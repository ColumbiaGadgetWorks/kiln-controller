"""fork layer: tools/migrate-fork-settings.py, old fork settings ->
upstream config.py and storage/alerts.json"""

import importlib.util
import json
import os
import subprocess
import sys
import types

import pytest

HERE = os.path.dirname(__file__)
ROOT = os.path.abspath(os.path.join(HERE, ".."))

# the old fork's config.py (defaults only; the kiln's values were in
# storage/settings.json), as on origin/main before the sync
OLD_CONFIG = """
import logging
import os
log_level = logging.INFO
listening_port = 8081
kwh_rate        = 0.1319  # cost per kilowatt hour
kw_elements     = 9.460
currency_type   = "$"
spi_mode  = "software"
spi_sclk  = 17
spi_miso  = 27
spi_cs    = 22
spi_mosi  = 10
gpio_heat = 23
gpio_heat_invert = False
sensor_board = "max6675"
thermocouple_type = "K"
seek_start = True
sensor_time_wait = 2
pid_kp = 10
pid_ki = 80
pid_kd = 220.83497910261562
simulate = True
sim_t_env      = 65
sim_speedup_factor = 1
temp_scale          = "f"
time_scale_slope    = "h"
time_scale_profile  = "m"
emergency_shutoff_temp = 2350
kiln_must_catch_up = True
pid_control_window = 5
thermocouple_offset=0
temperature_average_samples = 10
ac_freq_50hz = False
automatic_restarts = True
automatic_restart_window = 60
automatic_restart_state_file = os.path.abspath(os.path.join(os.path.dirname( __file__ ),'state.json'))
kiln_profiles_directory = os.path.abspath(os.path.join(os.path.dirname( __file__ ),"storage", "profiles"))
throttle_below_temp = 300
throttle_percent = 20
web_password = ""
"""

# what the live kiln is like: a MAX31856 with a type K thermocouple
SETTINGS = {
    "sensor_board": "max31856",
    "thermocouple_type": "K",
    "simulate": False,
    "spi_mode": "hardware",
    "spi_cs": 5,
    "gpio_heat": 23,
    "emergency_shutoff_temp": 1287.7777777777778,
    "pid_kp": 18.5,
    "pid_ki": 44.4,
    "pid_kd": 397.5,
    "pid_control_window": 2.7777777777777777,
    "notify_service": "ntfy",
    "notify_url": "https://ntfy.sh/kiln-test-topic",
    "notify_on_complete": False,
    "public_status": True,
    "public_status_title": "CGW Kiln",
    "cooled_temp": 50.0,
    "runaway_rise": 20.0,
    "runaway_minutes": 15,
    "behind_schedule_minutes": 45,
    "stall_minutes": 40,
    "stall_rise": 5.0,
    "safety_grace_minutes": 7,
    "watchdog_enabled": True,
    "setup_done": True,
}


def load_tool():
    spec = importlib.util.spec_from_file_location(
        "migrate_fork_settings", os.path.join(ROOT, "tools", "migrate-fork-settings.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def tool():
    return load_tool()


@pytest.fixture
def old(tmp_path):
    d = tmp_path / "old"
    (d / "storage" / "profiles").mkdir(parents=True)
    (d / "config.py").write_text(OLD_CONFIG)
    (d / "storage" / "settings.json").write_text(json.dumps(SETTINGS))
    (d / "state.json").write_text(json.dumps({"state": "IDLE"}))
    (d / "storage" / "profiles" / "Cone-6-glaze-slow.json").write_text(
        json.dumps(
            {
                "type": "profile",
                "name": "Cone 6 glaze (slow)",
                "temp_units": "c",
                "data": [[0, 20], [3600, 600], [7200, 1222]],
                "notes": "for the celadon",
            }
        )
    )
    (d / "storage" / "profiles" / "legacy.json").write_text(
        json.dumps({"name": "legacy", "data": [[0, 70], [3600, 1000]]})
    )
    return d


@pytest.fixture
def new(tmp_path):
    """a checkout of this branch: its committed config.py"""
    d = tmp_path / "new"
    (d / "storage" / "profiles").mkdir(parents=True)
    with open(os.path.join(ROOT, "config.py")) as f:
        (d / "config.py").write_text(f.read())
    (d / "storage" / "settings.json").write_text(json.dumps(SETTINGS))
    return d


def load_config(path, tool):
    """the written config.py, run with stand-in hardware modules"""
    return tool.load_old_config(str(path))


def run(tool, old, new):
    lines = []
    tool.migrate(str(old), repo=str(new), out=lines.append)
    return lines


def test_values_land_in_upstream_config(tool, old, new):
    run(tool, old, new)
    cfg = load_config(new / "config.py", tool)
    assert cfg.temp_scale == "f"
    assert cfg.listening_port == 8081
    assert cfg.simulate is False
    assert cfg.kwh_rate == 0.1319
    assert cfg.emergency_shutoff_temp == 2350
    assert cfg.pid_kp == 18.5 and cfg.pid_ki == 44.4 and cfg.pid_kd == 397.5
    assert cfg.pid_control_window == 5
    assert cfg.cooled_safe_temp == 122
    assert cfg.relay_stuck_on_rise == 36 and cfg.relay_stuck_on_window == 15
    assert cfg.catch_up_stalled_minutes == 45
    assert cfg.stall_minutes == 40 and cfg.stall_rise == 9
    # fork layer block
    assert cfg.restart_loop_minutes == 7 and cfg.watchdog_enabled is True
    assert cfg.public_status is True and cfg.public_status_title == "CGW Kiln"
    assert cfg.update_repo_url == "https://github.com/ColumbiaGadgetWorks/kiln-controller"
    assert cfg.gpio_contactor is None


def test_sensor_and_hardware_spi(tool, old, new):
    run(tool, old, new)
    cfg = load_config(new / "config.py", tool)
    assert cfg.max31856 == 1 and cfg.max31855 == 0
    assert cfg.thermocouple_type == 3  # ThermocoupleType.K
    assert cfg.spi_cs.id == 5 and cfg.gpio_heat.id == 23
    # hardware spi: no clock/miso/mosi pins, upstream then uses board.SPI()
    assert not hasattr(cfg, "spi_sclk") and not hasattr(cfg, "spi_miso")


def test_software_spi_pins(tool, old, new):
    settings = dict(SETTINGS, spi_mode="software", spi_sclk=11, spi_miso=9, spi_mosi=10)
    (old / "storage" / "settings.json").write_text(json.dumps(settings))
    run(tool, old, new)
    cfg = load_config(new / "config.py", tool)
    assert (cfg.spi_sclk.id, cfg.spi_miso.id, cfg.spi_mosi.id) == (11, 9, 10)


def test_comments_and_structure_kept(tool, old, new):
    run(tool, old, new)
    text = (new / "config.py").read_text()
    assert "kwh_rate = 0.1319  # cost per kilowatt hour" in text
    assert text.count("\nemergency_shutoff_temp =") == 1
    assert "ColumbiaGadgetWorks fork additions" in text
    assert (new / "config.py.pre-migration").exists()


def test_config_runs_with_upstream_temperature_checks(tool, old, new):
    run(tool, old, new)
    code = (
        "import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n"
        "import config, config_check\n"
        "print(config_check.implausible_limits(config))\n"
    ) % (str(new), os.path.join(ROOT, "lib"))
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    # upstream's config.py prints a note off a pi; the check result is last
    assert p.stdout.strip().splitlines()[-1] == "[]"


def test_alerts(tool, old, new):
    run(tool, old, new)
    alerts = json.loads((new / "storage" / "alerts.json").read_text())
    assert alerts["delivery"] == {
        "webhook_enabled": True,
        "webhook_url": "https://ntfy.sh/kiln-test-topic",
    }
    assert alerts["enabled"]["run_started"] is False
    assert alerts["enabled"]["cooled_safe"] is True
    assert alerts["enabled"]["relay_stuck_on"] is True


def test_old_settings_file_is_set_aside(tool, old, new):
    run(tool, old, new)
    assert not (new / "storage" / "settings.json").exists()
    assert (new / "storage" / "settings.json.migrated").exists()


def test_profiles(tool, old, new):
    lines = run(tool, old, new)
    renamed = json.loads((new / "storage" / "profiles" / "Cone-6-glaze-slow.json").read_text())
    assert renamed["name"] == "Cone-6-glaze-slow"
    assert renamed["description"] == "for the celadon"
    assert renamed["temp_units"] == "c"
    legacy = json.loads((new / "storage" / "profiles" / "legacy.json").read_text())
    # the fork read a missing temp_units in config.py's scale (f here)
    assert legacy["temp_units"] == "f"
    assert any("renamed" in line for line in lines)


def test_running_again_gives_the_same_result(tool, old, new):
    run(tool, old, new)
    first = (new / "config.py").read_text()
    run(tool, old, new)
    assert (new / "config.py").read_text() == first


def test_refuses_while_firing(tool, old, new):
    (old / "state.json").write_text(json.dumps({"state": "RUNNING"}))
    with pytest.raises(tool.MigrationError):
        run(tool, old, new)
    assert (new / "storage" / "settings.json").exists()


def test_refuses_with_a_delayed_start(tool, old, new):
    (old / "storage" / "scheduled.json").write_text(json.dumps({"profile": "x", "start_at": 1}))
    with pytest.raises(tool.MigrationError):
        run(tool, old, new)


def test_refuses_an_unsupported_sensor(tool, old, new):
    (old / "storage" / "settings.json").write_text(
        json.dumps(dict(SETTINGS, sensor_board="max6675"))
    )
    with pytest.raises(tool.MigrationError):
        run(tool, old, new)


def test_dry_run_writes_nothing(tool, old, new):
    before = (new / "config.py").read_text()
    tool.migrate(str(old), repo=str(new), apply=False, out=lambda line: None)
    assert (new / "config.py").read_text() == before
    assert (new / "storage" / "settings.json").exists()


def test_celsius_kiln(tool, old, new):
    (old / "storage" / "settings.json").write_text(json.dumps(dict(SETTINGS, temp_scale="c")))
    run(tool, old, new)
    cfg = load_config(new / "config.py", tool)
    assert cfg.temp_scale == "c"
    assert round(cfg.emergency_shutoff_temp, 2) == 1287.78
    assert cfg.cooled_safe_temp == 50
    assert round(cfg.pid_control_window, 2) == 2.78
    # upstream's fahrenheit defaults converted
    assert round(cfg.emergency_heat_rate, 2) == 12.78


def test_pushover_and_password_are_reported(tool, old, new):
    settings = dict(SETTINGS, notify_service="pushover", web_password="secret")
    (old / "storage" / "settings.json").write_text(json.dumps(settings))
    lines = run(tool, old, new)
    text = "\n".join(lines)
    assert "Pushover" in text and "web_password" in text
    assert "secret" not in text


def test_legacy_blinka_config(tool, tmp_path, new):
    """an install that never had settings.json, with a pre-fork config.py"""
    d = tmp_path / "legacy"
    d.mkdir()
    (d / "config.py").write_text(
        "import board\nimport adafruit_max31856\n"
        "spi_cs = board.D22\ngpio_heat = board.D23\nmax31855 = 0\nmax31856 = 1\n"
        "thermocouple_type = adafruit_max31856.ThermocoupleType.S\n"
        "temp_scale = 'c'\nemergency_shutoff_temp = 1300\nsimulate = False\n"
    )
    (new / "storage" / "settings.json").unlink()
    run(tool, d, new)
    cfg = load_config(new / "config.py", tool)
    assert cfg.max31856 == 1 and cfg.thermocouple_type == 6
    assert cfg.emergency_shutoff_temp == 1300


def test_does_not_print_values_of_secrets(tool):
    values = tool.fork_defaults(types.SimpleNamespace(temp_scale="f"))
    out, alerts, notes = tool.plan(dict(values, sensor_board="max31855", pushover_token="tok"))
    assert "tok" not in json.dumps([out, alerts, notes])


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"] + list(args),
        check=True,
        capture_output=True,
    )


def test_bundled_profiles_stay_upstreams(tool, old, new):
    """profiles the old fork shipped: unchanged ones are left to this
    version's copies, edited ones get a new name; tracked files are never
    changed, so the web updater sees no local changes"""
    shipped_old = {"name": "test-fast", "temp_units": "f", "data": [[0, 70], [60, 200]]}
    dropped = {"name": "cone-05-fast-bisque", "temp_units": "f", "data": [[0, 70], [60, 1888]]}
    glaze_old = {"name": "cone-6-long-glaze", "temp_units": "f", "data": [[0, 70], [60, 2232]]}
    profiles = old / "storage" / "profiles"
    (profiles / "test-fast.json").write_text(json.dumps(shipped_old))
    (profiles / "cone-05-fast-bisque.json").write_text(json.dumps(dropped))
    (profiles / "cone-6-long-glaze.json").write_text(json.dumps(glaze_old))
    _git(old, "init", "-q")
    _git(old, "add", "storage/profiles")
    _git(old, "commit", "-q", "-m", "old fork")
    # the kiln's owner edited the glaze schedule
    (profiles / "cone-6-long-glaze.json").write_text(
        json.dumps(dict(glaze_old, data=[[0, 70], [90, 2232]]))
    )

    upstream_fast = json.dumps({"name": "test-fast", "temp_units": "f", "data": [[0, 65]]})
    upstream_glaze = json.dumps(dict(glaze_old, description="upstream"))
    (new / "storage" / "profiles" / "test-fast.json").write_text(upstream_fast)
    (new / "storage" / "profiles" / "cone-6-long-glaze.json").write_text(upstream_glaze)
    _git(new, "init", "-q")
    _git(new, "add", "config.py", "storage/profiles")
    _git(new, "commit", "-q", "-m", "upstream")

    run(tool, old, new)
    assert (new / "storage" / "profiles" / "test-fast.json").read_text() == upstream_fast
    assert (new / "storage" / "profiles" / "cone-6-long-glaze.json").read_text() == upstream_glaze
    mine = json.loads((new / "storage" / "profiles" / "cone-6-long-glaze-mine.json").read_text())
    assert mine["data"] == [[0, 70], [90, 2232]] and mine["name"] == "cone-6-long-glaze-mine"
    # a sample this version no longer ships is kept
    kept = json.loads((new / "storage" / "profiles" / "cone-05-fast-bisque.json").read_text())
    assert kept["data"] == dropped["data"]
    status = subprocess.run(
        ["git", "-C", str(new), "status", "--porcelain", "storage/profiles"],
        capture_output=True,
        text=True,
    ).stdout
    assert " M " not in status and "D " not in status


def test_current_sensor(tool, old, new):
    settings = dict(SETTINGS, ct_sensor="ads1115", ct_amps_per_volt=50.0)
    (old / "storage" / "settings.json").write_text(json.dumps(settings))
    run(tool, old, new)
    cfg = load_config(new / "config.py", tool)
    assert cfg.ct_sensor == "ads1115" and cfg.ct_amps_per_volt == 50
    assert cfg.ct_channel == "diff_0_1" and cfg.ct_on_threshold == 2
