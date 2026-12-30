# Media processing: conversions, repairs, upgrades and subtitles

How a file gets from a download (or from the library) to its finished form, which machine does
the work, in what order, and every setting that changes it. For the bigger picture see the
[user manual](USER_MANUAL.md); for installing the workers see the
[install manual](INSTALL_MANUAL.md) and [transcode-queue.md](transcode-queue.md).

## Contents

1. [What a finished file looks like](#1-what-a-finished-file-looks-like)
2. [How work gets into the queues](#2-how-work-gets-into-the-queues)
3. [Machines and the order they take work](#3-machines-and-the-order-they-take-work)
4. [Holding back for viewers](#4-holding-back-for-viewers)
5. [Repairs](#5-repairs)
6. [Upgrades](#6-upgrades)
7. [Subtitles](#7-subtitles)
8. [A day on the server](#8-a-day-on-the-server)
9. [Settings](#9-settings)
10. [Common changes](#10-common-changes)
11. [Checking on it](#11-checking-on-it)

## 1. What a finished file looks like

The converter (`scripts/media_update.py`) turns every video into the same target. A file that
already matches is left alone; the library scan uses the same rules
(`media_database.needs_conversion` and `ffmpeg_probe.track_rule_issues`) to find files that
don't.

### Video

| Rule | Target | What the converter does |
|---|---|---|
| Container | **MP4**, "fast start" (plays before it's fully read) | `.mkv`, `.avi`, … become `.mp4`; the old file is deleted |
| Codec | **H.264, 8-bit, `yuv420p`** | Anything else (HEVC, 10-bit, VC-1, MPEG-2…) is re-encoded, always to 8-bit (`-pix_fmt yuv420p`; before 2026-12-14 a 10-bit source stayed 10-bit and the library scan kept requeuing it) |
| Resolution | **1080p at most** | Taller than 1080: scaled to 1080 high (`scale=-2:1080`). Wider than 1920: scaled to 1920 wide. Never scaled up |
| HDR | **SDR, BT.709** | HDR10/HLG are tone-mapped (zscale to linear, `hable`, back to BT.709). Dolby Vision profile 5 can't be (no SDR/HDR10 base layer): the release is rejected (§5) |
| Already right | 8-bit SDR H.264 at ≤1080p | Video is **copied** untouched; only audio, subtitles and container are redone. This is a "copy" job that the small helpers can take |
| Quality | x264 CRF 23 | Preset `medium` for HDR and 4K sources (always software: VAAPI gives pink gradients on 4K WEB-DLs), `fast` for software otherwise. VAAPI (mercury's iGPU) at QP 23 for ≤1080p SDR |
| Colour tags | BT.709, TV range | Written on every encode, and stamped on copied video too |

The file name follows the picture: `2160p`, `4K`, `UHD`, `1440p` etc. in the name become
`1080p`, and subtitle and other side files (`.srt`, `.sup`, `.nfo`…) are renamed to match.

### Audio

Exactly one **source track** is picked, and every output track is built from it:

1. Commentary never counts (title contains "commentary", or marked as a comment track).
2. Tracks tagged English win. Untagged (`und`) tracks are used only when nothing is tagged
   English. Other languages never count.
3. Among those: most channels, then highest bitrate (TrueHD/DTS-HD beats a lossy track of
   the same layout).

If no track is tagged English, Whisper first **listens** to each track to find out what it
really is (`detect_language.py`; see [transcode-queue.md](transcode-queue.md#audio-language-is-checked-by-ear)).
If there's still no English, the release is rejected (§5).

The output tracks, all AAC, all tagged English, in this order:

| Source | Tracks in the finished file |
|---|---|
| 7.1 | **7.1 Surround** · **5.1 Surround** (built from the 7.1, side channels folded into the rear at 0.7) · **English Stereo** |
| 5.1 | **5.1 Surround** · **English Stereo** |
| Stereo or mono | the one track |

- The surround tracks keep their layout: **7.1 at 512 kb/s, 5.1 at 384 kb/s** (about 64 kb/s
  per full channel, close to what the streaming sources carry). A stereo or mono source track
  kept as is gets 192 kb/s.
  - Until 2026-12-14 surround tracks were 192 kb/s for the whole track (about 32 kb/s a
    channel: smeared effects and a swishy top end on a surround system). Files converted before
    then keep that; the library scan doesn't redo them. This made new 5.1 files about 7% bigger
    (+86 MB an hour); stereo-only files (about 80% of the library) didn't change.
- The **English Stereo** track is a dialogue mix, not a plain downmix: centre channel at 0.5,
  fronts at 0.35, surrounds at 0.25, then a compressor (ratio 6, threshold 0.1, attack 20 ms,
  release 250 ms) so speech stays clear at low volume. AAC VBR quality 2. Its title records
  this, e.g. `English Stereo (C0.5-R6-AAC-VBR2)`.
- Commentary and other languages are dropped.

### Subtitles

- English text subtitles (SRT, ASS, mov_text) are kept **inside** the MP4 as `mov_text`.
- English Blu-ray picture subtitles (PGS) can't go in an MP4, so they're extracted next to the
  video as `<name>.eng.sup` (forced ones `<name>.forced.eng.sup`). Untagged PGS tracks are kept
  only if they're forced.
- Other languages are dropped.
- What's still missing is filled in by Bazarr and Whisper (§7).

### Music

Lossless and other formats (FLAC, WAV, AIFF, APE, WavPack, M4A, OGG, Opus, WMA) become
**MP3, 320 kb/s CBR** with the tags copied and the cover art left out of the stream (Plex
uses the album's art). MP3s are left alone.

### Telling Sonarr and Radarr

After a video is converted, media's worker asks the app to rescan the folder, so it (and
Bazarr) see the new name. The rescan finds the old file (`.mkv`, `2160p`) gone, and with
"unmonitor deleted" on the app unmonitors the movie or episode even though the new `.mp4` is
there. So the worker notes what was monitored before the rescan and turns it back on
afterwards, for whatever still has a file. Something Cleanup deleted in the meantime has no
file and stays unmonitored. (Before 2026-12-14 Radarr was left unmonitoring converted movies;
the 30 affected were monitored again.)

### Where the result is recorded

Each folder has a `.mediabox_cache.json` with the probe of every file in it (fingerprint by
name, size and time), so the library scan doesn't have to re-read files. When a file is
deleted, its entry goes, then the cache file if it's empty, then the folder if that's empty.

## 2. How work gets into the queues

There are two shared queues on the media share, worked by services on several machines:

- **Conversion queue:** `/Storage/media/.transcode-queue` (`pending/`, `running/`,
  `failed/`, `history/`, `arr/` for requests to Sonarr/Radarr/Lidarr).
- **Subtitle queue:** `/Storage/media/.subtitle-queue`.

| Source | When | Priority | Notes |
|---|---|---|---|
| **New download** | Sonarr/Radarr/Lidarr import a file and run `/scripts/import.sh` (Connect → Custom Script) | normal | With `TRANSCODE_QUEUE=true` (the setting here) import.sh only queues the job; the workers convert |
| **Upgrade or repair download** | Same path: the replacement is an ordinary import | normal | |
| **Library scan** | `library_scan.py --enqueue 5000`, cron nightly at 4:17 | **low** | Queues every library file that needs work at once (cap 5000) with its `tier`, and drops waiting repairs whose file is gone or already fine. Repair order (`transcode_queue.REPAIR_TIERS`; older jobs get it from their `scan_reasons`): 1. files that won't play properly (not H.264, not MP4, audio not AAC, HDR, unconvertible), 2. audio problems (no English audio, a wrong or missing language tag: the worker listens, then retags or rejects; no dialogue stereo; commentary), 3. short glitches (10-bit H.264, which Tunarr passes on as is and TVs show as grey blocks), then the rest. Skips files changed in the last hour, locked, queued, running or failed |
| **Subtitle scan** | `subtitle_worker.py scan --enqueue 30`, cron at :15 and :45 | | Newest files first |
| **Audio repair** | `audio_repair.py run`, cron 1:00 AM | | Doesn't use the queue itself: it triggers re-downloads, which arrive as new downloads |

A job is probed once (`probe/`) before anyone takes it; the probe decides whether it is
**heavy** (HDR or above 1080p), **light**, or **copy** (video copied as is).

## 3. Machines and the order they take work

Each worker runs **one job at a time** and checks the queue every 45 s.

| | media | mercury | dnd, pluto |
|---|---|---|---|
| Hardware | Xeon E5-2650 v2, 16 threads; no usable GPU | i3 + Intel iGPU (VAAPI) + GTX 745 (CUDA, subtitles) | 4-core i5-3470S, 1 Gb/s |
| Library | local disk | NFS `/FileServer/media` | NFS `/FileServer/media` |
| Unit | `mediabox-transcode-worker@media` | `@mercury` | `@copy` |
| `TRANSCODE_WORKER_PREFER` | `hdr` | `gpu` | (copy only) |
| Order it takes jobs | imports heavy → light, then repairs by tier (heavy → light within one) | imports light → heavy, then repairs by tier (light → heavy) | only **copy** jobs, same order |
| Avoids | nothing | **4K and HDR** (`TRANSCODE_WORKER_AVOID=4k,hdr`, the default for `gpu`) | everything that isn't a copy |
| Threads | all (`FFMPEG_THREADS=0`) | 4 | 4 |
| Encodes into | the file's own folder (`.tmp.mp4`) | `/tmp/mediabox-transcode`, then copies to the share | same |
| Holds back for viewers | **yes** (§4) | no | no |
| Takeover | hands a paused job over when asked | when idle, asks media for a job paused 15+ min | never |
| Acts on Sonarr/Radarr requests (`arr/`) | **yes** (has the API keys) | no | no |
| Subtitles | CPU Whisper, waits for viewers and conversions | GPU Whisper, doesn't wait | none |

Within each group, **oldest first**. Imports always go first, on every machine; repairs
("low", from the library scan) follow, tier 1 before tier 2 and so on.

**Repairs give way.** A repair (a) starts only when other programs leave enough CPUs free:
the worker samples `/proc/stat` for 5 s and, with fewer than `CONVERSION_MIN_CORES` (4) left
after `CONVERSION_SPARE_HEADROOM` (2), waits ("Not starting repairs…"); (b) while it runs,
every 30 s it may use only the CPUs other programs leave (ffmpeg's own use left out; others
using no more than the headroom count as quiet = all CPUs), and freezes when too few are
left (🐢 / ⏸️ in the log); (c) every minute it checks for an import this worker would take
that has waited `TRANSCODE_PREEMPT_AFTER` seconds (120). If there is one, the repair goes
back to `pending/` (no attempt counted; its work so far is lost) and the import runs. Imports
are held back only by viewers (§4), never by load. `CONVERSION_LOAD_GUARD=false` turns
(a) and (b) off.

**Avoided jobs.** mercury sets aside 4K and HDR jobs (its CPU decodes them slowly, and 4K
can't use its GPU). It takes one only when **it has nothing else** and the job has waited
`TRANSCODE_AVOID_WAIT` hours (6) since it was queued. The same wait applies before it asks
media to hand over a paused 4K/HDR job.

**Stuck jobs.** A running job whose heartbeat doesn't change for `TRANSCODE_STALE_AFTER`
(600 s), as seen by another worker, is put back. A job that fails is retried up to 3 times,
then goes to `failed/`.

## 4. Holding back for viewers

Only **media** holds back; the other machines have their own CPUs.

A "viewer" is anyone on a Tunarr channel, or anyone Plex is **transcoding** for (direct play
costs nothing). `busy_guard.py` checks every few seconds and limits the running conversion's
threads to particular cores, whole physical cores first:

| Viewers | Conversion on media gets |
|---|---|
| none | all 16 threads |
| 1 | 10 |
| 2 | 4 |
| 3 or more | paused; no new job starts |

Each viewer keeps `CONVERSION_CORES_PER_VIEWER` (6) threads free; fewer than
`CONVERSION_MIN_CORES` (4) left means pause. A tighter limit applies at once; cores come back
after 2 minutes without the extra viewer. `CONVERSION_BUSY_MODE=pause` brings back the old
behaviour (pause for any viewer).

Media's **subtitle** worker waits completely while anyone watches or a conversion runs there.
Plex's own heavy jobs run only 2–6 AM.

## 5. Repairs

A repair replaces a bad file and never changes what's wanted: the item stays monitored.

### Rejected releases (conversion queue)

| Problem | Found by |
|---|---|
| No English audio (after listening), or only commentary | converter or library scan |
| Dolby Vision profile 5 (can't be tone-mapped here) | converter or library scan |
| The same file converted 3 times in 7 days (the app keeps re-importing it). Library-scan jobs don't count: only downloads the app imports | worker |

The worker files a request in `arr/`; media's worker then, through Sonarr/Radarr/Lidarr:

1. finds the grab in the app's history and marks it **failed**, which **blocklists** that
   release;
2. **deletes** the file through the app (so the replacement isn't refused as "not an
   upgrade");
3. makes sure the item is **monitored** and **searches** again (Redownload failed is on).

Requests are retried up to 6 times. If the app has no grab for the file (a disc rip, a hand
import), the worker leaves the file alone and `status` shows "gave up" under
"*arr requests". A rejected file the app doesn't track at all (a stray copy) is deleted by the
worker itself, with its side files, cache entry, empty cache file and empty folder.

### Audio repair (flattened surround)

Before a fix in November 2026, conversions wrote the surround track as a stereo downmix that
was still titled "5.1/7.1 Surround". `scripts/audio_repair.py` finds those files (MP4s with
two or more audio tracks, all stereo) and replaces them in nightly batches. The files stay
watchable meanwhile: their dialogue stereo is fine.

| Step | Detail |
|---|---|
| `scan` | Records damaged files in `scripts/audio_repair_state.json` |
| `run` (cron 1:00 AM) | Checks earlier batches, then starts a new one |
| Batch choice | **Most-watched first** (Tautulli plays), a **whole TV season at a time**, up to `--max-items` 40 files / `--max-gb` 50 GB |
| Before touching anything | Asks the app for releases; an item with nothing usable is **skipped** and retried after `--retry-days` 30 |
| Swap | Moves the file into `.audio-repair-hold/` in its folder (instant; Plex ignores it), rescans, **re-monitors**, searches |
| Afterwards | Held file deleted once a replacement MP4 is in place; moved back if nothing arrived in `--hold-days` 4 (and re-monitored) |
| `status` | Progress: pending, held, done, skipped |

`--dry-run` searches and reports without moving or deleting anything. Remove the cron line
when `status` shows nothing pending.

## 6. Upgrades

An upgrade is a better copy of something you already have. Sonarr/Radarr decide what's
"better" from each item's **quality profile**; Mediabox only paces the searching.

- **Ceiling: 1080p.** Everything is on the "Any" profile: every quality, upgrades up to WEB
  1080p, 4K and remuxes ranked below it (Radarr's leaves out theater copies). Anything above
  1080p is scaled down by the converter anyway.
- **Paced searches (Seasons, in Plex Channel Creator), TV and movies alike:** with "upgrade"
  on (default), Seasons reads Sonarr's and Radarr's *cutoff unmet* lists (monitored episodes
  and movies below their profile's cutoff, on profiles that allow upgrades) and searches
  **one season of one show, or one movie, at a time**, earliest season first, shows and movies
  taking turns, after every download job (priority: first seasons → next seasons → gaps →
  fill-ins → **upgrades**). It starts the next one only when the conversion queue has fewer
  than `max_waiting` (10) normal jobs waiting and Sonarr and Radarr together have no more than
  `max_downloads` items downloading. Something that turns up nothing is tried again after 1,
  2, 4, 8 weeks, at most every 3 months.
- **Between those,** Sonarr and Radarr also upgrade from new releases in their RSS feeds.
- **To keep something as it is:** unmonitor it, or give it a profile without upgrades.
- The replacement arrives as a normal download and is converted like one; the app deletes the
  old file.
- "Unmonitor deleted" is **on** in Sonarr/Radarr: that's for removals (§ user manual 5).
  Repairs, upgrades and conversions keep items monitored.

## 7. Subtitles

Three sources, in order: **the release** (kept by the converter, §1), **Bazarr** (downloads
English, forced included), then **Whisper** for what's still missing
(`scripts/subtitle_worker.py`):

| Job | When | Output |
|---|---|---|
| **Forced** | File has no real English forced subtitle. Whisper finds stretches of non-English speech | `<name>.en.forced.srt` with those lines translated, or a note that there's no foreign speech |
| **Full** | File has no English subtitle at all and is older than `SUBTITLE_FULL_AFTER_DAYS` (7), so Bazarr gets the first chance | `<name>.en.srt` |
| **Mislabeled forced** | A `.forced.srt` that's really a full subtitle | Becomes the `.en.srt`, or is removed if there is one |
| **Retranslate** | mercury made a forced file with the `small` model | media redoes those stretches with `medium` and replaces it |

| | media | mercury |
|---|---|---|
| Runs on | CPU, 8 threads, int8 | GTX 745, float32 |
| Translate model (forced) | `medium` | `small` (then media retranslates) |
| Transcribe model (full) | `small` | `small` |
| Waits for viewers / conversions | yes | no |
| Reads audio | from local disk; also extracts the next 4 jobs' audio (`.ogg`) for mercury | prepared `.ogg` first, else the video over NFS |

Each folder's `.mediabox_subs.json` records what was checked, so a file is done once. After
writing a file the worker asks Bazarr to rescan that show or movie (so Bazarr doesn't
replace it) and Plex to refresh it. Details: [subtitles.md](subtitles.md).

## 8. A day on the server

| Time | What |
|---|---|
| all day | Downloads convert as they arrive; library jobs fill in when no download waits; subtitles every 30 min |
| every 10 min | Seasons: next season / upgrade search, if the queue is short |
| 1:00 AM | Audio repair batch |
| 2–6 AM | Plex thumbnails, intro/credits markers, loudness analysis |
| 4:00 AM | Cleanup (removals) |
| Sun 4:00 AM | Cache cleanup (stale entries) |
| 5:00 AM | Kometa |

## 9. Settings

Set in `.env` (media) or in the worker's systemd unit (`scripts/systemd/`; on the other
machines `/etc/systemd/system/mediabox-*-worker.service`). After changing a unit:
`sudo systemctl daemon-reload && sudo systemctl restart <unit>`; after changing `.env`:
`sudo systemctl reload <unit>` (picked up after the current job).

### Conversion worker

| Setting | Default | media | mercury | dnd/pluto | Meaning |
|---|---|---|---|---|---|
| `TRANSCODE_QUEUE` | `false` | `true` (`.env`) | | | import.sh queues instead of converting inside the app's container |
| `TRANSCODE_WORKER_PREFER` | `hdr` | `hdr` | `gpu` | | Order of §3 |
| `TRANSCODE_WORKER_AVOID` | `4k,hdr` with `gpu`, else none | | (default) | | Kinds this machine leaves to others while it has anything else |
| `TRANSCODE_AVOID_WAIT` | `6` h | | | | How long an avoided job waits before an avoiding machine takes it |
| `TRANSCODE_WORKER_ONLY` | none | | | `copy` | Only jobs whose video is copied |
| `TRANSCODE_TAKEOVER` | on with `gpu` | | on | | Ask for media's paused jobs |
| `TRANSCODE_TAKEOVER_AFTER` | `15` min | | | | How long a job must be paused first |
| `TRANSCODE_STALE_AFTER` | `600` s | | | | Heartbeat silence before a job is put back |
| `TRANSCODE_POLL` | `45` s | | | | Queue check interval |
| `TRANSCODE_MEDIA_ROOT` | parent of the media folders | | `/FileServer/media` | `/FileServer/media` | Where this machine sees the library |
| `TRANSCODE_PLEX_MEDIA_ROOT` | `/Storage/media` | | `/Storage/media` | `/Storage/media` | The library as media sees it (for Plex scans) |
| `TRANSCODE_TEMP_DIR` | none (same folder) | | `/tmp/mediabox-transcode` | `/tmp/mediabox-transcode` | Encode locally, then copy. A RAM disk or too small (1.5× the source) → `/var/tmp/mediabox-transcode` |
| `TRANSCODE_ARR_ACTIONS` | on where the apps' `config.xml` exist | on | | | Carry out blocklist/delete/search requests |
| `TRANSCODE_REJECT_DELETE` | `true` | | | | Delete rejected files |
| `FFMPEG_THREADS` | `0` (all) | | `4` | `4` | Encoder threads |
| `FFMPEG_VAAPI_DEVICE` | Intel render node | | | | VAAPI device |
| `CONVERSION_BUSY_GUARD` | `true` | | `false` | `false` | Hold back for viewers (§4) |
| `CONVERSION_BUSY_MODE` | `throttle` | | | | `pause` = stop for any viewer |
| `CONVERSION_CORES_PER_VIEWER` | `6` | | | | Threads kept free per viewer |
| `CONVERSION_MIN_CORES` | `4` | | | | Fewer left → pause |
| `CONVERSION_LOAD_GUARD` | `true` | | | | Repairs use only CPUs other programs leave (§3) |
| `CONVERSION_SPARE_HEADROOM` | `2` | | | | CPUs repairs leave on top of what others use |
| `TRANSCODE_PREEMPT_AFTER` | `120` | | | | Seconds an import waits before a repair steps aside |
| `WORKER_AUTO_PULL` | on where the library isn't local | | on | on | `git pull` on reload |

Fixed in code (`scripts/media_update.py`, top of file and `build_ffmpeg_command`), not settings
yet:

| Value | Now | Where |
|---|---|---|
| Video quality | CRF 23 (QP 23 on VAAPI) | `build_ffmpeg_command` |
| x264 preset | `medium` (HDR/4K), `fast` (other software) | same |
| Max height | 1080 | same; `RESOLUTION_PATTERNS` for file names |
| Surround AAC bitrate | 7.1: 512 kb/s, 5.1: 384 kb/s | `AAC_BITRATE_71`, `AAC_BITRATE_51` |
| Kept stereo/mono AAC bitrate | 192 kb/s | `AAC_BITRATE_CBR` |
| Stereo AAC quality | VBR 2 | `AAC_QUALITY_VBR` |
| Dialogue mix | centre 0.5, front 0.35, surround 0.25 | `CENTER_BOOST`, `FRONT_MIX`, `SURROUND_MIX` |
| Compressor | ratio 6, threshold 0.1, 20/250 ms | `COMPRESSOR_*` |
| Music | MP3 320 kb/s | `build_audio_ffmpeg_command` |
| Retries | 3 per job; 6 per app request; loop = 3 conversions in 7 days | `transcode_queue.py`, `transcode_worker.py` |

### Library scan, audio repair

| Setting | Default | Where |
|---|---|---|
| Library scan | nightly 4:17, everything at once (cap 5000) | cron `library_scan.py --enqueue 5000` |
| Repairs: CPUs kept free for other programs | 2 (`CONVERSION_SPARE_HEADROOM`), freeze below 4 (`CONVERSION_MIN_CORES`) | `.env` |
| Import waits before a repair steps aside | 120 s | `TRANSCODE_PREEMPT_AFTER` |
| Library scan folders | movies, then TV | `--dirs` |
| Audio repair batch | 40 files / 50 GB | cron `audio_repair.py run --max-items --max-gb` |
| Hold before restoring | 4 days | `--hold-days` |
| Retry skipped items | 30 days | `--retry-days` |

### Subtitles

| Setting | Default | media | mercury | Meaning |
|---|---|---|---|---|
| `SUBTITLE_DEVICE` | `cuda` if a GPU works, else `cpu` | `cpu` | `cuda` | |
| `SUBTITLE_THREADS` | `8` | | | CPU threads |
| `SUBTITLE_TRANSLATE_MODEL` | `small` on cuda, `medium` on cpu | | | Forced subtitles |
| `SUBTITLE_TRANSCRIBE_MODEL` | `small` | | | Full subtitles |
| `SUBTITLE_FULL_AFTER_DAYS` | `7` | | | Bazarr's head start |
| `SUBTITLE_BUSY_GUARD` | on for cpu, off for cuda | on | off | Wait for viewers and conversions |
| `SUBTITLE_REMOTE_LIBRARY` | detected from `/proc/mounts` | | | Treat library as a network mount |
| `SUBTITLE_WAIT_FOR_PREP` | `false` | | | Only take jobs with audio already extracted |
| `BAZARR_URL`, `BAZARR_API_KEY` | `http://media.lan:6767`, from Bazarr's config | | | |
| Subtitle jobs kept waiting | 30 | | | cron `subtitle_worker.py scan --enqueue 30` |

### Upgrades (Plex Channel Creator → Seasons page)

| Setting | Default | Meaning |
|---|---|---|
| upgrade | on | Pace Sonarr's cutoff-unmet searches |
| `max_waiting` | 10 | Start a new season only below this many normal conversion jobs |
| `max_downloads` | 0 | …and no more than this many episodes downloading (0 = none) |
| Quality profiles | in Sonarr/Radarr | What counts as better; stop at 1080p |

## 10. Common changes

| I want… | Change |
|---|---|
| mercury to take 4K/HDR jobs normally | its unit: `Environment=TRANSCODE_WORKER_AVOID=` (empty). 4K is still software-encoded there, so slow |
| mercury to step in sooner on a 4K backlog | `TRANSCODE_AVOID_WAIT=2` |
| Fewer stutters on media while people watch | `CONVERSION_CORES_PER_VIEWER=8`, or `CONVERSION_BUSY_MODE=pause` |
| media to convert harder while people watch | `CONVERSION_CORES_PER_VIEWER=4` |
| A machine to stop converting | `sudo systemctl stop mediabox-transcode-worker` (its job goes back after 10 min) |
| A one-off conversion now | `python3 scripts/media_update.py --file <path> --type video` (or let the queue do it: `transcode_worker.py retry <id>`) |
| Repairs to leave more CPU free | raise `CONVERSION_SPARE_HEADROOM` in `.env`, then reload the workers |
| Surround closer to the source / smaller | `AAC_BITRATE_51` / `AAC_BITRATE_71` in `media_update.py` (e.g. `640k` / `768k`, or back to `256k`); only new conversions change |
| Smaller files | raise CRF in `media_update.py` (e.g. 24–25) |
| Forced subtitles only, no full | `SUBTITLE_FULL_AFTER_DAYS=100000` |
| Subtitles off on media | `sudo systemctl stop mediabox-subtitle-worker` on media; mercury keeps going |
| Audio repair to go faster | `--max-items 80 --max-gb 100` on its cron line |
| No more upgrades for a show | Sonarr: unmonitor it or give it a profile without upgrades |
| Upgrades off entirely | Seasons page: upgrade off |

## 11. Checking on it

| Command | Shows |
|---|---|
| `scripts/.venv/bin/python scripts/transcode_worker.py status` | Conversion queue: pending (kind, age, tries), running (machine, heartbeat), app requests, failed |
| `scripts/.venv-whisper/bin/python scripts/subtitle_worker.py status` | Subtitle queue |
| `python3 scripts/audio_repair.py status` | Audio repair progress |
| `python3 scripts/library_scan.py` | What the library scan would queue, and why |
| `scripts/logs/transcode-worker-media.log`, `subtitle-worker-media.log` | media's workers |
| `journalctl -u mediabox-transcode-worker` (on mercury, dnd, pluto) | Their workers |
| Plex Channel Creator → Seasons | Downloads and upgrades in flight |

Older documents from before the shared queue (`SMART_BULK_CONVERSION_*`,
`DISTRIBUTED_PROCESSING.md`, `STANDALONE_CONVERTER_SETUP.md`) describe a setup that is no
longer used; where they disagree, this guide is right.
