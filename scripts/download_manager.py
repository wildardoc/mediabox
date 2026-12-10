#!/usr/bin/env python3
"""
Keep the downloads folder nearly empty and the download slots free.

Deluge holds the downloads; its labels (tv-sonarr, radarr, lidarr) say which
app grabbed each one. Every pass this script looks at every torrent and at the
leftover folders in downloads/completed, and decides:

  junk       no usable video (audio for Lidarr) in it: an .exe, an .iso, only
             archives. Removed and blocklisted in its app, which searches again.
  skip files a good release with extras (samples, programs, disc images):
             those files are set to "don't download".
  stalled    no file list after an hour, or no progress and no seeds for six
             hours while downloading: removed and blocklisted, the app
             searches again.
  done       imported by its app: seeded for up to an hour or a 1.0 ratio,
             then removed with its files.
  not imported  finished but its app hasn't imported it after 12 hours:
             removed and blocklisted (the app's queue says why).
  leftover   a folder in downloads/completed that no torrent owns and no app
             is waiting on, untouched for a day: deleted.

Blocklisting goes through the app's own queue (remove from client +
blocklist), so it won't grab the same release again. Something no app knows
about is just removed.

Nothing changes unless --act is given; without it every decision is only
reported (and logged by `tick`).

    download_manager.py report          # one pass, print what it would do
    download_manager.py tick [--act]    # one pass for cron; logs decisions
"""

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from env_config import get_env_value  # noqa: E402

STATE_FILE = os.path.join(HERE, 'download_manager_state.json')
LOG_FILE = os.path.join(HERE, 'logs', 'download-manager.log')
LOCK_FILE = os.path.join(HERE, '.download_manager.lock')

HOUR = 3600
NO_METADATA_AFTER = 1 * HOUR
STALL_AFTER = 6 * HOUR
SEED_FOR = 1 * HOUR
SEED_RATIO = 1.0
NOT_IMPORTED_AFTER = 12 * HOUR
LEFTOVER_AFTER = 24 * HOUR

VIDEO = {'mkv', 'mp4', 'm4v', 'avi', 'ts', 'm2ts', 'mov', 'wmv', 'mpg', 'mpeg', 'webm', 'vob', 'ogm'}
AUDIO = {'flac', 'mp3', 'm4a', 'm4b', 'aac', 'ogg', 'opus', 'wav', 'alac', 'ape', 'wv', 'dsf', 'dff', 'aiff', 'wma'}
ARCHIVE = {'rar', 'zip', '7z', 'tar', 'gz'}
UNWANTED = {'exe', 'msi', 'scr', 'com', 'bat', 'cmd', 'lnk', 'pif', 'vbs', 'js', 'jar', 'ps1', 'apk',
            'iso', 'img', 'dmg', 'bin', 'url', 'htm', 'html'}
SAMPLE = re.compile(r'(^|[\W_])(sample|trailer)([\W_]|$)', re.I)

# label -> (app, port, API version, events that mean "imported")
APPS = {
    'tv-sonarr': ('sonarr', 8989, 'v3', {'downloadFolderImported'}),
    'radarr': ('radarr', 7878, 'v3', {'downloadFolderImported'}),
    'lidarr': ('lidarr', 8686, 'v1', {'downloadImported', 'trackFileImported'}),
}


# ------------------------------------------------------------- decisions --
def ext(path):
    return path.rsplit('.', 1)[-1].lower() if '.' in os.path.basename(path) else ''


def is_media(path, label):
    wanted = AUDIO if label == 'lidarr' else VIDEO
    return ext(path) in wanted and not (label != 'lidarr' and SAMPLE.search(os.path.basename(path)))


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


def junk_reason(files, label):
    """Why a release with this file list can't be used, or None if it can."""
    if not files:
        return None
    media = sum(f['size'] for f in files if is_media(f['path'], label))
    if media:
        bad = sum(f['size'] for f in files if ext(f['path']) in UNWANTED)
        return f"mostly {biggest_ext(files)} files, little real media" if bad > media else None
    kind = 'audio' if label == 'lidarr' else 'video'
    if any(ext(f['path']) in ARCHIVE for f in files):
        return f"no {kind}, only archives the apps can't unpack"
    return f"no {kind} in it (mostly .{biggest_ext(files)})"


def biggest_ext(files):
    return ext(max(files, key=lambda f: f['size'])['path']) or 'unknown'


def decide(t, now, seen, app_view):
    """Decide what to do with one torrent.

    t:        Deluge status dict (plus 'hash')
    seen:     this script's memory of the torrent (updated in place)
    app_view: {'known': bool, 'imported': bool, 'queue': queue record or None}
              or None when the torrent has no app label
    Returns (action, reason, extra): action is one of
    keep, skip_files, give_up, remove.
    """
    files = t.get('files') or []
    label = t.get('label') or ''
    done = t.get('progress', 0) >= 100

    seen.setdefault('first_seen', now)
    if app_view is None:
        return 'keep', 'no app label: not managed', None

    if not done:
        reason = junk_reason(files, label)
        if reason:
            return 'give_up', f'junk: {reason}', None

        # The stall clock only runs while Deluge is actually trying to download
        # (not while it waits in the queue for a slot), and restarts on progress.
        total_done = t.get('total_done', 0)
        if t.get('state') != 'Downloading' or total_done != seen.get('done_bytes') or 'since' not in seen:
            seen['done_bytes'], seen['since'] = total_done, now
        waited = now - seen['since']
        if not files and waited >= NO_METADATA_AFTER:
            return 'give_up', f"stalled: no file list after {hours(waited)} of trying", None
        if waited >= STALL_AFTER and t.get('num_seeds', 0) == 0:
            return 'give_up', f"stalled: no progress and no seeds for {hours(waited)}", None

        skip = [i for i in unwanted_files(files, label)
                if (t.get('file_priorities') or [1] * (i + 1))[i] != 0]
        if skip:
            return 'skip_files', f"don't download {len(skip)} extra file(s)", skip
        return 'keep', 'downloading', None

    finished = t.get('completed_time') or seen.setdefault('finished', now)
    if app_view['imported']:
        if now - finished >= SEED_FOR or t.get('ratio', 0) >= SEED_RATIO:
            return 'remove', f"imported; seeded {hours(now - finished)}, ratio {t.get('ratio', 0):.2f}", None
        return 'keep', 'imported, seeding a little', None
    if now - finished >= NOT_IMPORTED_AFTER:
        why = queue_problem(app_view.get('queue'))
        return 'give_up', f"not imported {hours(now - finished)} after finishing{': ' + why if why else ''}", None
    return 'keep', 'finished, waiting for import', None


def queue_problem(rec):
    if not rec:
        return ''
    msgs = [m for s in rec.get('statusMessages') or [] for m in [s.get('title')] + (s.get('messages') or []) if m]
    return '; '.join(msgs[:2]) or rec.get('trackedDownloadState', '')


def hours(sec):
    return f"{sec / HOUR:.1f}h" if sec < 48 * HOUR else f"{sec / 86400:.1f}d"


# ------------------------------------------------------------ the outside --
class Apps:
    """Sonarr/Radarr/Lidarr: queue, import history, blocklisting."""

    def __init__(self, host):
        self.host, self.queues, self.keys = host, {}, {}
        for label, (app, port, ver, _) in APPS.items():
            m = re.search(r'<ApiKey>([^<]+)', open(os.path.join(ROOT, app, 'config.xml')).read())
            self.keys[label] = m.group(1)

    def _call(self, label, path, method='GET'):
        app, port, ver, _ = APPS[label]
        req = urllib.request.Request(f"http://{self.host}:{port}/api/{ver}/{path}",
                                     headers={'X-Api-Key': self.keys[label]}, method=method)
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
        return json.loads(body) if body else None

    def queue(self, label):
        if label not in self.queues:
            unknown = {'tv-sonarr': 'includeUnknownSeriesItems', 'radarr': 'includeUnknownMovieItems',
                       'lidarr': 'includeUnknownArtistItems'}[label]
            recs = self._call(label, f'queue?pageSize=5000&{unknown}=true')['records']
            self.queues[label] = recs
        return self.queues[label]

    def view(self, label, h):
        """What the app knows about download h."""
        if label not in APPS:
            return None
        rec = next((r for r in self.queue(label) if (r.get('downloadId') or '').lower() == h.lower()), None)
        hist = self._call(label, f"history?downloadId={h.upper()}&pageSize=100")
        hist = hist.get('records', []) if isinstance(hist, dict) else hist
        events = {x['eventType'] for x in hist}
        imported = bool(events & APPS[label][3])
        return {'known': bool(rec or events), 'imported': imported, 'queue': rec}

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
                        out.add(os.path.basename(r[k].rstrip('/')).lower())
        return out


def deluge():
    from deluge_client import DelugeRPCClient
    with open(os.path.join(ROOT, 'delugevpn', 'config', 'auth')) as f:
        user, pw = f.readline().strip().split(':')[:2]
    c = DelugeRPCClient(get_env_value('IP_ADDRESS', '127.0.0.1'), 58846, user, pw, decode_utf8=True)
    c.connect()
    return c


FIELDS = ['name', 'label', 'state', 'progress', 'time_added', 'completed_time', 'ratio', 'num_seeds',
          'total_seeds', 'total_done', 'total_size', 'files', 'file_priorities', 'save_path']


def leftovers(completed, owned, waiting, now):
    """Folders/files in completed/ that nothing owns and nothing waits for."""
    out = []
    for parent in [completed] + [os.path.join(completed, d) for d in ('Movies', 'Series', 'Music', 'Books')]:
        if not os.path.isdir(parent):
            continue
        for name in os.listdir(parent):
            path = os.path.join(parent, name)
            if parent == completed and name in ('Movies', 'Series', 'Music', 'Books'):
                continue
            if name.lower() in owned or name.lower() in waiting or name.startswith('.'):
                continue
            age = now - newest_mtime(path)
            if age >= LEFTOVER_AFTER:
                out.append((path, age))
    return out


def newest_mtime(path):
    newest = os.lstat(path).st_mtime
    for dirpath, dirs, files in os.walk(path):
        for n in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(dirpath, n)).st_mtime)
            except OSError:
                pass
    return newest


# ------------------------------------------------------------------- pass --
def one_pass(act, log):
    now = time.time()
    state = load_state()
    c, apps = deluge(), Apps(get_env_value('IP_ADDRESS', '127.0.0.1'))
    torrents = c.call('core.get_torrents_status', {}, FIELDS)
    decisions = []
    for h, t in torrents.items():
        t['hash'] = h
        label = t.get('label') or ''
        view = apps.view(label, h) if label in APPS else None
        action, reason, extra = decide(t, now, state.setdefault(h, {}), view)
        decisions.append((action, reason, t, view, extra))
    for h in list(state):
        if not h.startswith('queue:') and h not in torrents:
            del state[h]

    # Downloads from other clients (NZBGet) that an app can't import
    for label in APPS:
        for rec in apps.queue(label):
            if (rec.get('downloadClient') or '').lower() == 'deluge' or (rec.get('downloadId') or '').lower() in torrents:
                continue
            if rec.get('trackedDownloadState') not in ('importBlocked', 'importFailed', 'failedPending'):
                continue
            key = f"queue:{label}:{rec.get('downloadId') or rec['id']}"
            since = state.setdefault(key, {}).setdefault('since', now)
            if now - since >= NOT_IMPORTED_AFTER:
                why = queue_problem(rec)
                decisions.append(('give_up', f"{rec.get('downloadClient', 'other client')}: not imported for "
                                  f"{hours(now - since)}{': ' + why if why else ''}",
                                  {'name': rec.get('title', '?'), 'label': label}, {'queue': rec}, None))
    live = {f"queue:{lb}:{r.get('downloadId') or r['id']}" for lb in APPS for r in apps.queue(lb)}
    for k in [k for k in state if k.startswith('queue:') and k not in live]:
        del state[k]

    completed = os.path.join(get_env_value('DLDIR', os.path.join(ROOT, 'downloads')), 'completed')
    owned = {t['name'].lower() for t in torrents.values()}
    for path, age in leftovers(completed, owned, apps.waiting_titles(), now):
        decisions.append(('delete_leftover', f"nothing owns or waits for it; untouched {hours(age)}",
                          {'name': os.path.relpath(path, completed), 'path': path}, None, None))

    for action, reason, t, view, extra in decisions:
        if action == 'keep':
            continue
        line = f"{'' if act else '[would] '}{action}: {t['name']} ({t.get('label', '') or 'leftover'}): {reason}"
        try:
            if act:
                do(c, apps, action, t, view, extra)
            log(line)
        except Exception as e:
            log(f"FAILED {line}: {type(e).__name__}: {e}")
    save_state(state)
    return decisions


def do(c, apps, action, t, view, extra):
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
        else:
            c.call('core.remove_torrent', t['hash'], True)
    elif action == 'delete_leftover':
        p = t['path']
        shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('command', choices=['report', 'tick'])
    ap.add_argument('--act', action='store_true', help='actually do it (default: only report)')
    args = ap.parse_args()

    lock = open(LOCK_FILE, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return

    if args.command == 'tick':
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        logging.basicConfig(filename=LOG_FILE, level=logging.INFO, format='%(asctime)s %(message)s')
        logging.getLogger('deluge_client').setLevel(logging.WARNING)
        try:
            one_pass(args.act, logging.info)
        except Exception as e:
            logging.error(f"pass failed: {type(e).__name__}: {e}")
        return

    decisions = one_pass(args.act, lambda s: None)
    order = ['give_up', 'remove', 'skip_files', 'delete_leftover', 'keep']
    for action, reason, t, view, extra in sorted(decisions, key=lambda d: order.index(d[0])):
        label = t.get('label', '') or '-'
        pct = f"{t['progress']:5.1f}%" if 'progress' in t else '      '
        print(f"{action:15} {label:9} {pct} {t['name'][:58]:58} {reason}")
    if not args.act:
        print("\n(report only: nothing was changed)")


if __name__ == '__main__':
    main()
