"""fork layer: lib/cgw_current.py (is the kiln switched on) and its hooks in
lib/oven.py, lib/tuner.py and the web api"""

import json
import math
import sys
import types

import pytest

import cgw_current
import config
import lib.oven as oven_module
from lib.oven import Profile, SimulatedOven


class FakeCt:
    def __init__(self, amps=40.0):
        self.amps = amps
        self.error = None
        self.reads = 0
        self.during = None  # called in the middle of a measurement

    def measure(self):
        self.reads += 1
        if self.during:
            self.during()
        if self.error:
            raise self.error
        return self.amps


class FakeOutput:
    def __init__(self):
        self.events = []

    def heat(self, seconds):
        self.events.append("on")

    def cool(self, seconds):
        self.events.append("off")

    def shutdown(self):
        pass


@pytest.fixture
def ct(monkeypatch):
    sensor = FakeCt()
    monkeypatch.setattr(config, "ct_sensor", "ads1115", raising=False)
    monkeypatch.setattr(cgw_current, "make_sensor", lambda: sensor)
    return sensor


@pytest.fixture
def oven(tmp_path, monkeypatch, ct):
    monkeypatch.setattr(SimulatedOven, "start", lambda self: None)
    monkeypatch.setattr(config, "automatic_restarts", True)
    monkeypatch.setattr(config, "automatic_restart_state_file", str(tmp_path / "state.json"))
    # the module object is shared, so this covers every sleep in the loop
    monkeypatch.setattr(oven_module.time, "sleep", lambda s: None)
    oven = SimulatedOven()
    oven.output = FakeOutput()
    oven.alerts = []
    oven._emit = lambda alert_id, **context: oven.alerts.append(alert_id)
    return oven


def profile():
    return Profile(json.dumps({"name": "glaze", "data": [[0, 200], [7200, 1000]]}))


def start(oven, passes=1):
    oven.run_profile(profile(), allow_seek=False)
    for _ in range(passes):
        oven._run_once()


def test_off_by_default(oven, monkeypatch, ct):
    monkeypatch.setattr(config, "ct_sensor", None)
    ct.amps = 0
    start(oven, 3)
    assert ct.reads == 0 and oven.output.events == []
    assert oven.get_state()["power_check"] is None


def test_kiln_on_fires_and_checks_once(oven, ct):
    start(oven, 3)
    assert ct.reads == 1
    assert oven.output.events == ["on", "off"]
    assert oven.heat > 0 and oven.alerts == []


def test_kiln_off_waits_with_the_elements_off(oven, ct):
    ct.amps = 0.1
    start(oven, 5)
    problem = oven.get_state()["power_check"]
    assert problem["reason"] == "no_power" and problem["waiting"] is True
    assert "power switch" in problem["message"]
    assert oven.state == "RUNNING" and oven.heat == 0
    assert oven.runtime == 0  # the schedule waits too
    assert ct.reads == 1  # no pulses while waiting
    assert oven.output.events == ["on", "off"]
    assert oven.alerts == ["kiln_no_power"]


def test_check_again(oven, ct):
    ct.amps = 0.1
    start(oven, 2)
    assert cgw_current.answer(oven, "retry") is True
    assert oven.get_state()["power_check"]["checking"] is True
    oven._run_once()  # still off
    assert oven.get_state()["power_check"]["waiting"] is True
    ct.amps = 40
    cgw_current.answer(oven, "retry")
    oven._run_once()
    assert oven.get_state()["power_check"] is None
    assert oven.heat > 0


def test_fire_anyway_lasts_for_this_firing_only(oven, ct):
    ct.amps = 0.1
    start(oven, 2)
    cgw_current.answer(oven, "ignore")
    oven._run_once()
    assert oven.heat > 0 and oven.get_state()["power_check"] is None
    oven.abort_run()
    start(oven, 1)
    assert oven.get_state()["power_check"]["waiting"] is True


def test_stop_while_waiting(oven, ct):
    ct.amps = 0.1
    start(oven, 2)
    oven.abort_run()
    oven._run_once()
    assert oven.state == "IDLE" and oven.get_state()["power_check"] is None
    assert cgw_current.answer(oven, "retry") is False


def test_stop_during_the_pulse_is_not_reported_as_no_power(oven, ct):
    ct.amps = 0.1
    ct.during = oven.abort_run
    start(oven, 1)
    assert oven.state == "IDLE" and oven.alerts == []
    assert oven.output.events[-1] == "off"


def test_pause_and_resume_while_waiting(oven, ct):
    ct.amps = 0.1
    start(oven, 1)
    oven.state = "PAUSED"
    oven._run_once()
    assert oven.state == "PAUSED" and oven.heat == 0


def test_unreadable_sensor_warns_and_fires(oven, ct):
    ct.error = OSError("Remote I/O error")
    start(oven, 2)
    assert oven.alerts == ["current_sensor_failed"]
    problem = oven.get_state()["power_check"]
    assert problem["reason"] == "sensor" and problem["waiting"] is False
    assert oven.heat > 0
    assert oven.output.events == ["on", "off"]


def restart(oven):
    """what a new process does with the restart file the old one left"""
    oven.reset()
    oven.run_sequence = 0
    del oven.__dict__["power_check"]
    oven.automatic_restart()


def test_a_resumed_firing_is_not_held(oven, ct):
    start(oven, 2)
    ct.amps = 0.1
    restart(oven)
    oven._run_once()
    assert ct.reads == 1 and oven.heat > 0


def test_a_firing_that_was_waiting_still_waits_after_a_restart(oven, ct):
    ct.amps = 0.1
    start(oven, 2)
    restart(oven)
    oven._run_once()
    assert oven.state == "RUNNING" and oven.heat == 0
    assert oven.get_state()["power_check"]["waiting"] is True


def test_scheduling_checks_right_away(oven, ct):
    ct.amps = 0.1
    cgw_current.check_soon(oven)
    oven._run_once()
    oven._run_once()
    assert ct.reads == 1 and oven.alerts == ["kiln_no_power"]
    assert oven.get_state()["power_check"]["waiting"] is False
    # and again when it starts
    start(oven, 1)
    assert ct.reads == 2 and oven.get_state()["power_check"]["waiting"] is True


def test_scheduling_while_firing_does_not_pulse(oven, ct):
    start(oven, 1)
    cgw_current.check_soon(oven)
    oven._run_once()
    assert ct.reads == 1


def test_autotune_does_not_start_without_power(oven, ct):
    from tuner import Tuner

    ct.amps = 0.1
    tuner = Tuner(oven)
    tuner._record = lambda target: pytest.fail("the tune started")
    tuner.start(100)
    assert tuner.state == tuner.ERROR and "power switch" in tuner.error
    assert oven.state == "IDLE"


def test_unknown_sensor_setting(monkeypatch):
    monkeypatch.setattr(config, "ct_sensor", "ads1015", raising=False)
    with pytest.raises(ValueError, match="ads1015"):
        cgw_current.make_sensor()


########################################################################
# ADS1115


class FakeAds1115:
    """an ADC behind adafruit's I2CDevice: a 60 Hz sine on 1.65 V"""

    volts_rms = 0.5
    written = []

    def __init__(self, i2c, address):
        self.address = address
        self.n = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, data):
        self.written.append(bytes(data))

    def write_then_readinto(self, out, buf):
        assert bytes(out) == b"\x00"
        volts = 0.05 + self.volts_rms * math.sqrt(2) * math.sin(2 * math.pi * 60 * self.n / 860)
        self.n += 1
        buf[:] = int(volts / 2.048 * 32768).to_bytes(2, "big", signed=True)


def test_ads1115_reading(monkeypatch):
    monkeypatch.setitem(sys.modules, "board", types.SimpleNamespace(I2C=lambda: None))
    monkeypatch.setitem(
        sys.modules,
        "adafruit_bus_device.i2c_device",
        types.SimpleNamespace(I2CDevice=FakeAds1115),
    )
    monkeypatch.setattr(config, "ct_amps_per_volt", 60.0, raising=False)
    sensor = cgw_current.Ads1115Ct()
    assert sensor.device.address == 0x48
    assert sensor.measure() == pytest.approx(30.0, rel=0.02)  # 0.5 V x 60 A/V
    # A0 - A1, +/-2.048 V, continuous, 860/s, comparator off
    assert FakeAds1115.written == [bytes([0x01, 0b00000100, 0b11100011])]
