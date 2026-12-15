"""
Downloads: keep downloads/completed nearly empty and the download slots free.

Deluge holds the torrents; its labels (tv-sonarr, radarr, lidarr) say which
app grabbed each one. Every pass (app.py runs one every few minutes) looks at
every torrent, at the apps' queues for other clients (NZBGet), and at the
folders left in downloads/completed, and decides:

  junk          no usable video (audio for Lidarr) in it: removed and
                blocklisted in its app, which searches for another release
  skip files    a good release with extras (samples, programs, disc images,
                subtitles in other languages): those files are not downloaded
  stalled       no file list after an hour of trying, or no progress and no
                seeds for six hours while downloading: removed, blocklisted
  done          imported: seeded a little (an hour or a 1.0 ratio), then
                removed with its files
  not imported  finished but not imported after 12 hours: removed, blocklisted
  slow          after 2 hours of downloading, more than a day still to go at
                the speed of the last few hours (unless it's over 75% done
                and within 2 days): the app is asked which other releases
                exist (a lookup, nothing grabbed). An accepted Usenet
                release, or a torrent with 3x the seeders, is grabbed
                alongside and the two race: whichever imports first wins and
                the other is removed without blocklisting. Nothing better:
                left alone and looked at again in 12 hours.
  duplicate     a queued download (Deluge or NZBGet) whose episodes or movie
                were all imported from another download after it was grabbed:
                removed without blocklisting. This also settles a race.
  can't finish  under one full copy in the swarm for a day: replaced (the
                new release grabbed, this one blocklisted) when something
                better exists; otherwise paused so it doesn't hold a slot,
                woken (top of the queue) for an hour every 12 hours in case
                a seeder is back, and searched for again each time
  leftover      a folder in completed/ that nothing owns or waits for,
                untouched for a day: deleted

Blocklisting goes through the app's own queue (remove from client +
blocklist), so it won't grab the same release again. The times are settings
(the Downloads page); with the manager switched off, or in the test copy,
every decision is only recorded as "would".
"""

import json
import os
import re
import shutil
import threading
import time
import urllib.request

HOUR = 3600
DEFAULTS = {
    "on": True,
    "no_list_hours": 1,       # give up: no file list after this long trying
    "stall_hours": 6,         # give up: no progress and no seeds this long
    "seed_hours": 1,          # imported: seed this long...
    "seed_ratio": 1.0,        # ...or to this ratio, whichever comes first
    "not_imported_hours": 12,  # give up: finished but not imported
    "leftover_hours": 24,     # delete: unowned folder in completed/ untouched this long
    "slow_hours": 24,         # slow: more than this long still to go...
    "slow_grace_hours": 2,    # ...judged after this long actually downloading
    "protect_pct": 75,        # leave it be past this much done...
    "protect_hours": 48,      # ...unless more than this long still to go
    "better_seeders": 3,      # a torrent alternative needs this many times the seeders
    "slow_recheck_hours": 12,  # nothing better found: look again after this long
    "incomplete_hours": 24,   # under one full copy available this long: replace if possible
}
LIMITS = {"no_list_hours": (0.25, 72), "stall_hours": (0.5, 240), "seed_hours": (0, 720),
          "seed_ratio": (0, 10), "not_imported_hours": (1, 720), "leftover_hours": (1, 720),
          "slow_hours": (1, 720), "slow_grace_hours": (0.5, 48), "protect_pct": (0, 100),
          "protect_hours": (1, 720), "better_seeders": (1, 50), "slow_recheck_hours": (1, 168),
          "incomplete_hours": (1, 720)}
WAKE = HOUR             # a paused can't-finish torrent runs this long each time it's woken
WINDOW = 3 * HOUR        # speed: measured over this much downloading time
MAX_LOOKS = 6            # release searches per pass
QUEUE_ONLY = 'Release in queue'   # rejections that only say this one is already downloading

VIDEO = {'mkv', 'mp4', 'm4v', 'avi', 'ts', 'm2ts', 'mov', 'wmv', 'mpg', 'mpeg', 'webm', 'vob', 'ogm'}
AUDIO = {'flac', 'mp3', 'm4a', 'm4b', 'aac', 'ogg', 'opus', 'wav', 'alac', 'ape', 'wv', 'dsf', 'dff', 'aiff', 'wma'}
ARCHIVE = {'rar', 'zip', '7z', 'tar', 'gz'}
UNWANTED = {'exe', 'msi', 'scr', 'com', 'bat', 'cmd', 'lnk', 'pif', 'vbs', 'js', 'jar', 'ps1', 'apk',
            'iso', 'img', 'dmg', 'bin', 'url', 'htm', 'html'}
SUBTITLE = {'srt', 'ass', 'ssa', 'sub', 'idx', 'sup', 'vtt'}
NON_ENGLISH = set("""
ger deu fre fra spa por swe nor nob nno dan fin ita jpn dut nld kor ice isl hun cze ces chi zho gre ell hrv
rum ron est lit ukr bul ara lav tur pol slo slk slv hin tha rus ind heb lim may msa srp cat vie per fas
de fr es pt sv no nb da fi it ja nl ko is hu cs zh el hr ro et lt uk bg ar lv tr pl sk sl hi th ru id he ms sr ca vi fa
spanish french german italian portuguese brazilian dutch swedish norwegian danish finnish japanese korean chinese
russian arabic hebrew polish turkish greek czech hungarian romanian bulgarian ukrainian thai vietnamese hindi
indonesian malay croatian serbian slovenian slovak estonian latvian lithuanian icelandic catalan persian
""".split())
SUB_MODS = {'forced', 'hi', 'sdh', 'cc', 'default', 'full', 'sub', 'subs'}
SAMPLE = re.compile(r'(^|[\W_])(sample|trailer)([\W_]|$)', re.I)
CATEGORY_DIRS = ('Movies', 'Series', 'Music', 'Books')

# label -> (app, port, API version, history events that mean "imported")
APPS = {
    'tv-sonarr': ('Sonarr', 8989, 'v3', {'downloadFolderImported'}),
    'radarr': ('Radarr', 7878, 'v3', {'downloadFolderImported'}),
    'lidarr': ('Lidarr', 8686, 'v1', {'downloadImported', 'trackFileImported'}),
}
UNKNOWN_ITEMS = {'tv-sonarr': 'includeUnknownSeriesItems', 'radarr': 'includeUnknownMovieItems',
                 'lidarr': 'includeUnknownArtistItems'}


# ------------------------------------------------------------- the rules --
def ext(path):
    name = os.path.basename(path)
    return name.rsplit('.', 1)[-1].lower() if '.' in name else ''


def is_media(path, label):
    wanted = AUDIO if label == 'lidarr' else VIDEO
    return ext(path) in wanted and not (label != 'lidarr' and SAMPLE.search(os.path.basename(path)))


def subtitle_language(path):
    """The language a subtitle file's name ends with ('Show.S01E01.ger.sup',
    'Subs/3_Spanish.srt'), lowercased; '' if it doesn't say."""
    words = [w for w in re.split(r'[._\-\s()\[\]]+', os.path.splitext(os.path.basename(path))[0].lower()) if w]
    while words and (words[-1] in SUB_MODS or words[-1].isdigit()):
        words.pop()
    return words[-1] if words else ''


def unwanted_files(files, label):
    """Indexes of files not worth downloading in an otherwise good release:
    programs, disc images, samples, and subtitles in another language."""
    out = []
    for f in files:
        e, name = ext(f['path']), os.path.basename(f['path'])
        if (e in UNWANTED or (label != 'lidarr' and e in VIDEO and SAMPLE.search(name))
                or (e in SUBTITLE and subtitle_language(f['path']) in NON_ENGLISH)):
            out.append(f['index'])
    return out


def biggest_ext(files):
    return ext(max(files, key=lambda f: f['size'])['path']) or 'unknown'


def junk_reason(files, label):
    """Why a release with this file list can't be used, or None if it can."""
    if not files:
        return None
    media = sum(f['size'] for f in files if is_media(f['path'], label))
    if media:
        bad = sum(f['size'] for f in files if ext(f['path']) in UNWANTED)
        return f"mostly .{biggest_ext(files)}, little real media" if bad > media else None
    kind = 'audio' if label == 'lidarr' else 'video'
    if any(ext(f['path']) in ARCHIVE for f in files):
        return f"no {kind}, only archives the apps can't unpack"
    return f"no {kind} in it (mostly .{biggest_ext(files)})"


def decide(t, now, seen, app_view, s=DEFAULTS):
    """What to do with one torrent.

    t:        Deluge status dict
    seen:     the manager's memory of this torrent (updated in place)
    app_view: {'imported': bool, 'queue': queue record or None}, or None
              when the torrent has no app label
    s:        settings
    Returns (action, reason, extra), action one of keep, skip_files,
    give_up, remove.
    """
    files = t.get('files') or []
    label = t.get('label') or ''
    seen.setdefault('first_seen', now)
    track(t, now, seen)
    if app_view is None:
        return 'keep', 'no app label: not managed', None

    if t.get('progress', 0) < 100:
        reason = junk_reason(files, label)
        if reason:
            return 'give_up', f'junk: {reason}', None
        # The stall clock only runs while Deluge is actually trying to download
        # (not while it waits in the queue for a slot), and restarts on progress.
        total_done = t.get('total_done', 0)
        if t.get('state') != 'Downloading' or total_done != seen.get('done_bytes') or 'since' not in seen:
            seen['done_bytes'], seen['since'] = total_done, now
        waited = now - seen['since']
        if not files and waited >= s['no_list_hours'] * HOUR:
            return 'give_up', f"stalled: no file list after {hours(waited)} of trying", None
        if waited >= s['stall_hours'] * HOUR and t.get('num_seeds', 0) == 0:
            return 'give_up', f"stalled: no progress and no seeds for {hours(waited)}", None
        prios = list(t.get('file_priorities') or [])
        skip = [i for i in unwanted_files(files, label) if i >= len(prios) or prios[i] != 0]
        if skip:
            return 'skip_files', f"not downloading {len(skip)} extra file(s)", skip
        return slow_or_stuck(t, now, seen, label, s)

    finished = t.get('completed_time') or seen.setdefault('finished', now)
    if app_view['imported']:
        if now - finished >= s['seed_hours'] * HOUR or t.get('ratio', 0) >= s['seed_ratio']:
            return 'remove', f"imported; seeded {hours(now - finished)} (ratio {max(t.get('ratio', 0), 0):.2f})", None
        return 'keep', 'imported, seeding', None
    if now - finished >= s['not_imported_hours'] * HOUR:
        why = queue_problem(app_view.get('queue'))
        return 'give_up', f"not imported {hours(now - finished)} after finishing{': ' + why if why else ''}", None
    return 'keep', 'finished, waiting for import', None


def track(t, now, seen):
    """Remember speed while Deluge is actually downloading (queued time doesn't
    count) and how long the swarm has held less than one full copy."""
    last = seen.get('last', now)
    seen['last'] = now
    if t.get('state') != 'Downloading' or t.get('progress', 0) >= 100:
        return
    seen['dl_time'] = seen.get('dl_time', 0) + min(now - last, 900)
    samples = seen.setdefault('samples', [])
    samples.append([seen['dl_time'], t.get('total_done', 0)])
    while len(samples) > 2 and samples[1][0] <= seen['dl_time'] - WINDOW:
        samples.pop(0)
    copies = t.get('distributed_copies', 0)
    if copies >= 1:
        seen.pop('short_since', None)
    elif t.get('num_peers', 0) + t.get('num_seeds', 0) > 0:   # 0 with nobody connected says nothing
        seen.setdefault('short_since', now)


def time_left(t, seen):
    """(seconds still to go, bytes/s) at the speed of the last few hours'
    downloading, or None before there's an hour of it."""
    sm = seen.get('samples') or []
    if len(sm) < 2 or sm[-1][0] - sm[0][0] < HOUR:
        return None
    rate = (sm[-1][1] - sm[0][1]) / (sm[-1][0] - sm[0][0])
    left = max((t.get('total_wanted') or t.get('total_size', 0)) - t.get('total_done', 0), 0)
    return (left / rate if rate > 0 else float('inf')), max(rate, 0)


def slow_or_stuck(t, now, seen, label, s=DEFAULTS):
    """keep, or look (search for something better) when it's too slow or
    can't finish. Lidarr's albums are left alone."""
    if label == 'lidarr':
        return 'keep', 'downloading', None
    parked = seen.get('parked')
    if parked:
        if t.get('state') != 'Paused':
            seen.pop('parked')          # resumed by hand: judge it afresh
        elif now - parked >= s['slow_recheck_hours'] * HOUR:
            return 'wake', "can't finish, paused: waking it for an hour in case a seeder is back", None
        else:
            return 'keep', (f"paused: can't finish and nothing better; waking it in "
                            f"{hours(parked + s['slow_recheck_hours'] * HOUR - now)}"), None
    race = seen.get('race')
    if race:
        return 'keep', f"racing the {race['protocol']} release {race['title']}", None
    looked = seen.get('looked')
    again = looked is None or now - looked >= s['slow_recheck_hours'] * HOUR
    later = f"; searched {hours(now - looked)} ago, again in {hours(looked + s['slow_recheck_hours'] * HOUR - now)}" if looked else ''
    short = seen.get('short_since')
    if short and now - short >= s['incomplete_hours'] * HOUR:
        why = f"can't finish: under one full copy available for {hours(now - short)}"
        woke = seen.get('woke')
        if woke and now - woke < WAKE:
            return 'keep', why + "; woken for an hour in case a seeder is back", None
        if again:
            return 'look', why, {'why': 'incomplete'}
        return 'park', why + "; nothing better: pausing it", None
    est = time_left(t, seen)
    if not est or seen.get('dl_time', 0) < s['slow_grace_hours'] * HOUR:
        return 'keep', 'downloading', None
    left, rate = est
    if left <= s['slow_hours'] * HOUR:
        return 'keep', 'downloading', None
    why = f"slow: {'no progress' if rate == 0 else f'{hours(left)} to go at {rate / 1024:.0f} KiB/s'}"
    if t.get('progress', 0) >= s['protect_pct'] and left <= s['protect_hours'] * HOUR:
        return 'keep', f"{why}; {t['progress']:.0f}% done, letting it finish", None
    return ('look', why, {'why': 'slow'}) if again else ('keep', why + later, None)


def pick_alternative(releases, h, names, seeds, pack, better=3):
    """The release to use instead, from the app's search results: the first
    (the app ranks them) Usenet release it would accept, else the first
    torrent with `better` times the seeders. Rejections that only say this
    download is already in the queue don't count; this download itself is
    skipped."""
    norm = lambda x: re.sub(r'[^a-z0-9]', '', (x or '').lower())  # noqa: E731
    mine = [norm(n) for n in names if n]

    def is_mine(r):
        t = norm(r.get('title'))
        return (r.get('infoHash') or '').lower() == h.lower() or any(t and (m == t or (len(t) > 15 and m.endswith(t))) for m in mine)

    def rejections(r):
        return [x.get('reason', '') if isinstance(x, dict) else str(x) for x in r.get('rejections') or []]

    now_seeds = max([seeds] + [r.get('seeders') or 0 for r in releases if is_mine(r)])
    ok = [r for r in releases if not is_mine(r) and bool(r.get('fullSeason')) == pack
          and r.get('downloadAllowed', True) and all(x.startswith(QUEUE_ONLY) for x in rejections(r))]
    for r in ok:
        if r.get('protocol') == 'usenet':
            return r
    for r in ok:
        if r.get('protocol') == 'torrent' and (r.get('seeders') or 0) >= max(1, better * now_seeds):
            return r
    return None


def iso_ts(s):
    import calendar
    return calendar.timegm(time.strptime(s[:19], '%Y-%m-%dT%H:%M:%S')) if s else 0


def duplicates(records, imports, key):
    """Queue downloads already made pointless: every episode (key
    'episodeId') or movie ('movieId') in them was imported from another
    download after they were grabbed. imports: history import records.
    Returns one queue record per such download. Downloads being imported
    right now are left alone."""
    groups = {}
    for r in records:
        if r.get('downloadId') and r.get(key):
            groups.setdefault(r['downloadId'].lower(), []).append(r)
    done = {}
    for x in imports:
        if x.get(key):
            done.setdefault(x[key], []).append(((x.get('downloadId') or '').lower(), iso_ts(x.get('date'))))
    out = []
    for dl, recs in groups.items():
        if any(r.get('trackedDownloadState') in ('importing', 'importPending') for r in recs):
            continue
        added = min(iso_ts(r.get('added')) for r in recs)
        if added and all(any(d != dl and ts > added for d, ts in done.get(r[key], [])) for r in recs):
            out.append(recs[0])
    return out


def queue_problem(rec):
    if not rec:
        return ''
    msgs = [m for st in rec.get('statusMessages') or [] for m in [st.get('title')] + (st.get('messages') or []) if m]
    return '; '.join(msgs[:2]) or rec.get('trackedDownloadState', '')


def hours(sec):
    if sec < HOUR:
        return f"{round(sec / 60)} min"
    return f"{sec / HOUR:.1f} h" if sec < 48 * HOUR else f"{sec / 86400:.1f} days"


# ----------------------------------------------------- Deluge and the apps --
class Apps:
    """Sonarr, Radarr and Lidarr: queue, import history, blocklisting."""

    def __init__(self, host, config_dir):
        self.host, self.queues, self.keys = host, {}, {}
        for label, (app, *_rest) in APPS.items():
            path = os.path.join(config_dir, app.lower(), 'config.xml')
            try:
                m = re.search(r'<ApiKey>([^<]+)', open(path).read())
                self.keys[label] = m.group(1) if m else None
            except OSError:
                self.keys[label] = None

    def _call(self, label, path, method='GET', body=None, timeout=60):
        app, port, ver, _ = APPS[label]
        headers = {'X-Api-Key': self.keys[label]}
        if body is not None:
            body, headers['Content-Type'] = json.dumps(body).encode(), 'application/json'
        req = urllib.request.Request(f"http://{self.host}:{port}/api/{ver}/{path}", data=body,
                                     headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
        return json.loads(body) if body else None

    def queue(self, label):
        if not self.keys.get(label):
            return []
        if label not in self.queues:
            self.queues[label] = self._call(label, f'queue?pageSize=5000&{UNKNOWN_ITEMS[label]}=true')['records']
        return self.queues[label]

    def view(self, label, h):
        """What the app knows about download h."""
        if not self.keys.get(label):
            return None
        recs = [r for r in self.queue(label) if (r.get('downloadId') or '').lower() == h.lower()]
        hist = self._call(label, f"history?downloadId={h.upper()}&pageSize=100")
        hist = hist.get('records', []) if isinstance(hist, dict) else hist
        imported = bool({x['eventType'] for x in hist} & APPS[label][3])
        return {'imported': imported, 'queue': recs[0] if recs else None, 'records': recs}

    def blocklist(self, label, rec):
        """Remove from the client and blocklist; the app searches again."""
        self._call(label, f"queue/{rec['id']}?removeFromClient=true&blocklist=true&skipRedownload=false",
                   method='DELETE')

    def drop(self, label, rec, blocklist=False):
        """Remove from the client without the app searching again."""
        self._call(label, f"queue/{rec['id']}?removeFromClient=true&blocklist={str(blocklist).lower()}"
                          "&skipRedownload=true", method='DELETE')

    def releases(self, label, rec, pack):
        """The app's search results for what rec is downloading (nothing grabbed)."""
        if label == 'radarr':
            q = f"release?movieId={rec['movieId']}"
        elif pack:
            q = f"release?seriesId={rec['seriesId']}&seasonNumber={rec['seasonNumber']}"
        else:
            q = f"release?episodeId={rec['episodeId']}"
        return self._call(label, q, timeout=300) or []

    def grab(self, label, rel):
        self._call(label, 'release', 'POST', {'guid': rel['guid'], 'indexerId': rel['indexerId']}, timeout=120)

    def history_since(self, label, ts, event=None):
        """History since ts; event 3 is 'imported from a download' in Sonarr and Radarr."""
        d = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))
        return self._call(label, f"history/since?date={d}" + (f"&eventType={event}" if event else '')) or []

    def rescan_download(self, label, rec):
        """Ask the app to import a finished download's folder again."""
        self._call(label, 'command', 'POST', {'name': SCAN_COMMANDS[label], 'path': rec['outputPath'],
                                              'downloadClientId': rec.get('downloadId'), 'importMode': 'Move'})

    def waiting_titles(self):
        out = set()
        for label in APPS:
            for r in self.queue(label):
                for k in ('title', 'outputPath'):
                    if r.get(k):
                        out.add(os.path.basename(r[k].replace('\\', '/').rstrip('/')).lower())
        return out


FIELDS = ['name', 'label', 'state', 'progress', 'time_added', 'completed_time', 'ratio', 'num_seeds',
          'total_seeds', 'total_done', 'total_size', 'files', 'file_priorities', 'total_wanted',
          'distributed_copies', 'num_peers']


def newest_mtime(path):
    newest = os.lstat(path).st_mtime
    for dirpath, dirs, files in os.walk(path):
        for n in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(dirpath, n)).st_mtime)
            except OSError:
                pass
    return newest


OBFUSCATED_MIN = 50 * 1024 * 1024    # smaller extensionless files are never the video
SCAN_COMMANDS = {'tv-sonarr': 'DownloadedEpisodesScan', 'radarr': 'DownloadedMoviesScan',
                 'lidarr': 'DownloadedAlbumsScan'}


def video_kind(path):
    """The video container in a file's first bytes, or None."""
    try:
        with open(path, 'rb') as f:
            head = f.read(16)
    except OSError:
        return None
    if head[:4] == b'\x1a\x45\xdf\xa3':
        return 'mkv'
    if head[4:8] == b'ftyp':
        return 'mp4'
    if head[:4] == b'RIFF' and head[8:11] == b'AVI':
        return 'avi'
    if head[:1] == b'\x47' and len(head) >= 1:
        try:
            with open(path, 'rb') as f:
                f.seek(188)
                if f.read(1) == b'\x47':
                    return 'ts'
        except OSError:
            pass
    return None


def local_path(app_path, completed):
    """An app's download path (/data/completed/...) as this container sees it."""
    p = (app_path or '').replace('\\', '/')
    i = p.find('/completed/')
    return os.path.join(completed, p[i + len('/completed/'):]) if i >= 0 else None


def obfuscated(path):
    """Big files with no video extension whose bytes say they're video, as
    (file, new name): NZB posts often hide the name. The new name is the
    download folder's, which is the release name."""
    if not path or not os.path.exists(path):
        return []
    if os.path.isfile(path):
        cands, base = [path], os.path.basename(path)
    else:
        cands, base = [], os.path.basename(path.rstrip('/'))
        for root, _dirs, names in os.walk(path):
            cands += [os.path.join(root, n) for n in names]
    out = []
    for f in cands:
        if ext(f) in VIDEO | AUDIO | SUBTITLE | ARCHIVE:
            continue
        try:
            if os.path.getsize(f) < OBFUSCATED_MIN:
                continue
        except OSError:
            continue
        kind = video_kind(f)
        if kind:
            out.append((f, kind))
    if len(out) == 1:
        f, kind = out[0]
        return [(f, os.path.join(os.path.dirname(f), f"{base}.{kind}"))]
    return [(f, f"{f}.{kind}") for f, kind in out]


def leftovers(completed, owned, waiting, now, after):
    """Folders/files in completed/ that nothing owns and nothing waits for."""
    out = []
    for parent in [completed] + [os.path.join(completed, d) for d in CATEGORY_DIRS]:
        if not os.path.isdir(parent):
            continue
        for name in os.listdir(parent):
            path = os.path.join(parent, name)
            if (parent == completed and name in CATEGORY_DIRS) or name.startswith('.'):
                continue
            if name.lower() in owned or name.lower() in waiting:
                continue
            age = now - newest_mtime(path)
            if age >= after:
                out.append((path, age))
    return out


# ------------------------------------------------------------- the manager --
class Manager:
    def __init__(self, config_dir, preview=False):
        self.file = os.path.join(config_dir, 'downloads.json')
        self.preview = preview
        self.deluge_host = os.environ.get('DELUGE_HOST', '')
        self.deluge_port = int(os.environ.get('DELUGE_PORT', '58846'))
        self.deluge_auth = os.environ.get('DELUGE_AUTH', '/import/deluge/auth')
        self.arr_host = os.environ.get('ARR_HOST', self.deluge_host)
        self.arr_configs = os.environ.get('ARR_CONFIGS', '/import/arr')
        self.completed = os.environ.get('DOWNLOADS_COMPLETED', '/downloads/completed')
        self.lock = threading.Lock()

    # -- stored data: settings, memory of each download, what was done
    def load(self):
        try:
            with open(self.file) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data.setdefault('settings', {})
        data['settings'] = {**DEFAULTS, **data['settings']}
        data.setdefault('seen', {})
        data.setdefault('events', [])
        return data

    def save(self, data):
        tmp = self.file + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.file)

    def set_up(self):
        """'' if Deluge can be reached in principle, else what's missing."""
        if not self.deluge_host:
            return "DELUGE_HOST isn't set for the app"
        if not os.path.isfile(self.deluge_auth):
            return f"Deluge's auth file isn't mounted at {self.deluge_auth}"
        return ''

    def save_settings(self, new):
        with self.lock:
            data = self.load()
            s = dict(data['settings'])
            if 'on' in new:
                s['on'] = bool(new['on'])
            for k, (lo, hi) in LIMITS.items():
                if k in new and new[k] not in (None, ''):
                    try:
                        v = float(new[k])
                    except (TypeError, ValueError):
                        raise ValueError(f"{k.replace('_', ' ')} must be a number")
                    if not lo <= v <= hi:
                        raise ValueError(f"{k.replace('_', ' ')} must be between {lo:g} and {hi:g}")
                    s[k] = v
            data['settings'] = s
            self.save(data)
            return s

    def view(self):
        data = self.load()
        return {'settings': data['settings'], 'limits': LIMITS, 'preview': self.preview,
                'acting': data['settings']['on'] and not self.preview, 'problem': self.set_up(),
                'last_pass': data.get('last_pass'), 'last_error': data.get('last_error'),
                'now': data.get('now', []), 'events': data['events'][-400:]}

    # -- one pass
    def run(self):
        if not self.lock.acquire(blocking=False):
            raise ValueError('A downloads check is already running')
        try:
            data = self.load()
            try:
                self._pass(data)
                data['last_error'] = None
            except Exception as e:  # noqa: BLE001 - shown on the page, tried again next pass
                data['last_error'] = f"{type(e).__name__}: {e}"
            data['last_pass'] = time.time()
            del data['events'][:-1000]
            self.save(data)
            return {'last_error': data['last_error'], 'now': data.get('now', [])}
        finally:
            self.lock.release()

    def _deluge(self):
        from deluge_client import DelugeRPCClient
        with open(self.deluge_auth) as f:
            user, pw = f.readline().strip().split(':')[:2]
        c = DelugeRPCClient(self.deluge_host, self.deluge_port, user, pw, decode_utf8=True)
        c.connect()
        return c

    def _pass(self, data):
        problem = self.set_up()
        if problem:
            raise RuntimeError(problem)
        s, seen, now = data['settings'], data['seen'], time.time()
        act = s['on'] and not self.preview
        c, apps = self._deluge(), Apps(self.arr_host, self.arr_configs)
        torrents = c.call('core.get_torrents_status', {}, FIELDS)

        decisions, current = [], []
        for h, t in torrents.items():
            t['hash'] = h
            label = t.get('label') or ''
            view = apps.view(label, h) if label in APPS else None
            mem = seen.setdefault(h, {})
            settled = self._settle_race(apps, h, t, view, mem, now) if mem.get('race') and view else None
            if settled:
                s_action, s_reason, s_extra = settled
                decisions.append((h, s_action, s_reason, t, view, s_extra))
            action, reason, extra = decide(t, now, mem, view, s)
            decisions.append((h, action, reason, t, view, extra))
            current.append({'name': t['name'], 'app': APPS.get(label, ('',))[0], 'progress': round(t['progress'], 1),
                            'size': t.get('total_size', 0), 'action': action, 'reason': reason})

        # Queued downloads whose episodes/movie another download already brought in
        dup_ids = set()
        for label, key in (('tv-sonarr', 'episodeId'), ('radarr', 'movieId')):
            recs = apps.queue(label)
            oldest = min([iso_ts(r.get('added')) for r in recs if r.get('added')] or [0])
            if not oldest:
                continue
            imports = [x for x in apps.history_since(label, max(oldest, now - 30 * 86400), 3)
                       if x.get('eventType') in APPS[label][3]]
            for rec in duplicates(recs, imports, key):
                dl = rec['downloadId'].lower()
                dup_ids.add(dl)
                decisions.append((f"queue:{label}:{dl}", 'duplicate',
                                  'already imported from another download',
                                  {'name': rec.get('title', '?'), 'label': label, 'client': rec.get('downloadClient')},
                                  {'queue': rec}, None))
        if dup_ids:     # their own decisions this pass would act on something gone
            decisions = [d for d in decisions if d[0].lower() not in dup_ids or d[1] == 'duplicate']

        # Downloads from other clients (NZBGet) that an app can't import
        live = set()
        for label in APPS:
            for rec in apps.queue(label):
                key = f"queue:{label}:{rec.get('downloadId') or rec['id']}"
                live.add(key)
                if ((rec.get('downloadClient') or '').lower() == 'deluge' or (rec.get('downloadId') or '').lower() in torrents
                        or (rec.get('downloadId') or '').lower() in dup_ids):
                    continue
                state = rec.get('trackedDownloadState')
                stuck = state in ('importBlocked', 'importFailed', 'failedPending') or (
                    state == 'importPending' and rec.get('trackedDownloadStatus') == 'warning')
                if not stuck:
                    seen.pop(key, None)     # queued, downloading or importing: the clock only runs while stuck
                    continue
                since = seen.setdefault(key, {}).setdefault('since', now)
                if seen[key].get('reported') != 'deobfuscate' and rec.get('outputPath'):
                    renames = obfuscated(local_path(rec['outputPath'], self.completed))
                    if renames:
                        decisions.append((key, 'deobfuscate', 'the video had no file extension: renamed '
                                          + ', '.join(f"{os.path.basename(a)} to {os.path.basename(b)}"
                                                      for a, b in renames) + ' and asked for an import',
                                          {'name': rec.get('title', '?'), 'label': label,
                                           'client': rec.get('downloadClient')}, {'queue': rec}, renames))
                        continue
                if now - since >= s['not_imported_hours'] * HOUR:
                    why = queue_problem(rec)
                    decisions.append((key, 'give_up', f"not imported for {hours(now - since)}{': ' + why if why else ''}",
                                      {'name': rec.get('title', '?'), 'label': label, 'client': rec.get('downloadClient')},
                                      {'queue': rec}, None))
        for k in list(seen):
            if (k.startswith('queue:') and k not in live) or (not k.startswith(('queue:', 'leftover:')) and k not in torrents):
                del seen[k]

        owned = {t['name'].lower() for t in torrents.values()}
        found = set()
        if os.path.isdir(self.completed):
            for path, age in leftovers(self.completed, owned, apps.waiting_titles(), now, s['leftover_hours'] * HOUR):
                rel = os.path.relpath(path, self.completed)
                found.add(f"leftover:{rel}")
                decisions.append((f"leftover:{rel}", 'delete_leftover',
                                  f"nothing owns or waits for it; untouched {hours(age)}",
                                  {'name': rel, 'path': path}, None, None))
        for k in [k for k in seen if k.startswith('leftover:') and k not in found]:
            del seen[k]

        looks = 0
        for key, action, reason, t, view, extra in decisions:
            if action == 'keep':
                continue
            label = t.get('label') or ''
            event = {'ts': now, 'action': action, 'name': t['name'], 'reason': reason, 'acted': act,
                     'app': APPS.get(label, ('',))[0] or t.get('client') or ''}
            mem = seen.setdefault(key, {})
            if action == 'look':
                if looks >= MAX_LOOKS:
                    continue    # the rest wait for the next pass
                looks += 1
                mem['looked'] = now
                try:
                    event.update(self._look(c, apps, t, view, extra['why'], reason, act, mem, s, now))
                except Exception as e:  # noqa: BLE001
                    event['error'] = f"{type(e).__name__}: {e}"
                if event['action'] == 'park' and 'error' not in event:
                    if mem.get('told_park'):
                        continue    # paused again after a wake: already said so
                    mem['told_park'] = True
                data['events'].append(event)
                continue
            if action in ('park', 'wake'):
                if act:
                    try:
                        if action == 'park':
                            self._park(c, t, mem, now)
                        else:
                            c.call('core.resume_torrents', [t['hash']])
                            c.call('core.queue_top', [t['hash']])
                            mem.pop('parked', None)
                            mem['woke'] = now
                    except Exception as e:  # noqa: BLE001
                        event['error'] = f"{type(e).__name__}: {e}"
                if 'error' in event or not mem.get(f"told_{action}"):
                    mem[f"told_{action}"] = True    # every 12 hours would only be noise
                    data['events'].append(event)
                continue
            if not act and mem.get('reported') == action:
                continue    # report-only: note each decision once, not every pass
            try:
                if act:
                    self._do(c, apps, action, t, view, extra)
                mem['reported'] = action
            except Exception as e:  # noqa: BLE001
                event['error'] = f"{type(e).__name__}: {e}"
            if action == 'race_over':
                mem.pop('race', None)
                if action == 'race_over':
                    mem['looked'] = now
            data['events'].append(event)
        data['now'] = sorted(current, key=lambda x: (x['action'] == 'keep', x['name'].lower()))

    def _look(self, c, apps, t, view, why, reason, act, mem, s, now):
        """Search the app for a better release than slow or stuck torrent t;
        race it (slow) or replace it (can't finish). Returns event fields."""
        label, recs = t['label'], (view or {}).get('records') or []
        later = f"; looking again in {hours(s['slow_recheck_hours'] * HOUR)}"
        if not recs:
            return {'action': 'slow', 'reason': f"{reason}; its app has no queue entry for it{later}"}
        mem.pop('woke', None)
        pack = label == 'tv-sonarr' and len({r.get('episodeId') for r in recs}) > 1
        rel = pick_alternative(apps.releases(label, recs[0], pack), t['hash'], [t['name'], recs[0].get('title')],
                               max(t.get('total_seeds', 0), t.get('num_seeds', 0)), pack, s['better_seeders'])
        if not rel and why == 'incomplete':
            if act:
                self._park(c, t, mem, now)
            return {'action': 'park', 'reason': f"{reason}; nothing better found, so paused; waking it every "
                                                f"{hours(s['slow_recheck_hours'] * HOUR)} for an hour"}
        if not rel:
            return {'action': 'slow', 'reason': f"{reason}; nothing better found{later}"}
        what = f"{rel['protocol']} release {rel['title']}" + (
            f" ({rel.get('seeders')} seeders)" if rel.get('protocol') == 'torrent' else '')
        if why == 'incomplete':
            if act:
                apps.grab(label, rel)
                apps.drop(label, recs[0], blocklist=True)
            return {'action': 'replace', 'reason': f"{reason}; replaced with the {what}"}
        if act:
            apps.grab(label, rel)
            key = 'movieId' if label == 'radarr' else 'episodeId'
            mem['race'] = {'since': now, 'title': rel['title'], 'protocol': rel['protocol'],
                           'items': sorted({r[key] for r in recs if r.get(key)})}
        return {'action': 'race', 'reason': f"{reason}; racing the {what} against it"}

    @staticmethod
    def _park(c, t, mem, now):
        c.call('core.pause_torrents', [t['hash']])
        mem['parked'] = now
        mem.pop('woke', None)

    def _settle_race(self, apps, h, t, view, mem, now):
        """A slow torrent racing another release. Whichever imports first, the
        other is removed as a duplicate; here only: this one finished, or the
        other release failed or went."""
        race, label = mem['race'], t.get('label')
        if view.get('imported'):
            mem.pop('race', None)
            return None
        key = 'movieId' if label == 'radarr' else 'episodeId'
        alt_ids = {(r.get('downloadId') or '').lower() for r in apps.history_since(label, race['since'] - 300)
                   if r.get('eventType') == 'grabbed' and r.get(key) in race['items']} - {h.lower(), ''}
        if not any((r.get('downloadId') or '').lower() in alt_ids for r in apps.queue(label)) \
                and now - race['since'] > HOUR:
            return 'race_over', f"the {race['protocol']} release {race['title']} failed or went; this one carries on", None
        return None

    def _do(self, c, apps, action, t, view, extra):
        if action == 'skip_files':
            prios = list(t.get('file_priorities') or [1] * len(t['files']))
            for i in extra:
                prios[i] = 0
            c.call('core.set_torrent_options', [t['hash']], {'file_priorities': prios})
        elif action == 'remove':
            c.call('core.remove_torrent', t['hash'], True)
        elif action == 'give_up':
            if view and view.get('queue'):
                apps.blocklist(t['label'], view['queue'])
            elif t.get('hash'):
                c.call('core.remove_torrent', t['hash'], True)
        elif action == 'duplicate':
            apps.drop(t['label'], view['queue'])
        elif action == 'deobfuscate':
            for old, new in extra:
                if not os.path.exists(new):
                    os.rename(old, new)
            apps.rescan_download(t['label'], view['queue'])
        elif action == 'delete_leftover':
            p = t['path']
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
