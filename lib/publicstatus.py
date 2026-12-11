"""Public, read-only kiln status page. Fork layer, see FORK.md.

The controller can start a small second web server (tools/status-server.py)
as a separate, low-priority child process. That server:

  - fetches a sanitized status snapshot from the controller over loopback
    (/api/public-status) every few seconds, whatever the number of visitors
  - serves GET / (the page), /status.css, /status.js and /status.json
    from memory, and nothing else: there is no code in it that can change
    the kiln, so a reverse proxy pointing at it can only ever show status
  - limits connections and times out slow clients, so a flood can take
    the status page down but not the control loop

See docs/public-status.md for putting it behind Nginx Proxy Manager.
This module must import without config.py (the child process only needs
StatusApp); snapshot() reads config and the oven passed to it.
"""

import json
import os
import threading
import time

STATIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "public", "status"))
GRAPH_POINTS = 200
OFFLINE_AFTER = 30  # seconds without a snapshot before "controller offline"
SENSOR_STALE_AFTER = 30  # seconds without a good thermocouple read
ISSUE_SECONDS = 30 * 60  # how long a critical or warning alert is listed
MAX_SAMPLES = 20000  # graph samples kept for one firing


def _r(v, nd=0):
    if v is None:
        return None
    v = round(v, nd)
    return int(v) if nd == 0 else v


def _thin(points, n=GRAPH_POINTS):
    if len(points) <= n:
        return points
    step = len(points) / float(n - 1)
    out = [points[int(i * step)] for i in range(n - 1)]
    out.append(points[-1])
    return out


class Recorder(object):
    """an OvenWatcher observer: keeps (runtime, temperature) of the current
    firing for the graph, and the recent critical and warning alerts (as an
    AlertManager sink) for the "needs attention" list"""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.run_started = None
        self.samples = []
        self.alerts = []

    # OvenWatcher observer interface
    def send(self, message):
        try:
            d = json.loads(message)
        except (TypeError, ValueError):
            return
        if d.get("type") == "backlog" or d.get("state") not in ("RUNNING", "PAUSED"):
            return
        with self.lock:
            if d.get("run_started") != self.run_started:
                self.run_started = d.get("run_started")
                self.samples = []
            if d.get("runtime") is not None and d.get("temperature") is not None:
                self.samples.append((d["runtime"], d["temperature"]))
                del self.samples[:-MAX_SAMPLES]

    # AlertManager sink interface
    def deliver(self, alert_id, label, criticality, context):
        if criticality not in ("critical", "warning"):
            return
        with self.lock:
            self.alerts.append({"time": self.clock(), "title": label, "id": alert_id})
            del self.alerts[:-20]

    def graph(self):
        with self.lock:
            return list(self.samples)

    def recent_alerts(self):
        now = self.clock()
        with self.lock:
            return [a for a in self.alerts if now - a["time"] <= ISSUE_SECONDS]


def _sensor_ok(oven):
    sensor = getattr(getattr(oven, "board", None), "temp_sensor", None)
    if sensor is None:
        return False
    try:
        if hasattr(sensor, "has_reading") and not sensor.has_reading():
            return False
        return sensor.seconds_since_good_read() <= SENSOR_STALE_AFTER
    except Exception:
        return False


def _next_schedule(scheduler):
    try:
        pending = [
            e
            for e in scheduler.list()
            if not e.get("fired") and e.get("status", "pending") in ("pending", "waiting")
        ]
    except Exception:
        return None
    return min(pending, key=lambda e: e.get("start_time") or 0) if pending else None


def snapshot(oven, watcher=None, recorder=None, scheduler=None, now=None):
    """what the public may see, in display units. Never settings, pins,
    alert urls, costs or anything that could be used to act."""
    import config
    from temp import to_display

    s = oven.get_state()  # temperatures already in the display scale
    state = s.get("state")
    active = state in ("RUNNING", "PAUSED", "TUNING")
    firing = state in ("RUNNING", "PAUSED")
    sensor_ok = _sensor_ok(oven)
    time_step = s.get("time_step") or 1
    out = {
        "title": getattr(config, "public_status_title", "Kiln") or "Kiln",
        "time": now if now is not None else time.time(),
        "unit": str(config.temp_scale).upper(),
        "state": state,
        "temperature": _r(s.get("temperature")) if sensor_ok else None,
        "sensor_ok": sensor_ok,
        "target": _r(s.get("target")) if active else None,
        "heating_percent": _r(min(1.0, (s.get("heat") or 0) / time_step) * 100) if active else 0,
        "simulate": bool(config.simulate),
    }
    show_profile = getattr(config, "public_status_show_profile", True)
    if firing:
        total = s.get("totaltime") or 0
        runtime = s.get("runtime") or 0
        out["progress_percent"] = _r(min(100.0, 100.0 * runtime / total), 1) if total else None
        out["remaining_s"] = _r(max(0, total - runtime)) if total else None
        out["profile"] = s.get("profile") if show_profile else None
    elif state == "IDLE" and scheduler is not None:
        entry = _next_schedule(scheduler)
        if entry:
            out["state"] = "SCHEDULED"
            out["scheduled_start"] = entry.get("start_time")
            out["profile"] = entry.get("profile") if show_profile else None
    issues = recorder.recent_alerts() if recorder is not None else []
    if not sensor_ok:
        issues = issues + [{"title": "Thermocouple", "message": "No temperature reading."}]
    if getattr(config, "public_status_show_errors", True):
        out["error"] = None
        out["issues"] = [{"title": i.get("title"), "message": i.get("message")} for i in issues]
    else:
        out["error"] = None
        out["issues"] = []
        # still say that something needs attention, without details
        out["attention"] = bool(issues)
    if firing and recorder is not None:
        out["graph"] = {"actual": [[_r(t), _r(c)] for (t, c) in _thin(recorder.graph())]}
        prof = getattr(watcher, "last_profile", None)
        if prof is not None:
            out["graph"]["profile"] = [[_r(t), _r(to_display(c))] for (t, c) in prof.data]
    return out


# ---------------------------------------------------------------------
# the child process' web app (plain WSGI, testable without gevent)

SECURITY_HEADERS = [
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    (
        "Content-Security-Policy",
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    ),
]

FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/status.css": ("status.css", "text/css; charset=utf-8"),
    "/status.js": ("status.js", "application/javascript; charset=utf-8"),
}


class StatusApp(object):
    """serves the page and the latest snapshot from memory"""

    def __init__(self, static_dir=STATIC_DIR, clock=time.time):
        self.clock = clock
        self.files = {}
        for path, (name, ctype) in FILES.items():
            with open(os.path.join(static_dir, name), "rb") as f:
                self.files[path] = (f.read(), ctype)
        self.lock = threading.Lock()
        self.body = None  # latest snapshot, JSON bytes
        self.last_ok = None  # when it was fetched
        self.last_seen = None  # the snapshot's own time

    def update(self, raw):
        """store a snapshot (bytes or str of JSON) from the controller"""
        data = json.loads(raw)
        with self.lock:
            self.body = json.dumps(dict(data, online=True), separators=(",", ":")).encode()
            self.last_ok = self.clock()
            self.last_seen = data.get("time")

    def status_body(self):
        with self.lock:
            fresh = self.last_ok is not None and self.clock() - self.last_ok <= OFFLINE_AFTER
            if fresh:
                return self.body
            return json.dumps({"online": False, "last_seen": self.last_seen}).encode()

    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        if method not in ("GET", "HEAD"):
            start_response(
                "405 Method Not Allowed",
                [("Allow", "GET, HEAD"), ("Content-Length", "0")] + SECURITY_HEADERS,
            )
            return [b""]
        if path == "/favicon.ico":
            start_response(
                "204 No Content", [("Cache-Control", "public, max-age=86400")] + SECURITY_HEADERS
            )
            return [b""]
        if path == "/status.json":
            body, ctype, cache = self.status_body(), "application/json", "public, max-age=5"
        elif path in self.files:
            (body, ctype), cache = self.files[path], "public, max-age=300"
        else:
            body = b"not found"
            start_response(
                "404 Not Found",
                [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))]
                + SECURITY_HEADERS,
            )
            return [b"" if method == "HEAD" else body]
        start_response(
            "200 OK",
            [("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", cache)]
            + SECURITY_HEADERS,
        )
        return [b"" if method == "HEAD" else body]
