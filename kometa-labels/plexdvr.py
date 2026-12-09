"""Plex Live TV: show the Tunarr channels in Plex, with their logos.

Ported from scripts/plex_tunarr_dvr.py, which the app replaces:
  1. register the Tunarr tuner with Plex (if Plex hasn't found it)
  2. create a DVR for it with Tunarr's own XMLTV guide (Plex's wizard may
     fall back to a cable lineup that maps channels to unrelated ones)
  3. map every channel on Tunarr's tuner lineup to its guide entry and turn
     it on (hidden channels aren't on the lineup, so they drop out)
  4. point channel logos at the public proxy (TUNARR_LOGO_URL): Plex won't
     fetch images from LAN addresses, so a logo uploaded to Tunarr
     (http://<ip>:8001/images/uploads/<file>) shows as a generic icon
  5. reload the guide (Plex otherwise re-reads it once a day)

Other DVRs (a real HDHomeRun, say) are never touched.
"""
import json
import time
import urllib.parse
import urllib.request

XMLTV_PROVIDER = "lineup://tv.plex.providers.epg.xmltv/"


class Plex:
    def __init__(self, url, token, dry_run=False, log=print):
        self.url, self.token, self.dry_run, self.log = url.rstrip("/"), token, dry_run, log

    def call(self, method, path, params=None):
        query = "?" + urllib.parse.urlencode(params) if params else ""
        if self.dry_run and method != "GET":
            self.log(f"  (would {method} {path})")
            return {}
        req = urllib.request.Request(f"{self.url}{path}{query}", method=method,
                                     headers={"X-Plex-Token": self.token, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
        return json.loads(body).get("MediaContainer", {}) if body else {}


def _find_device(plex, tunarr_url):
    for dev in plex.call("GET", "/media/grabbers/devices").get("Device", []):
        if dev.get("uri", "").rstrip("/") == tunarr_url:
            return dev
    return None


def _find_dvr(plex, tunarr_url):
    for dvr in plex.call("GET", "/livetv/dvrs").get("Dvr", []):
        if any(d.get("uri", "").rstrip("/") == tunarr_url for d in dvr.get("Device", [])):
            return dvr
    return None


def publish_logos(tunarr, tunarr_url, logo_url, dry_run, log=print):
    """Rewrite channel icons from Tunarr's LAN upload address to the public
    proxy. Returns (old, new) URL pairs."""
    local = f"{tunarr_url}/images/uploads/"
    changed = []
    for ch in tunarr("GET", "/api/channels") or []:
        icon = ch.get("icon") or {}
        path = icon.get("path") or ""
        if not path.startswith(local):
            continue
        icon["path"] = logo_url + path[len(local):]
        changed.append((path, icon["path"]))
        if dry_run:
            log(f"  (would point the logo of {ch['number']} {ch['name'].strip()} at the public proxy)")
            continue
        tunarr("PUT", f"/api/channels/{ch['id']}", ch)
        log(f"  logo {ch['number']} {ch['name'].strip()} -> {icon['path']}")
    return changed


def _wait_for_guide(tunarr_url, changes, timeout=90):
    """Tunarr rewrites its guide shortly after a channel changes; wait, so
    Plex's reload doesn't pick up the old logo addresses."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with urllib.request.urlopen(f"{tunarr_url}/api/xmltv.xml", timeout=30) as resp:
            xml = resp.read().decode("utf-8", "replace")
        if all(new in xml and old not in xml for old, new in changes):
            return True
        time.sleep(5)
    return False


def update_plex(plex_url, token, tunarr, tunarr_url, logo_url="", dry_run=False, log=print):
    """Steps 1-5 above. Returns {"mapped": [...], "skipped": [...], ...}."""
    plex = Plex(plex_url, token, dry_run, log)
    tunarr_url = tunarr_url.rstrip("/")
    xmltv = f"{tunarr_url}/api/xmltv.xml"
    lineup = XMLTV_PROVIDER + urllib.parse.quote(xmltv, safe="") + "#Tunarr"
    out = {"mapped": [], "skipped": [], "logos": 0, "dry_run": dry_run}
    device = _find_device(plex, tunarr_url)
    if not device:
        log(f"Registering the Tunarr tuner {tunarr_url} with Plex")
        plex.call("POST", "/media/grabbers/devices", {"uri": tunarr_url})
        device = _find_device(plex, tunarr_url)
    dvr = _find_dvr(plex, tunarr_url)
    if dvr and not dvr.get("lineup", "").startswith(XMLTV_PROVIDER):
        raise ValueError("Plex's Tunarr DVR uses a cable/satellite guide, which Plex can't switch. Delete it "
                         "under Settings > Live TV & DVR, then update again.")
    if not dvr:
        log(f"Creating a Plex DVR with Tunarr's guide {xmltv}")
        plex.call("POST", "/livetv/dvrs", {"device": device["uuid"] if device else "device://tv.plex.grabbers.hdhomerun/Tunarr",
                                           "lineup": lineup, "language": "eng", "country": "usa"})
        dvr = _find_dvr(plex, tunarr_url)
    if not device or not dvr:
        out["note"] = "Plex has no Tunarr tuner or DVR yet" + (" (dry run)" if dry_run else "")
        return out
    channels = plex.call("GET", f"/media/grabbers/devices/{device['key']}/channels").get("DeviceChannel", [])
    guide = plex.call("GET", "/livetv/epg/lineupchannels", {"lineup": lineup}).get("Lineup", [{}])[0].get("Channel", [])
    by_id = {c.get("identifier"): c for c in guide}
    params = {}
    for ch in channels:
        ident = ch.get("identifier")
        match = by_id.get(ident)
        if not match:
            out["skipped"].append(f"{ident} {ch.get('name')}")
            continue
        params[f"channelMappingByKey[{ident}]"] = match["key"]
        params[f"channelMapping[{ident}]"] = match["identifier"]
        out["mapped"].append(f"{ident} {ch.get('name')}")
    if out["mapped"]:
        params["channelsEnabled"] = ",".join(m.split(" ", 1)[0] for m in out["mapped"])
        plex.call("PUT", f"/media/grabbers/devices/{device['key']}/channelmap", params)
    if logo_url:
        changed = publish_logos(tunarr, tunarr_url, logo_url.rstrip("/") + "/", dry_run, log)
        out["logos"] = len(changed)
        if changed and not dry_run and not _wait_for_guide(tunarr_url, changed):
            log("Tunarr hasn't rewritten its guide with the new logos yet; Plex picks them up at the next update")
    plex.call("POST", f"/livetv/dvrs/{dvr['key']}/reloadGuide")
    log(f"Plex: {'would map' if dry_run else 'mapped'} {len(out['mapped'])} channels"
        f"{', skipped ' + ', '.join(out['skipped']) if out['skipped'] else ''}; "
        f"{'would reload' if dry_run else 'reloaded'} the guide")
    return out
