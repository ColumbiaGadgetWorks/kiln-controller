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
# elements on, kiln not heating


@pytest.fixture
def clock(monkeypatch):
    """cgw_safety's monotonic clock, moved by hand"""
    now = types.SimpleNamespace(t=1000.0)
    monkeypatch.setattr(cgw_safety, "time", types.SimpleNamespace(monotonic=lambda: now.t))
    monkeypatch.setattr(config, "stall_minutes", 45, raising=False)
    monkeypatch.setattr(config, "stall_rise", 5.4, raising=False)  # 3 C on a F kiln
    monkeypatch.setattr(config, "temp_scale", "f")
    monkeypatch.setattr(config, "pid_control_window", 18)  # 10 C
    monkeypatch.setattr(config, "ignore_heat_rate_too_low", False, raising=False)
    return now


class StallOven:
    """what check_stalled needs of an Oven"""

    def __init__(self, temp=500.0, target=600.0):
        self.state = "RUNNING"
        self.run_sequence = 1
        self.profile = None
        self.temp = temp
        self.target = target
        self.alerts = []
        self.aborts = []

    def _current_temp(self):
        return self.temp

    def _emit(self, alert_id, **context):
        self.alerts.append(alert_id)

    def abort_run(self, reason="stopped"):
        self.aborts.append(reason)
        self.state = "IDLE"


def fire(oven, clock, minutes, rise_per_minute=0.0):
    for _ in range(minutes):
        cgw_safety.check_stalled(oven)
        if oven.state == "IDLE":
            return
        clock.t += 60
        oven.temp += rise_per_minute


@pytest.mark.parametrize("state", ["RUNNING", "PAUSED"])
@pytest.mark.parametrize("rate", [0.0, -1.0], ids=["flat", "cooling"])
def test_stall_ends_a_firing_that_does_not_heat(clock, state, rate):
    """a hold has no rising target, so upstream's check never fired"""
    oven = StallOven()
    oven.state = state
    fire(oven, clock, 44, rate)
    assert oven.aborts == []
    fire(oven, clock, 5, rate)
    assert oven.aborts == ["kiln not heating"]
    assert oven.alerts == ["heat_rate_too_low"]


def test_stall_leaves_a_slow_kiln_alone(clock):
    oven = StallOven(target=1000.0)
    fire(oven, clock, 600, rise_per_minute=0.1)  # 6 C an hour
    assert oven.aborts == [] and oven.alerts == []


def test_stall_ignores_a_kiln_at_its_target(clock):
    oven = StallOven(temp=595.0, target=600.0)
    fire(oven, clock, 600)
    assert oven.aborts == []


def test_stall_ignores_a_controlled_cooling(clock):
    oven = StallOven(temp=700.0, target=600.0)
    fire(oven, clock, 600)
    assert oven.aborts == []


def test_stall_timer_restarts_with_a_new_firing(clock):
    """time between two firings is not time without heat"""
    oven = StallOven()
    fire(oven, clock, 40)
    oven.state = "IDLE"
    clock.t += 3600
    oven.state = "RUNNING"
    oven.run_sequence = 2
    oven.temp = 100.0
    fire(oven, clock, 40)
    assert oven.aborts == []


def test_stall_only_alerts_when_told_to_ignore(clock, monkeypatch):
    monkeypatch.setattr(config, "ignore_heat_rate_too_low", True, raising=False)
    oven = StallOven()
    fire(oven, clock, 100)
    assert oven.aborts == []
    # once per stall_minutes, not on every duty cycle
    assert oven.alerts == ["heat_rate_too_low"] * 2


def test_stall_minutes_zero_turns_it_off(clock, monkeypatch):
    monkeypatch.setattr(config, "stall_minutes", 0, raising=False)
    oven = StallOven()
    fire(oven, clock, 600)
    assert oven.aborts == [] and oven.alerts == []


def test_emergency_checks_include_the_stall(monkeypatch):
    import inspect

    src = inspect.getsource(Oven.reset_if_emergency)
    assert "cgw_safety.check_stalled(self)" in src


########################################################################
# relay off while idle


def test_idle_pass_switches_the_relay_off(monkeypatch):
    """Stop between the pid result and the relay switching on used to leave
    the elements at full power while the kiln showed IDLE"""
    monkeypatch.setattr(oven_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(Oven, "automatic_restart", lambda self: False)
    oven = Oven()
    oven.output = FakeOutput([])
    oven.output.heat(0)
    oven.heat = 1.0
    assert oven.output.heater.value is True
    oven._run_once()
    assert oven.output.heater.value is False
    assert oven.heat == 0


def test_idle_off_leaves_a_firing_alone():
    oven = types.SimpleNamespace(state="RUNNING", heat=1.0, output=FakeOutput([]))
    oven.output.heat(0)
    cgw_safety.idle_off(oven)
    assert oven.output.heater.value is True and oven.heat == 1.0


def test_idle_off_without_a_relay():
    oven = types.SimpleNamespace(state="IDLE", heat=1.0)  # simulated oven
    cgw_safety.idle_off(oven)
    assert oven.heat == 0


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


########################################################################
# restarts on purpose


@pytest.fixture
def restarts(tmp_path, monkeypatch):
    monkeypatch.setenv("WATCHDOG_USEC", "90000000")
    monkeypatch.setenv(cgw_safety.PLANNED_ENV, "")  # put back after the test
    monkeypatch.setattr(cgw_safety, "RESTARTS_FILE", str(tmp_path / "restarts.json"))
    monkeypatch.setattr(cgw_safety, "LAST_EXIT_FILE", str(tmp_path / "last-exit"))


def test_config_saves_do_not_trip_the_restart_loop_guard(restarts):
    for now in (1000, 1060, 1120):
        cgw_safety.planned_restart()
        assert cgw_safety.resume_allowed(now) == (True, cgw_safety.PLANNED)


def test_crashes_after_a_config_save_still_trip_the_guard(restarts):
    cgw_safety.planned_restart()
    assert cgw_safety.resume_allowed(1000)[0] is True
    assert cgw_safety.resume_allowed(1060)[0] is True  # first crash
    assert cgw_safety.resume_allowed(1120)[0] is False  # second


def test_config_editor_marks_its_restart():
    with open(os.path.join(HERE, "..", "kiln-controller.py"), encoding="utf-8") as f:
        source = f.read()
    restart = source[source.index("def _do_restart") : source.index("os.execv(")]
    assert "cgw_safety.planned_restart()" in restart


def test_no_resume_when_the_restart_history_cannot_be_saved(monkeypatch, tmp_path):
    monkeypatch.setenv("WATCHDOG_USEC", "90000000")
    monkeypatch.setattr(config, "watchdog_enabled", True, raising=False)
    monkeypatch.setattr(cgw_safety, "RESTARTS_FILE", str(tmp_path / "missing" / "r.json"))
    monkeypatch.setattr(cgw_safety, "restart_cause", lambda now: "power cut")

    def fail(*a):
        raise OSError("read-only file system")

    monkeypatch.setattr(cgw_safety, "_atomic_write_json", fail)
    allow, cause = cgw_safety.resume_allowed(now=10000)
    assert allow is False
    assert "could not be saved" in cause


def test_a_hung_autotune_stops_the_watchdog_heartbeat(monkeypatch):
    sent = []
    clock = [100.0]
    monkeypatch.setattr(cgw_safety.sdnotify, "watchdog", lambda: sent.append(1))
    monkeypatch.setattr(cgw_safety.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cgw_safety, "watchdog_enabled", lambda: True)
    monkeypatch.setitem(cgw_safety._notify, "ready", True)
    monkeypatch.setitem(cgw_safety._tuner, "beat", None)
    cgw_safety.tuner_beat()
    clock[0] += 5
    cgw_safety.heartbeat()
    assert len(sent) == 1
    clock[0] += 120
    cgw_safety.heartbeat()
    assert len(sent) == 1
    cgw_safety.tuner_done()
    cgw_safety.heartbeat()
    assert len(sent) == 2
