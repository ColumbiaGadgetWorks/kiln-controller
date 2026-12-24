#!/usr/bin/env python
"""Print what the current sensor reads, once a second, until Ctrl-C.

    venv/bin/python tools/test-current-sensor.py

Uses the ct_ settings in config.py, also while ct_sensor is still None. It
never touches the relay and may run next to the controller: start a short
firing and watch the amps change. See docs/current-sensor.md.
"""

import os
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path[:0] = [ROOT, os.path.join(ROOT, "lib")]


def main():
    import cgw_current

    sensor = cgw_current.Ads1115Ct()
    limit = cgw_current.threshold()
    while True:
        amps = sensor.measure()
        print("%6.2f A  %s" % (amps, "on" if amps >= limit else "off"), flush=True)
        time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
