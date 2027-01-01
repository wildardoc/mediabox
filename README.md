# Mediabox

Mediabox is an all Docker Container based media aggregator stack with **automated media processing capabilities**.

> **Manuals:** start with the **[User manual](docs/USER_MANUAL.md)** (how it all works, what runs
> when, everyday tasks), the **[Media processing guide](docs/MEDIA_PROCESSING.md)** (what files are converted to, repairs, upgrades, subtitles, their settings), and the **[Install manual](docs/INSTALL_MANUAL.md)** (setup, the settings
> each app needs, what the system changes on its own, every setting). This README keeps the
> feature-by-feature detail.

## 🎯 **Active Components**

Your current Mediabox deployment includes:

* **[Sonarr](https://sonarr.tv/) - TV Show Management & Automation** ✅
* **[Radarr](https://radarr.video/) - Movie Management & Automation** ✅  
* **[Lidarr](https://lidarr.audio/) - Music Management & Automation** ✅
* **[Prowlarr](https://github.com/Prowlarr/Prowlarr) - Indexer Manager/Proxy** ✅
* **[Deluge torrent client (using VPN)](http://deluge-torrent.org/)** ✅
* **[NZBGet Usenet Downloader](https://nzbget.net/)** ✅
* **[Overseerr Media Request Management](https://github.com/sct/overseerr)** ✅
* **[Homer - Server Home Page](https://github.com/bastienwirtz/homer)** ✅
* **[Portainer Docker Container Manager](https://portainer.io/)** ✅
* **[Tautulli Plex Media Server Monitor](https://github.com/tautulli/tautulli)** ✅
* **Plex Channel Creator** - make and edit the live TV channels you watch in Plex, and the lists they play (port 8383) ✅
* **[Tunarr Live TV Channels](https://github.com/chrisbenincasa/tunarr)** - plays the channels; managed by Plex Channel Creator, not by hand (port 8001) ✅
* **[Kometa](https://kometa.wiki)** - holiday labels from curated IMDb lists and keywords (Plex Channel Creator builds the playlists and seasonal collections from them; needs a free TMDb key) ✅
* **Plex Antenna** - optional second Plex server (its own LAN address, port 32400) for an HDHomeRun antenna DVR, since Plex can't mix local listings and Tunarr's XMLTV guide on one server ✅

### **Optional Components** 
* **[Plex Media Server](https://www.plex.tv/)** - *Ready for Docker deployment when needed*

## 📚 **First-Time Setup Guide**

### **Prerequisites**
Before running Mediabox, ensure you have:

1. **Ubuntu 18.04 LTS / 20.04 LTS** (Server or Desktop)
2. **Private Internet Access (PIA) Account** - Required for torrent functionality
3. **MyPlex Account (Optional)** - For automatic Plex library updates
4. **Sufficient Disk Space** - Plan for significant media storage requirements

### **Quick Start Installation**

1. **Install Dependencies**
   ```bash
   sudo apt update && sudo apt full-upgrade
   sudo apt install curl git bridge-utils
   ```

2. **Install Docker & Docker Compose**
   ```bash
   # Install Docker CE
   curl -fsSL https://get.docker.com -o get-docker.sh && sudo sh get-docker.sh
   
   # Install Docker-Compose  
   sudo curl -s https://api.github.com/repos/docker/compose/releases/latest | grep "browser_download_url" | grep -i -m1 "$(uname -s)"-"$(uname -m)" | cut -d '"' -f4 | xargs sudo curl -L -o /usr/local/bin/docker-compose && sudo chmod +x /usr/local/bin/docker-compose
   
   # Configure Docker
   sudo usermod -aG docker $USER
   sudo /sbin/modprobe iptable_mangle && sudo bash -c "echo iptable_mangle >> /etc/modules"
   ```

3. **Reboot System** (Required)
   ```bash
   sudo reboot
   ```

4. **Deploy Mediabox**
   ```bash
   git clone https://github.com/wildardoc/mediabox.git && cd mediabox/
   ./mediabox.sh
   ```

### **Setup Process Walkthrough**

The `mediabox.sh` script will guide you through configuration:

#### **1. System Validation**
- Docker daemon health check
- Network connectivity test  
- Directory permissions validation
- Automatic dependency installation

#### **2. PIA VPN Configuration**
```
What is your PIA Username?: your_pia_username
What is your PIA Password: [hidden]
```

#### **3. Plex Integration Setup** ⭐ *New Feature*
```
🎬 Configure Plex Integration
==================================
To enable automatic library updates after media processing,
enter your Plex/MyPlex account details (optional - skip with Enter):

MyPlex Username (email): your_email@example.com  
MyPlex Password: [hidden]
```

**Benefits of Plex Integration:**
- ✅ **Automatic Library Updates** - Plex refreshes libraries after media processing
- ✅ **Seamless Token Management** - No manual token configuration required
- ✅ **Secure Credential Storage** - Credentials stored safely, never in code
- ✅ **Smart Notifications** - Only refreshes the specific library section that changed

#### **4. Media Directory Configuration**  
Choose your storage paths or use defaults:
```
Where do you store your DOWNLOADS?: /path/to/downloads
Where do you store your TV media?: /path/to/tv  
Where do you store your MOVIE media?: /path/to/movies
Where do you store your MUSIC media?: /path/to/music
```

#### **5. Automated Container Deployment**
- Docker image download (~1 minute)
- Container startup (~10 seconds)  
- Service configuration and validation
- **Automatic Plex token retrieval** (if credentials provided)
- Webhook configuration for media processing

### **⚠️ Important Setup Notes**

- **Never Cancel Setup**: The `./mediabox.sh` script takes 5-15 minutes - never cancel mid-process
- **Credential Security**: All passwords are stored securely in `~/.mediabox/credentials.env` (user-only access)  
- **Docker Image Pull**: Large downloads - ensure stable internet connection
- **First Startup**: Allow 10-30 seconds for services to fully initialize

### **Post-Setup Validation**

After setup completes, verify your installation:

```bash
# Check all containers are running
docker-compose ps

# Access web interfaces
open http://your-ip-address    # Homer dashboard
open http://your-ip-address:8989    # Sonarr (TV)
open http://your-ip-address:7878    # Radarr (Movies)  
open http://your-ip-address:8383    # Plex Channel Creator (live TV channels)
```

### **🎯 Plex Integration Status**

If you provided MyPlex credentials during setup, the system will automatically:
- ✅ Retrieve authentication token
- ✅ Configure library update notifications
- ✅ Enable automatic refresh after media processing

**Manual Configuration** (if automatic setup failed):
```bash
cd scripts  
python3 get-plex-token.py --interactive
```

**Updating Existing Credentials:**
```bash
cd scripts
./setup-secure-env.sh
```

## 🚀 **Enhanced Features**

### **Service Profiles for Flexible Deployment** 🎯

Mediabox now supports Docker Compose profiles for resource-efficient deployments based on your needs:

**Available Profiles:**
- **`core`**: Essential media management services (sonarr, radarr, prowlarr, delugevpn, homer)
- **`full`**: All services - complete mediabox experience (default behavior)
- **`plex`**: Plex Media Server with Tautulli monitoring, live TV channels (Plex Channel Creator and Tunarr) and Kometa's holiday labels
- **`monitoring`**: Plex with Tautulli for usage statistics (same as plex profile)
- **`music`**: Lidarr for music management
- **`usenet`**: NZBGet for Usenet downloads  
- **`requests`**: Overseerr for media request management
- **`maintenance`**: Portainer for system management

**Usage Examples:**
```bash
# Start core services only (minimal resource usage)
docker compose --profile core up -d

# Start everything (traditional behavior)  
docker compose --profile full up -d

# Start core services with Plex
docker compose --profile core --profile plex up -d

# Start Plex with monitoring (note: plex profile includes tautulli)
docker compose --profile plex up -d

# Custom combination: core + music + requests
docker compose --profile core --profile music --profile requests up -d
```

**Benefits:**
- **💰 Resource Savings**: Run only what you need
- **🔧 Flexible Deployment**: Perfect for different hardware configurations
- **⚡ Faster Startup**: Fewer containers = quicker initialization
- **📊 Better Performance**: Optimized resource allocation

### **Live TV Channels (Plex Channel Creator)**
Plex Channel Creator (`kometa-labels/`, port 8383, in the `plex` profile) is where the live TV channels
are made and changed. Tunarr plays them and Plex shows them in its Live TV guide, but neither is edited
by hand: the app overwrites changes made in Tunarr.

- **Channels:** pick a channel in the left column to change its name, number, logo, what it plays
  (shows, franchises such as every *Star Trek* film and series in release order, or lists), how it mixes
  them and when it's on. A channel can also **change with the calendar** (see below). Click a source to see what's in it and
  untick anything to leave out. **Save** keeps a change; **Apply to channel** updates Tunarr and Plex
  (the channel's lineup starts over). Leaving things out only updates the playlist, straight away.
- **Calendar channels** play different things at different times of year, always on the same number;
  the Holiday and Kids Holiday channels work this way. To make one: **New channel**, then under
  **What it plays** choose **Changes with the calendar**. **Add other dates** adds a named set of
  dates (MM-DD, may run over New Year); with it selected, add what plays then: any show, franchise,
  list or Plex playlist, not just holiday lists. **Add a holiday list…** is a shortcut that fills in a
  holiday's usual dates and its playlists. The channel plays every set of dates that's on (overlaps
  play together, a source in both plays once), and it's hidden in Plex when none is.
  **Switching without breaking the guide:** when every set of dates has the same layout (Holiday
  and Kids Holiday: Movies 80, Episodes 20), the channel plays two fixed playlists all year,
  "<channel> On Air 1" and "On Air 2", and only their contents change. Tunarr plans about three
  days ahead (its 48-hour guide plus the day it adds at a time) and never replans what's already
  planned, and the TV apps cache that guide on their own schedule. So every 10 minutes the app fills
  the On Air playlists with the holiday of the next day Tunarr will add (where its plan ends now);
  a holiday change is loaded about three days early and airs on its date, and no guide goes stale.
  The switch airs at the time of day the channel adds its days, so it can run up to a day late
  (Tunarr moves that time a little each day); it never airs early.
  Don't edit the On Air playlists in Plex: the app undoes it. A calendar whose sets differ in layout
  is rebuilt at 04:15 on the day instead. To keep it on all year, add a set such as
  "Everyday", 01-01 to 12-31, which then mixes in alongside the others. A list appears in the picker
  once its playlist is in Plex (has something in it).
- **Lists:** holiday lists, franchise lists and your own. The app keeps them itself (`plexlists.py`):
  it puts each list's label on what's in it (hand-picked titles, the Kids Animated Movies rule, and
  outside lists from TMDb: collections, studios, keywords or a TMDb list), builds each list's
  playlists from the labels in release order, and makes the holiday collections in the Movies
  library during their dates (New Year's, Easter, Independence Day, Halloween, Thanksgiving,
  Christmas). It updates within a minute of a change, after Kometa's morning run and every 6 hours,
  and has Tunarr re-copy any playlist that changed. **Update playlists now** runs it at once.
  Kometa only adds the holiday labels from IMDb lists and keywords, and the labels for outside lists
  from IMDb, Letterboxd or MDBList (IMDb has no API). State: `kometa/labeler.json`; TMDb answers
  are cached in `kometa/tmdb_cache.json`.
- **On its own**, every 10 minutes the app keeps each show and franchise playlist up to date (new
  episodes, converted files) and has Tunarr re-copy it; it also fills the calendar channels' On Air playlists ahead (above); at 04:15 seasonal channels are switched on or off. The **Activity** page shows what it did.

Channels stream in Tunarr's normal mode (`hls`): every program and the filler between them is
re-encoded to the same 1080p H.264/AAC, using 3-4 cores per channel being watched (the converter and
the Whisper worker pause while anyone watches). The direct modes were tried and dropped: the stream
changes size and frame rate at every program change, where Plex's Live TV gives up, and some files
can't be passed through at all. Plex helps by waiting 60 seconds for a channel to start (Settings >
Transcoder) and by doing its thumbnails, intro/credits detection and loudness analysis only in its
2-6 AM maintenance window, not as files arrive. media also caps the ZFS cache at 12 GB
(`/etc/modprobe.d/zfs-arc.conf`) with `vm.swappiness=10`, so Tunarr and Plex aren't pushed into swap.

Every channel uses the Tunarr stream selection profile **English forced subtitles**: when a program
has an English forced subtitle (the lines for foreign or alien dialogue), Tunarr burns it into the
picture; other programs play without subtitles. Plex Channel Creator makes the profile if it's missing
and puts every channel it creates or updates on it.

Logos uploaded in the app are served to Plex through `TUNARR_LOGO_URL` (a public address that proxies
Tunarr's `/images/uploads/`), because Plex won't load pictures from a LAN address. To try changes to the
app without touching the real channels, run `kometa-labels/dev.sh`: a test copy on port 8384 that only
makes hidden `TEST –` channels (90 and up) and playlists.

### **Downloads (Plex Channel Creator's Downloads page)**
Plex Channel Creator also manages the downloads, so `downloads/completed` stays nearly empty and a
dead torrent doesn't hold a download slot forever. Every 5 minutes it looks at each Deluge torrent
(its label, `tv-sonarr`, `radarr` or `lidarr`, says which app grabbed it), at the apps' queues for
NZBGet downloads, and at the folders left in `downloads/completed`:

| Situation | What it does |
|---|---|
| **Junk**: no real video (or audio, for Lidarr) in it, e.g. only an `.exe`, an `.iso`, archives or a sample | Removes it and **blocklists** it in its app, which searches for another release |
| A good release with extras: samples, programs, disc images, **subtitles in other languages** | Doesn't download those files |
| **No file list** after 1 hour of trying, or **no progress and no seeds** for 6 hours while downloading | Gives up: removes, blocklists, searches again |
| **Too slow**: after 2 hours of actual downloading, more than a day still to go at the speed of the last few hours (a torrent over 75% done is left to finish unless it's more than 2 days out) | Asks Sonarr/Radarr which other releases exist (a lookup, nothing grabbed). An accepted **Usenet** release, or a torrent with **3×** the seeders, is grabbed **alongside**; the slow one keeps going, not blocklisted. Nothing better: looks again in 12 hours |
| **Can't finish**: under one full copy in the swarm for a day | Replaced (the better release grabbed, this one blocklisted) if something better exists. Otherwise **paused**, so it doesn't hold a download slot, with its progress kept; every 12 hours it's woken at the top of the queue for an hour in case a seeder is back, then searched for again. Never given up on |
| **Duplicate**: a queued download (Deluge or NZBGet) whose episodes or movie were all imported from another download after it was grabbed | Removed without blocklisting. This is how a race ends: whichever imports first wins. Upgrades grabbed after the current file are not duplicates |
| **Imported** by its app | Seeds for up to 1 hour or a 1.0 ratio, then removes the torrent and its files |
| **Finished but not imported** after 12 hours (Deluge or NZBGet). The clock only runs while the app reports it stuck; queued or downloading NZBGet items are never given up | Gives up: removes, blocklists, searches again |
| **NZBGet download whose video has a hidden name** (no file extension, so the app finds nothing to import) | Renames the video after the release folder (`.mkv`, `.mp4`, `.avi` or `.ts`, read from the file's first bytes) and asks the app to import it again. Tried once; if it still won't import, the 12-hour give-up applies |
| A **leftover folder** in `completed/` that nothing owns or waits for, untouched for a day | Deletes it |

The times are settings on the **Downloads** page, which also shows what's in Deluge right now and,
day by day, everything it did and why. **Only report what it would do** turns the actions off (the
test copy always only reports). Blocklisting goes through the app's own queue (remove from the client,
blocklist), so the app won't grab the same release again. Time spent queued for a slot doesn't count
as stalled or slow. Lidarr's albums are never judged slow. There's no limit on how many times a slow
download is looked at again: the show is wanted, so it waits for something better.

It reads Deluge's login (`delugevpn/config/auth`) and the apps' API keys (`sonarr/`, `radarr/`,
`lidarr/` `config.xml`) through read-only mounts, connects to Deluge's daemon on `${IP_ADDRESS}:58846`,
and keeps its settings and history in `kometa/downloads.json`. It replaces the old weekly
`remove_files.py` cron job and `deluge-cleanup-orphaned.py`.

### **Music (Plex Channel Creator's Music page)**
Lidarr keeps **albums only**: its "Albums" metadata profile (studio albums and soundtracks; no singles,
EPs, live albums, remixes or compilations) is on every artist and is the default for new ones. Albums
already on disk stay, whatever their type.

- **New artists, once a week**: the artists played most in Plexamp over the last year and those with
  tracks rated 4-5 stars are the starting points, kept to one genre (default country: it must be among
  an artist's top three genres in Lidarr). ListenBrainz's similar-artists data (free, no account) suggests
  others; the best few not in Lidarr (default 5) are added with only their latest album wanted, plus
  what they release from now on. **Show who's next** lists the next picks and why; **Add them now** runs
  it early. An artist deleted in Lidarr isn't suggested again. State: `kometa/music.json`.
- **Add an album**: search Lidarr's catalogue and add just that album; its artist is added with nothing
  else wanted. An album Lidarr already wants but hasn't found is set to accept any edition and searched
  again.
- **Discover Mix playlist**: a normal Plex playlist (default 100 songs, rebuilt each morning after 4 AM)
  for Plexamp: about half songs you rated 4-5 stars, 30% songs you've never played by artists similar to
  the ones you play, and 20% unplayed songs from albums added in the last 60 days, spread through the
  liked ones. No Christmas songs, nothing rated under 3 stars, one copy of each song, at most 2-3 songs
  per new artist. **Rebuild now** makes a fresh one; name and size are set on the page.

### **Cleanup (Plex Channel Creator's Cleanup page)**
Deletes what's been watched, but only from shows and movies given a rule on the page; a title
with no rule is never touched. Each rule is one of:

- **Watched by…**: each episode (or the movie) is deleted once everyone ticked has watched it,
  after a wait (default 1 day). Plays through the Tunarr channels don't count.
- **Keep the latest season**: a season is deleted once the next one has its first episodes on disk
  (default 2). Specials stay.
- **Only a date**: deleted on that day. Any rule can also have a date, when whatever is left goes.
- **Keep**: nothing is deleted; it just marks the title as decided.

The page lists every show and movie: **Recently added** first (a show counts as added when a new
episode arrives), or **No rule yet**, **All** and **With a rule**, filtered by title or shows/movies.

Files are deleted through Sonarr/Radarr, and the episode, season or movie is unmonitored there so it
isn't downloaded again. A title Sonarr/Radarr doesn't have (added by hand) is deleted through
Plex instead, by the same rules (a show episode by episode). Either way the folder's media
cache entries go too, then the `.mediabox_cache.json` file once it's empty, then the folder
if nothing is left in it. When a title is gone for good its settings go too: a rule whose title
Plex no longer has is removed, and a show Cleanup finished (its date) or that Sonarr no longer
has loses its Seasons settings, so nothing fetches it again.

**Deleting somewhere else does the same tidy-up** (`kometa-labels/deleted.py`). A show or movie
deleted in Sonarr or Radarr (with its files) loses its Cleanup rule and Seasons settings at once:
`import.sh` tells the app through `scripts/title_deleted.py`. Plex has no deletion event, so every
5 minutes the app looks for titles with a rule or Seasons settings that Plex had and no longer has.
On a second look it confirms Sonarr/Radarr has no files for it (they're asked to rescan first).
Then it does what a finished delete rule does: it removes the rule and the settings, unmonitors
the title, and clears its media cache. A title Plex merely re-matched (a new Plex id, same show or
movie) keeps its rule. One Plex lost track of while the files are still there is left alone. Nothing
happens while Plex seems to be missing much of its library. "What it did" for these is under
`GET /api/deleted` (state: `kometa/deleted.json`). Nothing
being played (Tunarr included) is deleted. "What it did" lists every
deletion. State: `kometa/cleanup.json`. This replaced Maintainerr, which was removed.

Cleanup runs once a night at 4:00 (`CLEANUP_TIME`), so the automatic changes all land together while
nobody is watching: Cleanup deletes, Plex rescans, then the channel jobs rebuild every playlist the
channels play and Tunarr re-copies all of them (the lists' too), so no channel goes on to a deleted
file. Seasonal channels switch at 4:15 and Kometa adds the holiday labels at 5:00, after which the
app updates the lists' playlists and Tunarr copies any that changed. **Check now** on the page runs it straight away and re-syncs the channels the same way.

**Leaving the channels first.** Tunarr plans each channel about three days ahead, it can't take one
planned program out (replacing one drops the channel's daily rebuild), and a planned program whose
file is gone plays Tunarr's "technical issues" screen for that slot. Its error screen can't be
changed: the picture is built into Tunarr and the text option's wording is fixed. So a title that's
due but that a channel can still play (in a planned lineup, or in the custom shows new days come
from) isn't deleted yet. It's taken out of every playlist the channels play (`playlists.leaving`),
so no new day adds it, and it's deleted on the first night no channel has it planned, usually
within 3 days. The Cleanup page lists what's leaving. If Tunarr can't be read, nothing is deleted
that night.

**Repair for deletions made elsewhere** (in Plex, Sonarr or Radarr), which can't wait like that.
Every 5 minutes (`REPAIR_EVERY`) the app looks 15 minutes ahead on every channel. When a planned
program's file is gone, it takes the program out of that channel's playlists, has Tunarr copy them
again, and rebuilds the channel just as the program is due. If it's already on air, the rebuild
happens straight away. The show before it plays to the end, and the guide is right again once the
TV apps reload it. Each repair is noted in the channel jobs log. At most 3 channels are rebuilt in
one pass: more than that looks like Plex missing files rather than deletions, so they're only noted.

**A rebuild keeps each show's place.** Tunarr starts every in-order show at episode 1 on a new
schedule, so before any rebuild (a repair, an edit, Apply) the app turns each in-order show's
Tunarr list to start at the episode the channel is on, builds, and turns the list back. The
channel then carries on from there instead of rerunning the early seasons. Shuffled shows aren't
affected. A source listed twice on one channel is used once.

Each title on the page says which channels play it, and the rule form warns that what's deleted
leaves those channels too. A channel source with nothing left in Plex is flagged on the Activity
page and in the jobs log; remove it from the channel or get the title back.

### **New listings of followed shows (Plex Channel Creator's Follow page)**

A relaunched show can get a new listing on TheTVDB (Doctor Who's 2023 "Season 1" became
"Doctor Who (2023)", separate from "Doctor Who (2005)"), and Sonarr only follows the listings it has.
Follow searches Sonarr once a week for each followed name (Doctor Who, Star Trek and NCIS to start;
edit the list on the page) and adds a new listing that:

- wasn't there at the name's first check (that check only notes what exists, so nothing old is
  ever added);
- is the show itself: titled exactly the name or the name and a year ("Doctor Who (2027)"). Each
  followed show has its own choice: **The new show only** (the default) or **Spin-offs too**, where
  "<name>: …" counts as well;
- comes from a TV network one of your copies comes from. YouTube, podcasts and listings with no
  network never count, which keeps out fan films and audio dramas.

It's added monitored and searched for, with the quality profile and root folder of your newest copy
of the show. Once Plex has it, it joins every channel that plays the show, and the channel is
rebuilt. Other new listings under a name that have a network (a spin-off, or the show on another
network) are listed under **Found, not added** to add or ignore. State: `kometa/follow.json`. The
test copy only reports what it would add.

Since new Star Trek series are titled "Star Trek: …", they count as spin-offs here.

### **Downloading a season at a time (Plex Channel Creator's Seasons page)**
Big blocks of episodes back up the conversion queue, so shows can be fetched a season at a time.
The Seasons page lists every show in Sonarr (**Set up**, **Missing seasons**, **All shows**) with
the seasons on disk and who asked for it in Seerr. Separate from Cleanup's removal rules, each show
can have:

- **Stay a season ahead of…** chosen people: the first season asked for is fetched first, then
  when anyone ticked starts a season (plays any episode of it), the next season is fetched. Gaps in
  the season they're in are fetched too. Plays through the Tunarr channels don't count.
- **What Seasons fetches:** only episodes that are monitored and missing. Unmonitored means
  someone decided against it (Cleanup unmonitors what it deletes), so Seasons never turns those back
  on. The one exception is a whole season nothing was ever kept of (no file, nothing monitored) that
  a rule here asks for: the season after someone's furthest, past the last season kept, or "fill in"
  on a show without a delete rule. That season is monitored, then searched. Removal (Cleanup), repair
  (rejected files: deleted, kept monitored, searched again), downloading (Seasons) and upgrades
  (Sonarr's cutoff list) are separate jobs that don't undo each other.
- **Holiday specials** come with their season: British shows file Christmas specials under Specials
  (season 0), so a season's fetch includes the specials shown after it started and before the next
  season that are named for a holiday or were shown Dec 15–Jan 6. Other specials are left alone.
- **Fill in missing seasons when the server is quiet:** the show's missing seasons, one at a time,
  earliest first. Not with a delete rule (it would bring back what Cleanup deletes).
- **Upgrades (one switch, normally on), TV and movies:** when there's nothing else to fetch,
  Sonarr's and Radarr's own upgrade searches are run for what they say needs it ("cutoff unmet":
  monitored episodes and movies below their quality profile's cutoff, on profiles that allow
  upgrades), a show's season or one movie at a time, earliest season first, shows and movies taking
  turns. On their own they only upgrade from new releases in their feeds, and "Search All" would
  queue everything at once. To keep a show or movie as it is, unmonitor it or give it a profile
  without upgrades. The **Low quality** list shows what's waiting. A season with no better copy is
  tried again after a week, then less often.

**Every show added to Sonarr from now on starts staggered**, a season ahead of whoever asked for it
in Seerr. Only the first season asked for stays monitored; the rest wait their turn (seasons already
on disk or downloading are left alone). Seerr's Sonarr server has **prevent search** on (Settings →
Services → Sonarr → "Prevent search"), so a request adds the show without searching all of it; the
app does the searching. If Plex Channel Creator is stopped, requested shows aren't searched until it
runs again.

One season at a time for the whole server: the next starts only once the last is downloaded (or
Sonarr's search ended with nothing grabbed; it's tried again after 1, 2, 4, 8 weeks and then
every 3 months while nothing turns up), the conversion queue has
fewer than 10 normal jobs waiting (library-scan jobs don't count), and Sonarr has no more than the
set number of episodes downloading (set to 5). First seasons go first, then next seasons, gaps,
and fill-ins. Checks every 10 minutes. State: `kometa/seasons.json`. The container reads Seerr's
API key from `overseerr/settings.json` and the queue from the transcode queue folder (read only).

### **Subtitles (Bazarr)**
The installer creates the Bazarr container but its settings are made in Bazarr's own page
(port 6767). Use these settings so it only fetches the subtitles we keep, English only:

- **Language profile "English"**, the default for series and movies: English, plus English *forced*,
  **without** "Exclude if matching audio". Forced subtitles translate foreign-language scenes in
  English films (Lucy, Star Trek's Klingon) and matter most, so they're searched for every file.
  This keeps the "wanted" list long and adaptive search slow; subtitles Bazarr can't find are
  planned to come from Whisper in the converter.
- **Providers**: OpenSubtitles.com (account), YIFY Subtitles, Podnapisi, Gestdown (TV). The last three
  need no account.
- **OpenSubtitles.com**: AI-translated and machine-translated subtitles off.
- Minimum score 90 for series, 70 for movies; use embedded subtitles on.

What Bazarr can't find, Whisper makes: forced subtitles for foreign-language scenes and full
subtitles for shows no site has. See [docs/subtitles.md](docs/subtitles.md).

### **Automated Media Processing**
Mediabox includes intelligent media processing that automatically triggers when new content is downloaded:

- **📺 TV Shows**: Video conversion with subtitle preservation 
- **🎬 Movies**: Comprehensive audio/video processing
- **🎵 Music**: High-quality audio conversion (FLAC/WAV/etc → MP3 320kbps)
- **📋 Subtitles**: PGS subtitle extraction and preservation
- **🔗 *arr Integration**: Webhook-based automation with Sonarr/Radarr/Lidarr

Nothing stays above 1080p: 4K video is always scaled down to 1080p H.264 (re-encoding 4K at 4K on the
CPU took 10+ hours an episode and made bigger files). Sonarr's and Radarr's quality profiles match:
upgrades stop at 1080p, and 4K and remuxes rank below 1080p, so they're only grabbed when nothing else
exists. Set these in each app's Settings > Profiles (cutoff WEB 1080p in Sonarr, HDTV-1080p in Radarr).

### **Intelligent Log Management**
- **📊 Automatic rotation**: Weekly log compression and cleanup
- **💾 Space optimization**: 90%+ space savings on historical logs
- **🗓️ Smart retention**: 14 days active, 90 days archived, auto-delete thereafter

## Prerequisites

* [Ubuntu 24.04 LTS](https://www.ubuntu.com/) (see the [Install manual](docs/INSTALL_MANUAL.md) for the full list)
* [VPN account from Private internet Access](https://www.privateinternetaccess.com/) (Please see [binhex's Github Repo](https://github.com/binhex/arch-delugevpn) if you want to use a different VPN)
* [Git](https://git-scm.com/)
* [Docker](https://www.docker.com/)
* [Docker-Compose](https://docs.docker.com/compose/)

### **PLEASE NOTE**

For simplicity's sake (eg. automatic dependency management), the method used to install these packages is Ubuntu's default package manager, [APT](https://wiki.debian.org/Apt).  There are several other methods that work just as well, if not better (especially if you don't have superuser access on your system), so use whichever method you prefer.  Continue when you've successfully installed all packages listed.

### Installation

(You'll need superuser access to run these commands successfully)

Start by updating and upgrading our current packages:

`$ sudo apt update && sudo apt full-upgrade`

Install the prerequisite packages:

`$ sudo apt install curl git bridge-utils`

**Note** - Mediabox uses Docker CE as the default Docker version - if you skip this and run with older/other Docker versions you may have issues.

1. Uninstall old versions - It’s OK if apt and/or snap report that none of these packages are installed.  
    `$ sudo apt remove docker docker-engine docker.io containerd runc`  
    `$ sudo snap remove docker`  

2. Install Docker CE:  
    `$ curl -fsSL https://get.docker.com -o get-docker.sh`  
    `$ sudo sh get-docker.sh`  

3. Install Docker-Compose:  

    ```bash
    sudo curl -s https://api.github.com/repos/docker/compose/releases/latest | grep "browser_download_url" | grep -i -m1 `uname -s`-`uname -m` | cut -d '"' -f4 | xargs sudo curl -L -o /usr/local/bin/docker-compose
    ```

4. Set the permissions: `$ sudo chmod +x /usr/local/bin/docker-compose`  

5. Verify the Docker Compose installation: `$ docker-compose -v`  

Add the current user to the docker group:

`$ sudo usermod -aG docker $USER`

Adjustments for the the DelugeVPN container

**VPN Configuration**: Mediabox uses WireGuard for VPN connectivity, providing faster performance and simpler configuration compared to legacy OpenVPN methods.

`$ sudo /sbin/modprobe iptable_mangle`

`$ sudo bash -c "echo iptable_mangle >> /etc/modules"`

Reboot your machine manually, or using the command line:

`$ sudo reboot`

## Using mediabox

Once the prerequisites are all taken care of you can move forward with using mediabox.

1. Clone the mediabox repository: `$ git clone https://github.com/tom472/mediabox.git`

2. Change directory into mediabox: `$ cd mediabox/`

3. Run the mediabox.sh script: `$ ./mediabox.sh`  (**See below for the script questions**)

4. To upgrade Mediabox at anytime, re-run the mediabox script: `$ ./mediabox.sh`

### Please be prepared to supply the following details after you run Step 3 above

As the script runs you will be prompted for:

1. Your Private Internet Access credentials
    * **username**
    * **password**

2. The version of Plex you want to run
    * **latest**
    * **public**
    * **plexpass**

    Note: If you choose plexpass as your version you may optionally specify CLAIM_TOKEN - you can get your claim token by logging in at [plex.tv/claim](https://www.plex.tv/claim)

3. Credentials for the NBZGet interface and the Deluge daemon which needed for the CouchPotato container.
    * **username**
    * **password**

Upon completion, the script will launch your mediabox containers using the **full** profile (all services).

### **Customizing Your Deployment with Profiles**

After initial setup, you can customize which services run using Docker Compose profiles:

```bash
# Stop all services
docker compose down

# Start with different profiles
docker compose --profile core up -d                    # Essential services only
docker compose --profile core --profile plex up -d     # Core + Plex
docker compose --profile full up -d                    # All services (default)
```

**Profile Reference:**
- **Core**: `sonarr`, `radarr`, `prowlarr`, `delugevpn`, `homer` (essential media management)
- **Full**: All 18 services (complete functionality)  
- **Plex**: `plex`, `tautulli`, `tunarr`, `kometa` (media server with monitoring, live TV channels and holiday labels)
- **Monitoring**: `plex`, `tautulli` (same as plex profile)
- **Music**: `lidarr` (music management)
- **Usenet**: `nzbget` (Usenet downloads)
- **Requests**: `overseerr` (media requests)
- **Maintenance**: `portainer` (system management)

**Note**: The `mediabox.sh` script uses `docker compose --profile full up -d` for initial deployment. You can customize this after setup.  

## 🔐 **Credential Security**

Mediabox automatically implements secure credential management during setup:

- **🔒 Secure Storage**: Credentials are stored in `~/.mediabox/credentials.env` with user-only access (600 permissions)
- **📂 Project Safety**: No sensitive data remains in the project directory 
- **🚫 Git Protection**: Eliminates risk of accidentally committing passwords
- **🔄 Environment Integration**: Credentials are automatically sourced into Docker containers

### **Managing Credentials**

**To change your PIA or daemon passwords:**
```bash
# Option 1: Edit directly (recommended for quick changes)
nano ~/.mediabox/credentials.env

# Option 2: Interactive script (recommended for complete updates)
./scripts/setup-secure-env.sh
```

**To verify credential security:**
```bash
# Check file permissions (should show 600)
ls -la ~/.mediabox/credentials.env

# Test credential loading
source .env && echo "Credentials loaded successfully"
```

**Note**: The `mediabox.sh` script automatically calls `setup-secure-env.sh` during initial setup, ensuring consistent credential management across all scenarios.

**🎯 Automated Media Processing Setup**

The setup script automatically configures:
- **Python environment** with required packages (ffmpeg-python, future)
- **Log rotation** via weekly cron job (Sundays at 2 AM)  
- **Webhook scripts** for *arr application integration
- **Container dependencies** (Python3, ffmpeg, pip) installed automatically

**🔗 App settings (set by the installer)**

`scripts/configure_apps.py` (run by `mediabox.sh`) adds the Connect → Custom Script
(`/scripts/import.sh`) and Plex entries in Sonarr, Radarr and Lidarr, the download clients and
their labels, Prowlarr's app sync, Seerr's servers, the Plex settings and the Deluge Label
plugin. Check them any time with `python3 scripts/configure_apps.py --check`; run it without
`--check` to put them back. The [Install manual](docs/INSTALL_MANUAL.md) section 4 lists every
setting, its app default, and what's still by hand.

The system will automatically:
- Detect download completion via webhooks
- Process media based on type (TV/Movies/Music)
- Convert formats for Plex compatibility
- Preserve metadata and subtitles
- Log all activities with rotation

Portainer has been switched to the **CE** branch  

* **A Password** will now be required - the password can be set at initial login to Portiner.  
* **Initial Username** The initial username for Portainer is **admin**  

### **Mediabox runs on Ubuntu 24.04 LTS (older releases worked but aren't tested any more)**

## 🛠️ **Advanced Usage & Maintenance**

### **Scripts Directory**
All automation scripts are organized in the `scripts/` directory:
```
scripts/
├── import.sh                 # Webhook handler for *arr integration
├── media_update.py          # Core media processing engine  
├── subtitle_worker.py       # Whisper subtitles: forced ones for foreign scenes, full ones where none exist (docs/subtitles.md)
├── library_scan.py          # Queues library files that break the house rules (10-bit, HDR, tracks); cron nightly, all at once, ranked by tier (low priority)
├── audio_repair.py          # One-off: re-download files whose surround audio was flattened by the pre-Nov-2026 converter (nightly batches)
├── rotate-logs.sh           # Log rotation utility
├── mediabox_config.json     # Configuration file
├── requirements.txt         # Python dependencies
├── LOG_MANAGEMENT.md        # Log management documentation
└── .venv/                   # Python virtual environment (host-side use only - not shared with containers)
```

## **Core Processing Engine**

### **media_update.py Overview**
The `media_update.py` script is the intelligent core of the Mediabox automation system, providing comprehensive media processing capabilities:

**Key Features:**
- **Video Processing**: Converts video files to H.264/H.265 MP4 format with subtitle preservation
- **Audio Processing**: Converts FLAC, WAV, AIFF and other formats to high-quality MP3 (320kbps)
- **Subtitle Handling**: Keeps English subtitles only; extracts English Blu-ray (PGS) subtitles to .sup files for Plex
- **Batch Processing**: Handles both directory-wide and single-file processing
- **Metadata Preservation**: Maintains audio tags during conversion
- **Error Recovery**: Robust error handling with detailed logging

**Processing Modes:**
- `--type video`: Video conversion with subtitle preservation (TV shows via Sonarr)
- `--type audio`: Audio-only conversion (Music via Lidarr) 
- `--type both`: Complete audio and video processing (Movies via Radarr)

**Supported Formats:**
- **Video Input**: MKV, AVI, MOV, WMV, FLV, M4V, 3GP, WEBM → MP4 output
- **Audio Input**: FLAC, WAV, AIFF, APE, WV, M4A, OGG, OPUS, WMA → MP3 320kbps output
- **Subtitles**: English PGS subtitle tracks → SUP files for Plex (other languages are dropped)

### **Manual Media Processing**
```bash
# Process specific directory
cd /path/to/mediabox/scripts
python3 media_update.py --dir "/path/to/media" --type video

# Process single file  
python3 media_update.py --file "/path/to/file.mkv" --type both

# Audio-only conversion
python3 media_update.py --dir "/path/to/music" --type audio
```

### **Media Cleanup & Maintenance**
```bash
# Downloads are cleaned up by Plex Channel Creator (Downloads page, port 8383);
# "Check now" there runs a pass straight away.

# Manual log rotation
cd scripts && ./rotate-logs.sh

# View compressed logs
zcat media_update_*.log.gz | less

# Check automation history
ls scripts/log-rotation_*.log scripts/cleanup_downloads_*.log
# View latest automation logs
tail -50 scripts/log-rotation_*.log | tail -1
tail -50 scripts/cleanup_downloads_*.log | tail -1
```

**Automatic Cleanup Features:**
- **Smart Duplicate Detection**: Compares download files against library files
- **Resolution-Based Cleanup**: Removes lower-quality duplicates automatically  
- **Age-Based Cleanup**: Removes unmatched files older than 30 days
- **Deluge-Aware Deletion**: If a candidate file still belongs to a torrent Deluge is tracking, the torrent is removed through Deluge's own RPC (`core.remove_torrent`) instead of deleting the file directly - this keeps Deluge's fastresume state consistent and avoids torrents erroring/pausing on the next restart. Files not tracked by Deluge (e.g. NZBGet downloads) are deleted directly as before.
- **Weekly Schedule**: Runs automatically on Mondays at 3 AM

### **Automated Testing**
Run the integrated test suite to validate system health:
```bash
cd scripts && ./test-automation.sh
```

**Test Coverage:**
- ✅ **Configuration Loading**: Validates `mediabox_config.json` structure
- ✅ **Script Executability**: Ensures core scripts are executable and syntactically valid
- ✅ **Python Environment**: Verifies Python dependencies (ffmpeg-python, etc.)
- ✅ **Directory Structure**: Confirms required files and permissions
- ✅ **Basic Functionality**: Tests configuration parsing and access

**Benefits:**
- **Early Detection**: Catch configuration issues before they cause problems
- **System Validation**: Verify integrity after changes or updates
- **Quick Health Check**: Get instant feedback on system status

### **Troubleshooting**
- **Logs**: Check `scripts/import_YYYYMMDD.log` for webhook activity
- **Processing**: Check `scripts/media_update_*.log` for conversion details  
- **Webhooks**: Test via *arr application Settings → Connect → Test
- **Dependencies**: Containers auto-install Python packages on startup
- **System Health**: Run `./scripts/test-automation.sh` for comprehensive validation

**Thanks go out to:**

[@kspillane](https://github.com/kspillane)

[@mnkhouri](https://github.com/mnkhouri)

[@danipolo](https://github.com/danipolo)

[binhex](https://github.com/binhex)

[LinuxServer.io](https://github.com/linuxserver)

[Docker](https://github.com/docker)

[Portainer.io](https://github.com/portainer)

---

If you enjoy the project -- Fuel it with some caffeine :)

[![Donate](https://img.shields.io/badge/Donate-SquareCash-brightgreen.svg)](https://cash.me/$TomMorgan)

---

## Disclaimer

THIS SOFTWARE IS PROVIDED "AS IS" AND ANY EXPRESSED OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE REGENTS OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION)
HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

## License

MIT License

Copyright (c) 2017 Tom Morgan

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
