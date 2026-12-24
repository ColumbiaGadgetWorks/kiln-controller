#!/usr/bin/env python3
"""Move an old ColumbiaGadgetWorks fork install's settings onto upstream's
config.py. Fork layer, see FORK.md ("Upgrading from the old fork").

The old fork kept its settings in storage/settings.json (Celsius inside),
with config.py only as defaults. Upstream keeps them in config.py, in the
display scale, plus storage/alerts.json for alerts. This script reads a
copy of the old install and writes the new files:

    venv/bin/python tools/migrate-fork-settings.py --from ../kiln-controller.pre-sync

- config.py: upstream's committed config.py with the kiln's values put in;
  the previous file is kept as config.py.pre-migration
- storage/alerts.json: which alerts are on, and the ntfy/webhook url
- storage/profiles: schedules renamed where upstream needs a stricter name,
  temp_units made explicit, notes kept as the description
- storage/settings.json is renamed to settings.json.migrated, so the
  controller agrees to start (it refuses while that file exists)

It refuses while the old install has a firing in progress or a delayed
start waiting. Run with --dry-run first to see every value it would write.
Running it again from the same --from copy gives the same result.
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import types

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
FORK_REPO_URLS = ("https://github.com/adman234/kiln-controller",)
NEW_REPO_URL = "https://github.com/ColumbiaGadgetWorks/kiln-controller"
TC_TYPE_BY_INT = {0: "B", 1: "E", 2: "J", 3: "K", 4: "N", 5: "R", 6: "S", 7: "T"}
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
IGNORE_KEYS = (
    "ignore_temp_too_high",
    "ignore_tc_lost_connection",
    "ignore_tc_short_errors",
    "ignore_tc_unknown_error",
    "ignore_tc_cold_junction_range_error",
    "ignore_tc_range_error",
    "ignore_tc_cold_junction_temp_high",
    "ignore_tc_cold_junction_temp_low",
    "ignore_tc_temp_high",
    "ignore_tc_temp_low",
    "ignore_tc_voltage_error",
    "ignore_tc_too_many_errors",
)
# upstream's config.py defaults that are temperatures written for
# temp_scale "f" and that the fork has no value for
UPSTREAM_F_DELTAS = ("emergency_heat_rate", "temp_implausible_jump")


class MigrationError(Exception):
    pass


# ---------------------------------------------------------------------
# reading the old install


def f_to_c(v):
    return (v - 32) * 5.0 / 9.0


def c_to_f(v):
    return v * 9.0 / 5.0 + 32


def _stub_modules():
    """config.py files may import blinka and adafruit modules; give them
    harmless stand-ins so the old config can be read anywhere"""

    class Pin(object):
        def __init__(self, n):
            self.id = n

    board = types.ModuleType("board")
    for n in range(0, 41):
        setattr(board, "D%d" % n, Pin(n))
    tc = types.SimpleNamespace(**{v: k for k, v in TC_TYPE_BY_INT.items()})
    max31856 = types.ModuleType("adafruit_max31856")
    max31856.ThermocoupleType = tc
    return {"board": board, "adafruit_max31856": max31856}


def load_old_config(path):
    """the old config.py's top-level names. it is the kiln's own file, run
    with stand-in hardware modules."""
    saved = {k: sys.modules.get(k) for k in ("board", "adafruit_max31856")}
    sys.modules.update(_stub_modules())
    ns = {"__file__": path, "__name__": "old_config"}
    try:
        with open(path) as f:
            code = compile(f.read(), path, "exec")
        exec(code, ns)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return types.SimpleNamespace(**{k: v for k, v in ns.items() if not k.startswith("__")})


def pin_number(value, default):
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    pin_id = getattr(value, "id", None)
    if isinstance(pin_id, int):
        return pin_id
    try:
        return int(str(value).lstrip("D"))
    except ValueError:
        return default


def fork_defaults(cfg):
    """the fork's lib/settings.py defaults_from_config(): config.py values
    in internal units (Celsius), for every setting settings.json may lack"""
    scale = str(getattr(cfg, "temp_scale", "f")).lower()
    g = lambda name, default: getattr(cfg, name, default)  # noqa: E731

    def temp(name, default_c):
        if not hasattr(cfg, name):
            return default_c
        v = float(getattr(cfg, name))
        return f_to_c(v) if scale == "f" else v

    def delta(name, default_c):
        if not hasattr(cfg, name):
            return default_c
        v = float(getattr(cfg, name))
        return v * 5.0 / 9.0 if scale == "f" else v

    kp, ki, kd = float(g("pid_kp", 10)), float(g("pid_ki", 80)), float(g("pid_kd", 200))
    if scale == "f":
        kp, ki, kd = kp * 1.8, ki / 1.8, kd * 1.8
    if hasattr(cfg, "sensor_board"):
        board = cfg.sensor_board
    elif getattr(cfg, "max31856", 0):
        board = "max31856"
    else:
        board = "max31855"
    tc = g("thermocouple_type", "K")
    if isinstance(tc, int):
        tc = TC_TYPE_BY_INT.get(tc, "K")
    tc = str(tc).upper()
    pins_given = all(hasattr(cfg, p) for p in ("spi_sclk", "spi_miso", "spi_mosi"))
    d = {
        "temp_scale": scale if scale in ("c", "f") else "f",
        "time_scale_profile": g("time_scale_profile", "m"),
        "time_scale_slope": g("time_scale_slope", "h"),
        "kw_elements": float(g("kw_elements", 9.46)),
        "kwh_rate": float(g("kwh_rate", 0.15)),
        "currency_type": str(g("currency_type", "$")),
        "emergency_shutoff_temp": temp("emergency_shutoff_temp", 1288.0),
        "seek_start": bool(g("seek_start", True)),
        "kiln_must_catch_up": bool(g("kiln_must_catch_up", True)),
        "pid_control_window": delta("pid_control_window", 3.0),
        "throttle_below_temp": temp("throttle_below_temp", 150.0),
        "throttle_percent": int(g("throttle_percent", 20)),
        "automatic_restarts": bool(g("automatic_restarts", True)),
        "automatic_restart_window": int(g("automatic_restart_window", 60)),
        "pid_kp": kp,
        "pid_ki": ki,
        "pid_kd": kd,
        "sensor_board": board,
        "thermocouple_type": tc,
        "thermocouple_offset": delta("thermocouple_offset", 0.0),
        "ac_freq_50hz": bool(g("ac_freq_50hz", False)),
        "temperature_average_samples": int(g("temperature_average_samples", 10)),
        "spi_mode": g("spi_mode", "software" if pins_given else "hardware"),
        "spi_sclk": pin_number(g("spi_sclk", None), 17),
        "spi_miso": pin_number(g("spi_miso", None), 27),
        "spi_mosi": pin_number(g("spi_mosi", None), 10),
        "spi_cs": pin_number(g("spi_cs", None), 22),
        "gpio_heat": pin_number(g("gpio_heat", None), 23),
        "gpio_heat_invert": bool(g("gpio_heat_invert", False)),
        "sensor_time_wait": float(g("sensor_time_wait", 2)),
        "simulate": bool(g("simulate", True)),
        "sim_speedup_factor": int(g("sim_speedup_factor", 1)),
        "web_password": str(g("web_password", "")),
        "ct_sensor": str(g("ct_sensor", "none")),
        "ct_prefire_check": bool(g("ct_prefire_check", True)),
        "ct_i2c_address": str(g("ct_i2c_address", "0x48")),
        "ct_channel": str(g("ct_channel", "diff_0_1")),
        "ct_adc_range": float(g("ct_adc_range", 2.048)),
        "ct_amps_per_volt": float(g("ct_amps_per_volt", 30.0)),
        "ct_on_threshold": float(g("ct_on_threshold", 2.0)),
        "safety_grace_minutes": int(g("safety_grace_minutes", 5)),
        "runaway_detect": bool(g("runaway_detect", True)),
        "runaway_minutes": int(g("runaway_minutes", 15)),
        "runaway_rise": delta("runaway_rise", 20.0),
        "stall_detect": bool(g("stall_detect", True)),
        "stall_minutes": int(g("stall_minutes", 45)),
        "stall_rise": delta("stall_rise", 3.0),
        "tc_dropout_detect": bool(g("tc_dropout_detect", True)),
        "behind_schedule_minutes": int(g("behind_schedule_minutes", 60)),
        "behind_schedule_stop_hours": float(g("behind_schedule_stop_hours", 3)),
        "software_error_alert": bool(g("software_error_alert", True)),
        "watchdog_enabled": bool(g("watchdog_enabled", True)),
        "gpio_contactor": pin_number(g("gpio_contactor", None), -1),
        "gpio_contactor_invert": bool(g("gpio_contactor_invert", False)),
        "update_repo_url": str(g("update_repo_url", FORK_REPO_URLS[0])),
        "update_branch": str(g("update_branch", "main")),
        "public_status": bool(g("public_status", False)),
        "public_status_port": int(g("public_status_port", 8082)),
        "public_status_title": str(g("public_status_title", "Kiln")),
        "public_status_show_profile": bool(g("public_status_show_profile", True)),
        "public_status_show_errors": bool(g("public_status_show_errors", True)),
        "notify_service": str(g("notify_service", "none")),
        "notify_url": str(g("notify_url", "")),
        "pushover_user": str(g("pushover_user", "")),
        "pushover_token": str(g("pushover_token", "")),
        "notify_on_complete": bool(g("notify_on_complete", True)),
        "notify_cooled": bool(g("notify_cooled", True)),
        "cooled_temp": temp("cooled_temp", 50.0),
        "sim_t_env": temp("sim_t_env", 18.0),
    }
    for key in IGNORE_KEYS:
        d[key] = bool(g(key, False))
    for k in ("sim_c_heat", "sim_c_oven", "sim_p_heat", "sim_R_o_nocool", "sim_R_ho_noair"):
        if hasattr(cfg, k):
            d[k] = float(getattr(cfg, k))
    return d


def old_settings(old_dir):
    """the old install's effective settings (internal units) and its
    config.py namespace"""
    cfg_path = os.path.join(old_dir, "config.py")
    if not os.path.isfile(cfg_path):
        raise MigrationError("%s has no config.py: is --from the old install?" % old_dir)
    cfg = load_old_config(cfg_path)
    values = fork_defaults(cfg)
    path = os.path.join(old_dir, "storage", "settings.json")
    if os.path.exists(path):
        try:
            with open(path) as f:
                saved = json.load(f)
        except ValueError as e:
            raise MigrationError("%s is not valid json: %s" % (path, e))
        if not isinstance(saved, dict):
            raise MigrationError("%s is not a settings object" % path)
        values.update(saved)
    return values, cfg


def check_idle(old_dir, cfg):
    """refuse while the old install has a firing or a delayed start"""
    problems = []
    state_file = getattr(cfg, "automatic_restart_state_file", os.path.join(old_dir, "state.json"))
    # the old config computed it from its own location
    for path in (state_file, os.path.join(old_dir, "state.json")):
        try:
            with open(path) as f:
                state = json.load(f).get("state")
        except (OSError, ValueError, AttributeError):
            continue
        if state in ("RUNNING", "PAUSED", "SCHEDULED", "TUNING"):
            problems.append("%s says the kiln is %s" % (path, state))
    sched = os.path.join(old_dir, "storage", "scheduled.json")
    try:
        with open(sched) as f:
            if json.load(f):
                problems.append("%s holds a delayed start" % sched)
    except (OSError, ValueError):
        pass
    return problems


# ---------------------------------------------------------------------
# writing config.py


def number(v):
    if isinstance(v, bool):
        return repr(v)
    if isinstance(v, int):
        return str(v)
    v = float(v)
    if not math.isfinite(v):
        raise MigrationError("not a finite number: %r" % v)
    # 10 significant digits: drops the float noise of a C/F round trip
    # (2350.0000000004 -> 2350) and keeps every digit a person typed
    return "%.10g" % v


def _assignment_span(lines, key):
    """(first, last) line index of the top-level or try-block assignment
    of key, following open brackets onto later lines"""
    pat = re.compile(r"^(\s*)%s\s*=" % re.escape(key))
    for i, line in enumerate(lines):
        if pat.match(line):
            depth = 0
            j = i
            while True:
                code = lines[j].split("#", 1)[0]
                depth += code.count("(") + code.count("[") + code.count("{")
                depth -= code.count(")") + code.count("]") + code.count("}")
                if depth <= 0 or j == len(lines) - 1:
                    return i, j
                j += 1
    return None


def set_value(lines, key, literal, added):
    span = _assignment_span(lines, key)
    if span is None:
        added.append("%s = %s" % (key, literal))
        return
    first, last = span
    indent = re.match(r"^(\s*)", lines[first]).group(1)
    # keep the first trailing comment of the old assignment
    comment = ""
    for line in lines[first : last + 1]:
        code = re.sub(r"(\"[^\"]*\"|'[^']*')", lambda q: "x" * len(q.group(0)), line)
        if "#" in code:
            comment = "  #" + line[code.index("#") + 1 :].rstrip()
            break
    lines[first : last + 1] = ["%s%s = %s%s\n" % (indent, key, literal, comment)]


def comment_out(lines, key):
    span = _assignment_span(lines, key)
    if span is None:
        return
    first, last = span
    for i in range(first, last + 1):
        m = re.match(r"^(\s*)(.*)$", lines[i])
        lines[i] = "%s# %s  # hardware spi (migrated)\n" % (m.group(1), m.group(2).rstrip())


def plan(values):
    """(config.py values as literals, alerts.json, notes) for the old
    install's settings"""
    notes = []
    scale = values["temp_scale"]
    if scale not in ("c", "f"):
        raise MigrationError("temp_scale %r is not c or f" % scale)
    absolute = c_to_f if scale == "f" else (lambda v: v)
    delta = (lambda v: v * 9.0 / 5.0) if scale == "f" else (lambda v: v)
    out = {}

    def put(key, literal):
        out[key] = literal

    put("temp_scale", repr(scale))
    for key in ("time_scale_profile", "time_scale_slope", "currency_type"):
        put(key, repr(str(values[key])))
    for key in ("kw_elements", "kwh_rate", "sensor_time_wait"):
        put(key, number(values[key]))
    for key in ("throttle_percent", "automatic_restart_window", "temperature_average_samples"):
        put(key, str(int(values[key])))
    for key in (
        "seek_start",
        "kiln_must_catch_up",
        "automatic_restarts",
        "ac_freq_50hz",
        "gpio_heat_invert",
        "simulate",
    ) + IGNORE_KEYS:
        put(key, repr(bool(values[key])))
    for key in ("pid_kp", "pid_ki", "pid_kd"):
        # both the fork and upstream run the pid on celsius errors with the
        # same scaling, so the tuned gains carry over unchanged
        put(key, repr(float(values[key])))
    put("emergency_shutoff_temp", number(absolute(values["emergency_shutoff_temp"])))
    put("throttle_below_temp", number(absolute(values["throttle_below_temp"])))
    put("cooled_safe_temp", number(absolute(values["cooled_temp"])))
    put("sim_t_env", number(absolute(values.get("sim_t_env", 18.0))))
    put("pid_control_window", number(delta(values["pid_control_window"])))
    put("thermocouple_offset", number(delta(values["thermocouple_offset"])))
    put("relay_stuck_on_rise", number(delta(values["runaway_rise"])))
    put("relay_stuck_on_window", str(int(values["runaway_minutes"])))
    put("stall_minutes", str(int(values["stall_minutes"])))
    put("stall_rise", number(delta(values["stall_rise"])))
    put("catch_up_stalled_minutes", str(int(values["behind_schedule_minutes"])))
    put("sim_speedup_factor", str(int(values["sim_speedup_factor"])))
    for k in ("sim_c_heat", "sim_c_oven", "sim_p_heat", "sim_R_o_nocool", "sim_R_ho_noair"):
        if k in values:
            put(k, number(values[k]))
    if scale == "c":
        # upstream's defaults for these are written in fahrenheit
        put("emergency_heat_rate", number(23 * 5.0 / 9.0))
        put("temp_implausible_jump", number(50 * 5.0 / 9.0))
        notes.append(
            "emergency_heat_rate and temp_implausible_jump: upstream's defaults "
            "(23 F/hour, 50 F) written in Celsius"
        )

    # sensor board
    board = str(values["sensor_board"]).lower()
    if board == "max31856":
        put("max31855", "0")
        put("max31856", "1")
    elif board == "max31855":
        put("max31855", "1")
        put("max31856", "0")
    else:
        raise MigrationError(
            "sensor_board %s is not supported upstream (only max31855 and max31856)" % board
        )
    tc = str(values["thermocouple_type"]).upper()
    if tc not in TC_TYPE_BY_INT.values():
        raise MigrationError("thermocouple_type %r is not a known type" % tc)
    put("thermocouple_type", "adafruit_max31856.ThermocoupleType.%s" % tc)

    # pins (BCM numbers -> blinka pins)
    hardware_spi = values["spi_mode"] == "hardware"
    for key in ("spi_sclk", "spi_miso", "spi_mosi", "spi_cs", "gpio_heat"):
        if hardware_spi and key in ("spi_sclk", "spi_miso", "spi_mosi"):
            out[key] = None  # commented out: upstream then uses hardware spi
        else:
            put(key, "board.D%d" % int(values[key]))

    # fork layer settings (block at the end of config.py)
    put("watchdog_enabled", repr(bool(values["watchdog_enabled"])))
    put("restart_loop_minutes", str(int(values["safety_grace_minutes"])))
    contactor = int(values["gpio_contactor"])
    put("gpio_contactor", "None" if contactor < 0 else str(contactor))
    put("gpio_contactor_invert", repr(bool(values["gpio_contactor_invert"])))
    for key in ("public_status", "public_status_show_profile", "public_status_show_errors"):
        put(key, repr(bool(values[key])))
    put("public_status_port", str(int(values["public_status_port"])))
    put("public_status_title", repr(str(values["public_status_title"])))
    url = str(values["update_repo_url"]).rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    if url in FORK_REPO_URLS:
        url = NEW_REPO_URL
        notes.append("update_repo_url: the old fork address now points at %s" % NEW_REPO_URL)
    put("update_repo_url", repr(url))
    put("update_branch", repr(str(values["update_branch"])))

    # alerts
    enabled = {
        "relay_stuck_on": bool(values["runaway_detect"]),
        "run_started": bool(values["notify_on_complete"]),
        "run_completed": bool(values["notify_on_complete"]),
        "cooled_safe": bool(values["notify_cooled"]),
    }
    delivery = {}
    service = values["notify_service"]
    if service in ("ntfy", "webhook") and values["notify_url"]:
        delivery = {"webhook_enabled": True, "webhook_url": str(values["notify_url"])}
        if service == "ntfy":
            notes.append(
                "alerts: ntfy now gets upstream's json webhook post; the phone shows the "
                "json text as the message"
            )
    elif service == "pushover":
        notes.append(
            "WARNING alerts: Pushover is not supported upstream; set up a webhook "
            "(e.g. ntfy) on the Config tab, Alerts panel"
        )

    # behaviour that changed
    if not values["stall_detect"]:
        put("ignore_heat_rate_too_low", "True")
        notes.append("stall_detect was off: ignore_heat_rate_too_low = True (alert, do not stop)")
    if not values["tc_dropout_detect"]:
        notes.append(
            "tc_dropout_detect was off; upstream always stops a firing after "
            "emergency_stale_reading_seconds without a reading"
        )
    if values.get("web_password"):
        notes.append("WARNING web_password dropped: upstream has no web password (Adam's call)")
    if values["ct_sensor"] != "none":
        # the old fork could keep the sensor and switch this check off
        put("ct_sensor", repr(str(values["ct_sensor"])) if values["ct_prefire_check"] else "None")
        for key in ("ct_i2c_address", "ct_channel"):
            put(key, repr(str(values[key])))
        for key in ("ct_adc_range", "ct_amps_per_volt", "ct_on_threshold"):
            put(key, number(values[key]))
        notes.append(
            "current sensor: only the check at the start of a firing is kept; no current or "
            "a stuck relay during a firing, low current and measured energy are not ported"
        )
    notes.append(
        "dropped (upstream behaviour instead): safety wait before stopping, "
        "behind_schedule_stop_hours, software_error_alert, "
        "monotonic firing clock"
    )
    return out, {"enabled": enabled, "delivery": delivery}, notes


def committed_config(repo):
    """upstream's config.py as committed, so a second run starts clean"""
    try:
        return subprocess.run(
            ["git", "-C", repo, "show", "HEAD:config.py"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        with open(os.path.join(repo, "config.py")) as f:
            return f.read()


def render_config(template, values):
    lines = template.splitlines(True)
    added = []
    for key, literal in values.items():
        if literal is None:
            comment_out(lines, key)
        else:
            set_value(lines, key, literal, added)
    text = "".join(lines)
    if added:
        text = text.rstrip("\n") + "\n\n# migrated from the old fork's settings\n"
        text += "\n".join(added) + "\n"
    compile(text, "config.py", "exec")
    return text


# ---------------------------------------------------------------------
# profiles


def slug(name):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return s or "profile"


def committed_file(repo, path):
    """the bytes of path as committed in repo's HEAD, or None"""
    try:
        return subprocess.run(
            ["git", "-C", repo, "show", "HEAD:%s" % path],
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None


def same_schedule(a, b):
    try:
        return (
            a.get("data") == b.get("data")
            and str(a.get("temp_units") or "f").lower() == str(b.get("temp_units") or "f").lower()
        )
    except AttributeError:
        return False


def migrate_profiles(old_dir, new_dir, scale, apply, notes, repo=None):
    """copies the old install's profiles. profiles the old fork shipped and
    nobody changed are left to this version's set; a changed profile whose
    name this version also ships gets a new name, so git never sees a local
    change to a tracked file (the web updater refuses those)"""
    repo = repo or os.path.dirname(os.path.dirname(new_dir))
    src = os.path.join(old_dir, "storage", "profiles")
    try:
        names = sorted(n for n in os.listdir(src) if n.endswith(".json"))
    except OSError:
        return
    taken = set()
    for filename in names:
        rel = "storage/profiles/" + filename
        try:
            with open(os.path.join(src, filename), "rb") as f:
                raw = f.read()
            if raw == committed_file(old_dir, rel) and committed_file(repo, rel) is not None:
                continue  # an unchanged sample this version also ships
            p = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError) as e:
            notes.append("WARNING profile %s skipped: %s" % (filename, e))
            continue
        if not isinstance(p, dict) or not isinstance(p.get("data"), list):
            notes.append("WARNING profile %s skipped: not a schedule" % filename)
            continue
        name = str(p.get("name") or filename[:-5])
        new_name = name if PROFILE_NAME_RE.match(name) else slug(name)
        shipped = committed_file(repo, "storage/profiles/%s.json" % new_name)
        if shipped is not None:
            try:
                if same_schedule(p, json.loads(shipped.decode("utf-8"))):
                    continue  # this version ships the same schedule
            except ValueError:
                pass
            new_name += "-mine"
        base, n = new_name, 2
        while new_name.lower() in taken or (
            committed_file(repo, "storage/profiles/%s.json" % new_name) is not None
        ):
            new_name = "%s-%d" % (base, n)
            n += 1
        taken.add(new_name.lower())
        out = dict(p)
        out["name"] = new_name
        out["type"] = "profile"
        # the fork read a missing temp_units in config.py's scale,
        # upstream would read it as fahrenheit
        out["temp_units"] = str(p.get("temp_units") or scale).lower()
        if p.get("notes") and not p.get("description"):
            out["description"] = p["notes"]
        if new_name != name:
            why = (
                "this version ships a different %r" % name
                if shipped is not None
                else "upstream name rules"
            )
            notes.append("profile %r renamed to %r (%s)" % (name, new_name, why))
        if not apply:
            continue
        os.makedirs(new_dir, exist_ok=True)
        dest = os.path.join(new_dir, new_name + ".json")
        tmp = dest + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f)
        os.replace(tmp, dest)
        old_here = os.path.join(new_dir, filename)
        if (
            filename != new_name + ".json"
            and os.path.exists(old_here)
            and committed_file(repo, "storage/profiles/" + filename) is None
        ):
            os.remove(old_here)  # a copy stays in the --from backup


# ---------------------------------------------------------------------


def write_text(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def migrate(old_dir, repo=REPO, apply=True, force=False, out=print):
    old_dir = os.path.abspath(old_dir)
    if old_dir == os.path.abspath(repo):
        raise MigrationError("--from must be a copy of the old install, not this repository")
    values, cfg = old_settings(old_dir)
    problems = check_idle(old_dir, cfg)
    if problems and not force:
        raise MigrationError(
            "the old install is not idle (%s). Let the firing finish or stop it, "
            "cancel the delayed start, then copy it again." % "; ".join(problems)
        )
    config_values, alerts, notes = plan(values)
    listening_port = getattr(cfg, "listening_port", None)
    if isinstance(listening_port, int):
        config_values["listening_port"] = str(listening_port)
    text = render_config(committed_config(repo), config_values)

    out("config.py values:")
    for key, literal in config_values.items():
        out("  %s = %s" % (key, "(commented out)" if literal is None else literal))
    out("storage/alerts.json: %s" % json.dumps(alerts))
    for note in notes:
        out("note: %s" % note)

    profiles_dir = os.path.join(repo, "storage", "profiles")
    migrate_profiles(old_dir, profiles_dir, values["temp_scale"], apply, notes, repo=repo)
    for note in notes:
        if note.startswith("profile"):
            out("note: %s" % note)
    if not apply:
        out("dry run: nothing written")
        return text, alerts

    config_path = os.path.join(repo, "config.py")
    if os.path.exists(config_path) and not os.path.exists(config_path + ".pre-migration"):
        with open(config_path) as f:
            write_text(config_path + ".pre-migration", f.read())
    write_text(config_path, text)

    alerts_path = os.path.join(repo, "storage", "alerts.json")
    current = {}
    try:
        with open(alerts_path) as f:
            current = json.load(f)
    except (OSError, ValueError):
        pass
    if not isinstance(current, dict) or "enabled" not in current:
        current = {"enabled": current if isinstance(current, dict) else {}, "delivery": {}}
    current["enabled"].update(alerts["enabled"])
    current.setdefault("delivery", {}).update(alerts["delivery"])
    os.makedirs(os.path.dirname(alerts_path), exist_ok=True)
    write_text(alerts_path, json.dumps(current, indent=4))

    old_settings_here = os.path.join(repo, "storage", "settings.json")
    if os.path.exists(old_settings_here):
        os.replace(old_settings_here, old_settings_here + ".migrated")
    for name in ("scheduled.json", "restarts.json"):
        path = os.path.join(repo, "storage", name)
        if os.path.exists(path):
            os.replace(path, path + ".migrated")
    out("written: config.py (old one in config.py.pre-migration), storage/alerts.json")
    return text, alerts


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--from", dest="old_dir", required=True, help="copy of the old fork install")
    p.add_argument("--dry-run", action="store_true", help="show what would be written")
    p.add_argument("--force", action="store_true", help="migrate even if the kiln was not idle")
    a = p.parse_args(argv)
    try:
        migrate(a.old_dir, apply=not a.dry_run, force=a.force)
    except MigrationError as e:
        print("migration refused: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
