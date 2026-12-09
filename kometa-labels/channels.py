"""Channels: every Tunarr channel, described in the app's own terms.

A channel here is a name, a number, how its sources mix, and its sources:
  show       a Plex TV show (exact title)
  franchise  films and/or shows whose titles start with given words, as one
             timeline in release order (Star Trek, NCIS, Good Witch)
  playlist   a Plex playlist: a list made in this app, or another Kometa
             playlist (the holiday rotation, Kids Animated Movies)
Each source may set its own order and weight.

Mixes:
  weighted    each slot picks a random source, weighted by size (or by the
              weight given), so every source moves through its run at about
              the same pace
  sequential  sources play one after another, each start to finish
  marathon    a random source is picked and played whole (channel 13)

This module only reads. import_channels() turns what Tunarr has now, plus
scripts/tunarr_channels.yml where it covers a channel, into definitions the
app keeps in labeler.json; nothing in Tunarr changes until the app applies
them (a later step).
"""
import json
import os
import re
import time

import yaml

MIXES = ("weighted", "sequential", "marathon")
ORDERS = ("chronological", "next", "shuffle", "ordered_shuffle", "alphanumeric")
YAML_IMPORT = os.environ.get("CHANNELS_IMPORT", "/import/tunarr_channels.yml")


# ------------------------------------------------------------- reading -----

def read_tunarr(tunarr):
    """Every Tunarr channel with its schedule, and what the hand-built ones
    play. Returns (channels by number, custom shows by id, Plex playlist
    titles by ratingKey)."""
    customs = {c["id"]: c for c in tunarr("GET", "/api/custom-shows") or []}
    titles = {}
    for src in tunarr("GET", "/api/media-sources") or []:
        if src.get("type") != "plex":
            continue
        listing = tunarr("GET", f"/api/plex/{src['id']}/playlists") or []
        listing = listing.get("result", []) if isinstance(listing, dict) else listing
        titles.update({str(p["externalId"]): p["title"] for p in listing})
    out = {}
    for ch in tunarr("GET", "/api/channels") or []:
        try:
            schedule = (tunarr("GET", f"/api/channels/{ch['id']}/schedule") or {}).get("schedule")
        except (OSError, ValueError):
            schedule = None
        entry = {"id": ch["id"], "number": ch["number"], "name": ch["name"].strip(),
                 "stealth": bool(ch.get("stealth")), "icon": (ch.get("icon") or {}).get("path") or "",
                 "programs": ch.get("programCount"), "schedule": schedule}
        # A fixed lineup, or a slot playing a custom show that no longer syncs
        # from Plex: look at what it actually plays
        unsynced = [s for s in (schedule or {}).get("slots") or []
                    if s.get("type") == "custom-show"
                    and not (customs.get(s.get("customShowId")) or {}).get("syncExternalPlaylistId")]
        if not schedule or unsynced:
            entry["contents"] = lineup_contents(tunarr, ch["id"])
        out[ch["number"]] = entry
    return out, customs, titles


def lineup_contents(tunarr, channel_id):
    """What a channel's lineup plays: {"shows": {title: episodes},
    "movies": [titles], "special_films": [titles of Specials that are also
    films], "in_release_order": bool}."""
    p = tunarr("GET", f"/api/channels/{channel_id}/programming") or {}
    progs = p.get("programs") or {}
    shows, movies, dates, specials = {}, [], [], set()
    for item in p.get("lineup") or []:
        if item.get("id") not in progs:      # flex gaps have no program
            continue
        x = progs[item["id"]].get("program") or {}
        show = x.get("show") if isinstance(x.get("show"), dict) else x.get("grandparent")
        if x.get("type") == "episode" and isinstance(show, dict) and show.get("title"):
            shows[show["title"]] = shows.get(show["title"], 0) + 1
            season = x.get("season") if isinstance(x.get("season"), dict) else x.get("parent")
            if isinstance(season, dict) and season.get("index") == 0:
                specials.add(x.get("title"))
        elif x.get("type") == "movie" and x.get("title") and x["title"] not in movies:
            movies.append(x["title"])
        if x.get("releaseDate"):
            dates.append(x["releaseDate"])
    # Release order, give or take: a lineup that starts part way through
    # wraps around once, and specials are often placed after their season
    backs = sum(1 for a, b in zip(dates, dates[1:]) if b < a)
    return {"shows": shows, "movies": movies, "special_films": sorted(specials & set(movies)),
            "in_release_order": bool(dates) and backs <= max(1, len(dates) // 10)}


def common_prefix(titles):
    """What every title starts with, ending on a word boundary ("The Good
    Witch" for The Good Witch, The Good Witch's Garden, ...)."""
    if not titles:
        return ""
    prefix = os.path.commonprefix(list(titles))
    # Cut a word in half ("Harr" from Harry/Harrison) back to the last whole word
    if any(len(t) > len(prefix) and t[len(prefix)].isalnum() for t in titles) and prefix[-1:].isalnum():
        prefix = prefix.rsplit(" ", 1)[0] if " " in prefix else ""
    return prefix.rstrip(" :-'")


def filter_prefixes(node, out=None):
    """Show and film title prefixes in a Tunarr smart-collection filter."""
    out = out if out is not None else {"episodes": [], "movies": []}
    if node.get("type") == "op":
        kinds = [c.get("fieldSpec", {}).get("value") for c in node.get("children", [])
                 if c.get("type") == "value" and c.get("fieldSpec", {}).get("key") == "type"]
        movie = any("movie" in (k or []) for k in kinds)
        for c in node.get("children", []):
            spec = c.get("fieldSpec") or {}
            if c.get("type") == "value" and spec.get("key") == "title" and movie:
                out["movies"] += spec.get("value") or []
            else:
                filter_prefixes(c, out)
    elif node.get("type") == "value":
        spec = node.get("fieldSpec") or {}
        if spec.get("key") == "grandparent.title":
            out["episodes"] += spec.get("value") or []
    return out


# ------------------------------------------------------------- import ------

def from_yaml(spec):
    """A channel from scripts/tunarr_channels.yml, in the app's terms."""
    sources = []
    for slot in spec.get("slots") or []:
        if "show" in slot:
            src = {"type": "show", "show": slot["show"]}
        elif "search" in slot:
            name = re.sub(r"\s*\(release order\)$", "", slot["search"])
            src = {"type": "franchise", "name": name,
                   "movies": _as_list(slot.get("movies")), "episodes": _as_list(slot.get("episodes_of"))}
        else:
            src = {"type": "playlist", "playlist": slot["playlist"]}
        for key in ("order", "weight"):
            if key in slot:
                src[key] = slot[key]
        sources.append(src)
    ch = {"number": spec.get("number"), "name": spec["name"],
          "mix": spec.get("distribution", "weighted"), "sources": sources}
    for key in ("order", "season"):
        if spec.get(key):
            ch[key] = spec[key]
    if "pad_minutes" in spec:
        ch["pad_minutes"] = spec["pad_minutes"]
    return ch


def _as_list(v):
    return [v] if isinstance(v, str) else list(v or [])


def from_tunarr(live, customs, titles):
    """A hand-built channel, worked out from its Tunarr schedule or lineup.
    Returns (channel, [notes about what changes when the app takes over])."""
    ch = {"number": live["number"], "name": live["name"], "mix": "weighted", "sources": []}
    notes = []
    schedule = live.get("schedule") or {}
    slots = schedule.get("slots") or []
    contents = live.get("contents")
    if contents and (not schedule or all(s.get("type") == "custom-show" for s in slots)):
        # A fixed lineup, or a copy that no longer syncs: rebuild it from what it plays
        shows, movies = contents["shows"], contents["movies"]
        order = "next" if contents["in_release_order"] else "shuffle"
        if movies:
            prefix = common_prefix(movies)
            ch["sources"].append({"type": "franchise", "name": live["name"].removeprefix("The ").strip(),
                                  "movies": [prefix] if prefix else [],
                                  "episodes": sorted(shows), "order": order})
            if contents["special_films"]:
                notes.append(f"The series' Specials season has its own copies of {len(contents['special_films'])} "
                             "of the films; only the films are played, so they no longer air twice.")
            notes.append(f"Plays one playlist of the {len(movies)} films and "
                         f"{', '.join(sorted(shows)) or 'no shows'} in release order, instead of a copy "
                         "that no longer follows Plex." if prefix else
                         f"{len(movies)} films don't share a title; they need a list of their own.")
            if not prefix:
                ch["needs"] = "a list for its films"
        for title in sorted(shows):
            if not movies:
                ch["sources"].append({"type": "show", "show": title,
                                      "order": "chronological" if contents["in_release_order"] else "shuffle"})
        if not schedule:
            notes.append("Becomes a schedule rebuilt every day from Plex, instead of a fixed list "
                         "(new and converted episodes are picked up; nothing repeats).")
        ch["mix"] = "sequential"
        if schedule.get("padMs") is not None:
            ch["pad_minutes"] = schedule["padMs"] // 60000
        return ch, notes
    marathon = (len(slots) > 1 and schedule.get("randomDistribution") == "none"
                and all((s.get("durationSpec") or {}).get("programCount", 1) > 1 for s in slots))
    if marathon:
        ch["mix"] = "marathon"
    elif schedule.get("randomDistribution") == "none":
        ch["mix"] = "sequential"
    for s in slots:
        src = None
        if s.get("type") == "custom-show":
            cs = customs.get(s.get("customShowId")) or {}
            title = titles.get(str(cs.get("syncExternalPlaylistId"))) or cs.get("name")
            src = {"type": "playlist", "playlist": title}
        elif s.get("type") == "smart-collection":
            sc = s.get("smartCollection") or {}
            found = filter_prefixes(sc.get("filter") or {})
            src = {"type": "franchise", "name": sc.get("name") or live["name"],
                   "movies": found["movies"], "episodes": found["episodes"]}
            notes.append(f"Uses the {src['name']} franchise playlist instead of Tunarr's “{sc.get('name')}” "
                         "search, which kept old copies of converted episodes.")
        elif s.get("type") == "show":
            src = {"type": "show", "show": (s.get("show") or {}).get("title")}
        if not src:
            notes.append(f"A {s.get('type')} slot can't be described yet; it's left out.")
            continue
        if s.get("order") and s["order"] != "next":
            src["order"] = s["order"]
        if not marathon and s.get("weight") not in (None, 1) and len(slots) > 1:
            src["weight"] = s["weight"]
        ch["sources"].append(src)
    if schedule.get("padMs") is not None:
        ch["pad_minutes"] = schedule["padMs"] // 60000
    return ch, notes


def show_notes(ch):
    shows = [s for s in ch["sources"] if s["type"] == "show"]
    if not shows:
        return []
    return [f"Plays {'each show' if len(shows) > 1 else shows[0]['show']} from "
            f"{'its own' if len(shows) > 1 else 'a'} playlist instead of straight from Tunarr's index, "
            "so converted episodes don't repeat."]


def import_channels(tunarr, yaml_path=YAML_IMPORT):
    """Definitions for every Tunarr channel: from tunarr_channels.yml where
    it has the channel, otherwise worked out from Tunarr."""
    live, customs, titles = read_tunarr(tunarr)
    try:
        with open(yaml_path) as f:
            managed = (yaml.safe_load(f) or {}).get("channels") or []
    except OSError:
        managed = []
    by_name = {c["name"]: c for c in managed}
    out = []
    for number in sorted(live):
        lv = live[number]
        spec = by_name.get(lv["name"])
        if spec:
            ch, notes = from_yaml(spec), []
            ch["number"] = number
            how = "scripts/tunarr_channels.yml"
            if any(s["type"] == "franchise" for s in ch["sources"]):
                notes.append("Uses a franchise playlist (films and shows in release order) instead of "
                             "Tunarr's search, which keeps old copies of converted episodes.")
        else:
            ch, notes = from_tunarr(lv, customs, titles)
            how = "Tunarr (built by hand)"
        notes = show_notes(ch) + notes
        ch["imported"] = {"from": how, "at": time.time(), "notes": notes}
        out.append(ch)
    return out


# ------------------------------------------------------------- views -------

def describe_source(src):
    if src["type"] == "show":
        return src["show"]
    if src["type"] == "playlist":
        return src["playlist"]
    parts = []
    if src.get("movies"):
        parts.append("films starting " + " or ".join(f"“{p}”" for p in src["movies"]))
    if src.get("episodes"):
        parts.append("shows starting " + " or ".join(f"“{p}”" for p in src["episodes"]))
    return f"{src['name']}: " + " and ".join(parts)


def source_size(src, lib, playlists):
    """How many items a source holds now (None if unknown)."""
    if src["type"] == "playlist":
        return playlists.get(src["playlist"])
    if not lib:
        return None
    if src["type"] == "show":
        return next((s.get("count") for s in lib["shows"] if s["title"] == src["show"]), 0)
    n = sum(s.get("count") or 0 for s in lib["shows"]
            if any(s["title"].startswith(p) for p in src.get("episodes") or []))
    n += sum(1 for m in lib["movies"] if any(m["title"].startswith(p) for p in src.get("movies") or []))
    return n


def season_text(season, rotation):
    if not season:
        return ""
    if season == "rotation":
        return "on during every holiday window"
    if isinstance(season, dict) and "holiday" in season:
        row = next((r for r in rotation if r["holiday"] == season["holiday"]), None)
        return f"on during {season['holiday']}" + (f" ({row['from']} to {row['to']})" if row else "")
    ranges = season if isinstance(season, list) else [season]
    return "on " + ", ".join(f"{r['from']} to {r['to']}" for r in ranges)


def view(defs, live, lib, playlists, rotation, list_of_playlist):
    """The Channels page: each definition with what Tunarr has now."""
    rows = []
    for ch in defs:
        lv = live.get(ch["number"]) or {}
        sources = []
        for src in ch["sources"]:
            entry = dict(src, text=describe_source(src), size=source_size(src, lib, playlists))
            if src["type"] == "playlist":
                entry["list"] = list_of_playlist.get(src["playlist"])
                entry["missing"] = src["playlist"] not in playlists
            sources.append(entry)
        rows.append(dict(ch, sources=sources, season_text=season_text(ch.get("season"), rotation),
                         live={"exists": bool(lv), "hidden": lv.get("stealth"), "icon": lv.get("icon"),
                               "programs": lv.get("programs"), "scheduled": bool(lv.get("schedule"))}))
    extra = [{"number": n, "name": lv["name"]} for n, lv in sorted(live.items())
             if n not in {c["number"] for c in defs}]
    return {"channels": rows, "unknown": extra}


def dump(defs):
    return json.dumps(defs, indent=1)


# ------------------------------------------------------------- applying ----
#
# A channel becomes a Tunarr slot schedule that Tunarr rebuilds every day
# (rebuildEachCycle), with one slot per source. Every source plays from a
# Plex playlist through a Tunarr custom show synced to it, so Tunarr never
# plays from its own library index (which keeps old copies of converted
# episodes).

DAY_MS = 86_400_000
TEST_FIRST = 90          # the test copy's channels: 90 + real number - 1


def source_playlist_title(src, prefix=""):
    """The Plex playlist a source plays. Show and franchise playlists are the
    app's own (the test copy's carry the TEST prefix); other playlists are
    Kometa's, which the test copy reads as they are."""
    import playlists
    own = playlists.playlist_title(src)
    return prefix + own if own else src["playlist"]


class Tunarr:
    """Caches for one apply run."""

    def __init__(self, call):
        self.call = call
        src = [s for s in call("GET", "/api/media-sources") or [] if s.get("type") == "plex"]
        if not src:
            raise ValueError("Tunarr has no Plex media source")
        self.source = src[0]
        listing = call("GET", f"/api/plex/{self.source['id']}/playlists") or []
        listing = listing.get("result", []) if isinstance(listing, dict) else listing
        self.playlist_ids = {p["title"]: str(p["externalId"]) for p in listing}
        self.customs = {}
        for cs in call("GET", "/api/custom-shows") or []:
            if cs.get("syncExternalPlaylistId"):
                # Several copies of one playlist: use the first
                self.customs.setdefault(str(cs["syncExternalPlaylistId"]), cs)
        self.channels = call("GET", "/api/channels") or []

    def custom_show(self, title, name, sync=False, log=print):
        """(id, item count) of the custom show copying Plex playlist `title`,
        made (named `name`) if missing. sync: have Tunarr re-copy it now."""
        pid = self.playlist_ids.get(title)
        if not pid:
            raise LookupError(f"Plex playlist “{title}” not found")
        cs = self.customs.get(pid)
        if not cs:
            cs = self.call("POST", "/api/custom-shows", {
                "name": name, "programs": [], "syncMediaSourceId": self.source["id"],
                "syncMediaSourceType": "plex", "syncExternalPlaylistId": pid}) or {}
            if not cs.get("id"):      # the reply may come back empty: look it up
                cs = next(c for c in self.call("GET", "/api/custom-shows")
                          if str(c.get("syncExternalPlaylistId")) == pid and c["name"] == name)
            self.customs[pid] = cs
            log(f"  + Tunarr copy of “{title}”")
            sync = True
        if sync:
            self.call("POST", f"/api/custom-shows/{cs['id']}/sync")
            cs = self.call("GET", f"/api/custom-shows/{cs['id']}") or cs
            self.customs[pid] = cs
        return cs["id"], cs.get("contentCount") or 0


def build_schedule(ch, t, prefix="", log=print):
    """Tunarr schedule for a channel, and a signature of its definition
    (sizes left out, so growing playlists don't reset the channel)."""
    mix = ch.get("mix", "weighted")
    if mix not in MIXES:
        raise ValueError(f"{ch['name']}: unknown mix “{mix}”")
    slots, signature = [], []
    for src in ch["sources"]:
        title = source_playlist_title(src, prefix)
        own = src["type"] in ("show", "franchise")
        cid, count = t.custom_show(title, title, sync=own, log=log)
        if not count:
            log(f"  ! {title} is empty - left out")
            continue
        order = src.get("order") or ch.get("order") or "next"
        if order not in ORDERS:
            raise ValueError(f"{ch['name']}: unknown order “{order}”")
        # Tunarr has no air-date order for a playlist; the app's playlists are
        # already in air-date order, so playing them in order is the same
        if order == "chronological":
            order = "next"
        whole = mix == "marathon" or (mix == "sequential" and len(ch["sources"]) > 1)
        weight = src.get("weight") or (count if mix == "weighted" else 1)
        slots.append({"type": "custom-show", "customShowId": cid, "id": str(__import__("uuid").uuid4()),
                      "order": order, "direction": "asc", "weight": weight, "cooldownMs": 0,
                      "durationSpec": {"type": "dynamic", "programCount": count if whole else 1}})
        signature.append([cid, order, src.get("weight"), whole])
    pad = int(ch.get("pad_minutes", 5)) * 60_000
    schedule = {"type": "random", "flexPreference": "end", "maxDays": 1, "periodMs": DAY_MS,
                "padMs": pad, "padStyle": "episode", "slots": slots,
                "randomDistribution": "weighted" if mix == "weighted" else "none"}
    signature.append([mix, pad])
    import hashlib
    return schedule, hashlib.sha1(json.dumps(signature).encode()).hexdigest()[:12]


def find_or_create_channel(t, number, name, hidden=False, log=print):
    for c in t.channels:
        if c["number"] == number:
            return c, False
    template = t.call("GET", f"/api/channels/{t.channels[0]['id']}") if t.channels else {}
    new = {k: v for k, v in template.items() if k not in ("programs", "sessions", "programCount")}
    import uuid
    new.update(id=str(uuid.uuid4()), name=name, number=number, duration=0, stealth=hidden,
               startTime=int(time.time() // 1800 * 1800 * 1000),
               icon={"path": "", "width": 0, "duration": 0, "position": "bottom-right",
                     "useDefaultIconFallback": True},
               offline={"mode": "pic", "picture": "", "soundtrack": ""})
    created = t.call("POST", "/api/channels", {"type": "new", "channel": new})
    if not (created or {}).get("id"):
        created = next(c for c in t.call("GET", "/api/channels") if c["number"] == number)
    t.channels.append(created)
    log(f"  + channel {number} {name}" + (" (hidden)" if hidden else ""))
    return created, True


def apply_schedule(t, channel_id, schedule):
    # Tunarr carries each slot's position over when a schedule is edited
    # (a changed order would keep its old place), so start clean
    try:
        t.call("DELETE", f"/api/channels/{channel_id}/schedule")
    except Exception:  # noqa: BLE001 - a fixed lineup has no schedule
        pass
    preview = t.call("POST", f"/api/channels/{channel_id}/schedule-slots", {"schedule": schedule})
    ids = [i["id"] for i in preview["lineup"] if i.get("id")]
    t.call("POST", f"/api/channels/{channel_id}/programming", {
        "type": "random", "programs": ids, "schedule": schedule, "seed": preview["seed"],
        "discardCount": preview["discardCount"], "rebuildEachCycle": True})
    return len(ids)


def apply_channels(call, defs, applied, test_prefix="", only=None, force=False, log=print):
    """Make Tunarr match the definitions. applied: {channel id: signature}
    of schedules already applied (updated in place). test_prefix: the test
    copy's run, on hidden channels TEST_FIRST and up named with the prefix,
    playing the TEST playlists. Returns one result per channel."""
    t = Tunarr(call)
    results = []
    for ch in defs:
        if only and ch["number"] not in only:
            continue
        number = TEST_FIRST + ch["number"] - 1 if test_prefix else ch["number"]
        name = test_prefix + ch["name"]
        log(f"{number} {name}")
        r = {"number": number, "name": name}
        try:
            schedule, signature = build_schedule(ch, t, test_prefix, log)
            if not schedule["slots"]:
                raise ValueError("every source is empty")
            live, created = find_or_create_channel(t, number, name, hidden=bool(test_prefix), log=log)
            if test_prefix and not live["name"].startswith(test_prefix):
                raise ValueError(f"channel {number} is “{live['name']}”, not a test channel")
            r["slots"] = len(schedule["slots"])
            if not created and not force and applied.get(live["id"]) == signature:
                r["unchanged"] = True
                log("  unchanged")
            else:
                r["programs"] = apply_schedule(t, live["id"], schedule)
                applied[live["id"]] = signature
                log(f"  schedule applied: {r['slots']} slots, {r['programs']} programs (rebuilt daily)")
        except Exception as e:  # noqa: BLE001 - report and carry on
            r["error"] = f"{type(e).__name__}: {e}"
            log(f"  ! {r['error']}")
        results.append(r)
    return results
