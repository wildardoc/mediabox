#!/usr/bin/env python3
"""
Add Tunarr to Plex Live TV & DVR with Tunarr's own XMLTV guide.

Plex's setup wizard doesn't always offer the "use an XMLTV guide" option,
and falls back to a cable/satellite lineup that maps Tunarr channels to
unrelated real channels. This script makes the same API calls the wizard
would make for an XMLTV DVR:

  1. Register the Tunarr tuner with Plex (if Plex hasn't detected it yet)
  2. Create a DVR for it using Tunarr's /api/xmltv.xml as the guide
  3. Map every Tunarr channel to its matching guide channel and enable it
  4. Point Tunarr channel logos at TUNARR_LOGO_URL (see below)
  5. Reload the guide

Plex refuses to fetch images from LAN addresses ("not a permitted
destination for a caller-supplied URL"), so logos uploaded in Tunarr
(http://IP_ADDRESS:8001/images/uploads/<file>) show as a generic icon.
If TUNARR_LOGO_URL is set in .env (e.g. https://host/tunarr-logos/), each
channel icon under /images/uploads/ is rewritten to TUNARR_LOGO_URL<file>.
That URL must be a public proxy to Tunarr's /images/uploads/ (the VPS Caddy
does this). Re-run after uploading a new logo in Tunarr.

Safe to re-run: an existing Tunarr DVR is reused, and channels added in
Tunarr since the last run get mapped. Other DVRs (e.g. a real HDHomeRun)
are never touched.

Reads PLEX_URL, PLEX_TOKEN and IP_ADDRESS from the mediabox .env.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from env_config import get_env_value

XMLTV_PROVIDER = 'lineup://tv.plex.providers.epg.xmltv/'


class Plex:
    def __init__(self, url, token, dry_run=False):
        self.url = url.rstrip('/')
        self.token = token
        self.dry_run = dry_run

    def call(self, method, path, params=None):
        query = '?' + urllib.parse.urlencode(params) if params else ''
        if self.dry_run and method != 'GET':
            print(f"   [DRY RUN] {method} {path}{query}")
            return {}
        req = urllib.request.Request(
            f"{self.url}{path}{query}", method=method,
            headers={'X-Plex-Token': self.token, 'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
        return json.loads(body).get('MediaContainer', {}) if body else {}


def find_device(plex, tunarr_url):
    for dev in plex.call('GET', '/media/grabbers/devices').get('Device', []):
        if dev.get('uri', '').rstrip('/') == tunarr_url:
            return dev
    return None


def find_dvr(plex, tunarr_url):
    for dvr in plex.call('GET', '/livetv/dvrs').get('Dvr', []):
        for dev in dvr.get('Device', []):
            if dev.get('uri', '').rstrip('/') == tunarr_url:
                return dvr
    return None


def tunarr_call(tunarr_url, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{tunarr_url}{path}", data=data, method=method,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read() or b'null')


def publish_logos(tunarr_url, logo_url, dry_run):
    """Rewrite Tunarr channel icons from the LAN upload URL to the public proxy.

    Returns (old, new) icon URL pairs for the channels that changed.
    """
    local_prefix = f'{tunarr_url}/images/uploads/'
    wanted = []
    for ch in tunarr_call(tunarr_url, 'GET', '/api/channels'):
        icon = ch.get('icon') or {}
        path = icon.get('path') or ''
        if path.startswith(logo_url):
            continue
        if not path.startswith(local_prefix):
            if path:
                print(f"   Logo for {ch['number']} {ch['name'].strip()} isn't a Tunarr upload - left as {path}")
            continue
        icon['path'] = logo_url + path[len(local_prefix):]
        wanted.append((path, icon['path']))
        if dry_run:
            print(f"   [DRY RUN] logo {ch['number']} {ch['name'].strip()} → {icon['path']}")
            continue
        tunarr_call(tunarr_url, 'PUT', f"/api/channels/{ch['id']}", ch)
        print(f"   Logo {ch['number']} {ch['name'].strip()} → {icon['path']}")
    return wanted


def wait_for_guide(tunarr_url, changes, timeout=90):
    """Tunarr rewrites xmltv.xml shortly after a channel changes; wait for it
    so Plex's reload doesn't pick up the old icon URLs."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with urllib.request.urlopen(f'{tunarr_url}/api/xmltv.xml', timeout=30) as resp:
            xml = resp.read().decode('utf-8', 'replace')
        if all(new in xml and old not in xml for old, new in changes):
            return True
        time.sleep(5)
    return False


def main():
    ip = get_env_value('IP_ADDRESS', '127.0.0.1')
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument('--plex-url', default=get_env_value('PLEX_URL', f'http://{ip}:32400'))
    parser.add_argument('--tunarr-url', default=f'http://{ip}:8001',
                        help='Tunarr address as Plex should reach it (default: http://IP_ADDRESS:8001)')
    parser.add_argument('--logo-url', default=get_env_value('TUNARR_LOGO_URL', ''),
                        help='Public base URL proxying Tunarr /images/uploads/ (default: TUNARR_LOGO_URL from .env)')
    parser.add_argument('--dry-run', action='store_true', help='Show what would change without changing Plex or Tunarr')
    args = parser.parse_args()

    token = get_env_value('PLEX_TOKEN')
    if not token:
        sys.exit("❌ PLEX_TOKEN not set in .env (run scripts/get-plex-token.py first)")

    plex = Plex(args.plex_url, token, args.dry_run)
    tunarr_url = args.tunarr_url.rstrip('/')
    xmltv_url = f'{tunarr_url}/api/xmltv.xml'
    lineup = XMLTV_PROVIDER + urllib.parse.quote(xmltv_url, safe='') + '#Tunarr'

    try:
        device = find_device(plex, tunarr_url)
        if not device:
            print(f"📡 Registering Tunarr tuner {tunarr_url} with Plex")
            plex.call('POST', '/media/grabbers/devices', {'uri': tunarr_url})
            device = find_device(plex, tunarr_url)
            if not device and not args.dry_run:
                sys.exit(f"❌ Plex couldn't add a tuner at {tunarr_url} - is Tunarr running?")
        if device:
            print(f"✅ Tuner: {device.get('make')} {device.get('model')} at {tunarr_url} (device {device.get('key')})")

        dvr = find_dvr(plex, tunarr_url)
        if dvr:
            print(f"✅ Existing DVR {dvr.get('key')}: {dvr.get('lineupTitle') or dvr.get('lineup')}")
            if not dvr.get('lineup', '').startswith(XMLTV_PROVIDER):
                print("⚠️  This DVR uses a non-XMLTV guide. Plex can't switch a DVR's guide type;")
                print("   delete it under Settings → Live TV & DVR and re-run this script.")
                return 1
        else:
            print(f"📺 Creating DVR with XMLTV guide {xmltv_url}")
            plex.call('POST', '/livetv/dvrs', {
                'device': device['uuid'] if device else 'device://tv.plex.grabbers.hdhomerun/Tunarr',
                'lineup': lineup,
                'language': 'eng',
                # The setup wizard always sends a country; match wizard-made DVRs
                'country': 'usa',
            })
            dvr = find_dvr(plex, tunarr_url)

        if not device or not dvr:
            print("ℹ️  Dry run: stopping before channel mapping")
            return 0

        channels = plex.call('GET', f"/media/grabbers/devices/{device['key']}/channels").get('DeviceChannel', [])
        guide = plex.call('GET', '/livetv/epg/lineupchannels', {'lineup': lineup}).get('Lineup', [{}])[0].get('Channel', [])
        guide_by_id = {ch.get('identifier'): ch for ch in guide}

        params = {}
        enabled = []
        for ch in channels:
            ident = ch.get('identifier')
            match = guide_by_id.get(ident)
            if not match:
                print(f"⚠️  Channel {ident} ({ch.get('name')}) has no guide entry yet - skipped")
                continue
            params[f'channelMappingByKey[{ident}]'] = match['key']
            params[f'channelMapping[{ident}]'] = match['identifier']
            enabled.append(ident)
            print(f"   {ident}: {ch.get('name')} → {match.get('title')}")
        if not enabled:
            print("⚠️  No Tunarr channels to map - create channels in Tunarr, then re-run")
            return 0
        params['channelsEnabled'] = ','.join(enabled)
        plex.call('PUT', f"/media/grabbers/devices/{device['key']}/channelmap", params)

        if args.logo_url:
            logo_url = args.logo_url.rstrip('/') + '/'
            print(f"🖼️  Channel logos via {logo_url}")
            changed = publish_logos(tunarr_url, logo_url, args.dry_run)
            if changed and not args.dry_run and not wait_for_guide(tunarr_url, changed):
                print("⚠️  Tunarr hasn't rewritten its guide with the new logos yet;"
                      " re-run in a minute so Plex picks them up")
        else:
            print("ℹ️  TUNARR_LOGO_URL not set - channel logos left as-is (Plex won't load LAN logo URLs)")
        plex.call('POST', f"/livetv/dvrs/{dvr['key']}/reloadGuide")
        done = 'Would map {} channel(s) and reload' if args.dry_run else 'Mapped {} channel(s) and reloaded'
        print(f"✅ {done.format(len(enabled))} the guide for DVR {dvr['key']}")
    except urllib.error.HTTPError as e:
        sys.exit(f"❌ Plex API error {e.code} on {e.url}")
    except urllib.error.URLError as e:
        sys.exit(f"❌ Can't reach Plex at {args.plex_url}: {e.reason}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
