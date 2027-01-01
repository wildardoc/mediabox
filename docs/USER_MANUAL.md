# Mediabox user manual

How the system works from day to day: what each part does, how a show or movie moves through
it, what happens on its own and when, and what to do when you want something changed. For
setting it up, see the [install manual](INSTALL_MANUAL.md). For the details of one part,
follow the links to its own document.

## Contents

1. [The big picture](#1-the-big-picture)
2. [Machines](#2-machines)
3. [Web pages](#3-web-pages)
4. [How a show or movie moves through the system](#4-how-a-show-or-movie-moves-through-the-system)
5. [The four jobs: download, repair, upgrade, removal](#5-the-four-jobs-download-repair-upgrade-removal)
6. [Everyday tasks](#6-everyday-tasks)
7. [Watching versus background work](#7-watching-versus-background-work)
8. [What runs on its own, and when](#8-what-runs-on-its-own-and-when)
9. [Checking on things](#9-checking-on-things)
10. [Common situations](#10-common-situations)
11. [Where to read more](#11-where-to-read-more)

---

## 1. The big picture

Mediabox gets shows, movies and music, makes every file play the same way on every device,
and serves them through Plex: as a library and as live TV channels.

```
 Seerr request ─► Sonarr / Radarr / Lidarr ─► Deluge (VPN) or NZBGet
                         ▲                         │
                         │                         ▼
     Plex Channel Creator (Seasons, Cleanup,    import ─► import.sh ─► conversion queue
       Downloads, Music, Channels, Lists)                               │
                         │                       media, mercury, dnd, pluto convert
                         ▼                                              ▼
        Tunarr channels ◄── Plex library ◄──────────── library (MP4, English, ≤1080p)
                                 ▲                                      │
                         Bazarr + Whisper subtitles ◄───────────────────┘
```

Every file in the library ends up the same:

- **MP4, H.264 video, 1080p or less.** 4K is scaled down to 1080p. HDR is turned into SDR.
- **English audio only:** the single best English source, as 7.1, 5.1 and stereo tracks
  (the stereo track has boosted dialogue). A release with no English audio is rejected and
  a replacement is searched for.
- **English subtitles only:** full and *forced* (the lines for foreign-language scenes).
  Commentary tracks and other languages are removed.

The rules are in [media track rules](#where-the-rules-live) below and in the converter
(`scripts/media_update.py`).

## 2. Machines

| Machine | What it is | What it does |
|---|---|---|
| **media** | The server: 16 threads, 40 GB, ZFS pool `Storage`, no usable GPU | Runs every app (Docker), stores the library, converts (all 16 threads when nobody watches), makes subtitles on CPU, extracts audio for mercury |
| **mercury** | Small PC with an Intel iGPU (VAAPI) and a GTX 745 | Converts ≤1080p jobs on the iGPU; makes subtitles on the GTX 745. Avoids 4K/HDR jobs |
| **dnd**, **pluto** | Two 4-core helpers | Take only "copy" jobs: video already fine, only audio/subtitles/container redone. dnd also hosts the family Minecraft server |

The other machines reach the library over NFS at `/FileServer/media` and the config at
`/FileServer/docker`. Each runs its own copy of the code from GitHub.

## 3. Web pages

All at `http://media.lan:<port>` (or the server's IP). The Homer dashboard on port 80 links
to all of them.

| Page | Port | Use it for |
|---|---|---|
| **Homer** | 80 | Start page with links |
| **Plex** | 32400 | Watching; library; Live TV guide |
| **Plex antenna** | 192.168.86.3:32400 | The second Plex server for the HDHomeRun antenna |
| **Plex Channel Creator** | 8383 | Channels, lists, **Seasons**, **Cleanup**, **Downloads**, **Music**, Activity |
| **Seerr** | 5055 | Requesting shows and movies |
| **Sonarr** | 8989 | TV shows: what's wanted, quality, history |
| **Radarr** | 7878 | Movies: same |
| **Lidarr** | 8686 | Music (albums only) |
| **Prowlarr** | 9696 | Indexers (shared by Sonarr/Radarr/Lidarr) |
| **Deluge** | 8112 | Torrents (behind the VPN) |
| **NZBGet** | 6790 | Usenet downloads |
| **Bazarr** | 6767 | Subtitle downloads |
| **Tunarr** | 8001 | Plays the channels (don't edit channels here; see §6) |
| **Tautulli** | 8181 | Who watched what |
| **Portainer** | 9443 | Docker containers |

## 4. How a show or movie moves through the system

1. **Request.** Someone asks for it in **Seerr**. Seerr adds it to Sonarr or Radarr. For TV,
   Seerr is set to *not* search ("Prevent search"). Plex Channel Creator's **Seasons** page
   decides what to fetch (§5).
2. **Search and download.** Sonarr/Radarr search the indexers (Prowlarr) and send the release
   to **Deluge** (torrents, through the VPN) or **NZBGet** (Usenet).
3. **Download care.** Every 5 minutes the **Downloads** manager checks each download:
   - junk, stalled or never-imported downloads are removed and blocklisted;
   - slow ones get a faster copy grabbed alongside;
   - finished ones are seeded briefly, then removed.

   See [Downloads](../README.md#downloads-plex-channel-creators-downloads-page).
4. **Import.** Sonarr/Radarr move the file into the library and run `scripts/import.sh`. The
   script puts a job in the **conversion queue** and returns at once, so imports never wait.
5. **Conversion.** Whichever machine suits the job converts it to the standard above. media
   prefers 4K/HDR; mercury prefers ordinary 1080p; dnd and pluto take copy-only jobs. A file
   that can't be fixed goes back as a **repair** (§5). Then Sonarr/Radarr rescan, and Plex is
   told to scan the folder. See [transcode-queue.md](transcode-queue.md).
6. **Subtitles.** Bazarr fetches English subtitles. What it can't find, **Whisper** makes: forced
   subtitles for foreign-language scenes, and full subtitles after 7 days. See
   [subtitles.md](subtitles.md).
7. **Watching.** It shows up in Plex, in its lists and playlists, and on any channel that plays
   it.
8. **Removal.** When a title's **Cleanup** rule says so (watched by the chosen people, a date,
   or season by season), it's deleted, unmonitored so it isn't fetched again, and its cache
   entry is removed (§5).

The library is also checked on its own: every night at 4:17 the **library scan** queues every
older file that doesn't meet the standard yet (about 1,000 at the end of 2026) as a low-priority
**repair**, ranked: 1. won't play properly, 2. audio problems, 3. short picture glitches (10-bit),
4. the rest. Downloads always go first: a repair runs only on the CPUs other programs leave free,
and if a download has waited two minutes the repair steps aside and goes back in line.

## 5. The four jobs: download, repair, upgrade, removal

Four separate jobs change what's on disk. Each does one thing and leaves the others' work
alone, so they never undo each other.

| Job | Triggered by | What it does | Monitoring in Sonarr/Radarr |
|---|---|---|---|
| **Download** (Seasons) | Something monitored is missing, or a Seasons rule asks for a season | Searches for it; the file is converted and recorded | Only fetches what's **monitored**. Turns on a whole season only if nothing of it was ever kept |
| **Repair** (conversion queue, audio repair) | A file is wrong: no English audio, an unconvertible format, stereo-only surround | Deletes the bad file, blocklists that release, searches again, updates the cache | **Stays monitored**, even if the app tried to unmonitor it |
| **Upgrade** (Seasons, Sonarr and Radarr) | Sonarr or Radarr says an episode or movie is below its profile's cutoff | Paces their own upgrade searches, one season or one movie at a time; the better copy is imported over the old | Only monitored episodes and movies on profiles that allow upgrades |
| **Removal** (Cleanup) | A Cleanup rule is due | Deletes the files, removes the cache entry (then the empty cache file and folder) | **Unmonitored**, so it isn't fetched again |

The rules that keep them apart:

- **Unmonitored means "decided against".** Cleanup unmonitors what it deletes, so Seasons never
  turns those episodes back on. To get something back, monitor it in Sonarr/Radarr yourself.
- **A repair never changes what's wanted.** Sonarr/Radarr unmonitor a file when it goes missing.
  The repair jobs turn it back on before searching.
- **Nothing goes above 1080p.** Quality profiles stop at 1080p, and the converter scales 4K down.
- **Deleting a whole title removes its rules everywhere** (§6, "Deleting things").

### Seasons: what gets downloaded

On Plex Channel Creator's **Seasons** page, each show can have:

- **Stay a season ahead of…** chosen people. A new show gets its first season. When one of them
  starts a season, the next is fetched, along with any gaps in the season they're watching.
  Holiday specials come with their season.
- **Fill in missing seasons** when the server is quiet, earliest first. Not on shows with a delete
  rule: it would bring back what Cleanup deletes.
- **Upgrades** (one switch, normally on): when there's nothing else to fetch, Sonarr's upgrade
  search runs a season at a time, taking turns between shows.

Shows Seerr adds start with "a season ahead" of whoever asked. One season is fetched at a time
for the whole server, and only while the conversion queue is short (under 10 jobs waiting) and
few episodes are downloading.

### Follow: new listings of a show

When a show is relaunched it can get a new listing that Sonarr doesn't know about. That's how
Doctor Who (2023) was missed for a year. The **Follow** page searches Sonarr weekly for Doctor
Who, Star Trek and NCIS (add others there) and adds a new listing of the show itself from the same
TV network, such as "Doctor Who (2027)". It then joins the show's channel once it's in Plex.
Spin-offs are only listed for you to add, unless you set that show to **Spin-offs too** (each
show has its own setting; the default is the new show only).

### Cleanup: what gets deleted

Nothing is deleted without a rule. Rules, set per title on the **Cleanup** page:

- **watched**: each episode, or the movie, goes once every chosen person has watched it, plus a
  wait (default 1 day).
- **rolling** (shows): a season goes once the next season's first episodes are on disk.
- **deadline**: a date; whatever's left goes then. Any rule can also have one.
- **keep**: nothing is deleted. It only marks the title as decided.

Only plays in Plex count as watched; Tunarr channel plays don't. Nothing being played is
deleted. Titles Sonarr/Radarr don't have are deleted through Plex, episode by episode. Cleanup
runs nightly at 4:00.

Something still planned on a channel isn't deleted straight away. It **leaves the channels
first**: it's taken off their playlists at once, and the file goes on the first night no channel
has it planned (usually within 3 days). The Cleanup page lists what's leaving.

Deleting in Plex, Sonarr or Radarr yourself still works, but a channel may have the title planned
in the next few days. The app catches that: just before such a program is due, it rebuilds that
channel without it, so you don't get Tunarr's "technical issues" screen. The guide on the TV
catches up when the TV app next reloads it.

A rebuild never sends a show back to its first episode: shows that play in order carry on from
the episode the channel was on.

## 6. Everyday tasks

### Request something
Use **Seerr**. TV shows then download a season at a time (see Seasons above). To get a whole
show at once, tick **Fill in** for it on the Seasons page.

### Decide what happens to a show after it's watched
Give it a **Cleanup** rule. For "keep a season ahead and delete as someone watches", combine
**Seasons → Stay a season ahead of** that person with a **Cleanup → watched** rule for them
(e.g. Call the Midwife for Amanda).

### Delete things
Any of these does the full tidy-up: files, cache entry, rules and settings.

- **Cleanup page** (a deadline of today, or a rule). This is the most thorough: it unmonitors,
  deletes, and removes the rules in one go.
- **Sonarr / Radarr**: delete the series or movie *with its files*. Its Cleanup rule and Seasons
  settings are removed at once; the cache entry too. Deleting without the files keeps the rules.
- **Plex**: delete the show or movie. Within about 10 minutes the app notices it's gone. It
  confirms Sonarr/Radarr has no files left, then removes the rule and settings, unmonitors the
  title, and clears its cache entry. If Plex only lost track of it (the files are still there),
  it's left alone.

Deleting single episodes in Plex is fine too: Sonarr unmonitors them, and Seasons leaves
unmonitored episodes alone.

### Make or change a TV channel
Only in **Plex Channel Creator** (Channels). It builds the playlists, sets up Tunarr, and adds
the channel to Plex's Live TV guide. Changes made in Tunarr are overwritten. Calendar channels
(Holiday, Kids Holiday) switch what they play by date: they play "On Air" playlists whose contents
the app changes about three days ahead, so the holiday changes on its date without a rebuild and
the TV's cached guide stays right. See
[Live TV channels](../README.md#live-tv-channels-plex-channel-creator).

### Lists and playlists
Plex Channel Creator → **Lists**: holiday lists, franchise lists and your own. It labels the
titles, builds the playlists in release order, and makes the holiday collections during their
dates. Kometa only adds the IMDb-based holiday labels each morning.

### Music
Plex Channel Creator → **Music**:
- New artists each week, based on what you play.
- **Add an album** adds one album without the artist's back catalogue.
- The **Discover Mix** playlist is rebuilt each morning.

Lidarr keeps albums only.

### Downloads
Plex Channel Creator → **Downloads** shows what's in Deluge and everything the manager did and
why. **Only report what it would do** turns its actions off.

## 7. Watching versus background work

Playback comes first.

- **Conversions on media** are limited to the cores viewers don't need. A viewer here means
  anyone on a Tunarr channel, or anyone Plex is *transcoding* for; direct play doesn't count.
  - Nobody watching: all 16 threads.
  - One viewer: 10.
  - Two: 4.
  - Three or more: paused, and no new job starts.

  Cores come back 2 minutes after playback stops.
- **Subtitles on media** wait while anyone watches or a conversion runs there. mercury makes
  most subtitles on its own GPU and doesn't wait.
- **mercury, dnd and pluto** have their own CPUs and don't hold back.
- **Plex's own background work** (thumbnails, intro/credits detection, loudness) runs only between
  2 and 6 AM.
- **Cleanup** runs at 4:00, when nobody is watching.

If a channel stutters while media converts, the install manual's settings reference shows how
to keep more cores free (`CONVERSION_CORES_PER_VIEWER`) or go back to pausing
(`CONVERSION_BUSY_MODE=pause`).

## 8. What runs on its own, and when

| When | What | Where |
|---|---|---|
| Continuously | Conversion workers (each machine), subtitle workers (media, mercury) | systemd services |
| Every 5 min | Downloads manager; deleted-in-Plex check | Plex Channel Creator |
| Every 10 min | Seasons (every 2 min while a season is fetching); show/franchise playlists kept current | Plex Channel Creator |
| 4:17 AM | Library scan: queue every older file that needs converting, ranked; drop repairs no longer needed | cron on media |
| :15 and :45 past each hour | Subtitle scan: queue files needing Whisper subtitles | cron on media |
| Every 6 hours | Lists rebuilt | Plex Channel Creator |
| 01:00 | Audio repair: re-download files whose surround was flattened by the old converter | cron on media |
| 02:00–06:00 | Plex maintenance (thumbnails, markers, loudness) | Plex |
| 04:00 | Cleanup deletions, then Plex rescans and playlists are rebuilt | Plex Channel Creator |
| 04:15 | Seasonal channels switch on or off; calendar channels add their next day about now | Plex Channel Creator |
| Each morning after 04:00 | Discover Mix rebuilt | Plex Channel Creator |
| 05:00 | Kometa adds holiday labels | Kometa container |
| Weekly | New music artists; Follow looks for new listings of followed shows | Plex Channel Creator |
| Sunday 02:00 | Log rotation | cron on media |
| Sunday 04:00 | Media cache tidy-up (entries for files that no longer exist) | cron on media |
| Hourly | ZFS snapshots (sanoid) | systemd timer |
| At boot | Leftover conversion files cleaned up | cron on media |

## 9. Checking on things

- **Conversion queue:** `scripts/.venv/bin/python scripts/transcode_worker.py status`
  (waiting, running, failed, *arr requests).
- **Subtitle queue:** `scripts/.venv-whisper/bin/python scripts/subtitle_worker.py status`.
- **Audio repair:** `python3 scripts/audio_repair.py status`.
- **Plex Channel Creator:** the **Activity** page, and each page's "What it did" list.
  Deletions done outside the app are logged at `http://media.lan:8383/api/deleted`.
- **Logs:**
  - `scripts/logs/transcode-worker-<host>.log`
  - `journalctl -u mediabox-transcode-worker` and `journalctl -u mediabox-subtitle-worker`
  - `scripts/library_scan.log`, `scripts/subtitle_scan.log`, `scripts/audio_repair_*.log`
  - `docker logs kometa-labels`

## 10. Common situations

| You see | What's going on | What to do |
|---|---|---|
| A new episode isn't in Plex yet | It's probably converting or queued | `transcode_worker.py status`. Downloads go before library-scan jobs |
| A show fetched only one season | That's Seasons: a season ahead of its people | Tick **Fill in**, or wait for them to start the season |
| Something deleted keeps coming back | It's still monitored, or a rule wants it | Delete it the ways in §6, which also unmonitor |
| Something you want never downloads | It's unmonitored ("decided against") | Monitor it in Sonarr/Radarr; Seasons then fetches it |
| A file was rejected ("no English audio") | Repair: deleted, blocklisted, searched again | Nothing; if no English release exists, it stays wanted |
| Conversions crawl in the evening | People are watching; media is throttled | Normal. It catches up overnight |
| A channel shows old content on the TV app | Plex's TV apps cache the channel list | Restart the app or clear its cache; the server side is current |

### Where the rules live
- Media track rules (what's kept): `scripts/media_update.py`, `scripts/media_database.py`
  (`needs_conversion`).
- Download, repair, upgrade and removal logic: `kometa-labels/seasons.py`,
  `kometa-labels/cleanup.py`, `kometa-labels/deleted.py`, `scripts/arr_client.py`,
  `scripts/audio_repair.py`.

## 11. Where to read more

| Topic | Document |
|---|---|
| Setting up, app settings, what the system changes, every setting | [INSTALL_MANUAL.md](INSTALL_MANUAL.md) |
| **What files become, conversions, repairs, upgrades, subtitles: order, defaults, settings** | [MEDIA_PROCESSING.md](MEDIA_PROCESSING.md) |
| Conversion queue internals, machines, rejections, library scan | [transcode-queue.md](transcode-queue.md) |
| Subtitles (Bazarr, Whisper) | [subtitles.md](subtitles.md) |
| Channels, lists, downloads, music, cleanup, seasons (feature detail) | [README](../README.md) |
| Media cache files | [CACHE_CLEANUP_STRATEGY.md](CACHE_CLEANUP_STRATEGY.md), [MEDIA_DATABASE.md](MEDIA_DATABASE.md) |
| HDR to SDR | [HDR_TONE_MAPPING.md](HDR_TONE_MAPPING.md) |
| Compose profiles | [COMPOSE_PROFILES.md](COMPOSE_PROFILES.md) |
| Logs | [LOG_MANAGEMENT.md](LOG_MANAGEMENT.md) |
