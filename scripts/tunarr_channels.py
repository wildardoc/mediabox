#!/usr/bin/env python3
"""
Create and update Tunarr channels from scripts/tunarr_channels.yml.

Each channel becomes a slot schedule that Tunarr rebuilds every day
(rebuildEachCycle), built from Plex TV shows and Plex playlists (synced into
Tunarr as custom shows). Run it after editing the YAML; it is safe to re-run:

  - missing custom shows (one per playlist) and channels are created
  - a channel's schedule is only re-applied when its definition changed,
    because applying a schedule restarts the channel's lineup
  - channels not in the YAML are never touched
  - when anything changed, the Plex guide is reloaded (plex_tunarr_dvr.py),
    since Plex otherwise keeps showing the old lineup until its daily refresh
  - a channel with a season (e.g. Halloween) is hidden outside its dates:
    Tunarr's stealth flag drops it from the tuner lineup and guide, and
    scripts/plex_tunarr_dvr.py is re-run so Plex shows or hides it

Then run scripts/plex_tunarr_dvr.py so Plex maps any new channels.

Run daily with --seasons-only (cron) to switch seasonal channels on and off
without touching any schedules.

Reads IP_ADDRESS from the mediabox .env (Tunarr at http://IP_ADDRESS:8001).
"""

import argparse
import datetime
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import yaml

from env_config import get_env_value

HERE = os.path.dirname(os.path.abspath(__file__))
DAY_MS = 86_400_000
ORDERS = {'next', 'shuffle', 'ordered_shuffle', 'alphanumeric', 'chronological'}


class Tunarr:
    def __init__(self, url, dry_run=False):
        self.url = url.rstrip('/')
        self.dry_run = dry_run

    def call(self, method, path, body=None, write=False):
        if write and self.dry_run:
            return None
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json'} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.read()[:500].decode('utf-8', 'replace')
            # Tunarr's custom-show sync works but fails to serialize its reply
            if e.code == 500 and 'FST_ERR_RESPONSE_SERIALIZATION' in detail:
                return None
            raise RuntimeError(f"Tunarr {method} {path} -> {e.code}: {detail}") from None
        return json.loads(raw) if raw else None


def plex_media_source(tunarr):
    sources = [s for s in tunarr.call('GET', '/api/media-sources') if s.get('type') == 'plex']
    if not sources:
        sys.exit("❌ Tunarr has no Plex media source")
    return sources[0]


def load_shows(tunarr, source):
    """Map Plex show title -> (Tunarr show id, episode count) from Tunarr's index."""
    shows = {}
    for lib in source.get('libraries', []):
        if lib.get('mediaType') != 'shows':
            continue
        offset = 0
        while True:
            page = tunarr.call('GET', f"/api/media-libraries/{lib['id']}/programs?limit=1000&offset={offset}")
            for item in page['result']:
                prog = item['program']
                show = prog.get('show') or {}
                if isinstance(show, str):
                    show = json.loads(show)
                title, sid = show.get('title'), prog.get('showId')
                if title and sid:
                    entry = shows.setdefault(title, [sid, 0])
                    entry[1] += 1
            offset += len(page['result'])
            if not page['result'] or offset >= page['total']:
                break
    return shows


def custom_show_for(tunarr, source, playlist_title, cache):
    """Return (custom show id, item count) synced to the named Plex playlist,
    creating the custom show if needed."""
    if 'playlists' not in cache:
        listing = tunarr.call('GET', f"/api/plex/{source['id']}/playlists")
        listing = listing.get('result', []) if isinstance(listing, dict) else listing
        cache['playlists'] = {p['title']: p['externalId'] for p in listing}
        cache['custom'] = {s.get('syncExternalPlaylistId'): s for s in tunarr.call('GET', '/api/custom-shows')}
    pid = cache['playlists'].get(playlist_title)
    if not pid:
        raise LookupError(f"Plex playlist '{playlist_title}' not found (has Kometa created it?)")
    show = cache['custom'].get(pid)
    if show:
        return show['id'], show.get('contentCount') or 0
    print(f"   + custom show '{playlist_title}' (synced to Plex playlist {pid})")
    if tunarr.dry_run:
        return f'dry-run:{pid}', 1
    show = tunarr.call('POST', '/api/custom-shows', {
        'name': playlist_title, 'programs': [],
        'syncMediaSourceId': source['id'], 'syncMediaSourceType': 'plex',
        'syncExternalPlaylistId': pid}, write=True)
    cache['custom'][pid] = show
    return show['id'], show.get('contentCount') or 0


def _prefixes(value):
    return [value] if isinstance(value, str) else list(value or [])


def search_filter(spec):
    """Tunarr search filter for a 'search' slot: episodes of shows whose title
    starts with any `episodes_of` prefix, plus movies whose title starts with
    any `movies` prefix. A raw Tunarr `filter` can be given instead."""
    if spec.get('filter'):
        return spec['filter']

    def value(key, op, val):
        return {'type': 'value', 'fieldSpec': {'key': key, 'type': 'string', 'op': op, 'value': val}}
    parts = []
    for p in _prefixes(spec.get('episodes_of')):
        parts.append({'type': 'op', 'op': 'and', 'children': [
            value('type', '=', ['episode']), value('grandparent.title', 'starts with', [p])]})
    for p in _prefixes(spec.get('movies')):
        parts.append({'type': 'op', 'op': 'and', 'children': [
            value('type', '=', ['movie']), value('title', 'starts with', [p])]})
    if not parts:
        raise ValueError(f"search slot '{spec['search']}' needs episodes_of and/or movies")
    return parts[0] if len(parts) == 1 else {'type': 'op', 'op': 'or', 'children': parts}


def smart_collection_for(tunarr, spec, cache):
    """Return (smart collection id, item count), creating or updating the
    Tunarr smart collection named by the slot. It's a saved search, so new
    episodes and films that match join automatically."""
    name, filt = spec['search'], search_filter(spec)
    if 'smart' not in cache:
        cache['smart'] = {s['name']: s for s in tunarr.call('GET', '/api/smart_collections') or []}
    found = tunarr.call('POST', '/api/programs/search', {
        'query': {'query': None, 'filter': filt}, 'limit': 1, 'page': 1})
    count = found.get('totalHits', 0)
    existing = cache['smart'].get(name)
    body = {'name': name, 'keywords': '', 'filter': filt}
    if existing:
        sid = existing.get('uuid') or existing.get('id')
        if existing.get('filter') != filt:
            print(f"   ~ updating search '{name}'")
            tunarr.call('PUT', f"/api/smart_collections/{sid}", body, write=True)
        return sid, count
    print(f"   + search '{name}' ({count} matches)")
    if tunarr.dry_run:
        return f'dry-run:{name}', count
    created = tunarr.call('POST', '/api/smart_collections', body, write=True) or {}
    if not (created.get('uuid') or created.get('id')):
        created = {s['name']: s for s in tunarr.call('GET', '/api/smart_collections')}[name]
    cache['smart'][name] = created
    return created.get('uuid') or created.get('id'), count


def build_schedule(channel, tunarr, source, shows, cache):
    distribution = channel.get('distribution', 'weighted')
    default_order = channel.get('order')
    pad = int(channel.get('pad_minutes', 5)) * 60_000
    slots, signature = [], []
    for spec in channel['slots']:
        # Shows default to air-date order: Tunarr's "next" starts with the
        # Specials season in a jumbled order. Playlists keep their own order.
        order = spec.get('order', default_order or (
            'chronological' if 'show' in spec or 'search' in spec else 'next'))
        if order not in ORDERS:
            raise ValueError(f"{channel['name']}: unknown order '{order}'")
        if 'show' in spec:
            if spec['show'] not in shows:
                raise LookupError(f"{channel['name']}: show '{spec['show']}' isn't in Tunarr's library index")
            sid, count = shows[spec['show']]
            slot = {'type': 'show', 'showId': sid}
        elif 'search' in spec:
            sid, count = smart_collection_for(tunarr, spec, cache)
            slot = {'type': 'smart-collection', 'smartCollectionId': sid}
        else:
            sid, count = custom_show_for(tunarr, source, spec['playlist'], cache)
            slot = {'type': 'custom-show', 'customShowId': sid}
        if count == 0:
            print(f"   ⚠️  {spec.get('show') or spec.get('playlist') or spec.get('search')} is empty - skipped")
            continue
        weight = spec.get('weight', count if distribution == 'weighted' else 1)
        # Sequential: play the whole source before moving to the next slot
        program_count = count if distribution == 'sequential' and len(channel['slots']) > 1 else 1
        slot.update(id=str(uuid.uuid4()), order=order, weight=weight, cooldownMs=0,
                    durationSpec={'type': 'dynamic', 'programCount': program_count})
        slots.append(slot)
        # Item counts change as libraries grow; only explicit weights are part
        # of the definition, so new episodes don't force a schedule reset
        signature.append([slot['type'], sid, order, spec.get('weight'), distribution == 'sequential'])
    schedule = {
        'type': 'random', 'flexPreference': 'end', 'maxDays': 1, 'periodMs': DAY_MS,
        'padMs': pad, 'padStyle': 'episode', 'slots': slots,
        'randomDistribution': 'none' if distribution == 'sequential' else 'weighted',
    }
    signature.append([distribution, pad])
    return schedule, hashlib.sha1(json.dumps(signature).encode()).hexdigest()[:12]


def find_or_create_channel(tunarr, channel, existing):
    for ch in existing:
        if ch['name'].strip() == channel['name']:
            return ch, False
    taken = {c['number'] for c in existing}
    number = channel.get('number')
    if number in taken or number is None:
        number = max(taken | {0}) + 1
    print(f"   + channel {number} {channel['name']}")
    if tunarr.dry_run:
        return {'id': None, 'name': channel['name'], 'number': number}, True
    template = tunarr.call('GET', f"/api/channels/{existing[0]['id']}") if existing else {}
    new = {k: v for k, v in template.items() if k not in ('programs', 'sessions', 'programCount')}
    new.update(id=str(uuid.uuid4()), name=channel['name'], number=number, duration=0,
               startTime=int(time.time() // 1800 * 1800 * 1000),
               icon={'path': '', 'width': 0, 'duration': 0, 'position': 'bottom-right',
                     'useDefaultIconFallback': True})
    created = tunarr.call('POST', '/api/channels', {'type': 'new', 'channel': new}, write=True)
    existing.append(created)
    return created, True


# The off-air screen is encoded at the picture's own size and pixel format, so
# a 512x512 RGBA logo became a 512x512 High 4:4:4 stream in the middle of a
# 1080p channel: Plex's live session died at every hand-over between a show
# and the logo ("live session has ended"). A 1920x1080 JPEG encodes as plain
# High 4:2:0 1080p like the shows.
OFFLINE_SIZE = (1920, 1080)


def _multipart_upload(tunarr, filename, data, mime):
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f'Content-Type: {mime}\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    req = urllib.request.Request(f"{tunarr.url}/api/upload/image", data=body, method='POST',
                                 headers={'Content-Type': f'multipart/form-data; boundary={boundary}'})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read())


def offline_frame(tunarr, logo_url, frames):
    """URL of a full-frame 1080p JPEG of the logo (centered on black, half the
    frame tall), uploaded to Tunarr once and remembered in `frames`."""
    key = logo_url.rsplit('/', 1)[-1]
    if frames.get(key):
        return frames[key]
    w, h = OFFLINE_SIZE
    with tempfile.TemporaryDirectory() as tmp:
        src, out = os.path.join(tmp, 'logo'), os.path.join(tmp, 'offline.jpg')
        with urllib.request.urlopen(logo_url, timeout=60) as resp, open(src, 'wb') as f:
            f.write(resp.read())
        # Flatten any transparency onto black, then 4:2:0 JPEG
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', src, '-f', 'lavfi', '-i', f'color=black:s={w}x{h}',
                        '-filter_complex', f'[0:v]scale=-1:{h // 2}[l];[1:v][l]overlay=(W-w)/2:(H-h)/2:format=auto,'
                        f'format=yuvj420p', '-frames:v', '1', '-q:v', '2', out], check=True)
        with open(out, 'rb') as f:
            uploaded = _multipart_upload(tunarr, f"offline-{os.path.splitext(key)[0]}.jpg", f.read(), 'image/jpeg')
    frames[key] = f"{tunarr.url}/images/uploads/{uploaded['name']}"
    return frames[key]


def offline_logo(tunarr, ch, frames):
    """Show the channel's logo during gaps instead of Tunarr's "Channel Offline"
    card, as a full-frame 1080p picture (see OFFLINE_SIZE). Tunarr draws that
    screen itself, so use its own copy of the upload (not the public proxy
    address the Plex guide needs)."""
    if not ch.get('id'):
        return
    full = tunarr.call('GET', f"/api/channels/{ch['id']}")
    icon = (full.get('icon') or {}).get('path') or ''
    if not icon:
        return
    if '/tunarr-logos/' in icon or '/images/uploads/' in icon:
        icon = f"{tunarr.url}/images/uploads/{icon.rsplit('/', 1)[-1]}"
    if tunarr.dry_run:
        print("   [DRY RUN] would show the channel logo (1080p) while off air")
        return
    try:
        picture = offline_frame(tunarr, icon, frames)
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as e:
        print(f"   ⚠️  couldn't make a 1080p off-air picture ({e}); leaving it as it is")
        return
    offline = full.get('offline') or {}
    if offline.get('mode') == 'pic' and offline.get('picture') == picture:
        return
    full['offline'] = {**offline, 'mode': 'pic', 'picture': picture}
    tunarr.call('PUT', f"/api/channels/{ch['id']}", full, write=True)
    print("   🖼️  off-air screen now shows the channel logo (1080p)")


def _month_day(value):
    month, day = (int(part) for part in str(value).split('-'))
    datetime.date(2000, month, day)    # rejects 13-01, 02-30 (2000 allows 02-29)
    return month, day


ROTATION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'kometa', 'labeler.json')


def rotation_ranges(holiday=None):
    """The holiday rotation set in the Kometa Lists app: every window that's on,
    or one holiday's window."""
    try:
        rows = json.load(open(ROTATION_FILE)).get('rotation') or []
    except (OSError, ValueError):
        rows = []
    rows = [r for r in rows if r.get('on', True) and (holiday is None or r['holiday'] == holiday)]
    if not rows:
        raise ValueError(f"no {'window for ' + holiday if holiday else 'holiday windows'} in the "
                         "Kometa Lists app's holiday rotation")
    return [{'from': r['from'], 'to': r['to']} for r in rows]


def season_ranges(channel):
    """A channel's season as a list of {from, to}: one range or a list of them,
    "rotation" (every holiday window in the Kometa Lists app), or
    {holiday: <name>} (that holiday's window there)."""
    season = channel.get('season')
    if not season:
        return []
    if season == 'rotation':
        return rotation_ranges()
    if isinstance(season, dict) and 'holiday' in season:
        return rotation_ranges(season['holiday'])
    return season if isinstance(season, list) else [season]


def season_text(channel):
    return ', '.join(f"{r['from']} to {r['to']}" for r in season_ranges(channel))


def in_season(channel, today):
    """True if the channel should be on today. season: {from: MM-DD, to: MM-DD}
    or a list of them; both days included; a range like 12-26 to 01-04 runs
    over New Year."""
    ranges = season_ranges(channel)
    if not ranges:
        return True
    day = (today.month, today.day)
    hits = []
    for r in ranges:       # check every range, so a bad one is always reported
        start, end = _month_day(r['from']), _month_day(r['to'])
        hits.append(start <= day <= end if start <= end else (day >= start or day <= end))
    return any(hits)


def apply_season(tunarr, ch, channel, today):
    """Hide the channel (Tunarr stealth) outside its season. Returns True if
    the channel was switched on or off."""
    if not ch.get('id'):
        return False
    stealth = not in_season(channel, today)
    full = tunarr.call('GET', f"/api/channels/{ch['id']}")
    if bool(full.get('stealth')) == stealth:
        if channel.get('season'):
            print("   off season - hidden" if stealth else "   in season - on")
        return False
    verb = 'hiding (off season)' if stealth else 'showing (in season)'
    if tunarr.dry_run:
        print(f"   [DRY RUN] would be {verb}")
        return True
    full['stealth'] = stealth
    tunarr.call('PUT', f"/api/channels/{ch['id']}", full, write=True)
    print(f"   {'🙈' if stealth else '🎉'} {verb}")
    return True


def update_plex(dry_run):
    """Plex only lists channels on Tunarr's tuner lineup, which leaves out
    stealth channels; re-map so it drops or adds them. This also reloads the
    Plex guide, which otherwise only re-reads Tunarr's XMLTV once a day."""
    print("🔁 Updating the Plex channel map...", flush=True)
    cmd = [sys.executable, os.path.join(HERE, 'plex_tunarr_dvr.py')] + (['--dry-run'] if dry_run else [])
    return subprocess.run(cmd).returncode


def apply_schedule(tunarr, channel_id, schedule):
    # Tunarr carries each slot's position over when a schedule is edited, so
    # e.g. changing a show's order would keep its old place. Start clean.
    tunarr.call('DELETE', f"/api/channels/{channel_id}/schedule", write=True)
    preview =tunarr.call('POST', f"/api/channels/{channel_id}/schedule-slots", {'schedule': schedule})
    ids = [item['id'] for item in preview['lineup'] if item.get('id')]
    tunarr.call('POST', f"/api/channels/{channel_id}/programming", {
        'type': 'random', 'programs': ids, 'schedule': schedule,
        'seed': preview['seed'], 'discardCount': preview['discardCount'],
        'rebuildEachCycle': True}, write=True)
    return len(ids)


def main():
    ip = get_env_value('IP_ADDRESS', '127.0.0.1')
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument('--config', default=os.path.join(HERE, 'tunarr_channels.yml'))
    parser.add_argument('--tunarr-url', default=f'http://{ip}:8001')
    parser.add_argument('--state', default=os.path.join(HERE, '..', 'tunarr', 'managed_channels.json'),
                        help='Where applied schedule signatures are kept')
    parser.add_argument('--frames', default=os.path.join(HERE, '..', 'tunarr', 'offline_frames.json'),
                        help='Which 1080p off-air pictures were made for which logos')
    parser.add_argument('--only', action='append', help='Only process this channel (repeatable)')
    parser.add_argument('--force', action='store_true', help='Re-apply schedules even if unchanged (restarts lineups)')
    parser.add_argument('--dry-run', action='store_true', help='Show what would change without changing Tunarr')
    parser.add_argument('--seasons-only', action='store_true',
                        help='Only switch seasonal channels on or off for today (for a daily cron job)')
    parser.add_argument('--date', type=datetime.date.fromisoformat, default=datetime.date.today(),
                        help='Pretend today is YYYY-MM-DD (to check seasons)')
    args = parser.parse_args()

    config = yaml.safe_load(open(args.config))
    tunarr = Tunarr(args.tunarr_url, args.dry_run)
    try:
        state = json.load(open(args.state))
    except (OSError, ValueError):
        state = {}
    try:
        frames = json.load(open(args.frames))
    except (OSError, ValueError):
        frames = {}

    for channel in config['channels']:
        try:
            in_season(channel, args.date)
        except (KeyError, TypeError, ValueError):
            sys.exit(f"❌ {channel['name']}: season needs from: and to: as MM-DD (or a list of those), "
                     f"rotation, or holiday: <name>; got {channel['season']!r} ({sys.exc_info()[1]})")

    if args.seasons_only:
        try:
            existing = tunarr.call('GET', '/api/channels')
        except (RuntimeError, urllib.error.URLError) as e:
            sys.exit(f"❌ Can't talk to Tunarr at {args.tunarr_url}: {e}")
        by_name = {c['name'].strip(): c for c in existing}
        switched = False
        for channel in config['channels']:
            if not channel.get('season') or (args.only and channel['name'] not in args.only):
                continue
            ch = by_name.get(channel['name'])
            if not ch:
                print(f"📺 {channel['name']}\n   ⚠️  not in Tunarr yet - run without --seasons-only")
                continue
            print(f"📺 {channel['name']} ({season_text(channel)})")
            switched |= apply_season(tunarr, ch, channel, args.date)
        return update_plex(args.dry_run) if switched else 0

    try:
        source = plex_media_source(tunarr)
        print("📚 Reading Tunarr's TV show index...")
        shows = load_shows(tunarr, source)
        existing = tunarr.call('GET', '/api/channels')
    except (RuntimeError, urllib.error.URLError) as e:
        sys.exit(f"❌ Can't talk to Tunarr at {args.tunarr_url}: {e}")

    cache, failures, switched = {}, 0, False
    for channel in config['channels']:
        if args.only and channel['name'] not in args.only:
            continue
        print(f"📺 {channel['name']}")
        try:
            schedule, signature = build_schedule(channel, tunarr, source, shows, cache)
            if not schedule['slots']:
                print("   ⚠️  no non-empty sources - skipped")
                continue
            ch, created = find_or_create_channel(tunarr, channel, existing)
            offline_logo(tunarr, ch, frames)
            switched |= apply_season(tunarr, ch, channel, args.date)
            if not created and not args.force and state.get(ch['id']) == signature:
                print("   unchanged")
                continue
            if args.dry_run:
                print(f"   [DRY RUN] would apply a {len(schedule['slots'])}-slot schedule")
                continue
            count = apply_schedule(tunarr, ch['id'], schedule)
            state[ch['id']] = signature
            switched = True    # new lineup: Plex's guide is stale until reloaded
            print(f"   ✅ {len(schedule['slots'])} slots, {count} programs scheduled (rebuilt daily)")
        except (LookupError, ValueError, RuntimeError) as e:
            failures += 1
            print(f"   ❌ {e}")

    if not args.dry_run:
        with open(args.state, 'w') as f:
            json.dump(state, f, indent=1)
        with open(args.frames, 'w') as f:
            json.dump(frames, f, indent=1)
    if switched:
        update_plex(args.dry_run)
    if failures:
        print(f"⚠️  {failures} channel(s) had problems - see above")
        return 1
    print("✅ Done. Run scripts/plex_tunarr_dvr.py to map new channels in Plex.")
    return 0


if __name__ == '__main__':
    sys.exit(main())
