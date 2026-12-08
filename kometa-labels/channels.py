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
        if item.get("type") != "content" or item.get("id") not in progs:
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
