# Mediabox install manual

How to build the system from scratch, and the settings each app needs to work with the rest.
The manual also covers what the system changes on its own inside each app, and every setting
it reads. For day-to-day use, see the [user manual](USER_MANUAL.md).

## Contents

1. [Requirements](#1-requirements)
2. [Storage and the host](#2-storage-and-the-host)
3. [Running the installer](#3-running-the-installer)
4. [Settings in each app](#4-settings-in-each-app)
5. [Host services on media](#5-host-services-on-media)
6. [Extra machines](#6-extra-machines)
7. [What the system changes on its own](#7-what-the-system-changes-on-its-own)
8. [Settings reference](#8-settings-reference)
9. [Updating and loading new code](#9-updating-and-loading-new-code)
10. [Checking the install](#10-checking-the-install)

---

## 1. Requirements

- **Server ("media"):**
  - Ubuntu 24.04 LTS (current; older releases worked but aren't tested any more).
  - Docker with Compose v2, git, Python 3.
  - A ZFS pool. This one is `Storage`, with datasets `Storage/docker`, `Storage/media` and
    `Storage/users`.
  - CPU: the more cores the better, since all conversion on media is software.
  - RAM: 32 GB or more (40 GB here).
  - A GPU that can encode video is optional. media's can't, so everything there runs on the CPU.
- **Accounts and keys:**
  - A VPN for Deluge (PIA by default; see binhex/arch-delugevpn for others).
  - Usenet provider and indexers (optional), plus torrent indexers in Prowlarr.
  - A Plex account; Plex Pass for hardware transcoding and Live TV.
  - TMDb v3 API key and MDBList API key (free; Kometa and lists).
  - OpenSubtitles.com account (Bazarr).
- **For channel logos in Plex:** a public HTTPS address that proxies Tunarr's
  `/images/uploads/` (`TUNARR_LOGO_URL`). Plex won't load pictures from LAN addresses. Here a
  Caddy proxy on a VPS serves `/tunarr-logos/`.
- **Optional extra machines:** a PC with an Intel iGPU (VAAPI) and/or an NVIDIA GPU for
  conversions and Whisper (mercury), and small 4-core PCs as copy-only helpers (dnd, pluto).
  1 Gb/s wired links.

## 2. Storage and the host

| Item | Setting here | Why |
|---|---|---|
| ZFS datasets | `Storage/docker` (app config, this repo), `Storage/media` (library, queues), `Storage/users` | Snapshots per dataset; `make_zfs.sh` helps create them |
| NFS shares | `zfs set sharenfs=on` on each dataset | The extra machines mount them at `/FileServer/<name>` |
| Snapshots | sanoid, hourly timer: `Storage/docker` and the rest keep 12 hourly, 7 daily, 4 weekly, 1 monthly; `Storage/media` keeps about 3 days | Undo for config mistakes; the library changes too much to keep long. No hand-made `.bak` copies are needed |
| ZFS cache cap | `/etc/modprobe.d/zfs-arc.conf`: `options zfs zfs_arc_max=12884901888` (12 GB). The installer sets ~30% of RAM if no cap is set (ZFS default: half of RAM) | Keeps Plex and Tunarr out of swap |
| Swappiness | `vm.swappiness=10` in `/etc/sysctl.d/99-swappiness.conf`, set by the installer (default 60) | Same |
| User/group | Files owned by PUID/PGID (5000 here), set in `.env` | All containers and workers write as that user |
| Static address | DHCP reservation for media and each extra machine | The apps and workers are addressed by IP/`.lan` names |

## 3. Running the installer

```
git clone https://github.com/wildardoc/mediabox.git /Storage/docker/mediabox
cd /Storage/docker/mediabox
./mediabox.sh
```

The installer:

1. Checks Docker, folders, permissions and network.
2. Asks for the VPN login, the media folders (downloads, TV, movies, music, photos,
   recordings), the time zone and the Plex version tag. It optionally gets a Plex token.
3. Writes **`.env`** (permissions 600). It holds the compose settings and secrets:
   - `COMPOSE_PROFILES`, `IP_ADDRESS`, `PUID`/`PGID`, the folder paths, `TZ`, `PMSTAG`
   - `PLEX_TOKEN`, `TMDB_API_KEY`, `MDBLIST_API_KEY`, `TUNARR_LOGO_URL`
4. Starts the containers (`docker compose up -d`, profile `full` by default; see
   [COMPOSE_PROFILES.md](COMPOSE_PROFILES.md)).
5. Installs the Python packages the containers' `import.sh` needs, and connects Prowlarr to
   FlareSolverr (proxy and tag).
6. **Sets up the apps** with `scripts/configure_apps.py` (section 4: everything marked
   "installer").
7. Sets the host's swappiness and ZFS cache cap (section 2) if they aren't set yet, and adds
   the cron jobs (section 5).
8. Prints what's left to do by hand and checks the install.

### configure_apps.py

`scripts/configure_apps.py` makes the app settings in section 4 through each app's own API.
It reads every setting first and changes only what differs; it never removes anything. Run it
again whenever you like:

```
python3 scripts/configure_apps.py --check          # show what's different, change nothing
python3 scripts/configure_apps.py                  # put the settings back
python3 scripts/configure_apps.py --only seerr     # one app (sonarr, radarr, lidarr,
                                                   #   prowlarr, deluge, seerr, plex, tunarr)
```

It reads `IP_ADDRESS` and `PLEX_TOKEN` from `.env` and the API keys from the apps' own config
files. A new Deluge download client gets the password in `DELUGE_WEB_PASSWORD` (default
`deluge`, the image's default); a new NZBGet client uses the login in `nzbget/nzbget.conf`.
An app that isn't ready yet (Seerr before its first sign-in, Deluge while the VPN connects) is
reported as a problem: run it again later. It ends with a list of what's still by hand.

## 4. Settings in each app

Everything marked **required** is relied on by some part of the system; the "why" column says
what breaks without it. "Set by" says who makes the setting: **installer**
(`configure_apps.py`, which also puts it back if it's changed) or **by hand**. "Default" is
the app's own setting before Mediabox changes it.

### Sonarr (8989) and Radarr (7878)

| Setting | Mediabox | Default | Set by | Why |
|---|---|---|---|---|
| Connect → Custom Script | "MediaBox Converter", `/scripts/import.sh`. On Import, On Upgrade, On Rename, On Series/Movie Delete, On Episode/Movie File Delete (+ For Upgrade). **Required** | none | installer | Queues conversions; keeps the media cache tidy; tells Plex Channel Creator a title was deleted so its rules go |
| Connect → Plex Media Server | Update library; On Upgrade, On Series/Movie Delete, On File Delete (+ For Upgrade) | none | installer (needs `PLEX_TOKEN`) | Plex rescans after the app changes files |
| Download client Deluge | `IP:8112`, category/label `tv-sonarr` / `radarr` | none | installer | The Downloads manager tells which app owns a torrent by its label |
| Download client NZBGet | `IP:6790`, category `Series` / `Movies` | none | installer (an existing client's category; a new one if `nzbget.conf` has a login) | |
| Completed Download Handling; Redownload failed | On; On | On; On | installer (checked) | Repairs rely on "mark failed → search again" |
| Media Management → Unmonitor deleted episodes/movies | On | **Off** | installer | Removal relies on it. Repairs turn monitoring back on themselves |
| Media Management → Delete empty folders | On | **Off** | installer | |
| Root folder | `/tv` / `/movies` | none | installer | |
| Quality profiles | "Any": every quality, upgrades up to WEB 1080p; 4K and remuxes rank below 1080p. Radarr's leaves out CAM, TELESYNC, TELECINE and WORKPRINT. It's Seerr's default and the profile monitored collections add with | allow 4K | **by hand** | The converter scales 4K down anyway; grabbing 4K wastes time and space. Theater copies get replaced anyway, so they're not worth grabbing |
| Indexers | From Prowlarr | none | installer (Prowlarr sync) | |

### Lidarr (8686)

| Setting | Mediabox | Default | Set by |
|---|---|---|---|
| Connect → Custom Script `/scripts/import.sh` (On Import, On Upgrade). **Required** | as listed | none | installer |
| Connect → Plex Media Server | update library | none | installer |
| Download clients | Deluge label `lidarr`; NZBGet category `Music` | none | installer |
| Metadata profile **"Albums"**: studio albums and soundtracks, official releases only. The default for new artists; Music relies on it to add albums only | as listed | "Standard" (EPs, singles, compilations…) | installer |
| Root folder `/music` with the Albums profile | as listed | none | installer |
| Media Management → Delete empty folders | On | Off | installer |

### Prowlarr (9696)

| Setting | Mediabox | Set by |
|---|---|---|
| Apps → Sonarr, Radarr, Lidarr (full sync) | as listed | installer |
| FlareSolverr proxy (8191) and its tag | as listed | installer |
| Indexers | yours | **by hand**; they sync to the apps |

### Deluge (8112, behind the VPN)

| Setting | Mediabox | Default | Set by |
|---|---|---|---|
| **Label** plugin. The labels themselves are created by the apps | On | Off | installer |
| Daemon port 58846; Plex Channel Creator logs in with `delugevpn/config/auth` | as listed | same | image |

### NZBGet (6790)
Categories `Series`, `Movies`, `Music` match the apps' client settings (the first two are the
image's defaults). The Usenet server is **by hand**.

### Seerr (5055)

| Setting | Mediabox | Default | Set by |
|---|---|---|---|
| First-run setup: sign in with Plex | | | **by hand**, then run `configure_apps.py --only seerr` |
| Services → Sonarr and Radarr (if none yet: `/tv`, `/movies`, an upgrading profile) | as listed | none | installer |
| Sonarr server → **Prevent search. Required** (Seasons fetches each requested show a season at a time) | **On** | Off | installer |
| Radarr server → Prevent search | Off | Off | installer (checked) |

### Plex (32400)

| Setting | Mediabox | Default | Set by | Why |
|---|---|---|---|---|
| Sign-in, libraries "TV Shows", "Movies" (names used by the app: `TV_LIBRARY`, `MOVIES_LIBRARY`), Music | | | **by hand** | |
| Library → Allow media deletion. **Required** | On | **Off** | installer | Cleanup deletes titles Sonarr/Radarr don't have through Plex |
| Library → Empty trash automatically after every scan. **Required** | On | On | installer (checked) | Deleted titles leave Plex after the rescan |
| Library → Scan automatically / partial scan (FS events) | Off | varies by version | installer | The converter and apps ask Plex to scan exactly the folder that changed |
| Scheduled Tasks window | 02:00–06:00 | 02:00–05:00 | installer | Keeps that work away from viewing hours |
| Thumbnails, intro/credits markers, loudness and music analysis | "as a scheduled task" | some run when media is added | installer | Same |
| Run scanner tasks at lower priority | On | Off | installer | |
| Transcoder temp directory | `/transcode` | inside Plex's data folder | installer | Keeps transcode scratch out of the config dataset's snapshots |
| Live TV & DVR | Set up by Plex Channel Creator for Tunarr (don't add Tunarr by hand) | | Plex Channel Creator | It uses Tunarr's own guide |
| Network | LAN networks `192.168.86.0/24`; secure connections preferred; custom URL for remote access if you have one | | **by hand** | |

### Plex antenna (its own LAN IP, port 32400)
A second Plex server for the HDHomeRun antenna, because Plex ties a guide to its DVR. It runs on a
macvlan network at `PLEX_ANTENNA_IP`; media reaches it through the `mvshim` interface
(see [plex-antenna-network.md](plex-antenna-network.md)). Set up the shim before starting it.
1. Claim token from https://plex.tv/claim, then
   `PLEX_ANTENNA_CLAIM=claim-xxxx docker compose up -d plex-antenna`.
2. Name it, add a recordings library at `/data/recordings`, then Live TV & DVR → HDHomeRun by
   IP → local antenna listings.
3. Share it with whoever should see the antenna channels.

### Tunarr (8001)
- Settings → Sources: the Plex server (`http://<IP>:32400`). Added by the installer when it has
  `PLEX_TOKEN`; otherwise by hand.
- Stream mode **HLS** (normal). The direct modes break Plex Live TV at program changes.
- Hardware acceleration only if the GPU can encode. media's can't, so leave it off.
- Settings → FFmpeg → transcode config: video bitrate **4000 kbps**, buffer 8000 (set by the
  installer). Every channel is re-encoded on the way to the TV, and the 2000 default is soft.
  Its "8-bit" setting is ignored by the current engine, so 10-bit files reach the TV as 10-bit
  (grey blocks); the converter and library scan keep the library 8-bit instead.
- Settings → Sources → library scan schedule: **daily at 4:30 AM** (set by the installer).
  Tunarr's default is every 6 hours, and each scan freezes its server for seconds at a time, which
  makes live channels jump mid-show. Don't turn it off: when Plex Channel Creator has Tunarr
  re-copy a playlist, Tunarr leaves out anything it hasn't scanned yet, so new episodes would
  never reach the channels. With a daily scan they show up by the next morning.
- **Don't make or edit channels in Tunarr.** Plex Channel Creator owns them and overwrites
  changes. It also creates the stream selection profile "English forced subtitles".

### Plex Channel Creator (8383)
Built from `kometa-labels/` by compose. It needs no setup in its own pages beyond your choices.
Its container gets:

- Read-only mounts of `sonarr/`, `radarr/`, `lidarr/` (API keys from `config.xml`),
  `delugevpn/config` (Deluge login) and `overseerr/` (Seerr API key).
- Read-write mounts of `kometa/` (its state files) and the transcode queue folder (it leaves
  cache-cleanup requests there).
- `downloads/completed`.

Its environment comes from `.env`: `PLEX_TOKEN`, `TUNARR_URL`, `TUNARR_LOGO_URL`, `SEERR_URL`,
`TMDB_API_KEY`. The test copy (`kometa-labels/dev.sh`, port 8384) changes nothing.

### Bazarr (6767)

| Setting | Value |
|---|---|
| Language profile "English" (default for series and movies) | English + English *forced*, **without** "Exclude if matching audio" |
| Providers | OpenSubtitles.com (account), YIFY Subtitles, Podnapisi, Gestdown |
| OpenSubtitles.com | AI- and machine-translated off |
| Minimum score | 90 series, 70 movies; use embedded subtitles on |

The subtitle worker tells Bazarr about new subtitle files, which needs `BAZARR_API_KEY` in `.env`.

### Kometa
No web page; runs daily at 05:00. Needs `TMDB_API_KEY` and `MDBLIST_API_KEY` in `.env`. Its
`kometa/config.yml` and holiday label files only add holiday labels. Lists, playlists and
collections are Plex Channel Creator's.

### Tautulli (8181)
Point it at Plex. Audio repair uses its play counts to do the most-watched first (API key read
from `tautulli/config.ini`).

### Homer (80)
`homer/config.yml` (not in git): links to each page.

## 5. Host services on media

### Python environments
```
cd /Storage/docker/mediabox/scripts
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt      # converter, workers
sudo scripts/install-subtitle-worker.sh                                   # builds .venv-whisper
```

### systemd services

| Service | Install | Notes |
|---|---|---|
| `mediabox-transcode-worker` | `sudo scripts/install-transcode-worker.sh` (picks the `media` unit) | Runs `transcode_worker.py run`; `sudo systemctl reload` loads new code after the current job |
| `mediabox-subtitle-worker` | `sudo scripts/install-subtitle-worker.sh` | CPU Whisper on media; GPU build on mercury |
| `sanoid.timer` | System package; config managed outside this repo | Snapshots |

### cron (user crontab on media)
```
17 4 * * *    library_scan.py --enqueue 5000         (nice 19, ionice idle; queues everything, ranked)
15,45 * * * * subtitle_worker.py scan --enqueue 30
0 1 * * *     audio_repair.py run
0 2 * * 0     rotate-logs.sh
0 4 * * 0     build_media_database.py --cleanup /Storage/media/movies /Storage/media/tv /Storage/media/music
@reboot       cleanup-conversions.sh --live
```

## 6. Extra machines

All extra machines use the same layout:
- the repo cloned at `~/mediabox`, updated from GitHub;
- media's shares automounted at `/FileServer/<name>` (`media.lan:/Storage/<name>`);
- a small `~/mediabox/.env` holding only the Plex URL and token;
- systemd units whose settings sit in the unit file (see §8).

### Copy-only helpers (dnd, pluto)
```
sudo bash scripts/setup-copy-worker.sh
```
It installs ffmpeg, NFS/autofs and the venvs, writes the config, and installs the worker with
`TRANSCODE_WORKER_ONLY=copy`, `CONVERSION_BUSY_GUARD=false` and `FFMPEG_THREADS=4`. It's safe
to re-run.

### GPU machine (mercury)
Same mounts and clone, then:
```
sudo scripts/install-transcode-worker.sh mercury    # TRANSCODE_WORKER_PREFER=gpu, VAAPI, busy guard off
sudo scripts/install-subtitle-worker.sh             # picks the Whisper build for the NVIDIA card
```
mercury's worker avoids 4K/HDR jobs (default for `prefer=gpu`). It encodes to a local temp
folder and pulls new code from GitHub when reloaded.

### Access from media
- An SSH key from media to each machine.
- On each machine, sudoers `NOPASSWD` for
  `systemctl reload|restart mediabox-transcode-worker` (and the subtitle worker on mercury), so
  new code can be loaded remotely. The installers add these.

## 7. What the system changes on its own

What each part of Mediabox changes inside the other apps, so you know which changes in those
apps weren't made by a person.

| App | Changed by | What changes |
|---|---|---|
| **Sonarr** | Seasons | New shows: every season except the one to start with is unmonitored, and "monitor new seasons" set to none. Fetching: monitors the season it fetches (and later seasons plus "monitor new seasons: all" once caught up), turns on holiday specials of that season, runs Season/Episode searches and paced upgrade searches |
| | Cleanup | Deletes episode files; unmonitors the deleted episodes/seasons; unmonitors the show when its deadline finishes it |
| | Deletion watcher | Unmonitors a show deleted in Plex; asks for a rescan before deciding |
| | Conversion worker | Rescans a show after converting (and keeps monitored what the rescan would unmonitor); marks bad grabs failed (blocklist); deletes rejected files; **re-monitors** and searches for replacements |
| | Audio repair | Rescans, **re-monitors** and searches episodes whose damaged file it set aside |
| | Downloads manager | Removes queue items (with or without blocklisting); grabs a faster release alongside a slow one |
| **Radarr** | Cleanup, deletion watcher, conversion worker, audio repair, Downloads manager | Same as Sonarr for movies |
| **Lidarr** | Music | Adds artists (latest album monitored, new releases on) and single albums (artist with nothing else monitored); sets an album to accept any edition and searches it |
| | Downloads manager, conversion worker | Removes/blocklists; marks import-loop grabs failed |
| **Deluge** | Downloads manager | Removes torrents and their files; skips unwanted files inside a torrent; pauses torrents that can't finish and wakes them at the top of the queue every 12 hours |
| **NZBGet** | Downloads manager (through the apps) | Duplicate and never-imported downloads removed |
| **Plex** | Converter, workers | Partial scans of changed folders |
| | Cleanup | Deletes titles Sonarr/Radarr don't have; rescans; Plex empties its trash |
| | Lists (`plexlists.py`), Kometa | Adds and removes labels; creates and rebuilds playlists; makes holiday collections during their dates |
| | Channels (`plexdvr.py`) | Registers the Tunarr tuner, creates its DVR with Tunarr's guide, maps and enables channels, sets channel logos |
| **Tunarr** | Channels | Creates, updates, hides and deletes channels, custom shows and schedules; creates the "English forced subtitles" profile and puts channels on it; uploads logos |
| **Bazarr** | Subtitle worker | Asked to rescan when Whisper writes a subtitle |
| **Library files** | Converter | Replaces a file with its MP4; keeps a `.mediabox_cache.json` per folder; writes `.en.srt` / `.en.forced.srt` / `.sup` subtitles |
| | Rejections | Deletes a rejected file. If the app doesn't track it, the worker deletes it itself, with its sidecars, cache entry, and then the empty cache file and folder |
| | Audio repair | Moves damaged files into `.audio-repair-hold/` until a replacement arrives, then deletes them (or moves them back) |
| | Cache cleanup | Removes entries, then empty cache files, then empty folders, after any deletion |
| **Seerr** | (read only) | Nothing: Seasons reads who asked for a show |
| **Kometa files** | Plex Channel Creator | Writes the collection/label files Kometa reads |

Things the system never changes: quality profiles, indexers, download client setup, Plex
library and server settings, Bazarr settings, and anything unmonitored by a person. Seasons
leaves unmonitored episodes alone, except to start a season nothing of which was ever kept.

## 8. Settings reference

Settings are read from the environment first, then `.env`. On the extra machines they're in
the systemd unit (`Environment=` lines). Defaults in brackets.

### Converter and conversion queue (`scripts/`)

| Setting | Default | Meaning |
|---|---|---|
| `TRANSCODE_WORKER_PREFER` | `hdr` | `hdr`: 4K/HDR jobs first (media). `gpu`: ≤1080p jobs first (mercury) |
| `TRANSCODE_WORKER_AVOID` | `4k,hdr` with `prefer=gpu`, else none | Jobs this machine leaves to others while it has anything else |
| `TRANSCODE_AVOID_WAIT` | `6` hours | How long an avoided job waits before an avoiding machine takes it anyway |
| `TRANSCODE_WORKER_ONLY` | none | `copy`: take only jobs whose video is copied (dnd, pluto) |
| `TRANSCODE_TAKEOVER` | on with `prefer=gpu` | Ask media to hand over a job it has had paused |
| `TRANSCODE_TAKEOVER_AFTER` | `15` minutes | How long a job must be paused first |
| `TRANSCODE_STALE_AFTER` | `600` s | Heartbeat silence before another machine requeues a job |
| `TRANSCODE_POLL` | `45` s | Queue check interval |
| `TRANSCODE_TEMP_DIR` | none | Encode into this local folder (mercury, helpers). Falls back to `/var/tmp/mediabox-transcode` if it is a RAM disk (tmpfs) or too small (1.5× the source) |
| `TRANSCODE_ARR_ACTIONS` | on | Send blocklist/rescan requests to the apps |
| `TRANSCODE_REJECT_DELETE` | on | Delete unconvertible files (needed for the replacement to be accepted) |
| `TRANSCODE_PLEX_MEDIA_ROOT` | `/Storage/media` | Media root as media sees it (for Plex scans) |
| `TRANSCODE_WORKER_LOG_DIR` | `scripts/logs` | |
| `WORKER_AUTO_PULL` | on where the library isn't local | Pull from GitHub on reload |
| `FFMPEG_THREADS` | `0` (all) | Encoder threads. The helpers set 4 |
| `FFMPEG_VAAPI_DEVICE` | | VAAPI render node (mercury) |
| `CONVERSION_BUSY_GUARD` | on | Hold conversions back for viewers. Off on the extra machines |
| `CONVERSION_BUSY_MODE` | `throttle` | `pause` freezes the conversion for any viewer (the old way) |
| `CONVERSION_CORES_PER_VIEWER` | `6` | Logical CPUs kept free per Tunarr viewer or Plex transcode |
| `CONVERSION_MIN_CORES` | `4` | Fewer than this left: pause instead |
| `CONVERSION_LOAD_GUARD` | on | Library-scan repairs run only on CPUs other programs leave free |
| `CONVERSION_SPARE_HEADROOM` | `2` | CPUs repairs leave free on top of what other programs use |
| `TRANSCODE_PREEMPT_AFTER` | `120` | Seconds an import waits before a running repair goes back in line |
| `PLEX_URL`, `PLEX_TOKEN`, `PLEX_ANTENNA_URL`, `TUNARR_URL` | from `IP_ADDRESS` (antenna: `http://$PLEX_ANTENNA_IP:32400`) | Used to scan Plex and to see viewers |
| `PLEX_CHANNEL_CREATOR_URL` | `http://IP_ADDRESS:8383` | Where `title_deleted.py` reports deletions |
| `MEDIABOX_CONFIG_DIR` | checkout, else `/FileServer/docker/mediabox` | Where the apps' `config.xml` (API keys) are read |

### Subtitles (`scripts/subtitle_worker.py`)

| Setting | Default | Meaning |
|---|---|---|
| `SUBTITLE_DEVICE` | auto | `cpu` or `cuda` |
| `SUBTITLE_THREADS` | `8` | CPU threads (media) |
| `SUBTITLE_TRANSLATE_MODEL` / `SUBTITLE_TRANSCRIBE_MODEL` | by device | Whisper models for forced / full subtitles |
| `SUBTITLE_FULL_AFTER_DAYS` | `7` | Wait before making full subtitles (Bazarr's chance) |
| `SUBTITLE_BUSY_GUARD` | on for CPU | Wait while viewers watch or a conversion runs |
| `SUBTITLE_WAIT_FOR_PREP` | off | Remote host only takes jobs with audio already extracted |
| `SUBTITLE_REMOTE_LIBRARY` | auto | Treat the library as a network mount |
| `BAZARR_URL`, `BAZARR_API_KEY` | | Tell Bazarr about new subtitle files |

### Plex Channel Creator (`kometa-labels/`, container environment)

| Setting | Default | Meaning |
|---|---|---|
| `CLEANUP_TIME` | `04:00` | Nightly Cleanup |
| `SEASON_TIME` | `04:15` | Seasonal/calendar channels switch |
| `SEASONS_EVERY` | `600` s | Seasons check |
| `DELETED_EVERY` | `300` s | Deleted-in-Plex check |
| `DOWNLOADS_EVERY` | `300` s | Downloads manager pass |
| `JOBS_EVERY` | `600` s | Channel playlist upkeep |
| `KOMETA_TIMES` | `05:00` | Kometa run times |
| `TV_LIBRARY`, `MOVIES_LIBRARY` | `TV Shows`, `Movies` | Plex library names |
| `PLEX_MEDIA_ROOT` | `/data` | Plex's path for the media root |
| `TUNARR_URL`, `TUNARR_LOGO_URL`, `SEERR_URL`, `TMDB_API_KEY` | | |
| `DELUGE_HOST`, `DELUGE_PORT`, `DELUGE_AUTH` | IP, `58846`, `/import/deluge/auth` | |
| `TRANSCODE_QUEUE_DIR` | `/transcode-queue` | The queue mount |
| `PREVIEW` | off | Test copy: record only |

The page settings (rules, Seasons limits, Downloads times, Music) are saved in `kometa/*.json`
and changed on the pages, not in `.env`.

## 9. Updating and loading new code

- **media:** the checkout at `/Storage/docker/mediabox` is the live code.
  - Containers: `docker compose up -d --build kometa-labels` (rebuild after changing the app).
  - Workers: `sudo systemctl reload mediabox-transcode-worker` (and `mediabox-subtitle-worker`).
    The new code loads after the current job, so nothing is lost.
- **Extra machines:** commit and push to GitHub, then reload the worker on each:
  `ssh <host> sudo -n systemctl reload mediabox-transcode-worker`. The worker pulls from GitHub
  when its current job ends.
- **After changing a unit file:** re-run the matching install script.
- **Nothing reloads on its own.** Work in progress on media is never picked up unasked.

## 10. Checking the install

1. `scripts/health-check.sh`: containers, connectivity, disk, logs. `python3 scripts/configure_apps.py --check`: app settings (should say "0 would change").
2. Every page in the user manual's [web pages](USER_MANUAL.md#3-web-pages) table loads.
3. Sonarr/Radarr → Connect → test the custom script (a Test event is logged in
   `scripts/import_*.log`).
4. `scripts/.venv/bin/python scripts/transcode_worker.py status` lists every worker host.
5. Plex Channel Creator: Seasons, Cleanup and Downloads show a recent "last run" with no error;
   `http://<IP>:8383/api/deleted` shows a recent `last_sweep`.
6. Tests: `cd scripts && python3 -m unittest discover tests` and
   `cd kometa-labels && python3 -m unittest discover tests`.
