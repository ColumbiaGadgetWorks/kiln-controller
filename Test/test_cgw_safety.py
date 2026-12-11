"""fork layer: lib/cgw_safety.py (watchdog, restart loop guard, contactor)
and its hooks in lib/oven.py, plus tools/pins-off.py"""

import importlib.util
import json
import os
import types

import pytest

import config
import cgw_safety
import lib.oven as oven_module
from lib.oven import Oven

HERE = os.path.dirname(__file__)


class FakePin:
    def __init__(self, value=False):
        self.value = value
        self.history = [value]

    def __setattr__(self, name, value):
        object.__setattr__(self, name, value)
        if name == "value" and "history" in self.__dict__:
            self.history.append(value)


class FakeOutput:
    """upstream Output's interface, with a fake heater pin"""

    def __init__(self, events):
        self.events = events
        self.off = False
        self.on = True
        self.shut_down = False
        self.heater = FakePin(False)

    def heat(self, sleepfor):
        self.heater.value = self.off if self.shut_down else self.on
        self.events.append(("heat", sleepfor))

    def cool(self, sleepfor):
        self.heater.value = self.off
        self.events.append(("cool", sleepfor))

    def shutdown(self):
        self.shut_down = True
        self.heater.value = self.off


@pytest.fixture
def contactor(monkeypatch):
    monkeypatch.setattr(cgw_safety.time, "sleep", lambda s: None)
    events = []
    out = FakeOutput(events)
    pin = FakePin(True)
    return cgw_safety.ContactorOutput(out, pin, invert=False), out, pin


########################################################################
# contactor


def test_contactor_starts_open(contactor):
    wrapped, out, pin = contactor
    assert pin.value is False
    assert wrapped.closed is False


def test_contactor_closes_before_the_ssr_switches_on(contactor):
    wrapped, out, pin = contactor
    wrapped.heat(1.0)
    assert pin.value is True
    assert out.heater.value is True
    # the ssr was held off while the contactor closed
    assert out.heater.history[-2:] == [False, True]


def test_contactor_stays_closed_between_duty_cycles(contactor):
    wrapped, out, pin = contactor
    wrapped.heat(1.0)
    wrapped.cool(1.0)  # off part of a duty cycle
    assert pin.value is True
    assert out.heater.value is False


def test_contactor_opens_when_heating_ends(contactor):
    wrapped, out, pin = contactor
    wrapped.heat(1.0)
    wrapped.cool(0)  # upstream: Oven.reset, end of autotune
    assert pin.value is False
    assert out.heater.value is False


def test_contactor_shutdown_latches_everything_off(contactor):
    wrapped, out, pin = contactor
    wrapped.heat(1.0)
    wrapped.shutdown()
    assert pin.value is False and out.heater.value is False
    wrapped.heat(1.0)
    assert pin.value is False and out.heater.value is False


def test_inverted_contactor():
    events = []
    out = FakeOutput(events)
    pin = FakePin(False)
    wrapped = cgw_safety.ContactorOutput(out, pin, invert=True)
    assert pin.value is True  # open
    wrapped.close()
    assert pin.value is False


def test_contactor_passes_through_output_attributes(contactor):
    wrapped, out, pin = contactor
    assert wrapped.heater is out.heater
    assert wrapped.off is False


def test_make_output_without_contactor(monkeypatch):
    monkeypatch.setattr(config, "gpio_contactor", None, raising=False)
    made = cgw_safety.make_output(lambda: "plain")
    assert made == "plain"


def test_make_output_negative_pin_means_none(monkeypatch):
    monkeypatch.setattr(config, "gpio_contactor", -1, raising=False)
    assert cgw_safety.make_output(lambda: "plain") == "plain"


def test_real_oven_reset_opens_the_contactor(monkeypatch, contactor):
    """upstream RealOven.reset() calls output.cool(0): the contactor relies
    on that to open when a firing ends or is stopped"""
    wrapped, out, pin = contactor
    oven = oven_module.RealOven.__new__(oven_module.RealOven)
    oven.output = wrapped
    monkeypatch.setattr(Oven, "reset", lambda self: None)
    wrapped.heat(1.0)
    oven_module.RealOven.reset(oven)
    assert pin.value is False


def test_real_oven_uses_make_output():
    import inspect

    src = inspect.getsource(oven_module.RealOven.__init__)
    assert "cgw_safety.make_output(Output)" in src


########################################################################
# watchdog heartbeat


def test_heartbeat_sends_ready_once_then_watchdog(monkeypatch):
    sent = []
    monkeypatch.setattr(cgw_safety.sdnotify, "ready", lambda: sent.append("READY"))
    monkeypatch.setattr(cgw_safety.sdnotify, "watchdog", lambda: sent.append("WATCHDOG"))
    monkeypatch.setattr(cgw_safety, "_notify", {"ready": False})
    monkeypatch.setattr(config, "watchdog_enabled", True, raising=False)
    cgw_safety.heartbeat()
    cgw_safety.heartbeat()
    assert sent == ["READY", "WATCHDOG", "WATCHDOG"]


def test_heartbeat_off_sends_no_watchdog(monkeypatch):
    sent = []
    monkeypatch.setattr(cgw_safety.sdnotify, "ready", lambda: sent.append("READY"))
    monkeypatch.setattr(cgw_safety.sdnotify, "watchdog", lambda: sent.append("WATCHDOG"))
    monkeypatch.setattr(cgw_safety, "_notify", {"ready": True})
    monkeypatch.setattr(config, "watchdog_enabled", False, raising=False)
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    cgw_safety.heartbeat()
    assert sent == []


def test_heartbeat_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("socket gone")

    monkeypatch.setattr(cgw_safety, "_notify", {"ready": True})
    monkeypatch.setattr(cgw_safety.sdnotify, "watchdog", boom)
    monkeypatch.setattr(config, "watchdog_enabled", True, raising=False)
    cgw_safety.heartbeat()


def test_oven_loop_calls_heartbeat(monkeypatch):
    beats = []
    monkeypatch.setattr(cgw_safety, "heartbeat", lambda: beats.append(1))
    oven = Oven.__new__(Oven)

    def stop():
        raise StopIteration

    oven._run_once = stop
    with pytest.raises(StopIteration):
        Oven.run(oven)
    assert beats == [1]


def test_sdnotify_without_systemd(monkeypatch):
    import sdnotify

    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert sdnotify.watchdog() is False


########################################################################
# restart loop guard


@pytest.fixture
def guard_files(tmp_path, monkeypatch):
    monkeypatch.setattr(cgw_safety, "LAST_EXIT_FILE", str(tmp_path / "last-exit"))
    monkeypatch.setattr(cgw_safety, "RESTARTS_FILE", str(tmp_path / "restarts.json"))
    monkeypatch.setattr(config, "watchdog_enabled", True, raising=False)
    monkeypatch.setattr(config, "restart_loop_minutes", 5, raising=False)
    monkeypatch.setenv("WATCHDOG_USEC", "90000000")
    return tmp_path


def test_guard_inactive_outside_systemd(tmp_path, monkeypatch):
    monkeypatch.setattr(cgw_safety, "RESTARTS_FILE", str(tmp_path / "restarts.json"))
    monkeypatch.delenv("WATCHDOG_USEC", raising=False)
    assert cgw_safety.resume_allowed(now=1000)[0] is True
    assert cgw_safety.resume_allowed(now=1001)[0] is True
    assert not (tmp_path / "restarts.json").exists()


def test_guard_allows_first_resume_refuses_second(guard_files):
    assert cgw_safety.resume_allowed(now=10000)[0] is True
    assert cgw_safety.resume_allowed(now=10000 + 4 * 60)[0] is False


def test_guard_allows_resume_after_the_window(guard_files):
    assert cgw_safety.resume_allowed(now=10000)[0] is True
    assert cgw_safety.resume_allowed(now=10000 + 6 * 60)[0] is True


def test_guard_off_with_watchdog_disabled(guard_files, monkeypatch):
    monkeypatch.setattr(config, "watchdog_enabled", False, raising=False)
    assert cgw_safety.resume_allowed(now=10000)[0] is True
    assert cgw_safety.resume_allowed(now=10001)[0] is True


def test_guard_survives_a_corrupt_history(guard_files):
    (guard_files / "restarts.json").write_text("{not json")
    assert cgw_safety.resume_allowed(now=10000)[0] is True


def test_restart_cause_watchdog(guard_files):
    (guard_files / "last-exit").write_text("watchdog 9990\n")
    cause = cgw_safety.restart_cause(now=10000)
    assert "watchdog" in cause
    assert not (guard_files / "last-exit").exists()


def test_restart_cause_old_file_is_a_power_cut(guard_files):
    (guard_files / "last-exit").write_text("success 100\n")
    assert cgw_safety.restart_cause(now=100000) == cgw_safety.POWER_CUT


def test_restart_cause_no_file_is_a_power_cut(guard_files):
    assert cgw_safety.restart_cause(now=100000) == cgw_safety.POWER_CUT


def test_automatic_restart_refused_by_the_guard(tmp_path, monkeypatch, guard_files):
    profiles_dir = tmp_path / "storage" / "profiles"
    profiles_dir.mkdir(parents=True)
    with open(profiles_dir / "test-fast.json", "w") as f:
        f.write(open(os.path.join(HERE, "test-fast.json")).read())
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({"state": "RUNNING", "runtime": 600, "profile": "test-fast", "cost": 1})
    )
    monkeypatch.setattr(config, "automatic_restarts", True)
    monkeypatch.setattr(config, "automatic_restart_state_file", str(state_file))
    monkeypatch.setattr(config, "kiln_profiles_directory", str(profiles_dir))
    monkeypatch.setattr(oven_module.time, "sleep", lambda s: None)
    (guard_files / "restarts.json").write_text(json.dumps([cgw_safety.time.time() - 60]))

    oven = Oven()
    oven.board = types.SimpleNamespace(temp_sensor=types.SimpleNamespace(temperature=lambda: 500))
    oven.ovenwatcher = types.SimpleNamespace(record=lambda *a, **k: None)
    alerts = []
    oven.alert_manager = types.SimpleNamespace(
        emit=lambda alert_id, context=None: alerts.append((alert_id, context))
    )
    started = []
    monkeypatch.setattr(Oven, "run_profile", lambda self, *a, **k: started.append(a))

    assert oven.automatic_restart() is False
    assert started == []
    assert oven.state == "IDLE"
    assert json.loads(state_file.read_text())["state"] == "IDLE"
    assert alerts and alerts[-1][0] == "restart_not_resumed"
    assert "twice" in alerts[-1][1]["reason"]


########################################################################
# tools/pins-off.py


def _pins_off():
    spec = importlib.util.spec_from_file_location(
        "pins_off", os.path.join(HERE, "..", "tools", "pins-off.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pins_off_commands_for_blinka_pins_and_contactor():
    pins_off = _pins_off()
    cfg = types.SimpleNamespace(
        gpio_heat=types.SimpleNamespace(id=23),
        gpio_heat_invert=False,
        gpio_contactor=24,
        gpio_contactor_invert=True,
    )
    assert pins_off.commands(cfg) == [(23, "dl"), (24, "dh")]


def test_pins_off_without_contactor():
    pins_off = _pins_off()
    cfg = types.SimpleNamespace(gpio_heat=types.SimpleNamespace(id=5), gpio_heat_invert=True)
    assert pins_off.commands(cfg) == [(5, "dh")]
