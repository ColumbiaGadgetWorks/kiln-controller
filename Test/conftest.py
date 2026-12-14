import os
import sys
import threading

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LIB = os.path.join(ROOT, "lib")

for path in (ROOT, LIB):
    if path not in sys.path:
        sys.path.insert(0, path)


def _is_oven_thread(thread):
    return any(cls.__name__ == "Oven" for cls in type(thread).__mro__)


@pytest.fixture(autouse=True)
def no_leaked_oven_threads():
    """fail a test that leaves an oven control loop running. the loop
    never ends, and it reads the global config: a later test that points
    automatic_restart_state_file at its own tmp file gets that file
    resumed or rewritten under it (test_idle_tick_does_not_resume_a_
    firing_being_stopped failed this way on CI). patch Oven.start in a
    test that builds a SimulatedOven or RealOven."""
    before = {t for t in threading.enumerate() if _is_oven_thread(t)}
    yield
    leaked = [
        t for t in threading.enumerate() if _is_oven_thread(t) and t not in before and t.is_alive()
    ]
    assert not leaked, "test left an oven thread running: %s" % leaked
