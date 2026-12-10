# Subtitles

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
about 2½ of them reading the file over NFS; a 35-minute Good Eats episode 13 minutes for
full subtitles.

`subtitle_worker.py scan --enqueue 30` (cron, every 30 minutes) keeps the queue topped up,
newest files first, so a new download gets its forced subtitles within the hour. Each
folder's `.mediabox_subs.json` records what was done per file; a file is checked again only
if it changes (e.g. the converter rewrote it) or its full subtitle comes due. Files waiting
for conversion are skipped until it's done. After writing subtitles the worker asks Plex to
scan the season folder.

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
