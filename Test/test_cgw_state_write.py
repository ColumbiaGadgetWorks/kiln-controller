"""fork layer: a restart file that cannot be written does not end a firing
(cgw_safety.save_state and its hooks in lib/oven.py)"""

import json
import types

import pytest

import cgw_safety
import config
import lib.oven as oven_module


@pytest.mark.parametrize("state", ["RUNNING", "PAUSED"])
def test_failed_state_write_keeps_firing(tmp_path, monkeypatch, state):
    monkeypatch.setattr(oven_module.SimulatedOven, "start", lambda self: None)
    monkeypatch.setattr(oven_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "automatic_restarts", True)
    monkeypatch.setattr(config, "automatic_restart_state_file", str(tmp_path / "state.json"))
    oven = oven_module.SimulatedOven()
    alerts = []
    oven._emit = lambda alert_id, **context: alerts.append(alert_id)
    data = json.dumps({"name": "glaze", "data": [[0, 200], [7200, 1000]]})
    oven.run_profile(oven_module.Profile(data), allow_seek=False)
    oven.state = state

    def full(fd):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(oven_module.os, "fsync", full)
        oven._run_once()
    assert oven.state == state and oven.heat > 0
    assert alerts == ["restart_state_not_saved"]
    oven._run_once()  # the disk works again
    assert json.loads((tmp_path / "state.json").read_text())["state"] == state


def test_other_errors_while_saving_still_end_the_firing():
    def broken():
        raise KeyError("bug")

    oven = types.SimpleNamespace(save_automatic_restart_state=broken)
    with pytest.raises(KeyError):
        cgw_safety.save_state(oven)
