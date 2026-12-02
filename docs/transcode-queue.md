# Shared transcode queue

Conversions run in worker services on **media** and **mercury** instead of
inside the *arr containers. import.sh adds a job to the queue and returns at
once, so Sonarr/Radarr/Lidarr import without waiting for a conversion.

```
/Storage/media/.transcode-queue/        (mercury: /FileServer/media/.transcode-queue/)
  pending/<id>.json          waiting
  running/<host>__<id>.json  claimed by <host>; heartbeat every 30 s
  takeover/<id>.json         request for the running worker to give a job up
  failed/<id>.json           errored, with the error
  probe/<id>.json            cached resolution/HDR of a pending job
```

Code: `scripts/transcode_queue.py` (queue library and `enqueue` command; standard
library only), `scripts/transcode_worker.py` (the service), tests in
`scripts/tests/test_transcode_queue.py`.

## How work is split

| | media | mercury |
|---|---|---|
| Prefers | HDR / above 1080p (software x264 on 16 threads) | ≤1080p SDR; takes HDR/4K when nothing else waits |
| Playback | Pauses its job (busy_guard) and claims nothing new while viewers are busy | Ignores busy_guard |
| Takeover | Hands over a job that has been paused for a while when mercury asks | When idle, asks for a job media has had paused `TRANSCODE_TAKEOVER_AFTER` minutes (default 15) |

Oldest first within each preference. Each worker runs one job at a time.

## Commands

```
scripts/.venv/bin/python scripts/transcode_worker.py status         # what's queued, running, failed
scripts/.venv/bin/python scripts/transcode_worker.py cancel <id>    # stop a running job and drop it
scripts/.venv/bin/python scripts/transcode_worker.py requeue <id>   # stop a running job, put it back
scripts/.venv/bin/python scripts/transcode_worker.py retry <id>     # failed -> pending
python3 scripts/transcode_queue.py enqueue --path <file or dir> --type video --force-stereo
```

Logs: `scripts/logs/transcode-worker-<host>.log` (rotated at 10 MB, 5 kept).

## Recovery

- A worker that restarts requeues its own leftover jobs (conversions can't resume).
- A job from another host is requeued only after this worker has watched its heartbeat
  stay unchanged for `TRANSCODE_STALE_AFTER` seconds (default 600). It never compares
  clocks: mercury's NFS mount is `hard`, so its writes freeze while media reboots.
- After 3 attempts a job goes to `failed/`.
- cleanup-conversions, audio_repair and remove_files skip files that are locked or queued.

## Settings

| Setting | Default | |
|---|---|---|
| `TRANSCODE_QUEUE` | `false` | `true` makes import.sh queue jobs instead of converting in the container |
| `TRANSCODE_WORKER_PREFER` | `hdr` | `gpu` on mercury (set in its unit) |
| `TRANSCODE_TAKEOVER_AFTER` | `15` | minutes a media job must sit paused before mercury asks for it |
| `TRANSCODE_STALE_AFTER` | `600` | seconds of unchanged heartbeat before another host's job is requeued |
| `TRANSCODE_POLL` | `45` | seconds between queue checks |
| `TRANSCODE_MEDIA_ROOT` | common parent of TVDIR/MOVIEDIR/MUSICDIR | `/FileServer/media` on mercury |
| `TRANSCODE_TEMP_DIR` | unset | encode to local disk, then copy to the share (mercury) |
| `FFMPEG_VAAPI_DEVICE` | Intel render node | override the VAAPI device |

## Setting up mercury

1. Pull the repo: `cd ~/mediabox && git checkout master && git pull`
2. Create the venv: `python3 -m venv scripts/.venv && scripts/.venv/bin/pip install -r scripts/requirements.txt`
3. `scripts/mediabox_config.json` (not in git) with mercury's paths:
   ```json
   {"venv_path": "/home/robert/mediabox/scripts/.venv",
    "download_dirs": [],
    "library_dirs": {"tv": "/FileServer/media/tv", "movies": "/FileServer/media/movies",
                     "music": "/FileServer/media/music", "misc": "/FileServer/media/misc"}}
   ```
4. `~/mediabox/.env` with at least `PLEX_URL=http://192.168.86.2:32400` and `PLEX_TOKEN=...`
   (for the Plex refresh after each conversion).
5. Install the service: `sudo ~/mediabox/scripts/install-transcode-worker.sh`
   (picks the unit from the hostname, adds robert to render/video, removes any
   user-service copy, and restarts the worker; re-run it after unit changes).
   The same script installs media's worker.
