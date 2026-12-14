#!/usr/bin/env python3
"""
Tell Sonarr/Radarr/Lidarr that a release we imported is no good.

The transcode workers use this when a source can't be converted (e.g. Dolby
Vision profile 5) or when the same file keeps coming back (an import loop).
For the file at a library path it finds the history chain

    import event (importedPath == file)  ->  downloadId  ->  "grabbed" event

and marks that grab as failed. The app then blocklists the release and, with
"Redownload failed" on (the default), searches for another one. For an
unconvertible source the file is also deleted through the app first, so the
replacement isn't refused as "not an upgrade".

The apps' keys come from their config.xml: in this checkout on media, and
through the share (/FileServer/docker/mediabox) on mercury, dnd and pluto,
so every worker sends its own. A host that can't read them leaves the
requests in the queue for one that can (see transcode_worker.py).

Paths: the apps see the library as /tv, /movies, /music, i.e. "/" + the path
relative to the media root (the same mapping import.sh uses). Override with
ARR_PATH_ROOT if that ever changes.

Command line (by hand):
  arr_client.py reject /Storage/media/tv/Show/x.mkv --reason "..." [--delete] [--search] [--dry-run]
"""

import argparse
import json
import os
import sys
import urllib.error
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIABOX_DIR = os.path.dirname(HERE)
SHARED_DIR = '/FileServer/docker/mediabox'     # media's mediabox folder on the other hosts


def config_dir():
    """Where the apps' config folders are: MEDIABOX_CONFIG_DIR, this checkout
    (media), or media's folder through the share."""
    for d in (os.environ.get('MEDIABOX_CONFIG_DIR'), MEDIABOX_DIR, SHARED_DIR):
        if d and any(os.path.isfile(os.path.join(d, a, 'config.xml')) for a in APPS):
            return d
    return MEDIABOX_DIR

# app -> (api version, parent collection, parent id param, file collection, import event)
APPS = {
    'sonarr': ('v3', 'series', 'seriesId', 'episodefile', 'downloadFolderImported'),
    'radarr': ('v3', 'movie', 'movieId', 'moviefile', 'downloadFolderImported'),
    'lidarr': ('v1', 'artist', 'artistId', 'trackfile', 'trackFileImported'),
}
HISTORY_BY_PARENT = {'sonarr': 'history/series', 'radarr': 'history/movie', 'lidarr': 'history/artist'}


class ArrError(Exception):
    """permanent: retrying won't help (nothing to blocklist), as opposed to
    the app being unreachable or returning an error."""

    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


def _env(key, default=None):
    value = os.environ.get(key)
    if value:
        return value
    for d in dict.fromkeys((MEDIABOX_DIR, config_dir())):    # this host's .env, then media's
        try:
            with open(os.path.join(d, '.env')) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith(f'{key}='):
                        return line.split('=', 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
    return default


class Arr:
    def __init__(self, app, host=None):
        cfg = os.path.join(config_dir(), app, 'config.xml')
        root = ET.parse(cfg).getroot()
        self.app = app
        self.key = root.findtext('ApiKey')
        port = root.findtext('Port')
        host = host or _env('IP_ADDRESS', '127.0.0.1')
        self.version, self.parent, self.parent_param, self.files, self.import_event = APPS[app]
        self.base = f"http://{host}:{port}/api/{self.version}"
        self._roots = None

    def call(self, method, path, body=None, timeout=60, **query):
        url = f"{self.base}/{path.lstrip('/')}"
        if query:
            url += '?' + urllib.parse.urlencode(query, doseq=True)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={'X-Api-Key': self.key})
        if data is not None:
            req.add_header('Content-Type', 'application/json')
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise ArrError(f"{self.app} {method} {path}: HTTP {e.code} {e.read()[:200]!r}") from e
        except OSError as e:
            raise ArrError(f"{self.app} {method} {path}: {e}") from e
        return json.loads(raw) if raw else None

    def root_folders(self):
        if self._roots is None:
            self._roots = [r['path'].rstrip('/') for r in self.call('GET', 'rootfolder')]
        return self._roots

    def owns(self, arr_path):
        return any(arr_path.startswith(r + '/') for r in self.root_folders())


def available_apps():
    """Apps whose config.xml this host can read."""
    d = config_dir()
    return [a for a in APPS if os.path.isfile(os.path.join(d, a, 'config.xml'))]


def can_act():
    return bool(available_apps())


def arr_path_for(rel):
    root = _env('ARR_PATH_ROOT', '/')
    return os.path.join(root, *rel.split('/'))


def app_for(arr_path, prefer=None):
    """The Arr whose root folders contain arr_path (trying `prefer` first)."""
    apps = available_apps()
    if prefer in apps:
        apps.remove(prefer)
        apps.insert(0, prefer)
    for app in apps:
        try:
            arr = Arr(app)
            if arr.owns(arr_path):
                return arr
        except (ArrError, OSError, ET.ParseError):
            continue
    return None


def _same(a, b):
    return os.path.normpath(a) == os.path.normpath(b)


def locate(arr, arr_path):
    """Everything needed to reject the release behind arr_path:
    {parent_id, file, grab, import, failed_already}."""
    parents = [p for p in arr.call('GET', arr.parent) if arr_path.startswith(p['path'].rstrip('/') + '/')]
    if not parents:
        raise ArrError(f"no {arr.parent} in {arr.app} contains {arr_path}", permanent=True)
    parent = max(parents, key=lambda p: len(p['path']))
    pid = parent['id']
    files = arr.call('GET', arr.files, **{arr.parent_param: pid})
    file = next((f for f in files if _same(f.get('path', ''), arr_path)), None)
    history = arr.call('GET', HISTORY_BY_PARENT[arr.app], **{arr.parent_param: pid})
    history.sort(key=lambda h: h.get('date', ''), reverse=True)
    imp = next((h for h in history if h.get('eventType') == arr.import_event
                and _same((h.get('data') or {}).get('importedPath', ''), arr_path)), None)
    grab = failed = None
    if imp and imp.get('downloadId'):
        did = imp['downloadId']
        grab = next((h for h in history if h.get('eventType') == 'grabbed' and h.get('downloadId') == did), None)
        failed = any(h.get('eventType') == 'downloadFailed' and h.get('downloadId') == did for h in history)
    return {'parent_id': pid, 'parent_title': parent.get('title') or parent.get('artistName'),
            'file': file, 'import': imp, 'grab': grab, 'failed_already': bool(failed)}


RESCAN_COMMAND = {'sonarr': 'RescanSeries', 'radarr': 'RescanMovie', 'lidarr': 'RefreshArtist'}


def _monitored_before(arr, parent):
    """What's monitored in this show/movie before a rescan: the movie's own
    flag (Radarr), or the ids of its monitored episodes (Sonarr)."""
    if arr.app == 'radarr':
        return bool(parent.get('monitored'))
    if arr.app == 'sonarr':
        return {e['id'] for e in arr.call('GET', 'episode', seriesId=parent['id']) if e.get('monitored')}
    return None


def _keep_monitored(arr, parent, before):
    """Undo "unmonitor deleted" for a converted file. The rescan sees the old
    name (.mkv, 2160p) gone before it finds the new .mp4, and the app then
    unmonitors the movie/episode although it still has a file. Only what was
    monitored before and has a file now is turned back on, so a real
    deletion (Cleanup) in the meantime stays unmonitored. Returns a note."""
    if arr.app == 'radarr' and before:
        movie = arr.call('GET', f"movie/{parent['id']}")
        if not movie.get('monitored') and movie.get('hasFile'):
            arr.call('PUT', 'movie/editor', {'movieIds': [parent['id']], 'monitored': True})
            return '; kept monitored'
    if arr.app == 'sonarr' and before:
        ids = [e['id'] for e in arr.call('GET', 'episode', seriesId=parent['id'])
               if e['id'] in before and not e.get('monitored') and e.get('hasFile')]
        if ids:
            arr.call('PUT', 'episode/monitor', {'episodeIds': ids, 'monitored': True})
            return f"; kept {len(ids)} episode{'s' if len(ids) != 1 else ''} monitored"
    return ''


def _wait_command(arr, cmd, timeout=180, sleep=time.sleep):
    """Wait for an app command to finish (completed, failed or aborted)."""
    deadline = time.time() + timeout
    while cmd and cmd.get('id') and cmd.get('status') not in ('completed', 'failed', 'aborted', 'cancelled'):
        if time.time() > deadline:
            break
        sleep(3)
        cmd = arr.call('GET', f"command/{cmd['id']}")
    return cmd


def rescan(rel, sleep=time.sleep):
    """Ask the app that owns rel to rescan its show/movie/artist folder from
    disk (after the converter replaced a file, e.g. .mkv -> .mp4, the app and
    Bazarr would otherwise keep the old name until their next full refresh),
    and keep monitored what was monitored before (see _keep_monitored)."""
    arr_path = arr_path_for(rel)
    arr = app_for(arr_path)
    if not arr:
        raise ArrError(f"no *arr app has a root folder containing {arr_path}", permanent=True)
    parents = [p for p in arr.call('GET', arr.parent) if arr_path.startswith(p['path'].rstrip('/') + '/')]
    if not parents:
        raise ArrError(f"no {arr.parent} in {arr.app} contains {arr_path}", permanent=True)
    parent = max(parents, key=lambda p: len(p['path']))
    before = _monitored_before(arr, parent)
    name = RESCAN_COMMAND[arr.app]
    cmd = arr.call('POST', 'command', {'name': name, arr.parent_param: parent['id']})
    note = ''
    if before:
        _wait_command(arr, cmd, sleep=sleep)
        note = _keep_monitored(arr, parent, before)
    return f"{arr.app} {name} {parent.get('title') or parent.get('artistName')}{note}"


def _monitor(arr, search_cmd):
    """Keep what's being searched for monitored: deleting its file through the
    app unmonitors it when "unmonitor deleted" is on, and an unmonitored item
    isn't searched for."""
    name, args = search_cmd
    if name == 'EpisodeSearch':
        arr.call('PUT', 'episode/monitor', {'episodeIds': args['episodeIds'], 'monitored': True})
    elif name == 'MoviesSearch':
        arr.call('PUT', 'movie/editor', {'movieIds': args['movieIds'], 'monitored': True})
    elif name == 'AlbumSearch':
        arr.call('PUT', 'album/monitor', {'albumIds': args['albumIds'], 'monitored': True})


def _search(arr, info):
    f = info['file'] or {}
    if arr.app == 'sonarr':
        eps = [e['id'] for e in arr.call('GET', 'episode', seriesId=info['parent_id'])
               if f and e.get('episodeFileId') == f.get('id')]
        return ('EpisodeSearch', {'episodeIds': eps}) if eps else None
    if arr.app == 'radarr':
        return ('MoviesSearch', {'movieIds': [info['parent_id']]})
    album = f.get('albumId') or (info['import'] or {}).get('albumId')
    return ('AlbumSearch', {'albumIds': [album]}) if album else None


def reject(rel, reason, delete=False, search=False, prefer=None, dry_run=False):
    """Blocklist the release that imported media-root-relative `rel`.

    delete: also delete the file through the app (so a replacement isn't
            refused as "not an upgrade"), keep the item monitored (the apps'
            "unmonitor deleted" setting would otherwise stop the search) and
            search for a replacement. Without a grab to blocklist (imported by
            hand) the file is still deleted and searched for.
    search: also start a search (the app usually does this itself when a grab
            is marked failed; this covers "Redownload failed" being off).
    Returns a one-line summary. Raises ArrError when nothing could be done.
    """
    arr_path = arr_path_for(rel)
    arr = app_for(arr_path, prefer)
    if not arr:
        raise ArrError(f"no app on this host manages {arr_path}", permanent=True)
    info = locate(arr, arr_path)
    grab = info['grab']
    if not grab and not (delete and info['file']):
        raise ArrError(f"{arr.app}: no grab found for {arr_path} (imported by hand?); not blocklisting",
                       permanent=True)
    release = (grab or {}).get('sourceTitle', '?')
    if not grab:
        search_cmd = _search(arr, info)
        if dry_run:
            return f"{arr.app}: would delete file {info['file']['id']} and search (no grab to blocklist)"
        arr.call('DELETE', f"{arr.files}/{info['file']['id']}")
        done = ['deleted file', 'no grab to blocklist (imported by hand?)']
        if search_cmd:
            _monitor(arr, search_cmd)
            arr.call('POST', 'command', {'name': search_cmd[0], **search_cmd[1]})
            done.append(f"searching ({search_cmd[0]})")
        return f"{arr.app} {info['parent_title']}: " + '; '.join(done) + f" [{reason}]"
    if dry_run:
        return (f"{arr.app}: would mark failed: {release} (history {grab['id']})"
                f"{'; delete file ' + str((info['file'] or {}).get('id')) if delete and info['file'] else ''}")
    # Before marking failed: the app's own redownload search runs right away
    # and would skip the item while the file is still there
    search_cmd = _search(arr, info) if (delete or search) else None
    done = []
    if delete and info['file']:
        arr.call('DELETE', f"{arr.files}/{info['file']['id']}")
        done.append('deleted file')
    if info['failed_already']:
        done.append(f"already blocklisted: {release}")
    else:
        arr.call('POST', f"history/failed/{grab['id']}")
        done.append(f"blocklisted: {release}")
    if search_cmd and (search or delete):
        cfg = arr.call('GET', 'config/downloadclient') or {}
        if delete:
            _monitor(arr, search_cmd)
        if search or delete or not cfg.get('autoRedownloadFailed', False) or info['failed_already']:
            arr.call('POST', 'command', {'name': search_cmd[0], **search_cmd[1]})
            done.append(f"searching ({search_cmd[0]})")
        else:
            done.append('app re-searches (Redownload failed is on)')
    return f"{arr.app} {info['parent_title']}: " + '; '.join(done) + f" [{reason}]"


def main():
    p = argparse.ArgumentParser(description="Blocklist the release behind a library file")
    sub = p.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('reject')
    r.add_argument('path', help='Library path on this host, or a path relative to the media root')
    r.add_argument('--reason', default='rejected by hand')
    r.add_argument('--delete', action='store_true', help='also delete the file through the app')
    r.add_argument('--search', action='store_true', help='also search for a replacement')
    r.add_argument('--dry-run', action='store_true')
    args = p.parse_args()
    sys.path.insert(0, HERE)
    import transcode_queue as tq
    rel = tq.to_rel(args.path) if os.path.isabs(args.path) else args.path
    if not rel:
        print(f"{args.path} is not under the media root ({tq.media_root()})", file=sys.stderr)
        return 2
    try:
        print(reject(rel, args.reason, delete=args.delete, search=args.search, dry_run=args.dry_run))
    except ArrError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
