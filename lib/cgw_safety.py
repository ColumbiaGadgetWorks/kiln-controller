"""ColumbiaGadgetWorks fork layer: safety additions on top of upstream.

Kept small and in its own module so syncing with upstream rarely conflicts.
lib/oven.py calls into it from four places (marked "fork layer"):

- heartbeat(): every pass of the oven control loop. Tells systemd the loop
  is alive (Type=notify + WatchdogSec in the unit). If the loop hangs,
  systemd restarts the service and the firing resumes.
- resume_allowed(): just before an automatic restart resumes a firing. A
  second resume within restart_loop_minutes means the problem is not fixed,
  so the firing is stopped instead (restart_not_resumed alert).
- make_output(): the relay output, wrapped with an optional safety
  contactor that is closed only while the elements are in use.

Settings live in the fork block at the end of config.py. Every one has a
default here, so a config.py without that block still works.
See FORK.md and docs/fork-safety.md.
"""

import json
import logging
import os
import threading
import time

import config
import sdnotify

log = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STORAGE_DIR = os.path.join(BASE_DIR, "storage")
# written by the unit's ExecStopPost: "<SERVICE_RESULT> <epoch seconds>"
LAST_EXIT_FILE = os.path.join(STORAGE_DIR, "last-exit")
# epoch seconds of recent automatic resumes
RESTARTS_FILE = os.path.join(STORAGE_DIR, "restarts.json")

CAUSES = {
    "watchdog": "the controller froze and was restarted by its watchdog",
    "success": "the controller service was restarted",
}
POWER_CUT = "the Pi lost power or rebooted"


def setting(name, default):
    return getattr(config, name, default)


def watchdog_enabled():
    return bool(setting("watchdog_enabled", True))


# ---------------------------------------------------------------------
# systemd watchdog

_notify = {"ready": False}


def heartbeat():
    """called by the oven thread on every loop pass. never raises."""
    try:
        if not _notify["ready"]:
            _notify["ready"] = True
            sdnotify.ready()
            _start_keepalive()
        if watchdog_enabled():
            sdnotify.watchdog()
    except Exception as e:
        log.error("watchdog heartbeat failed: %s" % e)


def _start_keepalive():
    """watchdog switched off in config.py while the unit still has
    WatchdogSec: keep systemd happy from a timer thread instead."""
    usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0)
    if not usec or watchdog_enabled():
        return

    def ping():
        while True:
            sdnotify.watchdog()
            time.sleep(usec / 2e6)

    threading.Thread(target=ping, name="watchdog-keepalive", daemon=True).start()


# ---------------------------------------------------------------------
# restart loop guard


def _atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def restart_cause(now=None):
    """why the controller restarted, from the file the unit's ExecStopPost
    leaves behind. the file is removed once read. a missing (or old) file
    means the process never got to stop: power cut or reboot."""
    now = time.time() if now is None else now
    try:
        with open(LAST_EXIT_FILE) as f:
            parts = f.read().split()
    except OSError:
        return POWER_CUT
    try:
        os.remove(LAST_EXIT_FILE)
    except OSError:
        pass
    if not parts:
        return POWER_CUT
    result = parts[0]
    try:
        when = float(parts[1])
    except (IndexError, ValueError):
        when = None
    window = float(setting("automatic_restart_window", 15)) * 60 + 300
    if when is not None and not (-60 <= now - when <= window):
        # left over from an older, unrelated stop
        return POWER_CUT
    return CAUSES.get(result, "the controller stopped unexpectedly (%s) and was restarted" % result)


def resume_allowed(now=None):
    """called once, just before a firing is resumed after a restart.
    returns (allow, cause). records the resume; a resume within
    restart_loop_minutes of the previous one is refused while the watchdog
    is on (the fork's 'second restart within the safety wait' rule).

    Only active under the systemd watchdog (WATCHDOG_USEC set, as with the
    unit in lib/init/), the only setup that restarts the controller by
    itself; a manual run or the test suite is never refused."""
    if not (watchdog_enabled() and os.environ.get("WATCHDOG_USEC")):
        return True, "not running under the systemd watchdog"
    now = time.time() if now is None else now
    cause = restart_cause(now)
    minutes = float(setting("restart_loop_minutes", 5))
    try:
        with open(RESTARTS_FILE) as f:
            restarts = [float(t) for t in json.load(f)]
    except (OSError, ValueError, TypeError):
        restarts = []
    recent = [t for t in restarts if 0 <= now - t <= minutes * 60]
    try:
        _atomic_write_json(RESTARTS_FILE, (restarts + [now])[-10:])
    except OSError as e:
        log.error("could not save restart history: %s" % e)
    allow = not recent
    if allow:
        log.warning("resuming the firing: %s" % cause)
    return allow, cause


def refuse_resume(oven, d, cause):
    """stop instead of resuming: return to idle, write the idle state so a
    later tick does not retry, and alert."""
    minutes = setting("restart_loop_minutes", 5)
    reason = (
        "the controller restarted twice within %s minutes (%s); the firing was stopped "
        "instead of resumed. Check the kiln and the controller before starting again."
        % (minutes, cause)
    )
    log.error("automatic restart refused: %s" % reason)
    try:
        runtime = float(d.get("runtime", 0) or 0)
    except (TypeError, ValueError):
        runtime = 0
    try:
        oven.reset()
        oven.save_automatic_restart_state()
    except Exception as e:
        log.error("could not clear the restart state: %s" % e)
    oven._emit(
        "restart_not_resumed",
        profile=d.get("profile"),
        runtime_minutes=round(runtime / 60),
        reason=reason,
    )


# ---------------------------------------------------------------------
# safety contactor


def board_pin(bcm):
    """BCM number -> blinka pin. config.py gives the contactor as a plain
    number so the fork block also loads where blinka does not."""
    import board

    return getattr(board, "D%d" % int(bcm))


def contactor_pin():
    pin = setting("gpio_contactor", None)
    if pin is None or (isinstance(pin, int) and pin < 0):
        return None
    return pin


class ContactorOutput(object):
    """the upstream Output (the SSR) plus a contactor wired in series with
    it. The contactor closes before the SSR first switches on and opens on
    cool(0), which upstream uses exactly where heating ends: Oven.reset
    (end or abort of a firing), the end of autotune and kiln-tuner.py.
    shutdown() opens both and latches them off."""

    SETTLE_SECONDS = 0.3

    def __init__(self, output, contactor, invert=False):
        self.output = output
        self.contactor = contactor
        self.c_off = bool(invert)
        self.closed = False
        self.contactor.value = self.c_off

    def __getattr__(self, name):
        # heater, on, off, shut_down... of the wrapped output
        return getattr(self.__dict__["output"], name)

    def close(self):
        if self.closed or getattr(self.output, "shut_down", False):
            return
        self.output.heater.value = self.output.off
        self.contactor.value = not self.c_off
        self.closed = True
        # let the contacts settle before the SSR switches any current
        time.sleep(self.SETTLE_SECONDS)

    def open(self):
        self.output.heater.value = self.output.off
        self.contactor.value = self.c_off
        self.closed = False

    def heat(self, sleepfor):
        self.close()
        self.output.heat(sleepfor)

    def cool(self, sleepfor):
        if sleepfor == 0:
            self.open()
        self.output.cool(sleepfor)

    def shutdown(self):
        self.output.shutdown()
        try:
            self.contactor.value = self.c_off
            self.closed = False
        except Exception:
            log.error("could not drive the contactor pin off", exc_info=True)


def make_output(output_cls):
    """the output RealOven uses: upstream's, wrapped with the contactor
    when config.gpio_contactor is set"""
    output = output_cls()
    pin = contactor_pin()
    if pin is None:
        return output
    import digitalio

    invert = bool(setting("gpio_contactor_invert", False))
    contactor = digitalio.DigitalInOut(board_pin(pin))
    # start open: an inverted contactor would close on a plain OUTPUT (low)
    contactor.switch_to_output(value=invert)
    log.info("safety contactor on BCM %s" % pin)
    return ContactorOutput(output, contactor, invert)
