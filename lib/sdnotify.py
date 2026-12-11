"""Minimal systemd notify protocol (no dependency). Fork layer, see FORK.md.

The service runs with Type=notify and WatchdogSec. The oven loop reports
every cycle (cgw_safety.heartbeat); if the loop hangs, systemd restarts the
service and the firing resumes. Does nothing when not started by systemd.
"""

import os
import socket


def _send(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr or not hasattr(socket, "AF_UNIX"):
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
        return True
    except OSError:
        return False


def ready():
    return _send("READY=1")


def watchdog():
    return _send("WATCHDOG=1")


def status(text):
    return _send("STATUS=%s" % text)
