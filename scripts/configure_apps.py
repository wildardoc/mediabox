#!/usr/bin/env python3
"""
Set the settings Mediabox relies on inside each app, through the apps' own
APIs (see docs/INSTALL_MANUAL.md section 4, "Settings to make in each app").

Run by mediabox.sh after the containers are up. Safe to run again: it reads
each setting first and changes only what differs, and it never removes
anything. Settings it can't make (Plex libraries, Bazarr's language profile,
quality profiles, indexers) are listed at the end as "by hand".

  python3 scripts/configure_apps.py            # make the changes
  python3 scripts/configure_apps.py --check    # only show what would change
  python3 scripts/configure_apps.py --only sonarr,plex

Reads IP_ADDRESS and PLEX_TOKEN from .env, the apps' API keys from their
config files (sonarr/, radarr/, lidarr/, prowlarr/ config.xml,
overseerr/settings.json). Deluge's web password for a new download client:
DELUGE_WEB_PASSWORD (default "deluge", the image's own default). NZBGet's
login for a new download client is read from nzbget/nzbget.conf.
Standard library only.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from env_config import get_env_value  # noqa: E402

ROOT = os.path.dirname(HERE)

# ---------------------------------------------------------------- the settings
# Each app's settings, with Mediabox's value. "why" ends up in the output.

ARR = {
    # app: (port, api version, kind word, root folder, deluge label field/value, nzbget field/value)
    'sonarr': (8989, 'v3', 'Series', '/tv', ('tvCategory', 'tv-sonarr'), ('tvCategory', 'Series')),
    'radarr': (7878, 'v3', 'Movie', '/movies', ('movieCategory', 'radarr'), ('movieCategory', 'Movies')),
    'lidarr': (8686, 'v1', 'Artist', '/music', ('musicCategory', 'lidarr'), ('musicCategory', 'Music')),
}

IMPORT_SCRIPT = '/scripts/import.sh'
SCRIPT_TRIGGERS = {
    'sonarr': ['onDownload', 'onUpgrade', 'onRename', 'onSeriesDelete', 'onEpisodeFileDelete',
               'onEpisodeFileDeleteForUpgrade'],
    'radarr': ['onDownload', 'onUpgrade', 'onRename', 'onMovieDelete', 'onMovieFileDelete',
               'onMovieFileDeleteForUpgrade'],
    'lidarr': ['onReleaseImport', 'onUpgrade'],
}
PLEX_TRIGGERS = {
    'sonarr': ['onUpgrade', 'onSeriesDelete', 'onEpisodeFileDelete', 'onEpisodeFileDeleteForUpgrade'],
    'radarr': ['onUpgrade', 'onMovieDelete', 'onMovieFileDelete', 'onMovieFileDeleteForUpgrade'],
    'lidarr': ['onUpgrade', 'onArtistDelete', 'onAlbumDelete'],
}
MEDIA_MANAGEMENT = {
    'sonarr': {'autoUnmonitorPreviouslyDownloadedEpisodes': True, 'deleteEmptyFolders': True},
    'radarr': {'autoUnmonitorPreviouslyDownloadedMovies': True, 'deleteEmptyFolders': True},
    'lidarr': {'deleteEmptyFolders': True},
}
DOWNLOAD_HANDLING = {'enableCompletedDownloadHandling': True, 'autoRedownloadFailed': True}

PLEX_PREFS = {
    # Cleanup deletes titles Sonarr/Radarr don't have through Plex; deleted titles leave after the scan
    'allowMediaDeletion': True,
    'autoEmptyTrash': True,
    # The converter and the apps ask for a scan of exactly the folder that changed
    'FSEventLibraryUpdatesEnabled': False,
    'FSEventLibraryPartialScanEnabled': False,
    # Heavy analysis only in the 2-6 AM window, away from viewing
    'ButlerStartHour': 2,
    'ButlerEndHour': 6,
    'GenerateBIFBehavior': 'scheduled',
    'GenerateIntroMarkerBehavior': 'scheduled',
    'GenerateCreditsMarkerBehavior': 'scheduled',
    'LoudnessAnalysisBehavior': 'scheduled',
    'MusicAnalysisBehavior': 'scheduled',
    'ScannerLowPriority': True,
    'TranscoderTempDirectory': '/transcode',
}

BY_HAND = [
    "Plex: sign in, create the libraries (TV Shows /data/tv, Movies /data/movies, Music /data/music)",
    "Plex antenna (optional): claim it and set up the HDHomeRun (INSTALL_MANUAL.md, 'Plex antenna')",
    "Sonarr/Radarr: the 'Any' profile takes every quality and upgrades up to WEB 1080p (4K ranked below 1080p; "
    "Radarr: no CAM/TELESYNC/TELECINE/WORKPRINT); make it Seerr's default and monitored collections' profile",
    "Prowlarr: add your indexers (they sync to Sonarr/Radarr/Lidarr)",
    "NZBGet (optional): your Usenet server",
    "Bazarr: language profile 'English' (+ forced, no 'exclude if matching audio'), providers, scores",
    "Tunarr: if it has no Plex source yet, add one in Settings -> Sources (needs a Plex sign-in)",
    "Kometa: TMDB_API_KEY and MDBLIST_API_KEY in .env",
]


# ---------------------------------------------------------------- plumbing

class Api:
    def __init__(self, base, headers=None):
        self.base, self.headers = base.rstrip('/'), headers or {}

    def call(self, method, path, body=None, timeout=60):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json', 'Accept': 'application/json',
                                              **self.headers})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def up(self, path, tries=1, wait=10):
        for i in range(tries):
            try:
                self.call('GET', path, timeout=10)
                return True
            except (OSError, ValueError):
                if i + 1 < tries:
                    time.sleep(wait)
        return False


class Run:
    """Collects what was (or would be) changed, and does it unless checking."""

    def __init__(self, check):
        self.check, self.changes, self.ok, self.problems = check, [], [], []

    def change(self, app, what, fn=None):
        self.changes.append(f"{app}: {what}")
        print(f"  {'would ' if self.check else ''}{what}")
        if not self.check and fn:
            try:
                fn()
            except (OSError, ValueError, urllib.error.HTTPError) as e:
                self.problems.append(f"{app}: {what}: {e}")
                print(f"    ✗ {e}")

    def fine(self, app, what):
        self.ok.append(f"{app}: {what}")
        print(f"  ✓ {what}")

    def problem(self, app, what):
        self.problems.append(f"{app}: {what}")
        print(f"  ✗ {what}")


def api_key_xml(app):
    try:
        m = re.search(r'<ApiKey>([^<]+)', open(os.path.join(ROOT, app, 'config.xml')).read())
        return m.group(1) if m else None
    except OSError:
        return None


def field(obj, name):
    return next((f.get('value') for f in obj.get('fields', []) if f['name'] == name), None)


def set_field(obj, name, value):
    for f in obj.get('fields', []):
        if f['name'] == name:
            f['value'] = value
            return True
    return False


def from_schema(api, path, implementation, name):
    schema = next(s for s in api.call('GET', f'{path}/schema') if s['implementation'] == implementation)
    item = {k: v for k, v in schema.items() if k not in ('id', 'presets')}
    item['name'] = name
    item['enable'] = True
    return item


# ---------------------------------------------------------------- the apps

def configure_arr(run, app, ip, plex_token):
    port, ver, _kind, root, (dl_field, dl_label), (nzb_field, nzb_cat) = ARR[app]
    key = api_key_xml(app)
    if not key:
        return run.problem(app, f"no API key in {app}/config.xml (has it started once?)")
    api = Api(f'http://{ip}:{port}/api/{ver}', {'X-Api-Key': key})
    if not api.up('/system/status', tries=12):
        return run.problem(app, f"not answering on port {port}")

    # Media management: removal relies on "unmonitor deleted"; repairs turn it back on themselves
    mm = api.call('GET', '/config/mediamanagement')
    diff = {k: v for k, v in MEDIA_MANAGEMENT[app].items() if k in mm and mm[k] != v}
    if diff:
        run.change(app, f"media management: {', '.join(f'{k}={v}' for k, v in diff.items())}",
                   lambda: api.call('PUT', f"/config/mediamanagement/{mm['id']}", {**mm, **diff}))
    else:
        run.fine(app, "media management (unmonitor deleted, delete empty folders)")

    # Completed download handling + redownload failed: repairs rely on "mark failed -> search again"
    dc = api.call('GET', '/config/downloadclient')
    diff = {k: v for k, v in DOWNLOAD_HANDLING.items() if k in dc and dc[k] != v}
    if diff:
        run.change(app, f"download handling: {', '.join(f'{k}={v}' for k, v in diff.items())}",
                   lambda: api.call('PUT', f"/config/downloadclient/{dc['id']}", {**dc, **diff}))
    else:
        run.fine(app, "completed download handling, redownload failed")

    # Root folder
    roots = [r['path'].rstrip('/') for r in api.call('GET', '/rootfolder')]
    if root not in roots:
        if app == 'lidarr':
            run.change(app, f"root folder {root} (with the Albums metadata profile)",
                       lambda: lidarr_root(api, root))
        else:
            run.change(app, f"root folder {root}", lambda: api.call('POST', '/rootfolder', {'path': root}))
    else:
        run.fine(app, f"root folder {root}")

    # Download clients: Deluge's label tells the Downloads manager which app owns a torrent
    clients = api.call('GET', '/downloadclient')
    deluge = next((c for c in clients if c['implementation'] == 'Deluge'), None)
    if deluge and field(deluge, dl_field) != dl_label:
        def fix(c=deluge):
            set_field(c, dl_field, dl_label)
            api.call('PUT', f"/downloadclient/{c['id']}", c)
        run.change(app, f"Deluge client: label {dl_label}", fix)
    elif deluge:
        run.fine(app, f"Deluge client (label {dl_label})")
    else:
        def add_deluge():
            c = from_schema(api, '/downloadclient', 'Deluge', 'Deluge')
            set_field(c, 'host', ip)
            set_field(c, 'port', 8112)
            set_field(c, 'password', os.environ.get('DELUGE_WEB_PASSWORD') or 'deluge')
            set_field(c, dl_field, dl_label)
            api.call('POST', '/downloadclient', c)
        run.change(app, f"add Deluge client ({ip}:8112, label {dl_label})", add_deluge)
    nzb = next((c for c in clients if c['implementation'] == 'Nzbget'), None)
    if nzb and field(nzb, nzb_field) != nzb_cat:
        def fix_nzb(c=nzb):
            set_field(c, nzb_field, nzb_cat)
            api.call('PUT', f"/downloadclient/{c['id']}", c)
        run.change(app, f"NZBGet client: category {nzb_cat}", fix_nzb)
    elif nzb:
        run.fine(app, f"NZBGet client (category {nzb_cat})")
    elif nzbget_login():
        def add_nzb():
            c = from_schema(api, '/downloadclient', 'Nzbget', 'NZBGet')
            user, pw = nzbget_login()
            set_field(c, 'host', ip)
            set_field(c, 'port', 6790)
            set_field(c, 'username', user)
            set_field(c, 'password', pw)
            set_field(c, nzb_field, nzb_cat)
            api.call('POST', '/downloadclient', c)
        run.change(app, f"add NZBGet client ({ip}:6790, category {nzb_cat})", add_nzb)

    # Connect: the converter script, and Plex
    notes = api.call('GET', '/notification')
    script = next((n for n in notes if n['implementation'] == 'CustomScript'
                   and field(n, 'path') == IMPORT_SCRIPT), None)
    want = SCRIPT_TRIGGERS[app]
    if script:
        missing = [t for t in want if not script.get(t)]
        if missing:
            def fix_script(n=script):
                n.update({t: True for t in want})
                api.call('PUT', f"/notification/{n['id']}", n)
            run.change(app, f"Connect '{script['name']}': turn on {', '.join(missing)}", fix_script)
        else:
            run.fine(app, f"Connect '{script['name']}' runs {IMPORT_SCRIPT}")
    else:
        def add_script():
            n = from_schema(api, '/notification', 'CustomScript', 'MediaBox Converter')
            set_field(n, 'path', IMPORT_SCRIPT)
            n.update({t: True for t in want})
            api.call('POST', '/notification', n)
        run.change(app, f"add Connect 'MediaBox Converter' ({IMPORT_SCRIPT}: {', '.join(want)})", add_script)
    plex = next((n for n in notes if n['implementation'] == 'PlexServer'), None)
    want = PLEX_TRIGGERS[app]
    if plex:
        missing = [t for t in want if not plex.get(t)]
        if missing or not field(plex, 'updateLibrary'):
            def fix_plex(n=plex):
                n.update({t: True for t in want})
                set_field(n, 'updateLibrary', True)
                api.call('PUT', f"/notification/{n['id']}", n)
            run.change(app, f"Connect '{plex['name']}' (Plex): turn on {', '.join(missing) or 'update library'}",
                       fix_plex)
        else:
            run.fine(app, f"Connect '{plex['name']}' tells Plex")
    elif plex_token:
        def add_plex():
            n = from_schema(api, '/notification', 'PlexServer', 'Plex')
            set_field(n, 'host', ip)
            set_field(n, 'port', 32400)
            set_field(n, 'authToken', plex_token)
            set_field(n, 'updateLibrary', True)
            n.update({t: True for t in want})
            api.call('POST', '/notification', n)
        run.change(app, f"add Connect 'Plex' ({ip}:32400)", add_plex)
    else:
        run.problem(app, "no PLEX_TOKEN in .env: Connect -> Plex not added")

    if app == 'lidarr':
        configure_lidarr_profile(run, api)


ALBUMS = {'primary': {'Album'}, 'secondary': {'Studio', 'Soundtrack'}, 'status': {'Official'}}


def configure_lidarr_profile(run, api):
    """Lidarr keeps albums only: an "Albums" metadata profile, the default for new artists."""
    profiles = api.call('GET', '/metadataprofile')
    albums = next((p for p in profiles if p['name'] == 'Albums'), None)
    if not albums:
        def add():
            p = json.loads(json.dumps(next(p for p in profiles if p['name'] == 'Standard')))
            p.pop('id', None)
            p['name'] = 'Albums'
            for t in p['primaryAlbumTypes']:
                t['allowed'] = t['albumType']['name'] in ALBUMS['primary']
            for t in p['secondaryAlbumTypes']:
                t['allowed'] = t['albumType']['name'] in ALBUMS['secondary']
            for t in p['releaseStatuses']:
                t['allowed'] = t['releaseStatus']['name'] in ALBUMS['status']
            api.call('POST', '/metadataprofile', p)
        run.change('lidarr', "add metadata profile 'Albums' (studio albums and soundtracks)", add)
        return
    run.fine('lidarr', "metadata profile 'Albums'")
    for r in api.call('GET', '/rootfolder'):
        if r.get('defaultMetadataProfileId') != albums['id']:
            def fix(r=r):
                r['defaultMetadataProfileId'] = albums['id']
                api.call('PUT', f"/rootfolder/{r['id']}", r)
            run.change('lidarr', f"root folder {r['path']}: new artists get 'Albums'", fix)


def lidarr_root(api, root):
    profiles = api.call('GET', '/metadataprofile')
    meta = next((p for p in profiles if p['name'] == 'Albums'), profiles[0])
    quality = api.call('GET', '/qualityprofile')[0]
    api.call('POST', '/rootfolder', {'name': 'Music', 'path': root, 'defaultMetadataProfileId': meta['id'],
                                     'defaultQualityProfileId': quality['id'], 'defaultMonitorOption': 'all',
                                     'defaultNewItemMonitorOption': 'all', 'defaultTags': []})


def nzbget_login():
    """NZBGet's control login, for a new download client (nzbget/nzbget.conf)."""
    try:
        conf = open(os.path.join(ROOT, 'nzbget', 'nzbget.conf')).read()
    except OSError:
        return None
    user = re.search(r'^ControlUsername=(.*)$', conf, re.M)
    pw = re.search(r'^ControlPassword=(.*)$', conf, re.M)
    return (user.group(1).strip(), pw.group(1).strip()) if user and pw else None


def configure_prowlarr(run, ip):
    """Prowlarr hands its indexers to Sonarr, Radarr and Lidarr."""
    key = api_key_xml('prowlarr')
    if not key:
        return run.problem('prowlarr', "no API key in prowlarr/config.xml")
    api = Api(f'http://{ip}:9696/api/v1', {'X-Api-Key': key})
    if not api.up('/system/status', tries=12):
        return run.problem('prowlarr', "not answering on port 9696")
    have = {a['implementation'] for a in api.call('GET', '/applications')}
    for app, (port, *_rest) in ARR.items():
        impl = app.title()
        if impl in have:
            run.fine('prowlarr', f"syncs indexers to {impl}")
            continue
        app_key = api_key_xml(app)
        if not app_key:
            run.problem('prowlarr', f"{impl} has no API key yet: not linked")
            continue

        def add(impl=impl, port=port, app_key=app_key):
            a = from_schema(api, '/applications', impl, impl)
            a['syncLevel'] = 'fullSync'
            set_field(a, 'prowlarrUrl', f'http://{ip}:9696')
            set_field(a, 'baseUrl', f'http://{ip}:{port}')
            set_field(a, 'apiKey', app_key)
            api.call('POST', '/applications', a)
        run.change('prowlarr', f"link {impl} (full sync)", add)


def configure_seerr(run, ip):
    """Seerr: Sonarr requests aren't searched (Seasons fetches a season at a time)."""
    try:
        settings = json.load(open(os.path.join(ROOT, 'overseerr', 'settings.json')))
    except (OSError, ValueError):
        return run.problem('seerr', "no overseerr/settings.json yet: open http://IP:5055 and finish its setup")
    if not settings.get('public', {}).get('initialized'):
        return run.problem('seerr', "not set up yet: open http://IP:5055, sign in with Plex, then run this again")
    api = Api(f'http://{ip}:5055/api/v1', {'X-Api-Key': settings['main']['apiKey']})
    if not api.up('/settings/main', tries=6):
        return run.problem('seerr', "not answering on port 5055")
    for app, prevent in (('sonarr', True), ('radarr', False)):
        servers = api.call('GET', f'/settings/{app}')
        if servers:
            for s in servers:
                if bool(s.get('preventSearch')) != prevent:
                    def fix(s=s, app=app):
                        api.call('PUT', f"/settings/{app}/{s['id']}", {**s, 'preventSearch': prevent})
                    run.change('seerr', f"{s['name']}: prevent search {'on' if prevent else 'off'}", fix)
                else:
                    run.fine('seerr', f"{s['name']}: prevent search {'on' if prevent else 'off'}")
            continue
        port, ver, _k, root, *_ = ARR[app]
        key = api_key_xml(app)
        if not key:
            run.problem('seerr', f"{app} has no API key yet: not added")
            continue

        def add(app=app, port=port, ver=ver, root=root, key=key, prevent=prevent):
            arr = Api(f'http://{ip}:{port}/api/{ver}', {'X-Api-Key': key})
            profiles = arr.call('GET', '/qualityprofile')
            profile = next((p for p in profiles if p['name'] == 'Any' and p.get('upgradeAllowed')),
                           next((p for p in profiles if p.get('upgradeAllowed')), profiles[0]))
            api.call('POST', f'/settings/{app}', {
                'name': app.title(), 'hostname': ip, 'port': port, 'apiKey': key, 'useSsl': False,
                'baseUrl': '', 'activeProfileId': profile['id'], 'activeProfileName': profile['name'],
                'activeDirectory': root, 'is4k': False, 'isDefault': True, 'enableSeasonFolders': True,
                'syncEnabled': True, 'preventSearch': prevent, 'tags': [], 'animeTags': [],
                'tagRequests': False})
        run.change('seerr', f"add {app.title()} (root {root}, prevent search {'on' if prevent else 'off'})", add)


def plex_value(v):
    return '1' if v is True else '0' if v is False else str(v)


def configure_plex(run, ip, token):
    if not token:
        return run.problem('plex', "no PLEX_TOKEN in .env (the installer's Plex step gets one)")
    api = Api(f'http://{ip}:32400', {'X-Plex-Token': token})
    if not api.up('/identity', tries=12):
        return run.problem('plex', "not answering on port 32400")
    current = {s['id']: s.get('value') for s in api.call('GET', '/:/prefs')['MediaContainer'].get('Setting', [])}
    diff = {}
    for k, v in PLEX_PREFS.items():
        if k not in current:
            continue                    # this Plex version doesn't have it
        have = current[k]
        same = (have is v) if isinstance(v, bool) else str(have) == str(v)
        if not same:
            diff[k] = v
    if diff:
        query = urllib.parse.urlencode({k: plex_value(v) for k, v in diff.items()})
        run.change('plex', f"settings: {', '.join(f'{k}={v}' for k, v in diff.items())}",
                   lambda: api.call('PUT', f'/:/prefs?{query}'))
    else:
        run.fine('plex', "settings (media deletion, empty trash, scheduled analysis 2-6 AM, scans)")


def configure_deluge(run):
    """The Label plugin: the apps label their torrents, the Downloads manager reads the labels."""
    try:
        out = subprocess.run(['docker', 'exec', 'delugevpn', 'deluge-console', '-c', '/config', 'plugin --show'],
                             capture_output=True, text=True, timeout=90).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        return run.problem('deluge', f"couldn't ask Deluge ({e})")
    enabled = out.split('Enabled Plugins:')[-1] if 'Enabled Plugins:' in out else ''
    if 'Label' in enabled:
        run.fine('deluge', "Label plugin on")
    elif 'Plugins' not in out:
        run.problem('deluge', "Deluge's daemon didn't answer (VPN still connecting?): run this again later")
    else:
        run.change('deluge', "turn on the Label plugin", lambda: subprocess.run(
            ['docker', 'exec', 'delugevpn', 'deluge-console', '-c', '/config', 'plugin --enable Label'],
            capture_output=True, timeout=90, check=True))


TUNARR_BITRATE = 4000


def configure_tunarr(run, ip, token):
    api = Api(f'http://{ip}:8001/api')
    if not api.up('/media-sources', tries=6):
        return run.problem('tunarr', "not answering on port 8001")
    sources = api.call('GET', '/media-sources') or []
    if any(s.get('type') == 'plex' for s in sources):
        run.fine('tunarr', "has a Plex source")
    elif token:
        run.change('tunarr', f"add Plex source (http://{ip}:32400)", lambda: api.call('POST', '/media-sources', {
            'type': 'plex', 'name': 'Plex', 'uri': f'http://{ip}:32400', 'accessToken': token,
            'sendGuideUpdates': True, 'sendChannelUpdates': False}))
    else:
        run.problem('tunarr', "no Plex source and no PLEX_TOKEN: add one in Tunarr -> Settings -> Sources")
    # Tunarr's library scan freezes its server (and so every live stream) for
    # seconds at a time, so it runs once a day at 4:30 AM instead of every 6
    # hours. It can't be off: playlist copies drop anything Tunarr hasn't
    # scanned, so new episodes would never reach channels.
    want = {'type': 'days', 'daysOfWeek': [0, 1, 2, 3, 4, 5, 6], 'hour': 4, 'minute': 30}
    have = (api.call('GET', '/settings/media-source') or {}).get('scanSchedule')
    if have == want:
        run.fine('tunarr', "library scan daily at 4:30 AM")
    else:
        run.change('tunarr', "library scan daily at 4:30 AM (not every 6 hours)",
                   lambda: api.call('PUT', '/settings/media-source', {'scanSchedule': want}))
    # Every channel is re-encoded on the way to the TV; Tunarr's 2000 kbps
    # default is soft next to ~5000 kbps files. 4000 costs little more CPU
    for tc in api.call('GET', '/transcode_configs') or []:
        if not tc.get('isDefault'):
            continue
        if (tc.get('videoBitRate') or 0) >= TUNARR_BITRATE:
            run.fine('tunarr', f"channels encoded at {tc['videoBitRate']} kbps")
        else:
            body = dict(tc, videoBitRate=TUNARR_BITRATE, videoBufferSize=TUNARR_BITRATE * 2)
            run.change('tunarr', f"encode channels at {TUNARR_BITRATE} kbps (was {tc.get('videoBitRate')})",
                       lambda body=body: api.call('PUT', f"/transcode_configs/{body['id']}", body))


STEPS = ['sonarr', 'radarr', 'lidarr', 'prowlarr', 'deluge', 'seerr', 'plex', 'tunarr']


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument('--check', action='store_true', help='only show what would change')
    ap.add_argument('--only', default='', help=f"comma list of: {', '.join(STEPS)}")
    args = ap.parse_args(argv)
    only = [s.strip() for s in args.only.split(',') if s.strip()] or STEPS
    ip = get_env_value('IP_ADDRESS', '127.0.0.1')
    token = get_env_value('PLEX_TOKEN', '')
    run = Run(args.check)
    for step in only:
        print(f"\n{step.title()}")
        try:
            if step in ARR:
                configure_arr(run, step, ip, token)
            elif step == 'prowlarr':
                configure_prowlarr(run, ip)
            elif step == 'deluge':
                configure_deluge(run)
            elif step == 'seerr':
                configure_seerr(run, ip)
            elif step == 'plex':
                configure_plex(run, ip, token)
            elif step == 'tunarr':
                configure_tunarr(run, ip, token)
            else:
                run.problem(step, "unknown step")
        except (OSError, ValueError, StopIteration, KeyError) as e:
            run.problem(step, f"{type(e).__name__}: {e}")
    verb = 'would change' if args.check else 'changed'
    print(f"\n{len(run.changes)} {verb}, {len(run.ok)} already right, {len(run.problems)} problem(s)")
    for p in run.problems:
        print(f"  ✗ {p}")
    print("\nStill by hand (see docs/INSTALL_MANUAL.md section 4):")
    for b in BY_HAND:
        print(f"  - {b}")
    return 1 if run.problems else 0


if __name__ == '__main__':
    sys.exit(main())
