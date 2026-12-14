# Subtitles

> Overview with the conversions, repairs and all settings: [MEDIA_PROCESSING.md](MEDIA_PROCESSING.md).

Three sources, in this order:

1. **The release itself.** The converter keeps English subtitle tracks and extracts English
   Blu-ray (PGS) subtitles to `.sup` files (forced ones as `.forced.eng.sup`). Other languages
   are dropped.
2. **Bazarr** (port 6767) downloads English subtitles, forced ones included. Its settings
   are in the README ("Subtitles (Bazarr)").
3. **Whisper** (`scripts/subtitle_worker.py`) makes what's still missing:
   - **Forced subtitles**: for a file with no real English forced subtitle, it finds the
     stretches of non-English speech and translates them into `<name>.en.forced.srt`
     (e.g. the Korean and French scenes in *Lucy*). Files with no foreign speech are noted
     and not checked again.
   - **Full subtitles**: for a file with no English subtitle at all, once it is
     `SUBTITLE_FULL_AFTER_DAYS` old (default 7, so Bazarr gets the first chance), it
     transcribes it into `<name>.en.srt`. Documentaries and cooking shows (Good Eats,
     Nature, NOVA) are rarely on subtitle sites.
   - **Mislabeled forced files**: a `.forced.srt` that is really a full subtitle (Bazarr
     sometimes gets these; it shows every line as "forced") becomes the `.en.srt`, or is
     removed when there already is one.

## How the work is shared

A queue in `<media root>/.subtitle-queue` (same layout and helpers as the transcode
queue), worked by one service per host:

| | media | mercury |
|---|---|---|
| Whisper runs on | CPU (16 cores, int8) | GTX 745 (CUDA 11, float32, 4 GB) |
| Finds foreign speech (`base`) | yes | yes |
| Translates forced (`SUBTITLE_TRANSLATE_MODEL`) | `medium` | `small` (medium doesn't fit in 4 GB) |
| Transcribes full (`SUBTITLE_TRANSCRIBE_MODEL`) | `small` | `small` |
| Busy check (`SUBTITLE_BUSY_GUARD`) | on: waits while Plex/Tunarr have viewers or a conversion runs on media | off (its own GPU) |

When mercury makes a forced file with `small`, it writes it at once and queues a
**retranslate** job: media redoes just those foreign stretches with `medium` (reading only
those seconds of audio) and replaces the file. Medium is noticeably better ("a scar on her
lower belly", where small said "forehead").

Timings measured 2026-12-10 on mercury: *Lucy* (89 min) 9 minutes for forced subtitles,
about 2½ of them reading the file over NFS (before the audio was extracted on media, below); a 35-minute Good Eats episode 13 minutes for
full subtitles.

### Audio is extracted on media for mercury

Mercury's wired link was 100 Mb/s until a cable was replaced on 2026-12-12; at that speed
reading a 9 GB remux just for its sound took 21 minutes. It's 1 Gb/s now. media's worker
still extracts the English audio track of the next 4 queued files into
`.subtitle-queue/audio/<job id>.ogg` (16 kHz mono Opus, about 10 MB per episode; about
80 seconds of one core at nice 19 for a 4.7 GB remux; it waits while Plex or Tunarr has
viewers, since reading whole files from the pool competes with playback), or writes `<job id>.none` when the file already has what it needs.
Mercury takes jobs whose audio is ready first; when none are, it reads the video itself
over the network rather than waiting. Each host decides for itself from
`/proc/mounts` whether the media folder is a network mount (`SUBTITLE_REMOTE_LIBRARY`
overrides). `SUBTITLE_WAIT_FOR_PREP=true` brings back the slow-link behaviour: mercury
only takes jobs whose audio is ready, unless media hasn't prepared anything for 15 minutes
(its worker is down). The audio file is deleted when the job finishes.

### Bazarr and Plex are told right away

Bazarr only notices subtitle files on its daily disk scan, so until then it keeps looking
for a forced subtitle Whisper already made, and could replace it with a download. So the
host that wrote the file asks Bazarr to rescan that show or movie from disk (in the
background, one call per show, about 30 seconds each; failed calls are retried every 30
seconds). Bazarr's API key is read from `bazarr/config/config.yaml`: in this checkout on
media, at `/FileServer/docker/mediabox` on mercury (`MEDIABOX_CONFIG_DIR` or
`BAZARR_API_KEY` override). `BAZARR_URL` defaults to `http://media.lan:6767` (Bazarr
listens on the LAN address, not localhost). Plex is asked to scan the season folder the
same way, with each host's own `PLEX_URL`/`PLEX_TOKEN`.

`subtitle_worker.py scan --enqueue 30` (cron, every 30 minutes) keeps up to 30 files queued (retranslations waiting for media don't count),
newest files first, so a new download gets its forced subtitles within the hour. Each
folder's `.mediabox_subs.json` records what was done per file; a file is checked again only
if it changes (e.g. the converter rewrote it) or its full subtitle comes due. Files waiting
for conversion are skipped until it's done. After writing subtitles the worker asks Plex to
scan the season folder.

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

## Commands

```
scripts/.venv-whisper/bin/python scripts/subtitle_worker.py status
scripts/.venv-whisper/bin/python scripts/subtitle_worker.py scan              # how many files to check
scripts/.venv-whisper/bin/python scripts/subtitle_worker.py file <video>      # one file, now
sudo systemctl restart mediabox-subtitle-worker                               # allowed without a password
```

Logs: `scripts/logs/subtitle-worker-<host>.log`.

## Install

`sudo scripts/install-subtitle-worker.sh` on each host. It builds `scripts/.venv-whisper`
for the machine (CUDA 12 for newer NVIDIA cards; faster-whisper 0.10.1 with CTranslate2
3.24 and CUDA 11 for compute-capability-5 cards like the GTX 745, which CTranslate2 4 no
longer supports; CPU otherwise), installs `mediabox-subtitle-worker.service` (niced on the
CPU host) and a sudoers rule to restart it. Whisper models download to
`~/.cache/huggingface` on first use.
