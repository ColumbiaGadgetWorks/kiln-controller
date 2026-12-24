# ColumbiaGadgetWorks fork

This fork is [jbruce12000/kiln-controller](https://github.com/jbruce12000/kiln-controller)
plus a small layer. Everything upstream has is used as upstream wrote it;
the layer only adds what upstream doesn't have. That keeps syncing
simple: upstream changes merge without conflicts unless upstream edits
one of the few lines marked `fork layer` below.

## What the layer adds

| Feature | Files |
|---|---|
| systemd watchdog: a hung control loop gets the service restarted and the firing resumes | `lib/cgw_safety.py`, `lib/sdnotify.py`, `lib/init/kiln-controller.service.d/cgw-fork.conf` |
| restart loop guard: a second automatic resume within `restart_loop_minutes` stops the firing (`restart_not_resumed` alert). Restarts after a config save don't count | `lib/cgw_safety.py` |
| stops a firing or autotune whose kiln does not get warmer, on ramps and holds (`stall_minutes`, `stall_rise`) | `lib/cgw_safety.py` |
| current sensor (optional): warns and waits when a firing is started and the kiln is not switched on | `lib/cgw_current.py`, `tools/test-current-sensor.py`, [docs/current-sensor.md](docs/current-sensor.md) |
| a failed write of the restart file alerts (`restart_state_not_saved`) instead of ending the firing | `lib/cgw_safety.py` |
| relay held off on every idle pass, and before a restart from the config editor | `lib/cgw_safety.py`, `kiln-controller.py` |
| optional safety contactor in series with the SSR, closed only while the elements are in use | `lib/cgw_safety.py` (`gpio_contactor`) |
| relay and contactor pins driven off after every stop of the service, also after a crash | `tools/pins-off.py`, the drop-in |
| Pi hardware watchdog (a locked-up Pi reboots) | `tools/install-fork-service.sh` |
| public read-only status page on its own port | `lib/publicstatus.py`, `public/status/`, `tools/status-server.py`, [docs/public-status.md](docs/public-status.md) |
| Stop and Run confirmed by the controller: a Stop button on every tab (firings and autotune), Run asks first and is gray for 3 seconds after a firing, a warning when the page's readings are old, and how a firing ended | `public/assets/js/cgw-controls.js` |
| the control page's websockets refuse connections from other websites' pages | `lib/cgw_layer.py` (`same_origin`) |
| backup and restore (Config tab → Maintenance) | `lib/cgw_layer.py`, `public/assets/js/cgw-maintenance.js` |
| software update from the web UI, keeping the kiln's `config.py`; restarts the controller once the kiln is idle | `lib/updater.py`, same panel |
| refuses to start on an install whose old settings weren't migrated | `lib/cgw_layer.py` |
| migration from the old fork | `tools/migrate-fork-settings.py` |

Lines in upstream's files (each marked `fork layer`):

* `lib/oven.py`: `import cgw_safety`, the restart guard in
  `automatic_restart()`, `cgw_safety.heartbeat()` in `Oven.run()`,
  `cgw_safety.idle_off()` and `cgw_safety.save_state()` in
  `Oven._run_once()`, the alert `restart_state_not_saved` in `lib/alerts.py`, `cgw_safety.check_stalled()`
  in `Oven.reset_if_emergency()`, and
  `cgw_safety.make_output(Output)` in `RealOven.__init__()`.
* `kiln-controller.py`: `import cgw_layer`, `cgw_layer.refuse_unmigrated()`,
  `cgw_layer.install(...)` in `main()`, `cgw_layer.same_origin()` in
  `get_websocket_from_request()`, and `cgw_current.check_soon()` in
  `api_schedule()`.
* `lib/oven.py`: `import cgw_current`, `resumed()` in `automatic_restart()`,
  `idle_check()` and `hold()` in `_run_once()`, and `power_check` in
  `get_state()`.
* `lib/tuner.py`: `StallWatch` in the heating phase, and
  `cgw_current.check_tune()` before it.
* `lib/alerts.py`: the alerts `kiln_no_power` and `current_sensor_failed`.
* `lib/oven.py`: `end_reason` in `Oven.get_state()`.
* `public/index.html`: the script tags for the Maintenance panel and the
  Stop and Run controls.
* `public/assets/js/kiln-controller.js`: the calls to `cgwControls.status()`
  and `cgwControls.runButtons()`, and no "Run completed" message when that is loaded.
* `kiln-controller.py`: `oven.shutdown()` and `cgw_safety.planned_restart()`
  before the config editor's restart.
* `config.py`: the block at the very end. Every setting in it has a default
  in the code, so a `config.py` without it still works.

The tests for the layer are `Test/test_cgw_*.py` and
`Test/test_migrate_fork_settings.py`; they run with upstream's tests.

## Settings

All settings are in `config.py`, as upstream does it. Edit the file, or
use upstream's **Config** tab, which saves it and restarts the controller.
The fork's own settings are the block at the end:

| Setting | Default | |
|---|---|---|
| `watchdog_enabled` | `True` | heartbeat to systemd (`WatchdogSec=90` in the drop-in) |
| `restart_loop_minutes` | `5` | a second resume within this many minutes stops the firing |
| `stall_minutes` | `45` | stop when the kiln should heat but is not `stall_rise` warmer in this time, `0` = off |
| `stall_rise` | `5.4` | degrees, display scale |
| `gpio_contactor` | `None` | BCM pin of the contactor relay, `None` = no contactor |
| `gpio_contactor_invert` | `False` | `True` if the contactor relay closes on a low pin |
| `ct_sensor` | `None` | `"ads1115"` = current sensor fitted |
| `ct_i2c_address`, `ct_channel`, `ct_adc_range` | `"0x48"`, `"diff_0_1"`, `2.048` | how the ADS1115 is wired |
| `ct_amps_per_volt` | `30.0` | calibration, from the model of the clamp |
| `ct_on_threshold` | `2.0` | less than this many amps counts as switched off |
| `public_status` | `False` | turn the status page on |
| `public_status_port` | `8082` | |
| `public_status_title` | `"Kiln"` | |
| `public_status_show_profile` | `True` | |
| `public_status_show_errors` | `True` | |
| `update_repo_url`, `update_branch` | this repository, `main` | what the Update button installs |

## Upgrading the kiln from the old fork

The old fork (up to commit `963ad67`, December 2026) kept its settings in
`storage/settings.json` and had its own settings pages. This version uses
upstream's `config.py` instead. The upgrade is done once, over SSH, with
the kiln idle (no firing and no delayed start). **Don't use the old Update
button for it**: it can't install this version (it stops and rolls back).

The commands assume the install is in `~/kiln-controller`; use your own
path if it's elsewhere.

1. **Stop the controller and copy the whole install.** The copy is your way
   back and the source for the migration.

   ```bash
   sudo systemctl stop kiln-controller
   cp -a ~/kiln-controller ~/kiln-controller.pre-sync
   sudo cp -a /etc/systemd/system/kiln-controller.service ~/kiln-controller.service.pre-sync
   ```

2. **Get the new code.**

   ```bash
   cd ~/kiln-controller
   git remote set-url origin https://github.com/ColumbiaGadgetWorks/kiln-controller
   git status --short
   ```

   If `git status` lists changed files (` M`), they're in the copy from
   step 1, and the migration takes them from there. Put them back to the
   committed version with `git checkout -- <file>`. Files marked `??` can
   stay. Then:

   ```bash
   git pull --ff-only origin main
   ```

3. **Install the packages.** The old installer took gevent from apt,
   because compiling it on a Pi Zero or Pi 1 takes hours. Allow only
   ready-built packages:

   ```bash
   venv/bin/pip install --only-binary gevent,greenlet -e .
   ```

   If that fails because no ready-built gevent exists for this Pi, stop
   here and go back (see below); don't let pip compile it.

4. **Install the service.** Upstream's unit plus the fork's drop-in
   (watchdog, restart, pins off after every stop, runs as you, not root):

   ```bash
   ./tools/install-fork-service.sh
   ```

5. **Migrate the settings.** Look at the list first, then write it:

   ```bash
   venv/bin/python tools/migrate-fork-settings.py --from ~/kiln-controller.pre-sync --dry-run
   venv/bin/python tools/migrate-fork-settings.py --from ~/kiln-controller.pre-sync
   ```

   Check every value it lists, above all the sensor (`max31856`,
   `thermocouple_type`), the pins, `emergency_shutoff_temp`, the PID
   values and `temp_scale`. Lines starting with `WARNING` need you: they
   name settings that have no place in this version. It writes
   `config.py` (the old one stays as `config.py.pre-migration`),
   `storage/alerts.json`, and the profiles, and renames
   `storage/settings.json` to `settings.json.migrated`. Until that file is
   renamed, the controller refuses to start (exit code 78, and systemd
   doesn't retry).

6. **Start it and check.**

   ```bash
   sudo systemctl start kiln-controller
   systemctl status kiln-controller
   journalctl -u kiln-controller -n 50
   ```

   * The web UI is on the same port as before (8081, kept by the
     migration), the status page on 8082.
   * The **Config** tab shows the migrated values; the schedules list shows
     your profiles.
   * Run a short test profile with the kiln empty and watch the relay
     click and the temperature follow.
   * On the **Config** tab, press **Send test alert** to check the webhook.

7. **Reboot once** (`sudo reboot`): the groups `install-fork-service.sh`
   added and the hardware watchdog take effect after a reboot.

### Going back

```bash
sudo systemctl stop kiln-controller
mv ~/kiln-controller ~/kiln-controller.failed
mv ~/kiln-controller.pre-sync ~/kiln-controller
sudo cp ~/kiln-controller.service.pre-sync /etc/systemd/system/kiln-controller.service
sudo rm -r /etc/systemd/system/kiln-controller.service.d
sudo systemctl daemon-reload
sudo systemctl start kiln-controller
```

### What happened to each old fork feature

| Old fork feature | Now |
|---|---|
| exit hook turns the relay off, refuse a second start, atomic restart file, `restart_not_resumed` alert, config limit check, cooled alert, `pinctrl` support, profile checks, no seek on scheduled starts | upstream has these; upstream's are used |
| stall stop (heating too slowly) | kept in the layer (`stall_minutes`, `stall_rise`), next to upstream's `heat_rate_too_low` abort; stops without the old safety wait |
| stuck relay | upstream's `relay_stuck_on` alert; alerts but doesn't stop (Adam's decision, 2026-12-11) |
| current sensor (CT clamp) | the check at the start of a firing is kept in the layer (`ct_sensor`); no current, low current or a stuck relay during a firing, and measured energy, are not ported |
| monotonic firing clock | dropped, upstream uses the wall clock (Adam's decision) |
| web password, cross-site block | password dropped (Adam's decision); websockets refuse other sites, and the layer's backup, restore and update endpoints still check for same-origin requests from the local network |
| ntfy and Pushover alerts | upstream's alerts with a JSON webhook; the migration moves an ntfy or webhook URL there; Pushover needs a webhook relay |
| settings pages, setup wizard, pin map, schedule library, cost learning, C/F toggle, SSE API | upstream's UI and Config tab |
| `install.sh` (zero-touch install) | upstream's `make install` and `start-on-boot`, then `tools/install-fork-service.sh` |
| MAX6675, MAX31865, MCP9600 sensors | upstream reads MAX31855 and MAX31856 only; the migration refuses other boards |
| firing history `storage/history.json` | stays on disk; upstream keeps new firings in `db/firings.db` |
| Renovate, the fork's CI workflow | upstream's Dependabot and workflows |
| watchdog, restart loop guard, contactor, pins off, hardware watchdog, status page, backup/restore, web update | kept, as the layer above |

## Syncing with upstream

`main` only accepts pull requests with passing checks, so GitHub's
**Sync fork** button can't update it. Merge upstream on a branch instead:

```bash
git fetch origin
git fetch upstream
git switch -c chore/sync-upstream origin/main
git merge upstream/main -m "chore: merge upstream main into the fork"
```

If there is a conflict, upstream changed one of the `fork layer` lines: keep
upstream's change and put the marked line back.

Run the tests (`uv run pytest Test`), push the branch and open a pull request
titled `chore: merge upstream main into the fork`. Merge it with **Create a
merge commit**. A squash or rebase merge would leave the fork showing as
behind upstream. Then update the kiln.
