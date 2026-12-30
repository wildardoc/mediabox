# Shared transcode queue

> The overview (finished-file format, priorities, repairs, upgrades, subtitles, every setting)
> is in [MEDIA_PROCESSING.md](MEDIA_PROCESSING.md). This page has the queue's details.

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
| Prefers | HDR / above 1080p (software x264 on 16 threads) | ≤1080p SDR. Avoids 4K and HDR (`TRANSCODE_WORKER_AVOID=4k,hdr`): takes one only when it has nothing else and the job has waited `TRANSCODE_AVOID_WAIT` hours (default 6) without media getting to it; same wait before asking for one of media's paused ones |
| Playback | Limits its job to the cores viewers don't need (busy_guard: 6 logical CPUs kept free per Tunarr viewer or Plex transcode, whole cores first); pauses it and claims nothing new only when fewer than 4 would be left. Uses all 16 threads when nobody watches. `CONVERSION_BUSY_MODE=pause` restores pausing on any viewer | Ignores busy_guard |
| Takeover | Hands over a job that has been paused for a while when mercury asks | When idle, asks for a job media has had paused `TRANSCODE_TAKEOVER_AFTER` minutes (default 15) |

Oldest first within each preference. Library-scan jobs (`priority: low`) come after every
download, on every host. Each worker runs one job at a time.

**Copy-only helpers (dnd, pluto):** two 4-core i5-3470S boxes with 1 Gb/s links, too slow to
re-encode video, run the worker with `TRANSCODE_WORKER_ONLY=copy`. They take only jobs whose
video the converter copies as is (8-bit `yuv420p` H.264, SDR, 1080p or less: it only redoes
audio, subtitles and the container), never ask for another host's job, and ignore viewers like
mercury. `status` marks these jobs `copy`. Probes record `pix_fmt` since 2026-12-12; older probes
are redone by whichever worker probes next, and a helper waits for that.

## Commands

```
scripts/.venv/bin/python scripts/transcode_worker.py status         # what's queued, running, failed
scripts/.venv/bin/python scripts/transcode_worker.py cancel <id>    # stop a running job and drop it
scripts/.venv/bin/python scripts/transcode_worker.py requeue <id>   # stop a running job, put it back
scripts/.venv/bin/python scripts/transcode_worker.py retry <id>     # failed -> pending
scripts/.venv/bin/python scripts/transcode_worker.py reject <id>    # blocklist a failed job's release (+ delete file)
python3 scripts/arr_client.py reject <path> [--delete] [--dry-run]  # same, for any library file
python3 scripts/transcode_queue.py enqueue --path <file or dir> --type video --force-stereo
scripts/.venv/bin/python scripts/library_scan.py [--list]          # report library files that need work
scripts/.venv/bin/python scripts/library_scan.py --enqueue 5000   # queue them all (cron does this nightly)
```

Logs: `scripts/logs/transcode-worker-<host>.log` (rotated at 10 MB, 5 kept).

## Loading new code

The workers run for days, and new code only counts once they reload. Nothing reloads
on its own: code being written or tested on media isn't picked up until someone asks.
When a change is committed and pushed:

    sudo systemctl reload mediabox-transcode-worker     # on media, and on mercury
    sudo systemctl reload mediabox-subtitle-worker

Each worker finishes the job it's on, then replaces itself with a fresh copy (same
process ID, so systemd doesn't notice; the subtitle worker first lets audio prep finish
its file and sends Bazarr what's waiting). Mercury runs from its own clone of the repo,
so its reload first fast-forwards to what's on GitHub. A host without /Storage/media pulls;
set WORKER_AUTO_PULL=true/false to override. Code that doesn't compile isn't loaded: the
worker logs why (♻) and keeps running what it had. The install scripts set up the reload
(ExecReload) and let the user run both commands without a password. See
`scripts/reload.py`.

## Recovery

- A worker that restarts requeues its own leftover jobs (conversions can't resume).
- A job from another host is requeued only after this worker has watched its heartbeat
  stay unchanged for `TRANSCODE_STALE_AFTER` seconds (default 600). It never compares
  clocks: mercury's NFS mount is `hard`, so its writes freeze while media reboots.
- After 3 attempts a job goes to `failed/`.
- cleanup-conversions and audio_repair skip files that are locked or queued. (The download
  manager only touches `downloads/`, never the library.)

## Library scan

`scripts/library_scan.py` checks files already in the library against the same rules the
converter uses (`media_database.needs_conversion`: MP4, H.264 8-bit SDR, AAC with the
English 7.1/5.1/stereo tracks, English subtitles only). Probes are cached in each folder's
`.mediabox_cache.json`; an entry that is missing or older than the current rules is probed
again (headers only). Cron runs `--enqueue 5000` nightly at 04:17 at the lowest CPU and disk
priority: every file that needs work is queued at once as a low-priority repair with its
`tier` (1 won't play, 2 audio, 3 10-bit glitches, 4 the rest; `transcode_queue.REPAIR_TIERS`),
and waiting repairs whose file is gone or already fine are dropped. The workers take imports
first, then repairs by tier; a repair uses only the CPUs other programs leave free and goes
back in line when an import has waited 2 minutes (see MEDIA_PROCESSING.md §3). `status`
shows the count per tier and each job's `imp`/`t1`…`t4`.

A repair the converter leaves unchanged while the scan still finds a problem goes to
`failed/` with the reasons ("converter left it unchanged; the scan still finds: …"), so
it isn't queued again every night. Look at those by hand (`status`, then `retry` or
`reject`).

It leaves alone files that are queued, running, failed, locked or changed in the last
hour. Files that can't be converted here (Dolby Vision profile 5, no English audio) are
queued too and go the way of a bad download (below): the app deletes the file,
blocklists the release and searches again. A file with no grab in the app's history (a
disc rip, a manual import) is left alone and shows under "*arr requests" in `status`.

## Audio language is checked by ear

Tags lie: an untagged track used to be taken as English, and a release whose only track is
tagged Portuguese was thrown out unheard. When a file has no audio track tagged English
(en, en-US and English all count), the converter has Whisper listen to each track at 20%,
50% and 80% of the way in, 30 seconds each (`scripts/detect_language.py`, about 30 seconds
a file, run under `.venv-whisper`). If those three don't settle it (music, action, no
speech), five more random spots between 10% and 90% are heard and all eight vote. Two
confident spots that agree, and a majority of the confident ones, decide the language,
which replaces the tag before the usual rules run: an untagged dub is rejected like any
foreign-only release, and an English track mis-tagged as another language is kept and
tagged English. Only when even eight spots can't tell, or Whisper isn't installed on that host, do
the tags decide as before. The log shows each decision with a 🎧.

## Bad releases

Some releases can't be fixed by converting them, so the worker hands them back to the
*arr app that grabbed them:

- **Unconvertible sources.** media_update rejects Dolby Vision profile 5 (no HDR10/SDR
  base layer: zscale fails with "no path between colorspaces"). The job goes to
  `failed/` marked `rejected`.
- **Import loops.** A file converted 3 times within 7 days (`history/`) means the app
  keeps re-importing it, e.g. Lidarr matching a karaoke release to the real album and
  grabbing it again from RSS every few minutes.

Either way the worker writes `arr/<id>.json` and sends it itself: every host reads the
apps' `config.xml` (media from its checkout, the others through
`/FileServer/docker/mediabox`). One still waiting after 10 minutes (its host is down or
can't read the keys) is sent by whichever worker gets to it. Requests go out on their own
thread, so a job paused for viewers doesn't hold them. The worker follows the file's import
in the app's history to its grab and marks the grab failed (blocklisting the release). For
unconvertible files (no English audio, Dolby Vision 5, ...) it also deletes the file through
the app first, so the replacement isn't refused as "not an upgrade", keeps the
episode/movie monitored (the apps' "unmonitor deleted" setting would otherwise stop the
search) and searches for a replacement. A file with no grab (imported by hand) is still
deleted and searched for, just not blocklisted. Results show under "*arr requests" in
`status`; failed calls are retried every 30 min. A rejected file always goes: when the app
doesn't track it (a stray copy in another folder) or the request keeps failing, the worker
deletes it itself, with its sidecars (subtitles, .nfo), its cache entry, then the cache file,
leftover artwork and folder once no video is left, and asks Plex to rescan.

After converting a video (usually `.mkv` → `.mp4`), the worker also writes
`arr/<id>.rescan.json`, and asks Sonarr or Radarr to rescan that show or
movie folder (`RescanSeries`/`RescanMovie`). Otherwise the app kept the old file name until
its next full refresh, and so did Bazarr (which follows the apps live), so Bazarr couldn't
see subtitles next to the new file. Finished rescans are deleted; waiting ones are counted
in `status`. Music is left to Lidarr's own scans.

Sonarr and Radarr also score DV releases without HDR in the name at -10000 (custom
format "DV without HDR fallback (unconvertible)"), so they aren't grabbed in the first
place; Lidarr ignores releases containing "karaoke".

## Why it works this way

Rules that look arbitrary but prevent real failures. Keep them when changing the code.

- **The worker owns the file lock and deletes the job file before releasing it.**
  At no moment is a file both unlocked and unqueued while its conversion is unfinished,
  so the cleanup scripts' `is_busy()` check can't miss it.
- **Paused jobs keep their lock fresh** (busy_guard refreshes it while ffmpeg is stopped),
  so a long pause never looks abandoned. That is why takeover is a request the running
  worker honours (it kills ffmpeg, cleans up and hands the job over) rather than another
  worker breaking the lock.
- **Never decide another host is dead by comparing timestamps.** Mercury's NFS mount is
  `hard`: while media reboots, mercury's writes freeze and resume afterwards, so its
  heartbeat looks minutes old even though its conversion is fine. Clocks can also differ.
  A worker only requeues another host's job after watching that heartbeat stay unchanged
  itself, and that observation restarts whenever the worker starts.
- **Don't switch mercury's mount to `soft` or add NFS timeouts.** A soft mount turns a
  reboot of media into corrupted reads and failed jobs; with `hard`, ffmpeg just waits.
- **A partial `x.mp4` must never sit next to `x.mkv`.** cleanup-conversions pairs files by
  name and deletes the source if the mp4 looks valid, or the mp4 if it doesn't. Finished
  output is therefore copied to `x.tmp.mp4` and renamed into place, and `x.tmp.mp4` has a
  different stem so it is never paired.
- **Requeueing renames first, then edits.** The rename out of `running/` is the commit
  point; if two workers race, the loser's rename fails and it does nothing. Editing the
  file in place first could recreate a job the other host had just moved.
- **`systemd` stops only the worker (`KillMode=mixed`).** The worker hands its job back at
  the next poll; if systemd killed ffmpeg directly the job would be recorded as failed.
- **Facts confirmed at cutover (2026-12-01):** the lock file is `<file>.lock`; mercury's
  Intel GPU is `renderD129` (`renderD128` is the NVIDIA card, which has no VAAPI), and
  robert must be in `render`/`video` for the service to use it.

## Settings

| Setting | Default | |
|---|---|---|
| `TRANSCODE_QUEUE` | `false` | `true` makes import.sh queue jobs instead of converting in the container |
| `TRANSCODE_WORKER_PREFER` | `hdr` | `gpu` on mercury (set in its unit) |
| `TRANSCODE_WORKER_ONLY` | unset | `copy` on the helpers: take only jobs whose video is copied |
| `TRANSCODE_TAKEOVER_AFTER` | `15` | minutes a media job must sit paused before mercury asks for it |
| `TRANSCODE_STALE_AFTER` | `600` | seconds of unchanged heartbeat before another host's job is requeued |
| `TRANSCODE_POLL` | `45` | seconds between queue checks |
| `TRANSCODE_MEDIA_ROOT` | common parent of TVDIR/MOVIEDIR/MUSICDIR | `/FileServer/media` on mercury |
| `TRANSCODE_TEMP_DIR` | unset | encode to local disk, then copy to the share (mercury, dnd, pluto); a RAM disk (dnd/pluto `/tmp` is 3.6 GB of tmpfs; big temp files pushed dnd's Minecraft into swap) or a folder with less than 1.5× the source free is never used: `/var/tmp/mediabox-transcode` instead |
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
4. `~/mediabox/.env` with at least `PLEX_URL=http://192.168.86.2:32400`, `PLEX_TOKEN=...`
   (for the Plex refresh after each conversion) and `TRANSCODE_MEDIA_ROOT=/FileServer/media`
   (so commands like `status` find the queue; the service also sets it in its unit).
5. Install the service: `sudo ~/mediabox/scripts/install-transcode-worker.sh`
   (picks the unit from the hostname, adds robert to render/video, removes any
   user-service copy, and restarts the worker; re-run it after unit changes).
   The same script installs media's worker.

## Setting up a copy-only helper

On the box (Ubuntu, `robert` with the same uid 5000 as media), run once with sudo:

```
curl -fsSL https://raw.githubusercontent.com/wildardoc/mediabox/master/scripts/setup-copy-worker.sh -o setup-copy-worker.sh
sudo bash setup-copy-worker.sh
```

It installs ffmpeg, git, nfs-common, autofs and python3-venv; automounts media's shares the way
mercury does (`/etc/auto.master.d/FileServer.autofs` → `/etc/FileServer.mount`:
`* -fstype=nfs,rw media.lan:/Storage/&`); clones the repo to `~/mediabox` over HTTPS; builds
`scripts/.venv` and a CPU `scripts/.venv-whisper` (language checks only, no subtitle service);
writes `mediabox_config.json` and `.env` (Plex URL and token copied from media's `.env` over the
share); and runs `install-transcode-worker.sh copy`. Running it again is safe. New code: commit
and push, then `sudo systemctl reload mediabox-transcode-worker` on the helper (it pulls first).
