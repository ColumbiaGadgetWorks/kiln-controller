"""fork layer: lib/cgw_layer.py (unmigrated guard, request checks, backup
and restore), lib/publicstatus.py and the hooks in kiln-controller.py"""

import io
import json
import os
import sqlite3
import tarfile
import types

import pytest

import config
import cgw_layer
import publicstatus

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


########################################################################
# unmigrated fork settings


def test_refuse_unmigrated_exits_78(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    codes = []
    cgw_layer.refuse_unmigrated(str(settings), exit=codes.append)
    assert codes == [78]


def test_no_old_settings_starts_normally(tmp_path):
    codes = []
    cgw_layer.refuse_unmigrated(str(tmp_path / "settings.json"), exit=codes.append)
    assert codes == []


def test_controller_hooks_are_in_place():
    with open(os.path.join(ROOT, "kiln-controller.py")) as f:
        src = f.read()
    assert "cgw_layer.refuse_unmigrated()" in src
    assert "cgw_layer.install(app, oven, ovenWatcher, alert_manager, scheduler)" in src


def test_dropin_does_not_restart_an_unmigrated_controller():
    with open(os.path.join(ROOT, "lib", "init", "kiln-controller.service.d", "cgw-fork.conf")) as f:
        conf = f.read()
    assert "RestartPreventExitStatus=%d" % cgw_layer.EXIT_NOT_MIGRATED in conf
    assert "WatchdogSec=" in conf and "Type=notify" in conf
    assert "tools/pins-off.py" in conf


########################################################################
# request checks


def request(addr="192.168.1.20", method="POST", headers=None):
    headers = dict(headers or {})
    return types.SimpleNamespace(
        environ={"REMOTE_ADDR": addr},
        method=method,
        get_header=lambda name, default=None: headers.get(name, default),
    )


def test_local_same_origin_post_is_allowed():
    req = request(headers={"Origin": "http://kiln:8081", "Host": "kiln:8081"})
    assert cgw_layer.local_request_error(req) is None


def test_cross_site_post_is_refused():
    req = request(headers={"Origin": "https://evil.example", "Host": "kiln:8081"})
    assert "cross-site" in cgw_layer.local_request_error(req)


def test_post_without_origin_is_refused():
    req = request(headers={"Host": "kiln:8081"})
    assert cgw_layer.local_request_error(req)


def test_public_address_is_refused():
    req = request(addr="8.8.8.8", method="GET")
    assert "local network" in cgw_layer.local_request_error(req)


def test_proxied_request_is_refused():
    req = request(addr="127.0.0.1", method="GET", headers={"X-Forwarded-For": "8.8.8.8"})
    assert "proxy" in cgw_layer.local_request_error(req)


def test_loopback_only_for_public_status_snapshot():
    assert cgw_layer.is_loopback(request(addr="127.0.0.1", method="GET"))
    assert not cgw_layer.is_loopback(request(addr="192.168.1.5", method="GET"))
    assert not cgw_layer.is_loopback(
        request(addr="127.0.0.1", method="GET", headers={"X-Forwarded-For": "1.2.3.4"})
    )


########################################################################
# backup and restore


@pytest.fixture
def kiln_dir(tmp_path, monkeypatch):
    base = tmp_path / "kiln"
    (base / "storage" / "profiles").mkdir(parents=True)
    (base / "db").mkdir()
    (base / "config.py").write_text("temp_scale = 'c'\n")
    (base / "storage" / "alerts.json").write_text('{"enabled": {}, "delivery": {}}')
    (base / "storage" / "schedules.json").write_text("[]")
    (base / "storage" / "profiles" / "bisque.json").write_text(
        '{"name": "bisque", "data": [[0, 20], [60, 100]], "temp_units": "c"}'
    )
    db = base / "db" / "firings.db"
    con = sqlite3.connect(str(db))
    con.execute("create table t (x)")
    con.execute("insert into t values (42)")
    con.commit()
    con.close()
    monkeypatch.setattr(cgw_layer, "BASE_DIR", str(base))
    monkeypatch.setattr(config, "alerts_state_file", str(base / "storage" / "alerts.json"))
    monkeypatch.setattr(config, "schedule_state_file", str(base / "storage" / "schedules.json"))
    monkeypatch.setattr(config, "kiln_profiles_directory", str(base / "storage" / "profiles"))
    monkeypatch.setattr(config, "firing_db_file", str(db))
    return base


def test_backup_holds_settings_profiles_and_history(kiln_dir):
    data = cgw_layer.make_backup()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = set(tar.getnames())
    assert {
        "manifest.json",
        "config.py",
        "storage/alerts.json",
        "storage/schedules.json",
        "storage/profiles/bisque.json",
        "db/firings.db",
    } <= names


def test_backup_restores_round_trip(kiln_dir, monkeypatch):
    data = cgw_layer.make_backup()
    # change everything, then restore
    (kiln_dir / "config.py").write_text("temp_scale = 'f'\n")
    (kiln_dir / "storage" / "profiles" / "bisque.json").write_text("{}")
    con = sqlite3.connect(str(kiln_dir / "db" / "firings.db"))
    con.execute("delete from t")
    con.commit()
    con.close()
    monkeypatch.setattr(cgw_layer, "check_config", lambda body: None)
    files = cgw_layer.read_backup(data)
    done = cgw_layer.restore_files(files)
    assert "config.py" in done and "db/firings.db" in done
    assert (kiln_dir / "config.py").read_text() == "temp_scale = 'c'\n"
    assert (kiln_dir / "config.py.before-restore").read_text() == "temp_scale = 'f'\n"
    assert json.loads((kiln_dir / "storage" / "profiles" / "bisque.json").read_text())["name"]
    con = sqlite3.connect(str(kiln_dir / "db" / "firings.db"))
    assert con.execute("select x from t").fetchall() == [(42,)]
    con.close()


def _tar(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def test_restore_refuses_paths_outside_the_kiln_files():
    manifest = json.dumps({"type": cgw_layer.BACKUP_TYPE}).encode()
    for bad in ("../../etc/passwd", "storage/profiles/../../x.json", "lib/oven.py"):
        with pytest.raises(cgw_layer.RestoreError):
            cgw_layer.read_backup(_tar({"manifest.json": manifest, bad: b"x"}))


def test_restore_refuses_other_files():
    with pytest.raises(cgw_layer.RestoreError):
        cgw_layer.read_backup(b"not a tarball")
    with pytest.raises(cgw_layer.RestoreError):
        cgw_layer.read_backup(_tar({"manifest.json": b'{"type": "something else"}'}))


def test_restore_refuses_a_broken_config():
    manifest = json.dumps({"type": cgw_layer.BACKUP_TYPE}).encode()
    with pytest.raises(cgw_layer.RestoreError):
        cgw_layer.read_backup(_tar({"manifest.json": manifest, "config.py": b"temp_scale = ("}))
    with pytest.raises(cgw_layer.RestoreError):
        cgw_layer.read_backup(
            _tar({"manifest.json": manifest, "config.py": b"raise SystemExit(3)\n"})
        )


def test_restore_accepts_a_loading_config():
    manifest = json.dumps({"type": cgw_layer.BACKUP_TYPE}).encode()
    files = cgw_layer.read_backup(
        _tar({"manifest.json": manifest, "config.py": b"temp_scale = 'c'\n"})
    )
    assert files["config.py"] == b"temp_scale = 'c'\n"


########################################################################
# public status page


class FakeSensor:
    def __init__(self, stale=0, has=True):
        self.stale = stale
        self.has = has

    def seconds_since_good_read(self):
        return self.stale

    def has_reading(self):
        return self.has


class FakeOven:
    def __init__(self, state="RUNNING", stale=0):
        self.state = state
        self.board = types.SimpleNamespace(temp_sensor=FakeSensor(stale))

    def get_state(self):
        return {
            "state": self.state,
            "temperature": 1000.4,
            "target": 1010.0,
            "heat": 1.0,
            "time_step": 2,
            "runtime": 3600,
            "totaltime": 7200,
            "profile": "cone-6",
            "cost": 9.99,
        }


def test_snapshot_while_firing(monkeypatch):
    monkeypatch.setattr(config, "public_status_title", "Test kiln", raising=False)
    recorder = publicstatus.Recorder()
    recorder.send(
        json.dumps({"state": "RUNNING", "run_started": 1, "runtime": 10, "temperature": 70})
    )
    recorder.send(
        json.dumps({"state": "RUNNING", "run_started": 1, "runtime": 12, "temperature": 72})
    )
    s = publicstatus.snapshot(FakeOven(), None, recorder, None, now=5)
    assert s["title"] == "Test kiln"
    assert s["temperature"] == 1000 and s["target"] == 1010
    assert s["heating_percent"] == 50
    assert s["progress_percent"] == 50.0 and s["remaining_s"] == 3600
    assert s["profile"] == "cone-6"
    assert s["graph"]["actual"] == [[10, 70], [12, 72]]
    # nothing that could be used to act, or that is private
    assert "cost" not in json.dumps(s)


def test_snapshot_hides_a_stale_temperature():
    s = publicstatus.snapshot(FakeOven(stale=120), None, publicstatus.Recorder(), None)
    assert s["temperature"] is None and s["sensor_ok"] is False
    assert s["issues"]


def test_snapshot_shows_a_scheduled_start():
    scheduler = types.SimpleNamespace(
        list=lambda: [
            {"profile": "late", "start_time": 2000, "fired": False, "status": "pending"},
            {"profile": "early", "start_time": 1000, "fired": False, "status": "pending"},
            {"profile": "done", "start_time": 10, "fired": True, "status": "fired"},
        ]
    )
    s = publicstatus.snapshot(FakeOven(state="IDLE"), None, None, scheduler)
    assert s["state"] == "SCHEDULED"
    assert s["scheduled_start"] == 1000 and s["profile"] == "early"


def test_snapshot_can_hide_error_details(monkeypatch):
    monkeypatch.setattr(config, "public_status_show_errors", False, raising=False)
    recorder = publicstatus.Recorder()
    recorder.deliver("relay_stuck_on", "Relay stuck on", "critical", {})
    s = publicstatus.snapshot(FakeOven(state="IDLE"), None, recorder, None)
    assert s["issues"] == [] and s["attention"] is True


def test_recorder_lists_only_recent_serious_alerts():
    clock = [1000.0]
    recorder = publicstatus.Recorder(clock=lambda: clock[0])
    recorder.deliver("run_started", "Run started", "info", {})
    recorder.deliver("relay_stuck_on", "Relay stuck on", "critical", {})
    assert [a["id"] for a in recorder.recent_alerts()] == ["relay_stuck_on"]
    clock[0] += publicstatus.ISSUE_SECONDS + 1
    assert recorder.recent_alerts() == []


def test_recorder_starts_a_new_graph_for_a_new_firing():
    recorder = publicstatus.Recorder()
    recorder.send(
        json.dumps({"state": "RUNNING", "run_started": 1, "runtime": 1, "temperature": 5})
    )
    recorder.send(
        json.dumps({"state": "RUNNING", "run_started": 2, "runtime": 1, "temperature": 6})
    )
    recorder.send(json.dumps({"type": "backlog", "profile": None}))
    recorder.send("not json")
    assert recorder.graph() == [(1, 6)]


def test_status_app_serves_only_reads():
    app = publicstatus.StatusApp()
    app.update(json.dumps({"time": 1, "state": "IDLE"}))
    out = {}

    def start_response(status, headers):
        out["status"] = status

    body = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": "/status.json"}, start_response))
    assert out["status"].startswith("200") and json.loads(body)["online"] is True
    app({"REQUEST_METHOD": "POST", "PATH_INFO": "/status.json"}, start_response)
    assert out["status"].startswith("405")
    app({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/control"}, start_response)
    assert out["status"].startswith("404")


########################################################################
# websockets from other sites


@pytest.mark.parametrize(
    "headers, allowed",
    [
        ({"Host": "kiln:8081", "Origin": "http://kiln:8081"}, True),
        ({"Host": "Kiln:8081", "Origin": "http://kiln:8081"}, True),
        ({"Host": "kiln:8081"}, True),  # a script, not a browser
        ({"Host": "kiln:8081", "Origin": "http://evil.example"}, False),
        ({"Host": "kiln:8081", "Origin": "http://kiln:80"}, False),
        ({"Host": "kiln:8081", "Origin": "http://kiln:8081.evil.example"}, False),
        ({"Host": "kiln:8081", "Origin": "null"}, False),
        (
            {
                "Host": "10.0.0.5:8081",
                "X-Forwarded-Host": "kiln.example",
                "Origin": "https://kiln.example",
            },
            True,
        ),
    ],
)
def test_same_origin(headers, allowed):
    environ = {"HTTP_" + k.upper().replace("-", "_"): v for k, v in headers.items()}
    request = types.SimpleNamespace(environ=environ)
    assert cgw_layer.same_origin(request) is allowed
