"""ColumbiaGadgetWorks fork layer: web additions on top of upstream.

kiln-controller.py calls two functions (marked "fork layer"):

- refuse_unmigrated(): right after config.py is read. If the old fork's
  storage/settings.json is still there, config.py was never migrated
  (tools/migrate-fork-settings.py), so the controller would run on
  upstream's defaults instead of the kiln's settings. It exits with
  status 78, which the fork's systemd drop-in does not restart.
- install(): in main(), before the web server starts. Adds
    GET  /api/public-status     snapshot for the public status page (loopback only)
    GET  /api/cgw/backup        settings, schedules, alerts and firing history
    POST /api/cgw/restore       restore a backup (kiln idle, then restart)
    GET  /api/cgw/update        running version and update status
    POST /api/cgw/update        {"action": "check" | "install" | "rollback"}
    POST /api/cgw/power         {"action": "retry" | "ignore"}, see cgw_current.py
  and starts the public status page child process when it is switched on.

Backup, restore and update only answer requests from the local network
(no proxy headers, private or loopback address) that are not cross-site.
See FORK.md.
"""

import io
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time

import cgw_safety
import config

log = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OLD_SETTINGS_FILE = os.path.join(BASE_DIR, "storage", "settings.json")
EXIT_NOT_MIGRATED = 78  # EX_CONFIG

BACKUP_TYPE = "kiln-controller-backup"
BACKUP_VERSION = 2
MAX_BACKUP_BYTES = 64 * 1024 * 1024
# any plain file name: a hand-copied "Cone 6.json" is in the backup too
PROFILE_MEMBER_RE = re.compile(r"^storage/profiles/[^/\\\x00-\x1f]+\.json\Z")


def refuse_unmigrated(settings_file=OLD_SETTINGS_FILE, exit=sys.exit):
    if not os.path.exists(settings_file):
        return
    log.critical(
        "%s is from the old fork and config.py was not migrated. Run "
        "'venv/bin/python tools/migrate-fork-settings.py --from <backup of the old install>' "
        "first, see FORK.md. Not starting." % settings_file
    )
    exit(EXIT_NOT_MIGRATED)


# ---------------------------------------------------------------------
# request checks


def _remote_ip(request):
    try:
        return ipaddress.ip_address((request.environ.get("REMOTE_ADDR") or "").split("%")[0])
    except ValueError:
        return None


def is_loopback(request):
    ip = _remote_ip(request)
    proxied = request.get_header("X-Forwarded-For") or request.get_header("Forwarded")
    return ip is not None and ip.is_loopback and not proxied


def same_origin(request):
    """False when a browser opens a websocket from another website's page.
    Browsers do not stop that themselves, unlike for json posts, and always
    send Origin. Scripts such as kiln-logger.py may leave it out. A proxy that
    changes Host passes the original on in X-Forwarded-Host."""
    origin = request.environ.get("HTTP_ORIGIN")
    if not origin:
        return True
    site = origin.split("://", 1)[-1].lower()
    hosts = (request.environ.get("HTTP_HOST"), request.environ.get("HTTP_X_FORWARDED_HOST"))
    return site in [h.lower() for h in hosts if h]


def local_request_error(request):
    """why a request may not change the kiln's software or settings
    through these endpoints, or None"""
    if request.get_header("X-Forwarded-For") or request.get_header("Forwarded"):
        return "not allowed through a proxy; use the kiln's local address"
    ip = _remote_ip(request)
    if ip is None or not (ip.is_private or ip.is_loopback):
        return "only allowed from the local network"
    if request.method != "GET":
        origin = request.get_header("Origin")
        host = request.get_header("Host")
        if not origin or not host or origin.split("://", 1)[-1] != host:
            return "cross-site request refused"
    return None


# ---------------------------------------------------------------------
# backup and restore


def _db_snapshot(path):
    """a consistent copy of the sqlite firing db, as bytes"""
    with tempfile.TemporaryDirectory() as tmp:
        dest_path = os.path.join(tmp, "firings.db")
        src = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        dest = sqlite3.connect(dest_path)
        try:
            src.backup(dest)
        finally:
            src.close()
            dest.close()
        with open(dest_path, "rb") as f:
            return f.read()


def _add(tar, name, data):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = int(time.time())
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def backup_members():
    """(name in the backup, path on disk) of everything a backup holds"""
    members = [("config.py", os.path.join(BASE_DIR, "config.py"))]
    for name in ("alerts_state_file", "schedule_state_file"):
        path = getattr(config, name, None)
        if path:
            members.append(("storage/%s" % os.path.basename(path), path))
    profiles = config.kiln_profiles_directory
    try:
        names = sorted(os.listdir(profiles))
    except OSError:
        names = []
    for name in names:
        if name.endswith(".json"):
            members.append(("storage/profiles/%s" % name, os.path.join(profiles, name)))
    return members


def make_backup():
    """a .tar.gz of config.py, alerts, scheduled runs, profiles and the
    firing history db"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        manifest = {
            "type": BACKUP_TYPE,
            "version": BACKUP_VERSION,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "hostname": socket.gethostname(),
        }
        _add(tar, "manifest.json", json.dumps(manifest, indent=1).encode())
        for name, path in backup_members():
            try:
                with open(path, "rb") as f:
                    _add(tar, name, f.read())
            except OSError:
                continue
        db = getattr(config, "firing_db_file", None)
        if db and os.path.exists(db):
            try:
                _add(tar, "db/firings.db", _db_snapshot(db))
            except sqlite3.Error as e:
                log.error("backup: could not copy the firing db: %s" % e)
    return buf.getvalue()


class RestoreError(Exception):
    pass


def read_backup(data):
    """name -> bytes of a backup's members, checked. raises RestoreError."""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError):
        raise RestoreError("this is not a kiln-controller backup file (.tar.gz)")
    files = {}
    with tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            name = m.name
            allowed = name in (
                "manifest.json",
                "config.py",
                "storage/alerts.json",
                "storage/schedules.json",
                "db/firings.db",
            ) or PROFILE_MEMBER_RE.match(name)
            if not allowed:
                raise RestoreError("unexpected file in the backup: %s" % name)
            files[name] = tar.extractfile(m).read()
    try:
        manifest = json.loads(files.get("manifest.json", b"{}"))
    except ValueError:
        manifest = {}
    if manifest.get("type") != BACKUP_TYPE:
        raise RestoreError("this is not a kiln-controller backup file")
    for name, body in files.items():
        if name.endswith(".json"):
            try:
                json.loads(body)
            except ValueError:
                raise RestoreError("%s in the backup is not valid json" % name)
    if "config.py" in files:
        check_config(files["config.py"])
    return files


def check_config(body, python=sys.executable):
    """a config.py must at least load before it replaces the kiln's"""
    try:
        compile(body, "config.py", "exec")
    except SyntaxError as e:
        raise RestoreError("config.py in the backup does not compile: %s" % e)
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, "config.py"), "wb") as f:
            f.write(body)
        p = subprocess.run(
            [python, "-c", "import config"],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=60,
        )
    if p.returncode != 0:
        raise RestoreError(
            "config.py in the backup does not load: %s" % (p.stderr.strip()[-300:] or p.returncode)
        )


def _write(path, body):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".restore-tmp"
    with open(tmp, "wb") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def restore_files(files):
    """write a checked backup over the kiln's files. profiles are added or
    replaced, never deleted. returns what was restored."""
    done = []
    targets = {
        "config.py": os.path.join(BASE_DIR, "config.py"),
        "storage/alerts.json": getattr(config, "alerts_state_file", None),
        "storage/schedules.json": getattr(config, "schedule_state_file", None),
    }
    if "config.py" in files:
        shutil.copy2(targets["config.py"], targets["config.py"] + ".before-restore")
    for name, path in targets.items():
        if name in files and path:
            _write(path, files[name])
            done.append(name)
    for name, body in files.items():
        if PROFILE_MEMBER_RE.match(name):
            _write(os.path.join(config.kiln_profiles_directory, os.path.basename(name)), body)
            done.append(name)
    db = getattr(config, "firing_db_file", None)
    if "db/firings.db" in files and db:
        # copy page by page into the live db: sqlite locks it, so the
        # controller's own connection never sees a half-written file
        with tempfile.TemporaryDirectory() as tmp:
            src_path = os.path.join(tmp, "firings.db")
            with open(src_path, "wb") as f:
                f.write(files["db/firings.db"])
            src = sqlite3.connect(src_path)
            dest = sqlite3.connect(db)
            try:
                src.backup(dest)
            finally:
                src.close()
                dest.close()
        done.append("db/firings.db")
    return done


# ---------------------------------------------------------------------
# wiring into the upstream web app


def restart_controller(oven):
    """outputs off, then start the controller again in place, the way
    upstream's config editor does"""
    log.warning("restarting the controller (fork layer)")
    cgw_safety.planned_restart()
    try:
        oven.shutdown()
    finally:
        os.execv(sys.executable, [sys.executable] + sys.argv)


def from_any_thread(callback):
    """a function that any thread may call to run callback on the calling
    thread's gevent loop. Timers and greenlets belong to the loop of the
    thread that makes them: gevent.spawn_later() in the updater's thread
    never fires, because nothing runs a loop there."""
    import gevent

    wake = gevent.get_hub().loop.async_()
    wake.start(callback)
    return lambda: wake.send()


def restart_when_idle(oven, delay=3.0):
    """an update takes minutes on a Pi Zero, so a firing may have been
    started since it began: never restart under it"""
    import gevent

    gevent.sleep(delay)
    if oven.state != "IDLE":
        log.warning("updated, but the kiln is in use: restarting when it is idle")
    while oven.state != "IDLE":
        gevent.sleep(5)
    restart_controller(oven)


def install(app, oven, watcher, alert_manager, scheduler):
    import bottle
    import gevent

    import cgw_current
    import publicstatus
    from updater import Updater, UpdateError

    recorder = publicstatus.Recorder()
    watcher.add_observer(recorder)
    alert_manager.add_sink(recorder)
    updater = Updater(restart=from_any_thread(lambda: gevent.spawn(restart_when_idle, oven)))

    def refuse(message, status=400):
        bottle.response.status = status
        bottle.response.content_type = "application/json"
        return json.dumps({"success": False, "error": message})

    def kiln_busy():
        return oven.state != "IDLE"

    @app.get("/api/public-status")
    def api_public_status():
        if not getattr(config, "public_status", False) or not is_loopback(bottle.request):
            return refuse("not found", 404)
        bottle.response.content_type = "application/json"
        return json.dumps(publicstatus.snapshot(oven, watcher, recorder, scheduler))

    @app.get("/api/cgw/backup")
    def api_backup():
        error = local_request_error(bottle.request)
        if error:
            return refuse(error, 403)
        data = make_backup()
        bottle.response.content_type = "application/gzip"
        bottle.response.set_header(
            "Content-Disposition",
            'attachment; filename="kiln-backup-%s-%s.tar.gz"'
            % (socket.gethostname(), time.strftime("%Y%m%d")),
        )
        return data

    @app.post("/api/cgw/restore")
    def api_restore():
        error = local_request_error(bottle.request)
        if error:
            return refuse(error, 403)
        if kiln_busy():
            return refuse("stop the kiln before restoring")
        if (bottle.request.content_length or 0) > MAX_BACKUP_BYTES:
            return refuse("the file is too large for a backup")
        upload = bottle.request.files.get("backup")
        if upload is None:
            return refuse("no backup file uploaded")
        try:
            files = read_backup(upload.file.read(MAX_BACKUP_BYTES + 1))
            restored = restore_files(files)
        except (RestoreError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as e:
            log.error("restore failed: %s" % e)
            return refuse(str(e))
        log.warning("restored from backup: %s" % ", ".join(restored))
        gevent.spawn_later(2.0, restart_controller, oven)
        bottle.response.content_type = "application/json"
        return json.dumps(
            {"success": True, "restored": restored, "message": "Restored. Restarting."}
        )

    @app.get("/api/cgw/update")
    def api_update_info():
        info = updater.info()
        info["repo_url"] = getattr(config, "update_repo_url", "")
        info["branch"] = getattr(config, "update_branch", "main")
        bottle.response.content_type = "application/json"
        return json.dumps(info)

    @app.post("/api/cgw/update")
    def api_update():
        error = local_request_error(bottle.request)
        if error:
            return refuse(error, 403)
        try:
            body = json.loads(bottle.request.body.read() or b"{}")
        except ValueError:
            return refuse("invalid json")
        action = body.get("action")
        repo_url = (getattr(config, "update_repo_url", "") or "").strip()
        branch = (getattr(config, "update_branch", "main") or "main").strip()
        try:
            if action == "check":
                updater.check(repo_url, branch)
            elif action in ("install", "rollback"):
                if kiln_busy():
                    return refuse("stop the kiln before updating")
                if action == "install":
                    updater.install(repo_url, branch, force=bool(body.get("force")))
                else:
                    updater.rollback()
            else:
                return refuse("unknown action %r" % (action,))
        except UpdateError as e:
            return refuse(str(e))
        bottle.response.content_type = "application/json"
        return json.dumps({"success": True, "status": updater.status})

    # like Run and Stop (/api), so not limited to the local network. json only:
    # another site cannot send that without the browser asking first
    @app.post("/api/cgw/power")
    def api_power():
        action = (bottle.request.json or {}).get("action")
        if action not in ("retry", "ignore"):
            return refuse("unknown action %r" % (action,))
        if not cgw_current.answer(oven, action):
            return refuse("nothing is waiting for an answer")
        return {"success": True}

    if getattr(config, "public_status", False):
        gevent.spawn(run_public_status)


def run_public_status():
    """the status page server as a low-priority child process, restarted
    if it stops.

    Not gevent.subprocess: that makes gevent collect every child process
    of the controller, and the subprocess module then reports exit code 0
    for all of them. The updater would take a config.py merge conflict or
    code that does not compile for a success."""
    import gevent

    cmd = [
        sys.executable,
        os.path.join(BASE_DIR, "tools", "status-server.py"),
        "--port",
        str(int(getattr(config, "public_status_port", 8082))),
        "--source",
        "http://127.0.0.1:%d/api/public-status" % int(config.listening_port),
        "--exit-with-stdin",
    ]
    while True:
        try:
            # the pipe closes when the controller ends or restarts in place
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            log.info("public status page started on port %s" % cmd[3])
            while p.poll() is None:  # wait() would block the web server
                gevent.sleep(2)
            log.warning("public status page exited with code %s, restarting in 10s" % p.returncode)
        except Exception as e:
            log.error("public status page failed: %s, restarting in 10s" % e)
        gevent.sleep(10)
