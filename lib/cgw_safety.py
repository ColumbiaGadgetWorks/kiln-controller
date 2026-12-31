"""ColumbiaGadgetWorks fork layer: safety additions on top of upstream.

Kept small and in its own module so syncing with upstream rarely conflicts.
lib/oven.py calls into it from a few places (marked "fork layer"):

- heartbeat(): every pass of the oven control loop. Tells systemd the loop
  is alive (Type=notify + WatchdogSec in the unit). If the loop hangs,
  systemd restarts the service and the firing resumes.
- resume_allowed(): just before an automatic restart resumes a firing. A
  second resume within restart_loop_minutes means the problem is not fixed,
  so the firing is stopped instead (restart_not_resumed alert).
- check_stalled(): with the other emergency checks. Ends a firing whose kiln
  does not get warmer for stall_minutes although it should (lib/tuner.py
  uses the same StallWatch).
- idle_off(): every idle pass. Keeps the relay off while no firing runs.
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
from temp import delta_to_c, to_display

log = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
STORAGE_DIR = os.path.join(BASE_DIR, "storage")
# written by the unit's ExecStopPost: "<SERVICE_RESULT> <epoch seconds>"
LAST_EXIT_FILE = os.path.join(STORAGE_DIR, "last-exit")
# epoch seconds of recent automatic resumes
RESTARTS_FILE = os.path.join(STORAGE_DIR, "restarts.json")
NO_HISTORY = "the restart history could not be saved"

CAUSES = {
    "watchdog": "the controller froze and was restarted by its watchdog",
    "success": "the controller service was restarted",
}
POWER_CUT = "the Pi lost power or rebooted"
PLANNED = "the controller restarted to use the saved settings"
# set just before the controller restarts itself. os.execv keeps the
# environment; a start by systemd after a crash or freeze never has it.
PLANNED_ENV = "KILN_PLANNED_RESTART"


def setting(name, default):
    return getattr(config, name, default)


def watchdog_enabled():
    return bool(setting("watchdog_enabled", True))


# ---------------------------------------------------------------------
# systemd watchdog

_notify = {"ready": False}

# autotune drives the elements from its own thread. While it runs, a pass of
# the oven loop alone does not prove that somebody can switch the relay off.
TUNER_STALL_SECONDS = 60
_tuner = {"beat": None}


def tuner_beat():
    """called by the tuner on every pass while it controls the relay"""
    _tuner["beat"] = time.monotonic()


def tuner_done():
    """the tuner has switched the relay off and let go of the oven"""
    _tuner["beat"] = None


def tuner_hung():
    beat = _tuner["beat"]
    limit = TUNER_STALL_SECONDS + float(getattr(config, "sensor_time_wait", 2))
    return beat is not None and time.monotonic() - beat > limit


def heartbeat():
    """called by the oven thread on every loop pass. never raises."""
    try:
        if not _notify["ready"]:
            _notify["ready"] = True
            sdnotify.ready()
            _start_keepalive()
        if tuner_hung():
            log.error("autotune is hung; no watchdog heartbeat, so systemd restarts the controller")
            return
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


def planned_restart():
    """the controller is about to restart itself on purpose (a config save):
    the restart loop guard must not take that for a crash"""
    os.environ[PLANNED_ENV] = "1"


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
    itself; a manual run or the test suite is never refused.

    A restart the controller did on purpose is neither refused nor counted."""
    if os.environ.pop(PLANNED_ENV, None):
        log.warning("resuming the firing: %s" % PLANNED)
        return True, PLANNED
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
        # without the history a crash loop would look like a first restart
        # every time, so do not resume
        log.error("could not save restart history: %s" % e)
        return False, "%s; %s" % (cause, NO_HISTORY)
    allow = not recent
    if allow:
        log.warning("resuming the firing: %s" % cause)
    return allow, cause


def refuse_resume(oven, d, cause):
    """stop instead of resuming: return to idle, write the idle state so a
    later tick does not retry, and alert."""
    minutes = setting("restart_loop_minutes", 5)
    if cause.endswith(NO_HISTORY):
        what = "the controller restarted (%s)" % cause
    else:
        what = "the controller restarted twice within %s minutes (%s)" % (minutes, cause)
    reason = (
        "%s; the firing was stopped instead of resumed. "
        "Check the kiln and the controller before starting again." % what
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
        # the file may still say RUNNING: block the once-a-second retry, or
        # the firing would resume when restart_loop_minutes have passed
        oven.restart_file_stale = True
        log.error("could not clear the restart state: %s" % e)
    oven._emit(
        "restart_not_resumed",
        profile=d.get("profile"),
        runtime_minutes=round(runtime / 60),
        reason=reason,
    )


# ---------------------------------------------------------------------
# restart file


def save_state(oven):
    """save the restart file on every pass of a firing. A write that fails
    (full or worn SD card) only means that a restart would resume from an
    older state, or not at all: alert, and keep firing. Other errors still end
    the firing."""
    try:
        oven.save_automatic_restart_state()
    except OSError as e:
        log.error("could not save the restart state, the firing goes on: %s" % e)
        oven._emit(
            "restart_state_not_saved",
            error=str(e),
            profile=oven.profile.name if oven.profile else None,
        )


# ---------------------------------------------------------------------
# elements on, kiln not heating


class StallWatch(object):
    """notices a kiln that is asked to heat and does not: a dead element, an
    open relay, a tripped breaker or a thermocouple that is not in the kiln.

    upstream's heat_rate_too_low check looks only at rising segments, and
    measures time on the schedule's clock, which kiln_must_catch_up stops
    while the kiln is behind. This one uses real time and any segment."""

    def __init__(self):
        self.clear()

    def clear(self):
        self.since = None
        self.lowest = None

    def update(self, temp, wants_heat):
        """call every duty cycle, temp in celsius. returns the minutes
        without progress once that is too long, otherwise None. stall_minutes
        = 0 turns the check off."""
        limit = float(setting("stall_minutes", 45))
        if not wants_heat or limit <= 0:
            self.clear()
            return None
        now = time.monotonic()
        rise = delta_to_c(float(setting("stall_rise", 5.4)))
        if self.since is None or temp >= self.lowest + rise:
            self.since = now
            self.lowest = temp
            return None
        # a kiln that is still cooling must climb back from its lowest point
        self.lowest = min(self.lowest, temp)
        minutes = (now - self.since) / 60
        return minutes if minutes >= limit else None


def check_stalled(oven):
    """end a firing whose kiln has been colder than the pid control window
    for stall_minutes without getting warmer"""
    watch = oven.__dict__.setdefault("stall_watch", StallWatch())
    if oven.state not in ("RUNNING", "PAUSED"):
        watch.clear()
        return
    # a new firing starts afresh, also when it follows a stop right away
    run = getattr(oven, "run_sequence", None)
    if run != oven.__dict__.get("stall_watch_run"):
        oven.stall_watch_run = run
        watch.clear()
    temp = oven._current_temp()
    if temp is None:
        return
    behind = oven.target - temp > delta_to_c(config.pid_control_window)
    minutes = watch.update(temp, behind)
    if minutes is None:
        return
    watch.clear()
    log.error("emergency!!! elements on for %d minutes and the kiln is not heating" % minutes)
    oven._emit(
        "heat_rate_too_low",
        minutes=round(minutes),
        temperature=to_display(temp),
        target=to_display(oven.target),
        profile=oven.profile.name if oven.profile else None,
    )
    if not setting("ignore_heat_rate_too_low", False):
        oven.abort_run(reason="kiln not heating")


# ---------------------------------------------------------------------
# relay off while idle


def idle_off(oven):
    """called on every idle pass. Stop runs on another thread: when it lands
    between the pid result and the relay switching on, the control thread
    switches the relay on after the firing has ended, and at full power
    nothing switched it off again."""
    if oven.state != "IDLE":
        return
    oven.heat = 0
    output = getattr(oven, "output", None)
    if output is not None:
        output.cool(0)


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
