#!/bin/bash
# Run this working copy of the app as a test container (kometa-labels-dev)
# beside the real one: http://<server>:8384
#
# PREVIEW mode: it reads Plex, Tunarr, Deluge and the *arr apps but changes
# nothing in them (downloads are only reported), runs no Kometa, and keeps
# its state in kometa-labels/dev-config/ (a copy of the live kometa/ files,
# made on first start). Kometa's logs and the downloads are mounted read-only.
#
#   ./dev.sh           build and (re)start
#   ./dev.sh --fresh   copy the live state again first (drops the test state)
#   ./dev.sh --stop    stop and remove the test container
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
LIVE=${MEDIABOX_LIVE:-/Storage/docker/mediabox}
DEV_CONFIG=$HERE/dev-config
NAME=kometa-labels-dev
PORT=8384

envval() { grep -E "^$1=" "$LIVE/.env" | tail -1 | cut -d= -f2- | sed -E "s/^[\"']//; s/[\"']$//"; }

if [[ "${1:-}" == "--stop" ]]; then
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    echo "Stopped $NAME"
    exit 0
fi

if [[ "${1:-}" == "--fresh" ]]; then
    rm -rf "$DEV_CONFIG"
fi
if [[ ! -f "$DEV_CONFIG/labeler.json" ]]; then
    mkdir -p "$DEV_CONFIG/logs"
    for f in labeler.json config.yml playlists.yml manual_playlists.yml \
             outside_lists_movies.yml manual_labels_movies.yml manual_labels_tv.yml tunarr_counts.json; do
        [[ -f "$LIVE/kometa/$f" ]] && cp -p "$LIVE/kometa/$f" "$DEV_CONFIG/"
    done
    echo "Copied the live state into $DEV_CONFIG"
fi

IP=$(envval IP_ADDRESS)
docker build -q -t "$NAME" "$HERE" >/dev/null
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" --network bridge \
    --user "$(envval PUID):$(envval PGID)" \
    -p "$IP:$PORT:$PORT" \
    -e TZ="$(envval TZ)" -e HOME=/config -e PORT=$PORT -e PREVIEW=1 \
    -e KOMETA_MB_PLEX_URL="$(envval PLEX_URL)" -e KOMETA_MB_PLEX_TOKEN="$(envval PLEX_TOKEN)" \
    -e KOMETA_MB_TMDB_KEY="$(envval TMDB_API_KEY)" -e KOMETA_MB_MDBLIST_KEY="$(envval MDBLIST_API_KEY)" \
    -e KOMETA_TIMES=05:00 -e TUNARR_URL="http://$IP:8001" -e TUNARR_LOGO_URL="$(envval TUNARR_LOGO_URL)" \
    -v "$DEV_CONFIG:/config" \
    -v "$LIVE/kometa/logs:/config/logs:ro" \
    -v "$LIVE/tunarr/offline_frames.json:/import/offline_frames.json:ro" \
    -e DELUGE_HOST="$IP" -e ARR_HOST="$IP" \
    -v "$LIVE/delugevpn/config:/import/deluge:ro" \
    -v "$LIVE/sonarr:/import/arr/sonarr:ro" \
    -v "$LIVE/radarr:/import/arr/radarr:ro" \
    -v "$LIVE/lidarr:/import/arr/lidarr:ro" \
    -v "$(envval DLDIR)/completed:/downloads/completed:ro" \
    -e SEERR_URL="http://$IP:5055" -v "$LIVE/overseerr:/import/seerr:ro" \
    -v "$(envval TRANSCODE_QUEUE_HOST_DIR | grep . || echo /Storage/media/.transcode-queue):/transcode-queue:ro" \
    "$NAME" >/dev/null
echo "Test copy running: http://$IP:$PORT"
