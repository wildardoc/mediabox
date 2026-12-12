#!/bin/bash
# Set up a small Linux box (dnd, pluto) as a "copy only" transcode helper.
#   sudo bash setup-copy-worker.sh
# Safe to run again: each step checks what's already there.
#
# What it does (the same setup mercury has, minus the GPU and the subtitles):
#   1. installs ffmpeg, git, the NFS client, autofs and python3-venv
#   2. automounts media's shares like mercury: /FileServer/<name> = media.lan:/Storage/<name>
#      (/FileServer/media is the library and the queue, /FileServer/docker the config)
#   3. clones the mediabox repo to ~/mediabox (read-only HTTPS: `git pull` updates it)
#   4. builds scripts/.venv (the converter) and scripts/.venv-whisper (CPU Whisper,
#      used only to hear the language of untagged audio tracks, as on media/mercury)
#   5. writes scripts/mediabox_config.json and ~/mediabox/.env (Plex URL and token
#      are copied from media's .env over the share)
#   6. installs the worker service: scripts/install-transcode-worker.sh copy
#      (TRANSCODE_WORKER_ONLY=copy: it takes only jobs whose video is copied, not re-encoded)
# See docs/transcode-queue.md ("Copy-only helpers").
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo bash $0" >&2
    exit 1
fi
RUN_USER="${SUDO_USER:-robert}"
USER_HOME=$(getent passwd "$RUN_USER" | cut -d: -f6)
REPO="$USER_HOME/mediabox"
MEDIA_HOST="${MEDIA_HOST:-media.lan}"
as_user() { sudo -u "$RUN_USER" -H "$@"; }
step() { echo; echo "== $*"; }

step "1. Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ffmpeg git nfs-common autofs python3-venv >/dev/null
echo "ffmpeg $(ffmpeg -version | head -1 | awk '{print $3}'), git, nfs-common, autofs, python3-venv installed"

step "2. Automount media's shares at /FileServer (like mercury)"
mkdir -p /etc/auto.master.d
echo "/FileServer /etc/FileServer.mount" > /etc/auto.master.d/FileServer.autofs
echo "* -fstype=nfs,rw ${MEDIA_HOST}:/Storage/&" > /etc/FileServer.mount
if ! grep -qE '^\+dir:/etc/auto.master.d' /etc/auto.master 2>/dev/null; then
    echo "+dir:/etc/auto.master.d" >> /etc/auto.master
fi
systemctl enable autofs >/dev/null 2>&1
systemctl restart autofs
sleep 2
if ! ls /FileServer/media/tv >/dev/null 2>&1; then
    echo "Can't reach ${MEDIA_HOST}:/Storage/media over NFS. Check the network, then run this again." >&2
    exit 1
fi
if ! as_user test -w /FileServer/media/.transcode-queue/pending; then
    echo "$RUN_USER can't write the queue on the share (user IDs must match media's: $(id "$RUN_USER"))" >&2
    exit 1
fi
echo "/FileServer/media and /FileServer/docker mount on demand; $RUN_USER can write the queue"

step "3. Repo at $REPO"
if [[ -d "$REPO/.git" ]]; then
    as_user git -C "$REPO" pull -q --ff-only
else
    as_user git clone -q https://github.com/wildardoc/mediabox.git "$REPO"
fi
echo "at $(as_user git -C "$REPO" log --oneline -1)"
SCRIPTS="$REPO/scripts"

step "4. Python environments"
[[ -x "$SCRIPTS/.venv/bin/python" ]] || as_user python3 -m venv "$SCRIPTS/.venv"
as_user "$SCRIPTS/.venv/bin/pip" install -q --upgrade pip
as_user "$SCRIPTS/.venv/bin/pip" install -q -r "$SCRIPTS/requirements.txt"
echo "converter venv ready"
[[ -x "$SCRIPTS/.venv-whisper/bin/python" ]] || as_user python3 -m venv "$SCRIPTS/.venv-whisper"
as_user "$SCRIPTS/.venv-whisper/bin/pip" install -q --upgrade pip
as_user "$SCRIPTS/.venv-whisper/bin/pip" install -q faster-whisper
echo "Whisper venv ready (CPU, language checks only)"

step "5. Config"
cfg="$SCRIPTS/mediabox_config.json"
if [[ ! -f "$cfg" ]]; then
    as_user tee "$cfg" >/dev/null <<EOF
{"venv_path": "$SCRIPTS/.venv",
 "download_dirs": [],
 "library_dirs": {"tv": "/FileServer/media/tv", "movies": "/FileServer/media/movies",
                  "music": "/FileServer/media/music", "misc": "/FileServer/media/misc"}}
EOF
    echo "wrote $cfg"
else
    echo "kept existing $cfg"
fi
media_env=/FileServer/docker/mediabox/.env
plex_url=$(grep -m1 '^PLEX_URL=' "$media_env" 2>/dev/null | cut -d= -f2- || true)
plex_token=$(grep -m1 '^PLEX_TOKEN=' "$media_env" 2>/dev/null | cut -d= -f2- || true)
if [[ -z "$plex_token" ]]; then
    echo "No PLEX_TOKEN in $media_env: conversions will work, but Plex won't be told to rescan" >&2
fi
as_user tee "$REPO/.env" >/dev/null <<EOF
# Copy-only transcode helper (written by scripts/setup-copy-worker.sh)
IP_ADDRESS=192.168.86.2
PLEX_URL=${plex_url:-http://192.168.86.2:32400}
PLEX_TOKEN=${plex_token}
TRANSCODE_MEDIA_ROOT=/FileServer/media
EOF
chmod 600 "$REPO/.env"
echo "wrote $REPO/.env"

step "6. Worker service"
bash "$SCRIPTS/install-transcode-worker.sh" copy

echo
echo "Done. Queue status: $SCRIPTS/.venv/bin/python $SCRIPTS/transcode_worker.py status"
