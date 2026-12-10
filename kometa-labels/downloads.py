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
}
LIMITS = {"no_list_hours": (0.25, 72), "stall_hours": (0.5, 240), "seed_hours": (0, 720),
          "seed_ratio": (0, 10), "not_imported_hours": (1, 720), "leftover_hours": (1, 720)}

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
        return 'keep', 'downloading', None

    finished = t.get('completed_time') or seen.setdefault('finished', now)
    if app_view['imported']:
        if now - finished >= s['seed_hours'] * HOUR or t.get('ratio', 0) >= s['seed_ratio']:
            return 'remove', f"imported; seeded {hours(now - finished)} (ratio {max(t.get('ratio', 0), 0):.2f})", None
        return 'keep', 'imported, seeding', None
    if now - finished >= s['not_imported_hours'] * HOUR:
        why = queue_problem(app_view.get('queue'))
        return 'give_up', f"not imported {hours(now - finished)} after finishing{': ' + why if why else ''}", None
    return 'keep', 'finished, waiting for import', None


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

    def _call(self, label, path, method='GET'):
        app, port, ver, _ = APPS[label]
        req = urllib.request.Request(f"http://{self.host}:{port}/api/{ver}/{path}",
                                     headers={'X-Api-Key': self.keys[label]}, method=method)
        with urllib.request.urlopen(req, timeout=60) as r:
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
        rec = next((r for r in self.queue(label) if (r.get('downloadId') or '').lower() == h.lower()), None)
        hist = self._call(label, f"history?downloadId={h.upper()}&pageSize=100")
        hist = hist.get('records', []) if isinstance(hist, dict) else hist
        imported = bool({x['eventType'] for x in hist} & APPS[label][3])
        return {'imported': imported, 'queue': rec}

    def blocklist(self, label, rec):
        """Remove from the client and blocklist; the app searches again."""
        self._call(label, f"queue/{rec['id']}?removeFromClient=true&blocklist=true&skipRedownload=false",
                   method='DELETE')

    def waiting_titles(self):
        out = set()
        for label in APPS:
            for r in self.queue(label):
                for k in ('title', 'outputPath'):
                    if r.get(k):
                        out.add(os.path.basename(r[k].replace('\\', '/').rstrip('/')).lower())
        return out


FIELDS = ['name', 'label', 'state', 'progress', 'time_added', 'completed_time', 'ratio', 'num_seeds',
          'total_seeds', 'total_done', 'total_size', 'files', 'file_priorities']


def newest_mtime(path):
    newest = os.lstat(path).st_mtime
    for dirpath, dirs, files in os.walk(path):
        for n in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(dirpath, n)).st_mtime)
            except OSError:
                pass
    return newest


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
            action, reason, extra = decide(t, now, seen.setdefault(h, {}), view, s)
            decisions.append((h, action, reason, t, view, extra))
            current.append({'name': t['name'], 'app': APPS.get(label, ('',))[0], 'progress': round(t['progress'], 1),
                            'size': t.get('total_size', 0), 'action': action, 'reason': reason})

        # Downloads from other clients (NZBGet) that an app can't import
        live = set()
        for label in APPS:
            for rec in apps.queue(label):
                key = f"queue:{label}:{rec.get('downloadId') or rec['id']}"
                live.add(key)
                if (rec.get('downloadClient') or '').lower() == 'deluge' or (rec.get('downloadId') or '').lower() in torrents:
                    continue
                if rec.get('trackedDownloadState') not in ('importBlocked', 'importFailed', 'failedPending'):
                    continue
                since = seen.setdefault(key, {}).setdefault('since', now)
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

        for key, action, reason, t, view, extra in decisions:
            if action == 'keep':
                continue
            label = t.get('label') or ''
            event = {'ts': now, 'action': action, 'name': t['name'], 'reason': reason, 'acted': act,
                     'app': APPS.get(label, ('',))[0] or t.get('client') or ''}
            mem = seen.setdefault(key, {})
            if not act and mem.get('reported') == action:
                continue    # report-only: note each decision once, not every pass
            try:
                if act:
                    self._do(c, apps, action, t, view, extra)
                mem['reported'] = action
            except Exception as e:  # noqa: BLE001
                event['error'] = f"{type(e).__name__}: {e}"
            data['events'].append(event)
        data['now'] = sorted(current, key=lambda x: (x['action'] == 'keep', x['name'].lower()))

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
        elif action == 'delete_leftover':
            p = t['path']
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
