#!/usr/bin/env python3
"""Drive the relay and safety contactor pins to "off". Fork layer, see FORK.md.

Run by systemd after the controller stops (ExecStopPost in the unit), so the
elements are off even when the process was killed (watchdog, OOM, SIGKILL)
and its own exit handler never ran. Uses the Pi's pinctrl tool (raspi-gpio
on older images). Never fails: a missing tool or pin is only reported.
"""

import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def bcm(value):
    """BCM number of a config.py pin: a blinka pin (board.D23) or a plain
    number. None when there is no pin."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    pin_id = getattr(value, "id", None)
    if isinstance(pin_id, int):
        return pin_id
    try:
        return int(str(value).lstrip("D"))
    except ValueError:
        return None


def commands(cfg):
    """(pin, level) pairs to set, level "dl" (drive low) or "dh" (high)"""
    out = []
    heat = bcm(getattr(cfg, "gpio_heat", None))
    if heat is not None:
        out.append((heat, "dh" if getattr(cfg, "gpio_heat_invert", False) else "dl"))
    contactor = bcm(getattr(cfg, "gpio_contactor", None))
    if contactor is not None:
        out.append((contactor, "dh" if getattr(cfg, "gpio_contactor_invert", False) else "dl"))
    return out


def main():
    try:
        import config
    except BaseException as e:  # config.py may sys.exit or fail to import
        print("pins-off: could not read config.py: %s" % e)
        return 0
    if getattr(config, "simulate", False):
        return 0
    tool = shutil.which("pinctrl") or shutil.which("raspi-gpio")
    if not tool:
        print("pins-off: neither pinctrl nor raspi-gpio found")
        return 0
    for pin, level in commands(config):
        cmd = [tool, "set", str(pin), "op", level]
        try:
            subprocess.run(cmd, timeout=5, check=False)
            print("pins-off: BCM %d %s" % (pin, level))
        except Exception as e:
            print("pins-off: %s failed: %s" % (" ".join(cmd), e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
