"""ColumbiaGadgetWorks fork layer: is the kiln switched on?

A clamp-on current transformer (CT) around one element wire, read by an
ADS1115 ADC over I2C, shows whether the elements really draw current. When a
firing starts they are switched on for a moment. No current means the kiln's
power switch or breaker is off: the firing then waits, elements off and
schedule held, until someone presses "Check again" or "Fire anyway".

Off unless ct_sensor is set in config.py. Called from (marked "fork layer"):

- hold(): lib/oven.py, every pass of a firing. True while it has to wait.
- idle_check() / check_soon(): the same check when a firing is scheduled for
  later, while the person who scheduled it is still at the kiln.
- check_tune(): lib/tuner.py, before an autotune.
- resumed(): lib/oven.py, a firing that continues after a restart.
- status() / answer(): the page, through get_state() and POST /api/cgw/power.

A sensor that cannot be read raises an alert but never holds a firing.
See docs/current-sensor.md.
"""

import logging
import math
import time

import cgw_safety
import config

log = logging.getLogger(__name__)

NO_POWER = "no_power"
SENSOR = "sensor"

# seconds the elements are on before measuring: contactor and SSR settle
SETTLE_SECONDS = 0.5
WINDOW_SECONDS = 0.25  # 15 mains cycles at 60 Hz

# ADS1115 registers and config bits
REG_CONVERSION = 0x00
REG_CONFIG = 0x01
MUX = {"diff_0_1": 0b000, "diff_2_3": 0b011, "a0": 0b100, "a1": 0b101, "a2": 0b110, "a3": 0b111}
PGA = {6.144: 0b000, 4.096: 0b001, 2.048: 0b010, 1.024: 0b011, 0.512: 0b100, 0.256: 0b101}


def setting(name, default):
    return getattr(config, name, default)


def enabled():
    return str(setting("ct_sensor", None) or "none").lower() != "none"


def threshold():
    return float(setting("ct_on_threshold", 2.0))


# ---------------------------------------------------------------------
# sensors


def rms(samples):
    """AC RMS: the DC part (bias voltage, ADC offset) is removed first"""
    if len(samples) < 2:
        return 0.0
    mean = sum(samples) / len(samples)
    return math.sqrt(sum((s - mean) ** 2 for s in samples) / len(samples))


class Ads1115Ct(object):
    """CT read by an ADS1115 in continuous mode at 860 samples/s"""

    def __init__(self):
        import board
        from adafruit_bus_device.i2c_device import I2CDevice

        self.full_scale = float(setting("ct_adc_range", 2.048))
        self.amps_per_volt = float(setting("ct_amps_per_volt", 30.0))
        mux = MUX[setting("ct_channel", "diff_0_1")]
        # MODE (bit 8) = 0: continuous. data rate 0b111: 860/s. comparator off.
        self.setup = (mux << 12) | (PGA[self.full_scale] << 9) | (0b111 << 5) | 0b11
        address = int(str(setting("ct_i2c_address", "0x48")), 0)
        self.device = I2CDevice(board.I2C(), address)

    def measure(self):
        """RMS amps over one window. raises when the ADC cannot be read."""
        samples = []
        buf = bytearray(2)
        with self.device as device:
            # every time: an ADC that lost power is back in single-shot mode,
            # where it repeats one old value, which would look like 0 A
            device.write(bytes([REG_CONFIG, self.setup >> 8, self.setup & 0xFF]))
            time.sleep(0.01)
            end = time.monotonic() + WINDOW_SECONDS
            while time.monotonic() < end:
                device.write_then_readinto(bytes([REG_CONVERSION]), buf)
                samples.append(int.from_bytes(buf, "big", signed=True))
        return rms(samples) * self.full_scale / 32768.0 * self.amps_per_volt


class SimulatedCt(object):
    """simulation mode: a kiln that is switched on"""

    amps = 40.0

    def measure(self):
        return self.amps


def make_sensor():
    kind = str(setting("ct_sensor", None)).lower()
    if kind != "ads1115":
        raise ValueError("ct_sensor %r is not known, use None or 'ads1115'" % kind)
    return SimulatedCt() if config.simulate else Ads1115Ct()


# ---------------------------------------------------------------------
# the check


class PowerCheck(object):
    """one oven's check. problem is what the page shows, None = nothing."""

    def __init__(self):
        self.sensor = None
        self.run = None  # run_sequence of the firing this is about
        self.pending = False  # pulse the elements on the next pass
        self.problem = None

    def begin(self, run):
        self.run = run
        self.pending = True
        self.problem = None

    def clear(self):
        self.pending = False
        self.problem = None


def _check(oven):
    return oven.__dict__.setdefault("power_check", PowerCheck())


def _pulse(oven):
    """switch the elements on for a moment. returns (amps, error): amps is
    None when the sensor could not be read."""
    check = _check(oven)
    output = getattr(oven, "output", None)  # a simulated oven has none
    try:
        if check.sensor is None:
            check.sensor = make_sensor()
        if output is not None:
            output.heat(SETTLE_SECONDS)
        return check.sensor.measure(), None
    except Exception as e:
        check.sensor = None  # set it up again next time
        log.error("current sensor: %s" % e, exc_info=True)
        return None, str(e) or repr(e)
    finally:
        if output is not None:
            output.cool(0)


def _no_power_message(amps):
    return (
        "The elements were switched on but no current flowed (%.1f A). "
        "Is the kiln's power switch on, and the breaker?" % amps
    )


def _run_check(oven, states, profile, waiting):
    """pulse and record the result. False if the oven moved on meanwhile
    (Stop, or a new firing), which makes the reading meaningless."""
    check = _check(oven)
    run = oven.run_sequence
    amps, error = _pulse(oven)
    # Stop and Run take this lock, so neither can land in the middle
    with oven._state_lock:
        if oven.state not in states or oven.run_sequence != run:
            return False
        if not check.pending:
            return True  # "Fire anyway" during the pulse
        check.pending = False
        if error is None and amps >= threshold():
            log.info("current sensor: the kiln has power (%.1f A)" % amps)
            check.problem = None
            return True
        if error is None:
            reason, message = NO_POWER, _no_power_message(amps)
        else:
            reason = SENSOR
            waiting = False
            message = (
                "The current sensor could not be read (%s), so nobody checked that the kiln is switched on."
                % error
            )
        check.problem = {"reason": reason, "message": message, "waiting": waiting}
    log.error("current sensor: %s" % message)
    oven._emit(
        "kiln_no_power" if reason == NO_POWER else "current_sensor_failed",
        profile=profile,
        reason=message,
        waiting=waiting,
    )
    return True


def hold(oven):
    """called on every pass of a firing, before anything heats. True: the
    kiln has no power, this pass is over."""
    if not enabled():
        return False
    check = _check(oven)
    if check.run != oven.run_sequence:
        check.begin(oven.run_sequence)
    if check.pending:
        profile = oven.profile.name if oven.profile else None
        if not _run_check(oven, ("RUNNING", "PAUSED"), profile, waiting=True):
            return True
    if not (check.problem and check.problem["waiting"]):
        return False
    with oven._state_lock:
        if oven.state not in ("RUNNING", "PAUSED"):
            return True
        oven.heat = 0
        oven.start_time = oven.get_start_time()  # the schedule waits too
    # keeps the restart file fresh, so a restart does not lose the firing
    cgw_safety.save_state(oven)
    oven.reset_if_emergency()
    oven.check_safety_detectors()
    time.sleep(oven.time_step)
    return True


def resumed(oven, saved):
    """a firing continues after a restart. It passed its check, or someone
    chose to fire anyway, so it is not held in the middle; unless it was
    still waiting for power."""
    was = saved.get("power_check")
    waiting = isinstance(was, dict) and was.get("waiting")
    check = _check(oven)
    check.begin(oven.run_sequence)
    check.pending = bool(waiting)


def check_soon(oven):
    """a firing was scheduled: check now, if the kiln is idle"""
    if enabled() and oven.state == "IDLE":
        _check(oven).pending = True


def idle_check(oven):
    """called on every idle pass"""
    check = _check(oven)
    if check.run is not None:
        # the firing this was about has ended
        check.run = None
        check.clear()
    if check.pending and enabled():
        _run_check(oven, ("IDLE",), None, waiting=False)


def check_tune(oven):
    """before an autotune. raises ValueError if the kiln has no power."""
    if not enabled():
        return
    amps, error = _pulse(oven)
    if error is None and amps < threshold() and oven.state == "TUNING":
        raise ValueError(_no_power_message(amps))


# ---------------------------------------------------------------------
# the page


def status(oven):
    """for get_state(): what is wrong, or None"""
    check = oven.__dict__.get("power_check")
    problem = check.problem if check else None
    if problem is None or (check.run is not None and check.run != oven.run_sequence):
        return None
    return dict(problem, checking=check.pending)


def answer(oven, action):
    """a button on the page: "retry", or "ignore" (fire anyway, or just
    dismiss the message)"""
    check = _check(oven)
    with oven._state_lock:
        if check.problem is None:
            return False
        if action == "retry":
            check.pending = True
        else:
            log.warning("current sensor: ignored by the user")
            check.clear()
    return True
