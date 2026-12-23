"""fork layer: the controller really restarts after an update, and its child
processes neither hide exit codes from the updater nor outlive a restart"""

import json
import os
import shutil
import subprocess
import sys
import threading
import types

import pytest

gevent = pytest.importorskip("gevent")

import cgw_layer

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def test_callback_from_another_thread_runs_on_the_main_loop():
    """the updater works in its own thread, where no gevent timer ever fires"""
    ran = []
    wake = cgw_layer.from_any_thread(lambda: ran.append(threading.get_ident()))
    t = threading.Thread(target=wake)
    t.start()
    t.join()
    for _ in range(100):
        if ran:
            break
        gevent.sleep(0.02)
    assert ran == [threading.get_ident()]


def test_update_does_not_restart_under_a_firing(monkeypatch):
    oven = types.SimpleNamespace(state="RUNNING")
    events = []

    def sleep(seconds):
        events.append(oven.state)
        if len(events) == 3:
            oven.state = "IDLE"

    monkeypatch.setattr(gevent, "sleep", sleep)
    monkeypatch.setattr(cgw_layer, "restart_controller", lambda o: events.append("restart"))
    cgw_layer.restart_when_idle(oven)
    assert events == ["RUNNING", "RUNNING", "RUNNING", "restart"]


def test_updater_is_given_a_restart_that_works_from_its_thread():
    with open(os.path.join(ROOT, "lib", "cgw_layer.py"), encoding="utf-8") as f:
        assert "Updater(restart=from_any_thread(" in f.read()


EXIT_CODES = """
import json, shutil, subprocess, sys, threading
import gevent
import cgw_layer

sys.executable = shutil.which("true")  # stands in for the status server
gevent.spawn(cgw_layer.run_public_status)
gevent.sleep(0.5)
codes = []


def work():
    for _ in range(10):
        # output captured, as the updater runs git: gevent then wins the
        # race for the exit code nearly every time
        p = subprocess.run(["sh", "-c", "sleep 0.05; exit 3"], capture_output=True)
        codes.append(p.returncode)


t = threading.Thread(target=work)
t.start()
while t.is_alive():
    gevent.sleep(0.005)
print(json.dumps(codes))
"""


@pytest.mark.skipif(not shutil.which("true"), reason="needs a posix system")
def test_status_page_does_not_hide_exit_codes():
    """gevent.subprocess collects every child of the process, and the
    updater then saw exit code 0 for failed git and compile checks"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([ROOT, os.path.join(ROOT, "lib")]))
    p = subprocess.run(
        [sys.executable, "-c", EXIT_CODES],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout.splitlines()[-1]) == [3] * 10


@pytest.mark.skipif(os.name != "posix", reason="needs a posix system")
def test_status_server_exits_when_the_controller_restarts():
    p = subprocess.Popen(
        [
            sys.executable,
            os.path.join(ROOT, "tools", "status-server.py"),
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--source",
            "http://127.0.0.1:9/",
            "--exit-with-stdin",
        ],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for line in p.stderr:
            if "public status page on port" in line:
                break
        assert p.poll() is None
        p.stdin.close()
        assert p.wait(timeout=20) == 0
    finally:
        p.kill()
        p.wait()
        p.stderr.close()
