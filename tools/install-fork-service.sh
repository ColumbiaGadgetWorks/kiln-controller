#!/bin/bash
# Install the systemd service with the fork's additions (see FORK.md):
# upstream's unit (via ./start-on-boot) plus the drop-in
# lib/init/kiln-controller.service.d/cgw-fork.conf (watchdog, restart,
# pins off after every stop, runs as your user), and the Pi's hardware
# watchdog. Run it from the repository as the user that owns it:
#
#     ./tools/install-fork-service.sh
#
# Safe to run again. It does not start or restart the service.
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
user="${SUDO_USER:-$(id -un)}"
if [ "$user" = "root" ]; then
    echo "run this as the user that owns $repo_dir, not as root" >&2
    exit 1
fi

"$repo_dir/start-on-boot"

dropin_dir=/etc/systemd/system/kiln-controller.service.d
sudo mkdir -p "$dropin_dir"
sed -e "s|@REPO_DIR@|$repo_dir|g" -e "s|@USER@|$user|g" \
    "$repo_dir/lib/init/kiln-controller.service.d/cgw-fork.conf" \
    | sudo tee "$dropin_dir/cgw-fork.conf" > /dev/null

# the service runs as $user: it needs the hardware groups, and the journal
# for upstream's firing log pages
for group in gpio spi i2c systemd-journal; do
    if getent group "$group" > /dev/null; then
        sudo usermod -aG "$group" "$user"
    fi
done
mkdir -p "$repo_dir/storage"

# hardware watchdog: if the whole Pi locks up it reboots by itself, and a
# firing resumes (or is stopped, see restart_loop_minutes)
sudo mkdir -p /etc/systemd/system.conf.d
printf '[Manager]\nRuntimeWatchdogSec=15s\nRebootWatchdogSec=2min\n' \
    | sudo tee /etc/systemd/system.conf.d/kiln-watchdog.conf > /dev/null

sudo systemctl daemon-reload
echo "installed. start it with: sudo systemctl restart kiln-controller"
