#!/bin/bash
# Install the shared-queue transcode worker as a system service.
#   sudo scripts/install-transcode-worker.sh            # picks media or mercury from the hostname
#   sudo scripts/install-transcode-worker.sh mercury    # or name the unit explicitly
# Re-run it after pulling changes to the unit file; it restarts the worker.
# See docs/transcode-queue.md.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROLE="${1:-$(hostname -s)}"
UNIT_SRC="$SCRIPT_DIR/systemd/mediabox-transcode-worker@${ROLE}.service"
UNIT_DST=/etc/systemd/system/mediabox-transcode-worker.service
RUN_USER="${SUDO_USER:-robert}"

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo $0 ${1:-}" >&2
    exit 1
fi
if [[ ! -f "$UNIT_SRC" ]]; then
    echo "No unit for '$ROLE'. Available: $(ls "$SCRIPT_DIR"/systemd/ | sed -n 's/mediabox-transcode-worker@\(.*\)\.service/\1/p' | tr '\n' ' ')" >&2
    exit 1
fi

# The worker needs its venv (the unit runs scripts/.venv/bin/python)
python_path=$(sed -n 's/^ExecStart=\([^ ]*\).*/\1/p' "$UNIT_SRC")
if [[ ! -x "$python_path" ]]; then
    echo "Missing $python_path - create the venv first (docs/transcode-queue.md, 'Setting up mercury')" >&2
    exit 1
fi

# A user-service copy of the worker would run alongside and fight over jobs
user_home=$(getent passwd "$RUN_USER" | cut -d: -f6)
user_unit="$user_home/.config/systemd/user/mediabox-transcode-worker.service"
if [[ -f "$user_unit" ]]; then
    echo "Removing user-service copy: $user_unit"
    sudo -u "$RUN_USER" XDG_RUNTIME_DIR="/run/user/$(id -u "$RUN_USER")" \
        systemctl --user disable --now mediabox-transcode-worker 2>/dev/null || true
    rm -f "$user_unit"
fi

# GPU access (only matters where there is one): render/video groups
for g in render video; do
    if getent group "$g" >/dev/null && ! id -nG "$RUN_USER" | tr ' ' '\n' | grep -qx "$g"; then
        echo "Adding $RUN_USER to group $g"
        usermod -aG "$g" "$RUN_USER"
    fi
done

install -m 0644 "$UNIT_SRC" "$UNIT_DST"
systemctl daemon-reload
systemctl enable mediabox-transcode-worker >/dev/null
systemctl restart mediabox-transcode-worker
sleep 5
systemctl --no-pager --lines=0 status mediabox-transcode-worker | sed -n '1,4p'
echo
echo "Log: $(dirname "$python_path")/../../logs/transcode-worker-$(hostname -s).log"
echo "Queue: $(dirname "$python_path")/python $SCRIPT_DIR/transcode_worker.py status"
