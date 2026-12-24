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
import urllib.request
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


def view(defs, live, lib, playlists, rotation, list_of_playlist, today=None):
    """The Channels page: each definition with what Tunarr has now."""
    import datetime
    today = today or datetime.date.today()

    def described(srcs):
        out = []
        for src in srcs:
            entry = dict(src, text=describe_source(src), size=source_size(src, lib, playlists))
            if src["type"] == "playlist":
                entry["list"] = list_of_playlist.get(src["playlist"])
                entry["missing"] = src["playlist"] not in playlists
            out.append(entry)
        return out

    rows = []
    for ch in defs:
        lv = live.get(ch["number"]) or {}
        extra = {}
        if ch.get("calendar"):
            extra["calendar"] = [dict(r, sources=described(r["sources"]), on=in_range(r, today))
                                 for r in ch["calendar"]]
            now = [r["name"] for r in active_rows(ch, today)]
            if now:
                text = "playing " + " and ".join(now)
            else:
                nxt, day = next_row(ch, today)
                text = f"off until {nxt['name']} ({md_text(nxt['from'])})" if nxt else "off"
        else:
            text = season_text(ch.get("season"), rotation)
        rows.append(dict(ch, sources=described(ch["sources"]), season_text=text, **extra,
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
        self._subs_profile = None

    def subs_profile(self):
        """Id of the stream selection profile every channel uses (made if
        missing): default audio, English forced subtitles burned in."""
        if not self._subs_profile:
            for p in self.call("GET", "/api/stream-selection-profiles") or []:
                if p.get("name") == SUBS_PROFILE["name"]:
                    self._subs_profile = p["uuid"]
                    break
            else:
                made = self.call("POST", "/api/stream-selection-profiles", SUBS_PROFILE)
                self._subs_profile = made["uuid"]
        return self._subs_profile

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
    whole_count = len(ch["sources"])
    for src in ch["sources"]:
        title = source_playlist_title(src, prefix)
        own = src["type"] in ("show", "franchise") or src.get("on_air")
        try:
            # The test copy names any copy it makes as its own
            name = prefix + title if prefix and not title.startswith(prefix) else title
            cid, count = t.custom_show(title, name, sync=own, log=log)
        except LookupError:
            log(f"  ! {title} isn't in Plex (yet) - left out")
            continue
        if not count:
            log(f"  ! {title} is empty - left out")
            continue
        # The same show twice would play each episode twice
        if any(x["customShowId"] == cid for x in slots):
            log(f"  ! {title} is listed twice - used once")
            continue
        order = src.get("order") or ch.get("order") or "next"
        if order not in ORDERS:
            raise ValueError(f"{ch['name']}: unknown order “{order}”")
        # Tunarr has no air-date order for a playlist; the app's playlists are
        # already in air-date order, so playing them in order is the same
        if order == "chronological":
            order = "next"
        whole = mix == "marathon" or (mix == "sequential" and whole_count > 1)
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


# Tunarr's normal mode: every program (and the filler between them) is
# re-encoded to the same 1080p H.264/AAC, so Plex sees one steady stream.
# The direct modes (hls_direct_v2) were tried on 2026-12-10 and dropped: the
# stream changes size and frame rate at each program change (Plex's Live TV
# gave up there), and some files can't be passed through at all ("sample rate
# not set": an empty stream, a failed tune).
STREAM_MODE = "hls"

# Subtitles: Tunarr burns a chosen subtitle into the picture (the stream to
# Plex can't carry a subtitle track). Only English *forced* ones (foreign or
# alien dialogue the film means to be read) - programs without one play as is.
# Since Tunarr 1.x the channel's stream selection profile decides; the old
# per-channel subtitlesEnabled switch is unused.
SUBS_PROFILE = {
    "name": "English forced subtitles",
    "rules": [{"label": "Forced English subtitles", "condition": "true",
               "audioAction": {"type": "default"},
               "subtitleAction": {"type": "by_language", "languages": ["eng"],
                                  "filterType": "forced", "allowImageBased": True,
                                  "allowExternal": True, "preferTextBased": False}}],
}


def find_or_create_channel(t, number, name, hidden=False, channel_id=None, log=print):
    """The Tunarr channel for a definition: by its Tunarr id when known (so a
    renamed or renumbered channel stays the same channel), else by number;
    made if missing."""
    for c in t.channels:
        if channel_id and c["id"] == channel_id:
            return c, False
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
               offline={"mode": "pic", "picture": "", "soundtrack": ""},
               # Direct: Tunarr passes the (already H.264/AAC) files through
               # instead of re-encoding them; starts in ~1 s, not 10-20 s
               streamMode=STREAM_MODE, streamSelectionProfileId=t.subs_profile())
    created = t.call("POST", "/api/channels", {"type": "new", "channel": new})
    if not (created or {}).get("id"):
        created = next(c for c in t.call("GET", "/api/channels") if c["number"] == number)
    t.channels.append(created)
    log(f"  + channel {number} {name}" + (" (hidden)" if hidden else ""))
    return created, True


def update_channel(t, live, name, number, logo, hidden, log=print):
    """Bring a Tunarr channel's name, number, logo and visibility in line.
    Returns the list of what changed."""
    full = t.call("GET", f"/api/channels/{live['id']}") or {}
    changed = []
    if full.get("name", "").strip() != name:
        full["name"] = name
        changed.append("name")
    if full.get("number") != number:
        if any(c["number"] == number and c["id"] != live["id"] for c in t.channels):
            raise ValueError(f"Tunarr already has a channel {number}")
        full["number"] = number
        changed.append("number")
    if logo and (full.get("icon") or {}).get("path") != logo:
        full["icon"] = {**(full.get("icon") or {}), "path": logo}
        changed.append("logo")
    if hidden is not None and bool(full.get("stealth")) != hidden:
        full["stealth"] = hidden
        changed.append("hidden" if hidden else "shown")
    if full.get("streamSelectionProfileId") != t.subs_profile():
        full["streamSelectionProfileId"] = t.subs_profile()
        changed.append("forced subtitles")
    if changed:
        full = {k: v for k, v in full.items() if k not in ("programs", "sessions", "programCount")}
        t.call("PUT", f"/api/channels/{live['id']}", full)
        live.update(name=name, number=number)
        log(f"  updated: {', '.join(changed)}")
    return changed


def timed_lineup(channel, programming, now_ms):
    """(start, end, item) for each lineup item still to finish airing. A plan
    that ran out loops from its start, and then all of it can play."""
    lineup, offs = programming.get("lineup") or [], programming.get("startTimeOffsets") or []
    start = channel.get("startTime") or 0
    total = offs[-1] + lineup[-1]["duration"] if lineup and len(offs) == len(lineup) else 0
    loop = (now_ms - start) // total * total if total and now_ms >= start + total else 0
    for i, it in enumerate(lineup):
        if not it.get("id") or i >= len(offs):
            continue
        s = start + loop + offs[i]
        e = s + it["duration"]
        if e <= now_ms and not loop:
            continue
        yield s, e, it


def resume_points(channel, programming, schedule, now_ms):
    """{custom show id: program ids in the order they're due} for every slot
    that plays its show in order, from the episode on now (unless it's all
    but over). A rebuild starts those shows here instead of at episode 1."""
    in_order = {s["customShowId"] for s in schedule.get("slots") or []
                if s.get("customShowId") and s.get("order") == "next"}
    due = {}
    for s, e, it in timed_lineup(channel, programming, now_ms):
        if it.get("customShowId") in in_order and e > now_ms + 60_000:
            due.setdefault(it["customShowId"], []).append(it["id"])
    return due


def rotate(programs, due):
    """The show's programs starting at the first due one it still has (None:
    nothing to change)."""
    ids = [p["id"] for p in programs]
    first = next((i for i in due if i in ids), None)
    if first is None or ids.index(first) == 0:
        return None
    k = ids.index(first)
    return programs[k:] + programs[:k]


def _put_programs(t, cs, programs):
    body = {"name": cs["name"], "enableSync": bool(cs.get("syncExternalPlaylistId")),
            "programs": [{"type": "content", "id": p["id"], "duration": p.get("duration") or 0}
                         for p in programs]}
    # Leaving the sync fields out would unlink the show from its playlist
    for k in ("syncMediaSourceId", "syncMediaSourceType", "syncExternalPlaylistId"):
        body[k] = cs.get(k)
    try:
        t.call("PUT", f"/api/custom-shows/{cs['id']}", body)
    except Exception:  # noqa: BLE001 - the reply fails Tunarr's own schema, the change is made
        pass


def _synced(t, cs_id, wait=60):
    for _ in range(wait):
        cs = t.call("GET", f"/api/custom-shows/{cs_id}") or {}
        if not cs.get("isSyncing"):
            return cs
        time.sleep(1)
    return cs


def apply_schedule(t, channel_id, schedule, now_ms=None, log=print):
    now_ms = now_ms or int(time.time() * 1000)
    # Where each in-order show is now. Tunarr starts every show at episode 1
    # on a new schedule, so for the build its list starts at that episode
    # instead (put back right after; its place is then kept by program id)
    try:
        live = t.call("GET", f"/api/channels/{channel_id}") or {}
        due = resume_points(live, t.call("GET", f"/api/channels/{channel_id}/programming") or {},
                            schedule, now_ms)
    except Exception:  # noqa: BLE001 - a new or empty channel has no place to keep
        due = {}
    restore = []
    try:
        for cs_id, due_ids in due.items():
            cs = _synced(t, cs_id)
            programs = t.call("GET", f"/api/custom-shows/{cs_id}/programs") or []
            turned = rotate(programs, due_ids)
            if turned:
                _put_programs(t, cs, turned)
                restore.append((cs, programs))
        if restore:
            log("  keeps its place in " + ", ".join(cs["name"] for cs, _ in restore))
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
    finally:
        for cs, programs in restore:
            _put_programs(t, cs, programs)
    return len(ids)


def apply_channels(call, defs, applied, test_prefix="", only=None, force=False, log=print,
                   upload=None, tunarr_url="", frames=None, rotation=None, today=None, on_air=None):
    """Make Tunarr match the definitions. applied: {channel id: signature}
    of schedules already applied (updated in place). test_prefix: the test
    copy's run, on hidden channels TEST_FIRST and up named with the prefix,
    playing the TEST playlists. upload(filename, bytes, mime) -> stored
    name: for the off-air pictures (frames: their record, updated in place).
    rotation/today: to show or hide a seasonal channel straight away.
    on_air(ch, when): fills a calendar channel's On Air playlists (see
    onair.py) with today's holiday ("now") just before its schedule is
    rebuilt, and with the next added day's ("ahead") right after.
    Returns one result per channel; r["id"] is the Tunarr channel's id."""
    import onair
    import datetime
    t = Tunarr(call)
    today = today or datetime.date.today()
    results = []
    for ch in defs:
        if only and ch["number"] not in only:
            continue
        number = TEST_FIRST + ch["number"] - 1 if test_prefix else ch["number"]
        name = test_prefix + ch["name"]
        log(f"{number} {name}")
        r = {"number": number, "name": name}
        on = channel_on(ch, rotation, today)
        orig = ch
        ch = effective(ch, today)
        if onair.shape(orig):
            # Plays the same On Air playlists all year: only their contents change
            ch = dict(ch, sources=onair.sources(orig, test_prefix))
        try:
            if not ch["sources"]:
                # A calendar channel between its dates: hide it, keep its lineup
                live = next((c for c in t.channels if (not test_prefix and ch.get("id") and c["id"] == ch["id"])
                             or c["number"] == number), None)
                if live:
                    if test_prefix and not live["name"].startswith(test_prefix):
                        raise ValueError(f"channel {number} is “{live['name']}”, not a test channel")
                    r["id"] = live["id"]
                    r["updated"] = update_channel(t, live, name, number, ch.get("logo"), True, log)
                r["off"] = True
                log("  none of its dates is today: hidden")
                results.append(r)
                continue
            schedule, signature = build_schedule(ch, t, test_prefix, log)
            if not schedule["slots"]:
                raise ValueError("every source is empty")
            # The test copy's channels stay hidden; others follow their season
            hidden = True if test_prefix else not on
            live, created = find_or_create_channel(t, number, name, hidden=hidden,
                                                   channel_id=None if test_prefix else ch.get("id"), log=log)
            if test_prefix and not live["name"].startswith(test_prefix):
                raise ValueError(f"channel {number} is “{live['name']}”, not a test channel")
            r["id"] = live["id"]
            r["updated"] = update_channel(t, live, name, number, ch.get("logo"), hidden, log)
            r["slots"] = len(schedule["slots"])
            if not created and not force and applied.get(live["id"]) == signature:
                r["unchanged"] = True
                log("  schedule unchanged")
            else:
                if on_air and onair.shape(orig):
                    on_air(orig, "now")
                r["programs"] = apply_schedule(t, live["id"], schedule, log=log)
                applied[live["id"]] = signature
                if on_air and onair.shape(orig):
                    on_air(orig, "ahead")
                log(f"  schedule applied: {r['slots']} slots, {r['programs']} programs (rebuilt daily)")
            r["created"] = created
            if upload and frames is not None:
                try:
                    r["offline_logo"] = offline_logo(call, upload, tunarr_url, live["id"], frames,
                                                     "TEST-" if test_prefix else "", log)
                except Exception as e:  # noqa: BLE001 - cosmetic: report, don't fail the channel
                    log(f"  ! off-air picture: {type(e).__name__}: {e}")
        except Exception as e:  # noqa: BLE001 - report and carry on
            r["error"] = f"{type(e).__name__}: {e}"
            log(f"  ! {r['error']}")
        results.append(r)
    return results


def delete_channel(call, channel_id, log=print):
    call("DELETE", f"/api/channels/{channel_id}")
    log(f"Deleted Tunarr channel {channel_id}")


# ------------------------------------------------------------- off air -----
#
# During gaps between programs a channel shows a picture. It's encoded at the
# picture's own size and pixel format, so a 512x512 RGBA logo became a
# 512x512 High 4:4:4 stream in the middle of a 1080p channel, and Plex's live
# session died at every hand-over ("live session has ended"). A 1920x1080
# 4:2:0 JPEG encodes like the shows.

OFFLINE_SIZE = (1920, 1080)


def offline_picture(logo_bytes):
    """A 1080p JPEG of the logo, centred on black, half the frame tall."""
    import io
    from PIL import Image
    logo = Image.open(io.BytesIO(logo_bytes)).convert("RGBA")
    w, h = OFFLINE_SIZE
    scale = (h // 2) / logo.height
    logo = logo.resize((max(1, round(logo.width * scale)), h // 2), Image.LANCZOS)
    frame = Image.new("RGB", OFFLINE_SIZE, "black")
    frame.paste(logo, ((w - logo.width) // 2, (h - logo.height) // 2), logo)   # transparency onto black
    out = io.BytesIO()
    frame.save(out, "JPEG", quality=92, subsampling=2)                         # 2 = 4:2:0
    return out.getvalue()


def offline_logo(call, upload, tunarr_url, channel_id, frames, name_prefix="", log=print):
    """Show the channel's logo while it's off air instead of Tunarr's
    "Channel Offline" card. frames: {logo file: picture URL}, so each logo
    is drawn and uploaded once. Returns True if the channel changed."""
    full = call("GET", f"/api/channels/{channel_id}") or {}
    icon = (full.get("icon") or {}).get("path") or ""
    if not icon:
        return False
    if "/tunarr-logos/" in icon or "/images/uploads/" in icon:
        # Uploaded to Tunarr, which draws this screen itself: read it from
        # Tunarr, not the public proxy
        key = icon.rsplit("/", 1)[-1]
        source = f"{tunarr_url}/images/uploads/{key}"
    else:
        # A logo on another website (Wikimedia, ...)
        import hashlib
        key = "url-" + hashlib.sha1(icon.encode()).hexdigest()[:16]
        source = icon
    if not frames.get(key):
        req = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0 (Plex Channel Creator)"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            picture = offline_picture(resp.read())
        name = upload(f"{name_prefix}offline-{key.rsplit('.', 1)[0]}.jpg", picture, "image/jpeg")
        frames[key] = f"{tunarr_url}/images/uploads/{name}"
    offline = full.get("offline") or {}
    if offline.get("mode") == "pic" and offline.get("picture") == frames[key]:
        return False
    full["offline"] = {**offline, "mode": "pic", "picture": frames[key]}
    call("PUT", f"/api/channels/{channel_id}", full)
    log("  off-air screen now shows the channel logo (1080p)")
    return True


# ------------------------------------------------------------- daily -------

# ------------------------------------------------------------- calendar ----
#
# A calendar channel plays different sources at different times of year:
# ch["calendar"] = [{name, from, to, sources}] (MM-DD, both days included).
# Each morning it plays the sources of every row that's on (rows that
# overlap mix), and it's hidden when none is.

def all_sources(ch):
    """Every source a channel can play: its own and its calendar's."""
    return list(ch.get("sources") or []) + [s for r in ch.get("calendar") or [] for s in r["sources"]]


def in_range(r, today):
    day = (today.month, today.day)
    start = tuple(int(x) for x in r["from"].split("-"))
    end = tuple(int(x) for x in r["to"].split("-"))
    return (start <= day <= end) if start <= end else (day >= start or day <= end)


def active_rows(ch, today):
    return [r for r in ch.get("calendar") or [] if in_range(r, today)]


def effective(ch, today):
    """The channel as it plays today: a calendar channel's sources are those
    of the rows that are on (a source in two of them plays once)."""
    if not ch.get("calendar"):
        return ch
    seen, sources = set(), []
    for r in active_rows(ch, today):
        for src in r["sources"]:
            key = json.dumps({k: v for k, v in src.items() if k != "weight"}, sort_keys=True)
            if key not in seen:
                seen.add(key)
                sources.append(src)
    out = {k: v for k, v in ch.items() if k not in ("calendar", "season")}
    out["sources"] = sources
    return out


def channel_on(ch, rotation, today):
    if ch.get("calendar"):
        return bool(active_rows(ch, today))
    return in_season(ch.get("season"), rotation or [], today)


def md_text(v):
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    m, d = (int(x) for x in v.split("-"))
    return f"{months[m - 1]} {d}"


def next_row(ch, today):
    """The calendar row that starts next after today."""
    import datetime
    for i in range(1, 367):
        day = today + datetime.timedelta(days=i)
        rows = active_rows(ch, day)
        if rows:
            return rows[0], day
    return None, None


def season_ranges(season, rotation):
    """A season as [{from, to}] (MM-DD): one range or a list, "rotation"
    (every holiday window that's on), or {holiday: name} (its window)."""
    if not season:
        return []
    if season == "rotation" or (isinstance(season, dict) and "holiday" in season):
        rows = [r for r in rotation if r.get("on", True)
                and (season == "rotation" or r["holiday"] == season["holiday"])]
        if not rows:
            raise ValueError(f"no holiday window for {season}")
        return [{"from": r["from"], "to": r["to"]} for r in rows]
    return season if isinstance(season, list) else [season]


def in_season(season, rotation, today):
    """True if a channel with this season should be on today (both days
    included; a range like 12-26 to 01-04 runs over New Year)."""
    ranges = season_ranges(season, rotation)
    if not ranges:
        return True
    day = (today.month, today.day)
    for r in ranges:
        start = tuple(int(x) for x in r["from"].split("-"))
        end = tuple(int(x) for x in r["to"].split("-"))
        if (start <= day <= end) if start <= end else (day >= start or day <= end):
            return True
    return False


def apply_seasons(call, defs, rotation, today, dry_run=False, log=print):
    """Hide seasonal channels outside their season (Tunarr's stealth: off
    the tuner lineup and guide) and show them in season. Returns the
    channels switched (or that would be, in a dry run)."""
    live = {c["number"]: c for c in call("GET", "/api/channels") or []}
    switched = []
    for ch in defs:
        if not ch.get("season") or ch["number"] not in live:
            continue
        hide = not in_season(ch["season"], rotation, today)
        lv = live[ch["number"]]
        if bool(lv.get("stealth")) == hide:
            continue
        verb = "hiding (off season)" if hide else "showing (in season)"
        switched.append(f"{ch['number']} {ch['name']}: {verb}")
        if dry_run:
            log(f"(would be) {ch['number']} {ch['name']}: {verb}")
            continue
        full = call("GET", f"/api/channels/{lv['id']}")
        full["stealth"] = hide
        call("PUT", f"/api/channels/{lv['id']}", full)
        log(f"{ch['number']} {ch['name']}: {verb}")
    return switched


def recopy(call, titles, log=print):
    """Have Tunarr re-copy the Plex playlists with these titles now (instead
    of at its next scan, up to 12 hours away). Returns the titles copied."""
    t = Tunarr(call)
    done = []
    for title in titles:
        pid = t.playlist_ids.get(title)
        cs = t.customs.get(pid) if pid else None
        if not cs:
            continue
        call("POST", f"/api/custom-shows/{cs['id']}/sync")
        done.append(title)
    if done:
        log(f"Tunarr re-copied {len(done)} playlist(s): {', '.join(done[:5])}{' ...' if len(done) > 5 else ''}")
    return done


# ------------------------------------------------- what the channels hold ----
#
# Tunarr plans a channel about three days ahead and can't change one planned
# program without dropping the daily rebuild (tested 2026-12-19), and a
# planned program whose file is gone plays Tunarr's error screen. So Cleanup
# takes an item off the channels first and deletes it once no channel can
# play it, and the repair (app.py) rebuilds a channel just as a program whose
# file was deleted some other way is due.

def program_keys(p):
    """Plex keys of one Tunarr program: its rating key and its plex:// guid
    (the guid stays when a converted file gets a new rating key). Only the
    program's own: an episode also carries its show's and season's, which
    have no file and must not count."""
    while isinstance(p, dict) and "identifiers" not in p and "externalId" not in p \
            and isinstance(p.get("program"), dict):
        p = p["program"]
    if not isinstance(p, dict):
        return set()
    out = set()
    if p.get("sourceType") == "plex" and p.get("externalId"):
        out.add(str(p["externalId"]))
    for i in p.get("identifiers") or []:
        if i.get("type") in ("plex", "plex-guid") and i.get("id"):
            out.add(str(i["id"]))
    return out


def planned(call, now_ms, below=TEST_FIRST):
    """Every channel's plan from now on (test channels, `below` and up, left
    out): [{"number", "id", "name", "items": [{"start", "end", "keys"}],
    "shows": {custom show ids it adds new days from}}]."""
    out = []
    for c in call("GET", "/api/channels") or []:
        if c["number"] >= below:
            continue
        d = call("GET", f"/api/channels/{c['id']}/programming") or {}
        lineup = d.get("lineup") or []
        progs = d.get("programs") or {}
        items = []
        for s, e, it in timed_lineup(c, d, now_ms):
            p = progs.get(it["id"]) or it
            items.append({"start": s, "end": e, "keys": program_keys(p),
                          "title": (p.get("program") or {}).get("title") or p.get("title") or "?"})
        shows = {s["customShowId"] for s in (d.get("schedule") or {}).get("slots") or [] if s.get("customShowId")}
        shows |= {it["customShowId"] for it in lineup if it.get("customShowId")}
        out.append({"number": c["number"], "id": c["id"], "name": c.get("name", "").strip(),
                    "items": items, "shows": shows})
    return out


def in_use(call, now_ms, below=TEST_FIRST):
    """Plex keys of everything a channel can still play: what its plan holds
    from now on, and what its custom shows hold (the next days come from
    those)."""
    keys, shows = set(), set()
    for ch in planned(call, now_ms, below):
        for it in ch["items"]:
            keys |= it["keys"]
        shows |= ch["shows"]
    for sid in shows:
        for it in call("GET", f"/api/custom-shows/{sid}/programs") or []:
            keys |= program_keys(it)
    return keys
