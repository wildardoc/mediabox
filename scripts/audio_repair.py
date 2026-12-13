#!/usr/bin/env python3
"""
Re-download library files whose surround audio was flattened to stereo.

Before the fix in media_update.py (Nov 2026), conversions encoded the
kept surround track as a plain stereo downmix (still titled "5.1/7.1
Surround"). Damaged files show up as MP4s with two or more audio tracks
that are all stereo. The dialogue-boosted stereo track in them is fine,
so they stay watchable while this works through them a batch at a time.

  scan     Find damaged files and record them in the state file
  run      Nightly: check earlier batches, then start a new one
  status   Show progress

Each nightly batch:
  1. Picks damaged items, most-watched shows/movies first (Tautulli plays),
     a whole TV season at a time, up to --max-items / --max-gb
  2. Asks Sonarr/Radarr for releases; items with no usable release are
     skipped (retried after --retry-days) and never touched
  3. Moves the damaged file into a hidden hold folder on the same dataset
     (an instant rename; Plex ignores it), rescans, and searches, so the
     *arr downloads a replacement that import.sh converts with the fixed code.
     The held file looks deleted to Sonarr/Radarr, which then unmonitor it;
     it's monitored again before the search, and again once replaced or
     restored: a repair never changes what's wanted.
On later runs, held files are deleted once a replacement MP4 is in place,
or moved back if nothing arrived within --hold-days.

Sonarr/Radarr/Tautulli API keys are read from their config files under
the mediabox directory; IP_ADDRESS comes from .env.
"""

import argparse
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime

from env_config import get_env_value
import transcode_queue

MEDIABOX_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.path.join(MEDIABOX_DIR, 'scripts', 'audio_repair_state.json')
HOLD_DIRNAME = '.audio-repair-hold'
CACHE_FILENAME = '.mediabox_cache.json'
MAX_ATTEMPTS = 3

# kind -> (host library dir env key, path inside the *arr container, app)
LIBRARIES = {
    'tv': ('TVDIR', '/tv', 'sonarr'),
    'movie': ('MOVIEDIR', '/movies', 'radarr'),
}


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {'items': {}}


def save_state(state):
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------

def audio_channels(path):
    """Channel count of each audio stream, or None if ffprobe fails."""
    try:
        out = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'a',
             '-show_entries', 'stream=channels', '-of', 'csv=p=0', path],
            capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [int(c) for c in re.findall(r'\d+', out)]


def is_damaged(channels):
    return bool(channels) and len(channels) >= 2 and max(channels) <= 2


def cached_surround(directory):
    """file name -> has_surround_track from media_update's per-directory cache."""
    try:
        with open(os.path.join(directory, CACHE_FILENAME)) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    files = data.get('files', data) if isinstance(data, dict) else {}
    return {v['file_name']: bool(v.get('has_surround_track'))
            for v in files.values() if isinstance(v, dict) and v.get('file_name')}


def library_dir(kind):
    return get_env_value(LIBRARIES[kind][0])


# --------------------------------------------------------------------------
# APIs
# --------------------------------------------------------------------------

class Arr:
    def __init__(self, app, host):
        root = ET.parse(os.path.join(MEDIABOX_DIR, app, 'config.xml')).getroot()
        self.app = app
        self.key = root.findtext('ApiKey')
        self.base = f"http://{host}:{root.findtext('Port')}/api/v3"

    def call(self, method, path, body=None, timeout=120, **query):
        url = self.base + path + ('?' + urllib.parse.urlencode(query) if query else '')
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            'X-Api-Key': self.key, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    def command(self, name, wait=True, **params):
        cmd = self.call('POST', '/command', {'name': name, **params})
        while wait and cmd.get('status') in ('queued', 'started'):
            time.sleep(3)
            cmd = self.call('GET', f"/command/{cmd['id']}")
        return cmd


def usable_releases(releases):
    """Releases that would be grabbed if the existing file weren't there."""
    usable = []
    for r in releases:
        reasons = [x if isinstance(x, str) else x.get('reason', '') for x in r.get('rejections', [])]
        if all(x.startswith('Existing file on disk') for x in reasons):
            usable.append(r)
    return usable


def tautulli_plays(host):
    """Normalized show/movie title -> play count."""
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(os.path.join(MEDIABOX_DIR, 'tautulli', 'config.ini'))
    key, port = cfg.get('General', 'api_key', fallback=''), cfg.get('General', 'http_port', fallback='8181')
    if not key:
        return Counter()
    url = f"http://{host}:{port}/api/v2?" + urllib.parse.urlencode(
        {'apikey': key, 'cmd': 'get_history', 'length': 100000})
    try:
        with urllib.request.urlopen(url, timeout=120) as resp:
            rows = json.load(resp)['response']['data']['data']
    except (OSError, ValueError, KeyError) as e:
        log(f"⚠️  Tautulli history unavailable ({e}); batches will be in library order")
        return Counter()
    return Counter(norm_title(r.get('grandparent_title') or r.get('title') or '') for r in rows)


def norm_title(title):
    return re.sub(r'[^a-z0-9]', '', re.sub(r'\(\d{4}\)', '', title.lower()))


# --------------------------------------------------------------------------
# scan
# --------------------------------------------------------------------------

def cmd_scan(args, state):
    host = get_env_value('IP_ADDRESS', '127.0.0.1')
    items = state['items']
    found = 0
    if args.from_list:
        # Seed from a list of already-verified paths instead of probing the library
        for path in (l.strip() for l in open(args.from_list) if l.strip()):
            kind = next((k for k in LIBRARIES if path.startswith(library_dir(k).rstrip('/') + '/')), None)
            if kind and path not in items and os.path.exists(path):
                items[path] = {'kind': kind, 'status': 'pending', 'size': os.path.getsize(path)}
                found += 1
    for kind in ([] if args.from_list else LIBRARIES):
        lib = library_dir(kind)
        if not lib or not os.path.isdir(lib):
            log(f"⚠️  {kind} library {lib!r} not found, skipping")
            continue
        log(f"🔍 Scanning {lib}")
        for dirpath, dirnames, filenames in os.walk(lib):
            dirnames[:] = [d for d in dirnames if not d.startswith('.')]
            surround = cached_surround(dirpath)
            for name in filenames:
                if not name.lower().endswith('.mp4') or surround.get(name):
                    continue
                path = os.path.join(dirpath, name)
                if path in items:
                    continue
                if is_damaged(audio_channels(path)):
                    items[path] = {'kind': kind, 'status': 'pending', 'size': os.path.getsize(path)}
                    found += 1
    log(f"Found {found} new damaged file(s); resolving them in Sonarr/Radarr")
    resolve_ids(state, host)
    save_state(state)
    cmd_status(args, state)


def resolve_ids(state, host):
    """Attach Sonarr series/episode or Radarr movie ids to pending items."""
    todo = [p for p, it in state['items'].items() if it['status'] == 'pending' and 'arr_id' not in it]
    if not todo:
        return
    for kind, (env_key, cpath, app) in LIBRARIES.items():
        lib = library_dir(kind)
        mine = [p for p in todo if state['items'][p]['kind'] == kind]
        if not mine:
            continue
        arr = Arr(app, host)
        to_container = lambda p: cpath + p[len(lib):]
        if kind == 'tv':
            for series in arr.call('GET', '/series'):
                prefix = series['path'].rstrip('/') + '/'
                hits = [p for p in mine if to_container(p).startswith(prefix)]
                if not hits:
                    continue
                files = {f['path']: f for f in arr.call('GET', '/episodefile', seriesId=series['id'])}
                episodes = arr.call('GET', '/episode', seriesId=series['id'])
                for p in hits:
                    ef = files.get(to_container(p))
                    if not ef:
                        continue
                    state['items'][p].update(
                        arr_id=series['id'], title=series['title'], season=ef['seasonNumber'],
                        episode_ids=[e['id'] for e in episodes if e.get('episodeFileId') == ef['id']])
        else:
            for movie in arr.call('GET', '/movie'):
                mf = movie.get('movieFile')
                if mf and mf.get('path') and to_container_rev(mf['path'], cpath, lib) in mine:
                    state['items'][to_container_rev(mf['path'], cpath, lib)].update(
                        arr_id=movie['id'], title=movie['title'])
    for p in todo:
        if 'arr_id' not in state['items'][p]:
            state['items'][p]['status'] = 'unmanaged'


def to_container_rev(container_path, cpath, lib):
    return lib + container_path[len(cpath):] if container_path.startswith(cpath + '/') else container_path


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------

def hold_path(path, kind):
    lib = library_dir(kind)
    return os.path.join(lib, HOLD_DIRNAME, os.path.relpath(path, lib))


def ensure_hold_dir(kind):
    d = os.path.join(library_dir(kind), HOLD_DIRNAME)
    os.makedirs(d, exist_ok=True)
    ignore = os.path.join(d, '.plexignore')
    if not os.path.exists(ignore):
        with open(ignore, 'w') as f:
            f.write('*\n*/*\n*/*/*\n')


def current_file(arr, item):
    """Host path of the file Sonarr/Radarr now has for this item, or None."""
    kind = item['kind']
    lib, cpath = library_dir(kind), LIBRARIES[kind][1]
    if kind == 'tv':
        eps = [e for e in arr.call('GET', '/episode', seriesId=item['arr_id']) if e['id'] in item['episode_ids']]
        if not eps or not all(e.get('hasFile') for e in eps):
            return None
        ef = arr.call('GET', f"/episodefile/{eps[0]['episodeFileId']}")
        return to_container_rev(ef['path'], cpath, lib)
    movie = arr.call('GET', f"/movie/{item['arr_id']}")
    mf = movie.get('movieFile')
    return to_container_rev(mf['path'], cpath, lib) if movie.get('hasFile') and mf else None


def in_queue(arr, item):
    try:
        queue = arr.call('GET', '/queue', pageSize=1000).get('records', [])
    except (OSError, ValueError):
        return False
    if item['kind'] == 'tv':
        return any(r.get('episodeId') in item['episode_ids'] for r in queue)
    return any(r.get('movieId') == item['arr_id'] for r in queue)


def check_held(state, arrs, args):
    now = time.time()
    rescans, restored = set(), []
    try:
        queue_index = transcode_queue.QueueIndex()
    except OSError:
        queue_index = None
    for path, item in state['items'].items():
        if item['status'] != 'held':
            continue
        arr = arrs[item['kind']]
        new = current_file(arr, item)
        # The replacement may be waiting in the transcode queue as an mkv. Time
        # spent there doesn't count toward the hold limit, and restoring the old
        # mp4 next to it would make exactly the pair cleanup-conversions acts on.
        last_check = item.get('last_check', now)
        item['last_check'] = now
        queued = transcode_queue.is_busy(path, index=queue_index) or (
            new and transcode_queue.is_busy(new, index=queue_index))
        if queued:
            item['held_at'] += now - last_check
            log(f"⏳ Replacement is in the transcode queue, hold clock paused: {new or path}")
            continue
        age_days = (now - item['held_at']) / 86400
        if new and new.lower().endswith('.mp4') and os.path.exists(new):
            channels = audio_channels(new)
            if is_damaged(channels):
                log(f"⚠️  Replacement still all-stereo, keeping held copy for review: {new}")
                item.update(status='failed', note='replacement still damaged', new_path=new)
                continue
            log(f"✅ Replaced ({max(channels or [0])} ch): {new}")
            if not args.dry_run:
                os.remove(item['held_path'])
            item.update(status='done', new_path=new, done_at=now, channels=channels)
            if not args.dry_run:
                keep_monitored(arr, item)
        elif new or in_queue(arr, item):
            # Downloading, or imported but media_update hasn't finished the MP4 yet
            if age_days > args.hold_days * 3:
                log(f"⚠️  Still not finished after {age_days:.0f} days, needs a look: {path}")
                item['note'] = 'replacement stuck'
        elif age_days > args.hold_days:
            item['attempts'] = item.get('attempts', 0) + 1
            if os.path.exists(path):
                log(f"⚠️  Original path occupied, leaving held copy for review: {path}")
                item.update(status='failed', note='path occupied on restore')
                continue
            log(f"↩️  Nothing arrived in {args.hold_days} days, restoring: {path}")
            if not args.dry_run:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                shutil.move(item['held_path'], path)
            item.update(status='failed' if item['attempts'] >= MAX_ATTEMPTS else 'pending',
                        restored_at=now, note='no replacement arrived')
            rescans.add((item['kind'], item['arr_id']))
            restored.append(item)
    for kind, arr_id in rescans:
        if not args.dry_run:
            rescan(arrs[kind], kind, arr_id)
    if not args.dry_run:
        for item in restored:
            keep_monitored(arrs[item['kind']], item)


def keep_monitored(arr, item):
    """A held file looks deleted to Sonarr/Radarr, and with "unmonitor deleted"
    on they unmonitor it, so the search skips it and it stays off after the
    replacement (or the restored file) is in. A repair never changes what's
    wanted: turn it back on."""
    try:
        if item['kind'] == 'tv':
            arr.call('PUT', '/episode/monitor', {'episodeIds': item['episode_ids'], 'monitored': True})
        else:
            arr.call('PUT', '/movie/editor', {'movieIds': [item['arr_id']], 'monitored': True})
    except (OSError, ValueError) as e:
        log(f"⚠️  Couldn't re-monitor {item.get('title', '?')}: {e}")


def rescan(arr, kind, arr_id):
    if kind == 'tv':
        arr.command('RescanSeries', seriesId=arr_id)
    else:
        arr.command('RescanMovie', movieId=arr_id)


def pick_batch(state, plays, args):
    now = time.time()
    units = defaultdict(list)  # (kind, arr_id, season) -> paths
    for path, item in state['items'].items():
        if item['status'] == 'pending' or (
                item['status'] == 'no_release' and now - item.get('checked_at', 0) > args.retry_days * 86400):
            if item['status'] == 'pending' and now - item.get('restored_at', 0) < args.retry_days * 86400:
                continue
            units[(item['kind'], item['arr_id'], item.get('season'))].append(path)

    def priority(unit):
        paths = units[unit]
        return (plays.get(norm_title(state['items'][paths[0]].get('title', '')), 0), -unit[1])

    batch, count, size = [], 0, 0
    for unit in sorted(units, key=priority, reverse=True):
        paths = units[unit]
        unit_size = sum(state['items'][p]['size'] for p in paths)
        if batch and (count + len(paths) > args.max_items or size + unit_size > args.max_gb * 1e9):
            continue
        batch.append((unit, paths))
        count += len(paths)
        size += unit_size
        if count >= args.max_items or size >= args.max_gb * 1e9:
            break
    return batch, count, size


def start_batch(state, arrs, plays, args):
    batch, count, size = pick_batch(state, plays, args)
    if not batch:
        log("Nothing pending to start")
        return
    log(f"📦 Starting batch: {count} file(s), {size / 1e9:.1f} GB in {len(batch)} unit(s)")
    for (kind, arr_id, season), paths in batch:
        arr = arrs[kind]
        title = state['items'][paths[0]].get('title', '?')
        label = f"{title} S{season:02d}" if kind == 'tv' else title
        log(f"🔎 {label}: searching for releases ({len(paths)} file(s))")
        try:
            # Interactive searches hit every indexer and can be slow
            releases = (arr.call('GET', '/release', timeout=300, seriesId=arr_id, seasonNumber=season) if kind == 'tv'
                        else arr.call('GET', '/release', timeout=300, movieId=arr_id))
        except (OSError, ValueError) as e:
            log(f"⚠️  {label}: release search failed ({e}), will retry")
            continue
        usable = usable_releases(releases)
        if not usable:
            log(f"⏭️  {label}: no usable release, skipping ({len(paths)} file(s))")
            for p in paths:
                state['items'][p].update(status='no_release', checked_at=time.time())
            continue
        log(f"🔁 {label}: {len(usable)} usable release(s); holding {len(paths)} file(s) and searching")
        if args.dry_run:
            continue
        ensure_hold_dir(kind)
        for p in paths:
            held = hold_path(p, kind)
            os.makedirs(os.path.dirname(held), exist_ok=True)
            os.rename(p, held)  # same dataset: instant, no extra space
            state['items'][p].update(status='held', held_path=held, held_at=time.time())
        save_state(state)
        rescan(arr, kind, arr_id)
        for p in paths:
            keep_monitored(arr, state['items'][p])
        if kind == 'tv':
            ids = [i for p in paths for i in state['items'][p]['episode_ids']]
            arr.command('EpisodeSearch', wait=False, episodeIds=ids)
        else:
            arr.command('MoviesSearch', wait=False, movieIds=[arr_id])


def cmd_run(args, state):
    host = get_env_value('IP_ADDRESS', '127.0.0.1')
    arrs = {kind: Arr(app, host) for kind, (_, _, app) in LIBRARIES.items()}
    if args.dry_run:
        log("DRY RUN: no files will be moved or deleted")
    check_held(state, arrs, args)
    save_state(state)
    held = sum(1 for it in state['items'].values() if it['status'] == 'held')
    if held >= args.max_items * 3:
        log(f"⏸️  {held} files still waiting on replacements; not starting a new batch")
    else:
        start_batch(state, arrs, tautulli_plays(host), args)
    if not args.dry_run:
        save_state(state)
    cmd_status(args, state)


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------

def cmd_status(args, state):
    items = state['items'].values()
    by = Counter(it['status'] for it in items)
    size = defaultdict(float)
    for it in items:
        size[it['status']] += it['size'] / 1e9
    log("Status: " + ', '.join(f"{k} {by[k]} ({size[k]:.0f} GB)" for k in sorted(by)) if by else "Status: no items (run scan first)")


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    scan = sub.add_parser('scan', help='find damaged files')
    scan.add_argument('--from-list', metavar='FILE', help='seed from a file of verified paths instead of scanning')
    run = sub.add_parser('run', help='nightly batch')
    run.add_argument('--max-items', type=int, default=40, help='files per batch (default 40)')
    run.add_argument('--max-gb', type=float, default=50, help='GB per batch (default 50)')
    run.add_argument('--hold-days', type=int, default=4, help='days to wait before restoring (default 4)')
    run.add_argument('--retry-days', type=int, default=30, help='days before retrying skipped items (default 30)')
    run.add_argument('--dry-run', action='store_true', help='search and report, but move/delete nothing')
    sub.add_parser('status', help='show progress')
    args = parser.parse_args()

    state = load_state()
    {'scan': cmd_scan, 'run': cmd_run, 'status': cmd_status}[args.cmd](args, state)


if __name__ == '__main__':
    sys.exit(main())
