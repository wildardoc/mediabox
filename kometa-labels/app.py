"""Plex Channel Creator: builds and manages the Tunarr channels Plex shows
(see channels.py), and edits the lists Kometa turns into the playlists they play.

Every Plex playlist shows up in one of three groups:
  - Lists you edit here, of two kinds:
      label lists: a Plex label (List-<name>, or Holiday-<name> for the
        holiday lists); the playlists hold everything with the label
        ("<name> Movies" / "<name> Episodes"). Some are also filled by
        automatic Kometa rules; what you remove here stays out.
      outside lists: built from an IMDb, MDBList, Letterboxd or TMDb list,
        plus "never include" (label Exclude-<name>) and, in release-date
        order, "always include" for titles the list gets wrong. In release
        order a generated rule (outside_lists_movies.yml) gives everything on
        the list the label List-<name> and takes it off titles that left the
        list; the playlist is that label. In the list's own order the
        playlist is built straight from the list (Kometa allows only one
        source per playlist, so there's no always-include then).
  - Other Kometa playlists, built from rules in playlists.yml: view only.
  - Your own Plex playlists (The Good Witch, ...): shown read-only; edit them
    in Plex.

Changes are written as Kometa rules, so they survive the daily run and a
re-downloaded file gets its label back:
  /config/labeler.json              the app's own record (source of truth)
  /config/manual_labels_movies.yml  generated: add/remove rules, Movies library
  /config/manual_labels_tv.yml      generated: add/remove rules, TV Shows library
  /config/manual_playlists.yml      generated: playlists for lists made here
config.yml lists the manual_labels_* files LAST in each library, so their
"remove" rules run after the automatic rules that add labels. Every change
is also applied in Plex straight away; the playlists follow at the next
Kometa run (daily, KOMETA_TIMES) or when "Update playlists now" is pressed,
which also has Tunarr re-copy the playlists its channels use.

Runs inside the Kometa image (plexapi and PyYAML are already there, and it
can run kometa.py itself). Standard library otherwise.
"""
import datetime
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import yaml
from plexapi.server import PlexServer

import channels
import cleanup
import seasons
import downloads
import music
import playlists
import plexdvr

PLEX_URL = os.environ["KOMETA_MB_PLEX_URL"]
PLEX_TOKEN = os.environ["KOMETA_MB_PLEX_TOKEN"]
TUNARR_URL = os.environ.get("TUNARR_URL", "").rstrip("/")
# Public proxy to Tunarr's /images/uploads/ (Plex won't load logos from LAN addresses)
TUNARR_LOGO_URL = os.environ.get("TUNARR_LOGO_URL", "")
# The off-air pictures scripts/tunarr_channels.py made, so they aren't made again
FRAMES_IMPORT = os.environ.get("FRAMES_IMPORT", "/import/offline_frames.json")
KOMETA_TIMES = os.environ.get("KOMETA_TIMES", "05:00")
MOVIES = os.environ.get("MOVIES_LIBRARY", "Movies")
TV = os.environ.get("TV_LIBRARY", "TV Shows")
CONFIG = os.environ.get("CONFIG_DIR", "/config")
PORT = int(os.environ.get("PORT", "8383"))
# Preview: the test copy (kometa-labels/dev.sh). It reads Plex and Tunarr but
# changes nothing there, runs no Kometa, and keeps its state in its own folder.
PREVIEW = os.environ.get("PREVIEW", "") not in ("", "0", "false", "no")
# POSTs to Tunarr that only read (a schedule preview, a search)
TUNARR_READS = ("/schedule-slots", "/api/programs/search")
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

STATE_FILE = os.path.join(CONFIG, "labeler.json")
MOVIES_FILE = os.path.join(CONFIG, "manual_labels_movies.yml")
TV_FILE = os.path.join(CONFIG, "manual_labels_tv.yml")
PLAYLISTS_FILE = os.path.join(CONFIG, "manual_playlists.yml")
OUTSIDE_FILE = os.path.join(CONFIG, "outside_lists_movies.yml")
KOMETA_PLAYLIST_FILES = [os.path.join(CONFIG, "playlists.yml"), PLAYLISTS_FILE]
# Rule files a run processes (Kometa matches on file name)
RULE_FILES = "holiday_labels_movies|holiday_labels_tv|list_rules_movies|outside_lists_movies|manual_labels_movies|manual_labels_tv"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '&._-]{0,49}$")

# Outside lists Kometa can build a playlist from (movies). value() turns what
# was typed (a link or an ID) into what Kometa wants, or raises ValueError.
def _url(pattern, what):
    def check(v):
        v = v.strip()
        if v and not re.match(r"^https?://", v):
            v = "https://" + v           # pasted without https://
        if not re.match(pattern, v):
            raise ValueError(f"That doesn't look like {what}")
        return v
    return check


def _tmdb_id(kind):
    def check(v):
        m = re.search(rf"(?:/{kind}/)?(\d+)", v.strip())
        if not m:
            raise ValueError(f"Give a TMDb {kind} link or its number")
        return int(m.group(1))
    return check


def _tmdb_ids(kind):
    """One TMDb id, or several (links or numbers, separated by commas or
    spaces): Middle-earth is The Lord of the Rings and The Hobbit."""
    def check(v):
        ids = [int(x) for x in re.findall(rf"(?:/{kind}/)?(\d+)", str(v))]
        if not ids:
            raise ValueError(f"Give a TMDb {kind} link or its number (several: separate them with commas)")
        return ids[0] if len(ids) == 1 else ids
    return check


def _tmdb_links(kind):
    return lambda v: ", ".join(f"https://www.themoviedb.org/{kind}/{x}" for x in (v if isinstance(v, list) else [v]))


def _imdb(v):
    v = v.strip()
    m = re.search(r"(ls\d+)", v)
    if not m:
        raise ValueError("Give an IMDb list link (https://www.imdb.com/list/ls...)")
    return f"https://www.imdb.com/list/{m.group(1)}/"


SOURCES = {
    "imdb_list": {"name": "IMDb list", "hint": "https://www.imdb.com/list/ls…", "value": _imdb,
                  "link": lambda v: v, "builder": lambda v: {"imdb_list": v}},
    "mdblist_list": {"name": "MDBList list", "hint": "https://mdblist.com/lists/<user>/<list>",
                     "value": _url(r"^https?://(www\.)?mdblist\.com/lists/[^/\s]+/[^/\s]+", "an MDBList list link"),
                     "link": lambda v: v, "builder": lambda v: {"mdblist_list": v}},
    "letterboxd_list": {"name": "Letterboxd list", "hint": "https://letterboxd.com/<user>/list/<list>/",
                        "value": _url(r"^https?://(www\.)?letterboxd\.com/[^/\s]+/list/[^/\s]+", "a Letterboxd list link"),
                        "link": lambda v: v, "builder": lambda v: {"letterboxd_list": v}},
    "tmdb_list": {"name": "TMDb list", "hint": "https://www.themoviedb.org/list/<number>", "value": _tmdb_id("list"),
                  "link": lambda v: f"https://www.themoviedb.org/list/{v}", "builder": lambda v: {"tmdb_list": v}},
    "tmdb_collection": {"name": "TMDb collection",
                        "hint": "https://www.themoviedb.org/collection/<number> (several: separate with commas)",
                        "value": _tmdb_ids("collection"),
                        "link": _tmdb_links("collection"),
                        "builder": lambda v: {"tmdb_collection": v}},
    "tmdb_company": {"name": "TMDb company (its films join automatically)",
                     "hint": "https://www.themoviedb.org/company/<number> (several: separate with commas)",
                     "value": _tmdb_ids("company"),
                     "link": _tmdb_links("company"),
                     "builder": lambda v: {"tmdb_company": v}},
    "tmdb_keyword": {"name": "TMDb keyword (newest films join automatically)",
                     "hint": "https://www.themoviedb.org/keyword/<number>", "value": _tmdb_id("keyword"),
                     "link": lambda v: f"https://www.themoviedb.org/keyword/{v}",
                     "builder": lambda v: {"tmdb_discover": {"with_keywords": v, "sort_by": "primary_release_date.asc",
                                                             "limit": 500}}},
}

HOLIDAY_AUTO = "Kometa's holiday rules (IMDb and MDBList lists, IMDb keywords, holiday words in titles)"
# The holidays as they were set up in playlists.yml: name, label tag, rotation
# window, and the words the kids' rotation looked for in episode titles.
# Used once, to move the holidays into the app (see migrate()).
HOLIDAYS_SEED = [
    ("New Year's", "NewYears", "12-26", "01-04", ["new year"]),
    ("Valentine's Day", "Valentines", "02-01", "02-14", ["valentine"]),
    ("Easter", "Easter", "03-20", "04-30", ["easter"]),
    ("Fourth of July", "July4th", "06-23", "07-11", ["fourth of july", "4th of july", "independence day"]),
    ("Halloween", "Halloween", "10-01", "10-31", ["halloween", "trick or treat"]),
    ("Thanksgiving", "Thanksgiving", "11-01", "11-28", ["thanksgiving"]),
    ("Christmas", "Christmas", "11-29", "12-25", ["christmas", "xmas", "santa", "holiday", "reindeer", "snowman", "grinch"]),
]
# The kids' rotation used to pick by rating; the kids lists start from that.
KIDS_MOVIE_RATINGS = {"G", "TV-G", "TV-Y", "TV-Y7", "Not Rated"}
KIDS_SHOW_RATINGS = {"TV-Y", "TV-Y7", "TV-G"}
KIDS_GENRES = {"Animation", "Kids", "Family"}
ROTATIONS = (("main", "Holiday Season"), ("kids", "Kids Holiday Season"))

# Lists whose playlists are defined in playlists.yml (by hand). Lists made in
# the app (and the holidays) are in the state file and their playlists generated.
BUILTIN_LISTS = {
    "Kids Animated Movies": {
        "label": "List-Kids Animated Movies", "movies": "Kids Animated Movies", "episodes": None,
        "auto": "new animated movies rated G, PG, TV-G, TV-Y or TV-Y7, except holiday titles "
                "(kometa/list_rules_movies.yml)",
        "defined_in": "playlists.yml", "group": "Lists"},
}

lock = threading.Lock()          # guards the state file and generated YAML
_plex = None


def plex():
    global _plex
    if _plex is None:
        _plex = PlexServer(PLEX_URL, PLEX_TOKEN, timeout=60)
    return _plex


# ---------------------------------------------------------------- state ----

def load_state():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    state.setdefault("lists", {})    # lists made here: {name: {label, movies, episodes}}
    state.setdefault("rules", [])    # [{label, action, kind, key, title, year, show, season, episode}]
    state.setdefault("changes", [])  # [{ts, text}], newest last
    state.setdefault("done", [])     # one-time migrations already run
    state.setdefault("rotation", []) # [{holiday, from, to, main, kids, on}] (MM-DD dates)
    state.setdefault("channels", []) # channel definitions (see channels.py), by number
    # Labels made by the first version of the app become lists
    for label, info in state.pop("labels", {}).items():
        name = info.get("playlist") or label
        state["lists"].setdefault(name, {"label": label, "movies": f"{name} Movies",
                                         "episodes": f"{name} Episodes"})
    return state


def all_lists(state):
    lists = {}
    for name, info in BUILTIN_LISTS.items():
        lists[name] = dict(info, name=name, builtin=True, type="label")
    for name, info in state["lists"].items():
        lists[name] = dict(info, name=name, builtin=False, auto=info.get("auto"), type=info.get("type", "label"),
                           defined_in="manual_playlists.yml", group=info.get("group", "Lists"))
    return lists


def list_labels(info):
    """Every label a list uses (an outside list has its include and exclude labels)."""
    return [info["label"]] + ([info["exclude"]] if info.get("exclude") else [])


def list_playlists(info):
    if info.get("type") == "external":
        return [info["playlist"]]
    return [t for t in (info.get("movies"), info.get("episodes")) if t]


def get_list(state, name):
    lists = all_lists(state)
    if name not in lists:
        raise ValueError(f"No list named {name!r}")
    return lists[name]


def write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def note_change(state, text):
    state["changes"].append({"ts": time.time(), "text": text})
    del state["changes"][:-300]
    _library["at"] = 0           # labels changed: refresh the picker's copy soon


def save_state(state):
    write_atomic(STATE_FILE, json.dumps(state, indent=2) + "\n")
    write_yaml(state)


HEADER = """## GENERATED by Plex Channel Creator (http://<server>:{port}) - do not edit by hand:
## the app rewrites this file from {state} on every change.
## {what}
"""

TEMPLATES = {
    "Labeler Add": {
        "build_collection": False,
        "sync_mode": "append",
        "ignore_blank_results": True,
        "item_label": "<<label>>",
    },
    "Labeler Remove": {
        "build_collection": False,
        "sync_mode": "append",
        "ignore_blank_results": True,
        "item_label.remove": "<<label>>",
    },
}


def rule_search(rule):
    """The plex_search that finds a rule's item (Kometa has no ratingKey builder)."""
    if rule["kind"] == "movie":
        cond = {"title.is": rule["title"]}
        if rule.get("year"):
            cond["year"] = rule["year"]
        return {"all": cond}
    # In an episode search, "title" is the show's title
    cond = {"title.is": rule["show"]}
    if rule["kind"] == "episode":
        cond["episode_title.is"] = rule["title"]
    return {"type": "episode", "all": cond}


def rule_name(rule):
    verb = "Add" if rule["action"] == "add" else "Remove"
    if rule["kind"] == "movie":
        what = f"{rule['title']} ({rule.get('year') or '?'})"
    elif rule["kind"] == "show":
        what = f"{rule['show']} (all episodes)"
    else:
        what = f"{rule['show']} S{rule.get('season') or 0:02}E{rule.get('episode') or 0:02} {rule['title']}"
    return f"Labeler: {verb} {rule['label']}: {what} [{rule['key']}]"


def collection_file(rules, what, episodes=False):
    templates = TEMPLATES
    if episodes:
        # Without this Kometa labels the SHOW an episode search finds
        templates = {name: dict(t, builder_level="episode") for name, t in TEMPLATES.items()}
    collections = {}
    # Adds first, then removes: a remove must win over any add, ours included
    for rule in sorted(rules, key=lambda r: r["action"] != "add"):
        tmpl = "Labeler Add" if rule["action"] == "add" else "Labeler Remove"
        collections[rule_name(rule)] = {
            "template": {"name": tmpl, "label": rule["label"]},
            "plex_search": rule_search(rule),
        }
    if not collections:
        # Kometa wants at least one entry; this finds nothing and does nothing
        search = {"all": {"title.is": "Kometa Labels placeholder - matches nothing"}}
        if episodes:
            search["type"] = "episode"
        collections["Labeler: (no rules yet)"] = {
            "template": {"name": "Labeler Add", "label": "Labeler-Unused"},
            "plex_search": search,
        }
    head = HEADER.format(port=PORT, state="labeler.json", what=what)
    return head + "\n" + yaml.safe_dump(
        {"templates": templates, "collections": collections},
        sort_keys=False, allow_unicode=True, width=1000)


def source_text(info):
    src = SOURCES[info["source"]["type"]]
    return f"the {src['name'].split(' (')[0]} {src['link'](info['source']['value'])}"


def external_playlist(name, info, rules):
    spec = {"summary": f"{name}: from {source_text(info)} (Plex Channel Creator)", "sync_mode": "sync", "libraries": MOVIES}
    if info.get("order") == "list":
        # Straight from the list, in its order (a playlist takes one source only)
        spec.update(SOURCES[info["source"]["type"]]["builder"](info["source"]["value"]))
    else:
        spec["plex_search"] = {"all": {"label": info["label"]}, "sort_by": "release.asc", "validate": False}
    if any(r["label"] == info["exclude"] and r["action"] == "add" for r in rules):
        spec["filters"] = {"label.not": info["exclude"]}
    return spec


def outside_file(lists):
    """Rules that label everything on each release-order outside list, and take
    the label off titles that are no longer on it (only that label)."""
    collections = {}
    for name, info in sorted(lists.items()):
        if info.get("type") != "external" or info.get("order") == "list":
            continue
        collections[f"Outside list: {name}"] = {
            "build_collection": False, "sync_mode": "append", "ignore_blank_results": True,
            "item_label": info["label"], "non_item_remove_label": info["label"],
            **SOURCES[info["source"]["type"]]["builder"](info["source"]["value"])}
    if not collections:
        collections["Outside list: (none yet)"] = {
            "build_collection": False, "sync_mode": "append", "ignore_blank_results": True,
            "item_label": "Labeler-Unused",
            "plex_search": {"all": {"title.is": "Kometa Labels placeholder - matches nothing"}}}
    head = HEADER.format(port=PORT, state="labeler.json",
                         what="Outside lists in release order: label what's on each list (List-<name>).")
    return head + "\n" + yaml.safe_dump({"collections": collections}, sort_keys=False,
                                        allow_unicode=True, width=1000)


def md(value):
    """'12-26' -> (12, 26), checking it's a real day."""
    m, d = (int(x) for x in str(value).split("-"))
    datetime.date(2000, m, d)
    return m, d


def window_days(row):
    """Every (month, day) in a holiday's window; it may run over New Year."""
    start, end = md(row["from"]), md(row["to"])
    days, d = set(), datetime.date(2000, *start)
    while True:
        days.add((d.month, d.day))
        if (d.month, d.day) == end:
            return days
        d += datetime.timedelta(days=1)
        if d.year > 2000:
            d = datetime.date(2000, 1, 1)


def nothing_in(info, rules):
    """A hand-picked list nothing has been added to yet. Its label isn't in Plex,
    and Kometa fails a search for a label Plex doesn't have, so no playlist."""
    if info.get("auto") or info.get("type") == "external":
        return False
    return not any(r["label"] == info["label"] and r["action"] == "add" for r in rules)


# Labels Kometa's own rules have put on something in Plex, by kind; None
# until first checked (then every playlist is written, as before)
_present = {"movie": None, "episode": None}


def refresh_present(lists):
    """Ask Plex which automatic lists' labels are on any movie / episode.
    Returns True if that changed. Kept as it was if Plex can't be asked."""
    try:
        mv, tv = plex().library.section(MOVIES), plex().library.section(TV)
        found = {"movie": set(), "episode": set()}
        for info in lists.values():
            if not info.get("auto") or info.get("type") == "external":
                continue
            if info.get("movies") and mv.search(filters={"label": info["label"]}, maxresults=1):
                found["movie"].add(info["label"])
            if info.get("episodes") and tv.search(libtype="episode", filters={"episode.label": info["label"]}, maxresults=1):
                found["episode"].add(info["label"])
    except Exception as e:  # noqa: BLE001 - next time
        print(f"Couldn't check which list labels are in Plex: {e}", flush=True)
        return False
    changed = found != _present
    _present.update(found)
    return changed


def refresh_playlist_file():
    """Daily before Kometa (and at start): rewrite the playlist file if
    which automatic lists have anything changed."""
    if refresh_present(load_state()["lists"]):
        with lock:
            write_yaml(load_state())


def has_items(info, kind, rules, present=None):
    """Whether a list's movies (kind 'movie') or episodes ('episode') part has
    anything, so its Kometa playlist won't fail with 'No items found'.
    Hand-picked lists: something of that kind was added here. Automatic
    lists: Plex had the label at the last check (unknown counts as yes)."""
    present = _present if present is None else present
    if info.get("auto"):
        return present.get(kind) is None or info["label"] in present[kind]
    kinds = ("movie",) if kind == "movie" else ("episode", "show")
    return any(r["label"] == info["label"] and r["action"] == "add" and r["kind"] in kinds for r in rules)


def rotation_playlists(state):
    """The rotating playlists: one definition per holiday and rotation, each
    writing the shared playlist only during its window (Kometa schedule)."""
    lists = all_lists(state)
    out = {}
    for row in state["rotation"]:
        if not row.get("on", True):
            continue
        window = "range({}-{})".format(row["from"].replace("-", "/"), row["to"].replace("-", "/"))
        for feed, prefix in ROTATIONS:
            info = lists.get(row.get(feed) or "")
            if not info or info.get("type") == "external" or nothing_in(info, state["rules"]):
                continue
            # Tunarr reads these, so they're never deleted: between windows (or if a
            # holiday finds nothing) they keep the previous holiday's content
            common = {"name": None, "sync_mode": "sync", "delete_below_minimum": False, "schedule": window}
            out[f"{prefix}: {row['holiday']} Movies"] = dict(common, name=f"{prefix} Movies", libraries=MOVIES,
                summary=f"{prefix}: movies for the current holiday (rotates automatically; Plex Channel Creator)",
                plex_search={"all": {"label": info["label"]}, "sort_by": "release.desc", "validate": False})
            out[f"{prefix}: {row['holiday']} Episodes"] = dict(common, name=f"{prefix} Episodes", libraries=TV,
                summary=f"{prefix}: TV episodes for the current holiday (rotates automatically; Plex Channel Creator)",
                plex_search={"type": "episode", "all": {"episode_label": info["label"]},
                             "sort_by": "title.asc", "validate": False})
    return out


def playlist_file(lists, rules=(), rotation=None):
    playlists = dict(rotation or {})
    for name, info in sorted(lists.items()):
        label = info["label"]
        if info.get("type") == "external":
            playlists[info["playlist"]] = external_playlist(name, info, rules)
            continue
        if nothing_in(info, rules):
            continue
        if info.get("movies") and has_items(info, "movie", rules):
            playlists[info["movies"]] = {
                "summary": f"{name}: movies (Plex Channel Creator, label {label})",
                "sync_mode": "sync",
                "libraries": MOVIES,
                # validate: false - a new label isn't in Plex until something has it
                "plex_search": {"all": {"label": label}, "sort_by": "release.asc", "validate": False},
            }
        if info.get("episodes") and has_items(info, "episode", rules):
            playlists[info["episodes"]] = {
                "summary": f"{name}: TV episodes (Plex Channel Creator, label {label})",
                "sync_mode": "sync",
                "libraries": TV,
                "plex_search": {"type": "episode", "all": {"episode_label": label},
                                "sort_by": "episode_release.asc", "validate": False},
            }
    if not playlists:
        playlists["Kometa Labels placeholder"] = {
            "libraries": MOVIES,
            "sync_mode": "sync",
            "plex_search": {"all": {"title.is": "Kometa Labels placeholder - matches nothing"}},
        }
    head = HEADER.format(port=PORT, state="labeler.json",
                         what="Playlists for lists made in the app, and the holiday rotation.")
    return head + "\n" + yaml.safe_dump({"playlists": playlists}, sort_keys=False,
                                        allow_unicode=True, width=1000)


def write_yaml(state):
    rules = state["rules"]
    write_atomic(MOVIES_FILE, collection_file(
        [r for r in rules if r["kind"] == "movie"],
        "Movie label rules. Listed last in config.yml so removes win over the automatic rules."))
    write_atomic(TV_FILE, collection_file(
        [r for r in rules if r["kind"] != "movie"],
        "Episode label rules. Listed last in config.yml so removes win over the automatic rules.",
        episodes=True))
    write_atomic(PLAYLISTS_FILE, playlist_file(state["lists"], rules, rotation_playlists(state)))
    write_atomic(OUTSIDE_FILE, outside_file(state["lists"]))


# ---------------------------------------------------------------- plex -----

def movie_info(m):
    return {"key": m.ratingKey, "title": m.title, "year": m.year, "rating": m.contentRating}


def episode_info(e):
    return {"key": e.ratingKey, "title": e.title, "show": e.grandparentTitle,
            "showKey": e.grandparentRatingKey, "season": e.parentIndex, "episode": e.index}


def group_items(movies, episodes, keep_order=False):
    shows = {}
    for e in episodes:
        s = shows.setdefault(e.grandparentRatingKey, {"show": e.grandparentTitle,
                                                       "showKey": e.grandparentRatingKey, "episodes": []})
        s["episodes"].append(episode_info(e))
    for s in shows.values():
        s["episodes"].sort(key=lambda x: (x["season"] or 0, x["episode"] or 0))
    movies = [movie_info(m) for m in movies]
    if not keep_order:
        movies.sort(key=lambda m: (m["title"].lower(), m["year"] or 0))
    return {"movies": movies, "shows": sorted(shows.values(), key=lambda s: s["show"].lower())}


def items_with_label(label):
    p = plex()
    movies = p.library.section(MOVIES).search(filters={"label": label})
    eps = p.library.section(TV).search(libtype="episode", filters={"episode.label": label})
    return group_items(movies, eps)


def playlist_items(title):
    items = plex().playlist(title).items()
    # Movies in the playlist's own order (what a channel playing it in order plays)
    return group_items([i for i in items if i.TYPE == "movie"], [i for i in items if i.TYPE == "episode"], keep_order=True)


_library = {"at": 0, "data": None, "building": False}
_library_lock = threading.Lock()
LIBRARY_MAX_AGE = 900


def _build_library():
    """Every movie and show, A-Z, with their genres and labels, for the picker.
    Plex's listing only carries a couple of genres per item, so genres come
    from one search per genre (about 10-15 seconds); labels come in full."""
    p = plex()
    out = {}
    for lib, kind in ((MOVIES, "movies"), (TV, "shows")):
        sec = p.library.section(lib)
        items = {}
        for x in sec.all():
            info = {"key": x.ratingKey, "title": x.title, "year": x.year, "rating": x.contentRating,
                    "genres": [], "labels": sorted(l.tag for l in x.labels)}
            if kind == "shows":
                info["count"] = x.leafCount
            items[x.ratingKey] = info
        for genre in sec.listFilterChoices("genre"):
            for x in sec.search(filters={"genre": genre}):
                if x.ratingKey in items:
                    items[x.ratingKey]["genres"].append(genre.title)
        out[kind] = sorted(items.values(), key=lambda i: (i["title"].lower(), i["year"] or 0))
    out["ratings"] = sorted({x["rating"] for x in out["movies"] + out["shows"] if x["rating"]})
    return out


def _refresh_library():
    try:
        data = _build_library()
        _library.update(at=time.time(), data=data)
    finally:
        _library["building"] = False


def library():
    """The picker's library: built once, then refreshed in the background
    every LIBRARY_MAX_AGE seconds (the page gets the last copy meanwhile)."""
    with _library_lock:
        if _library["data"] is None:
            _library["building"] = True
            _refresh_library()
        elif time.time() - _library["at"] > LIBRARY_MAX_AGE and not _library["building"]:
            _library["building"] = True
            threading.Thread(target=_refresh_library, daemon=True).start()
    return _library["data"]


def episode_search(q):
    """Episodes whose title, or one of whose labels, contains q."""
    q = (q or "").strip()
    if len(q) < 3:
        return {"episodes": []}
    sec = plex().library.section(TV)
    found = {e.ratingKey: e for e in sec.search(libtype="episode", title=q, maxresults=1000)}
    for choice in sec.listFilterChoices("label", libtype="episode"):
        if q.lower() in choice.title.lower():
            for e in sec.search(libtype="episode", filters={"episode.label": choice.key}):
                found.setdefault(e.ratingKey, e)
    return {"episodes": [dict(episode_info(e), labels=[l.tag for l in e.labels]) for e in found.values()]}


def show_episodes(key, label):
    show = plex().fetchItem(int(key))
    return {"show": show.title, "showKey": show.ratingKey, "episodes": [
        dict(episode_info(e), has=any(l.tag == label for l in e.labels)) for e in show.episodes()]}


def describe(kind, key):
    """Look up an item for a rule: its titles are what Kometa searches on."""
    item = plex().fetchItem(int(key))
    if kind == "movie":
        if item.TYPE != "movie":
            raise ValueError("not a movie")
        return item, {"title": item.title, "year": item.year}
    if kind == "show":
        if item.TYPE != "show":
            raise ValueError("not a show")
        return item, {"show": item.title, "title": item.title}
    if kind == "episode":
        if item.TYPE != "episode":
            raise ValueError("not an episode")
        return item, {"show": item.grandparentTitle, "title": item.title, "showKey": item.grandparentRatingKey,
                      "season": item.parentIndex, "episode": item.index}
    raise ValueError("kind must be movie, show or episode")


def apply_in_plex(item, kind, label, add):
    """Add or remove the label now, so lists change without waiting for Kometa."""
    targets = item.episodes() if kind == "show" else [item]
    changed = 0
    for t in targets:
        has = any(l.tag == label for l in t.labels)
        if add and not has:
            t.addLabel(label)        # plexapi keeps the item's other labels
            changed += 1
        elif not add and has:
            t.removeLabel(label)
            changed += 1
    return changed


# ---------------------------------------------------------------- tunarr ---

def tunarr(method, path, body=None):
    if not TUNARR_URL:
        return None
    if PREVIEW and method != "GET" and not any(r in path for r in TUNARR_READS) \
            and not _test_write(method, path, body):
        raise ValueError(f"Preview copy: not sending {method} {path} to Tunarr")
    req = urllib.request.Request(TUNARR_URL + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        # Tunarr's playlist sync works but fails to serialize its reply
        if e.code == 500 and b"FST_ERR_RESPONSE_SERIALIZATION" in e.read()[:500]:
            return None
        raise
    return json.loads(raw) if raw else None


def _test_write(method, path, body):
    """The test copy may write to Tunarr only to make, or change, its own
    channels and custom shows: named with TEST_PREFIX (channels numbered
    channels.TEST_FIRST and up). Anything else is looked up first."""
    if path == "/api/custom-shows" and method == "POST":
        return str((body or {}).get("name", "")).startswith(TEST_PREFIX)
    if path == "/api/channels" and method == "POST":
        ch = (body or {}).get("channel") or {}
        return str(ch.get("name", "")).startswith(TEST_PREFIX) and ch.get("number", 0) >= channels.TEST_FIRST
    m = re.match(r"^/api/(channels|custom-shows)/([0-9a-fA-F-]{36})(/|$)", path)
    if not m:
        return False
    try:
        obj = tunarr("GET", f"/api/{m.group(1)}/{m.group(2)}") or {}
    except (OSError, ValueError):
        return False
    if not str(obj.get("name", "")).startswith(TEST_PREFIX):
        return False
    return m.group(1) != "channels" or obj.get("number", 0) >= channels.TEST_FIRST


def tunarr_upload(filename, data, mime):
    """Upload a picture to Tunarr; returns the name it's stored under. The
    test copy uploads only files named TEST-..."""
    if PREVIEW and not filename.startswith("TEST-"):
        raise ValueError(f"Preview copy: not uploading {filename} to Tunarr")
    import uuid
    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{TUNARR_URL}/api/upload/image", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read())["name"]


def tunarr_copies():
    """Tunarr's copies of Plex playlists, by Plex playlist ratingKey."""
    try:
        shows = tunarr("GET", "/api/custom-shows") or []
    except (OSError, ValueError):
        return {}
    return {str(s["syncExternalPlaylistId"]): s for s in shows if s.get("syncExternalPlaylistId")}


COUNTS_FILE = os.path.join(CONFIG, "tunarr_counts.json")


def fit_slots():
    """Keep "play the whole thing" slots whole. A Tunarr slot plays a set
    number of items from a playlist or show; one set to the full size when it
    was made (a franchise in a marathon, a show played start to finish) would
    fall behind as the playlist or show grows. Each pass, a slot whose count
    equals the size last time is moved to the new size. Returns log lines."""
    if not TUNARR_URL:
        return []
    names, sizes = {}, {}
    for cs in tunarr("GET", "/api/custom-shows") or []:
        names[cs["id"]], sizes[cs["id"]] = cs["name"], cs.get("contentCount") or 0
    channels = []
    for ch in tunarr("GET", "/api/channels") or []:
        schedule = ((tunarr("GET", f"/api/channels/{ch['id']}/schedule") or {}).get("schedule")) or {}
        if schedule.get("type") == "random":
            channels.append((ch, schedule))
    # Shows: only those played more than one episode at a time (whole-show slots)
    for ch, schedule in channels:
        for slot in schedule.get("slots") or []:
            sid = slot.get("showId")
            if (slot.get("type") == "show" and sid not in sizes
                    and (slot.get("durationSpec") or {}).get("programCount", 1) > 1):
                sizes[sid] = len(tunarr("GET", f"/api/programs/{sid}/descendants") or [])
                names[sid] = None
    try:
        before = json.load(open(COUNTS_FILE))
    except (OSError, ValueError):
        before = {}
    log = []
    for ch, schedule in channels:
        changed = []
        for slot in schedule.get("slots") or []:
            spec = slot.get("durationSpec") or {}
            sid = slot.get("customShowId") if slot.get("type") == "custom-show" else (
                slot.get("showId") if slot.get("type") == "show" else None)
            if spec.get("type") != "dynamic" or sid not in sizes:
                continue
            now, was = sizes[sid], before.get(sid)
            if was and now and now != was and spec.get("programCount") == was:
                spec["programCount"] = now
                changed.append(f"{names[sid] or 'a show'} {was} -> {now}")
        if changed:
            # Keeps each slot's place (no schedule reset), like saving the slots in Tunarr
            preview = tunarr("POST", f"/api/channels/{ch['id']}/schedule-slots", {"schedule": schedule})
            tunarr("POST", f"/api/channels/{ch['id']}/programming", {
                "type": "random", "programs": [i["id"] for i in preview["lineup"] if i.get("id")],
                "schedule": schedule, "seed": preview["seed"], "discardCount": preview["discardCount"],
                "rebuildEachCycle": True})
            log.append(f"Tunarr channel {ch['number']} {ch['name']}: whole slots resized ({', '.join(changed)})")
    write_atomic(COUNTS_FILE, json.dumps(sizes, indent=1))
    for line in log:
        print(line, flush=True)
    return log


def _fit_slots_forever():
    """Tunarr re-copies playlists every few hours (and Kometa runs at 5 AM),
    so check every 20 minutes."""
    while True:
        try:
            fit_slots()
        except Exception as e:  # noqa: BLE001
            print(f"Slot check failed: {e}", flush=True)
        time.sleep(1200)


def next_tunarr_copy(after):
    """When Tunarr next re-copies playlists (it scans Plex every few hours)."""
    try:
        sched = (tunarr("GET", "/api/settings/media-source") or {}).get("scanSchedule") or {}
    except (OSError, ValueError):
        sched = {}
    hours, minute = int(sched.get("hours") or 6), int(sched.get("minute") or 30)
    t = datetime.datetime.fromtimestamp(after).replace(minute=minute, second=0, microsecond=0)
    while t.timestamp() <= after or t.hour % hours:
        t += datetime.timedelta(hours=1)
    return t.timestamp()


# ---------------------------------------------------------------- views ----

def kometa_titles():
    """Titles of every playlist Kometa's playlist files define."""
    titles = set()
    for path in KOMETA_PLAYLIST_FILES:
        try:
            with open(path) as f:
                data = yaml.safe_load(f) or {}
        except OSError:
            continue
        templates = data.get("templates") or {}
        for key, spec in (data.get("playlists") or {}).items():
            tmpl = (spec or {}).get("template")
            tname = tmpl.get("name") if isinstance(tmpl, dict) else tmpl
            titles.add((templates.get(tname) or {}).get("name") or key)
    return titles


_usage = {"at": 0, "data": {}}


def tunarr_usage():
    """Which Tunarr channels play each Tunarr playlist copy: {copy id: [channel]}.
    Covers scheduled and hand-built channels (both list the copy's id)."""
    if time.time() - _usage["at"] < 120:
        return _usage["data"]
    data = {}
    try:
        for ch in tunarr("GET", "/api/channels") or []:
            req = urllib.request.Request(f"{TUNARR_URL}/api/channels/{ch['id']}/programming")
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode("utf-8", "replace")
            for cid in set(re.findall(r'"customShowId":"([^"]+)"', text)):
                data.setdefault(cid, []).append(f"{ch['number']} {ch['name'].strip()}")
    except (OSError, ValueError):
        return _usage["data"]
    _usage.update(at=time.time(), data=data)
    return data


def overview():
    """Every list and Plex playlist, grouped for the page."""
    state = load_state()
    lists = all_lists(state)
    playlists = {pl.title: pl for pl in plex().playlists(playlistType="video")}
    copies = tunarr_copies()
    usage = tunarr_usage() if TUNARR_URL else {}
    used = set()

    def pl_info(title):
        pl = playlists.get(title)
        if pl is None:     # not "if not pl": that fetches every item to count them
            return {"title": title, "exists": False}
        used.add(title)
        copy = copies.get(str(pl.ratingKey))
        return {"title": title, "exists": True, "count": pl.leafCount,
                "tunarr": {"name": copy["name"], "synced": (copy.get("lastSyncedAt") or 0) / 1000,
                           "channels": usage.get(copy["id"], [])} if copy else None}

    out = {"lists": [], "kometa": [], "plex": [], "rotation": bool(state["rotation"]),
           "sources": [{"type": k, "name": v["name"], "hint": v["hint"]} for k, v in SOURCES.items()]}
    order = {"Lists": 0, "Holidays": 1, "Kids Holidays": 2}
    for name, info in sorted(lists.items(), key=lambda kv: (order.get(kv[1]["group"], 3), kv[0].lower())):
        entry = {"name": name, "type": info["type"], "label": info["label"], "group": info["group"],
                 "auto": info.get("auto"), "builtin": info["builtin"],
                 "playlists": [pl_info(t) for t in list_playlists(info)]}
        if info["type"] == "external":
            src = SOURCES[info["source"]["type"]]
            entry.update(exclude=info["exclude"], order=info.get("order", "release"), source={
                "type": info["source"]["type"], "value": info["source"]["value"], "name": src["name"],
                "link": src["link"](info["source"]["value"])})
        out["lists"].append(entry)
    kometa = kometa_titles()
    for title in sorted(playlists, key=str.lower):
        if title in used or title == "Kometa Labels placeholder":
            continue
        out["kometa" if title in kometa else "plex"].append(pl_info(title))
    return out


def list_contents(name):
    state = load_state()
    info = get_list(state, name)
    labels = list_labels(info)
    rules = [r for r in state["rules"] if r["label"] in labels]
    if info["type"] != "external":
        return dict(items_with_label(info["label"]), type="label", rules=rules)
    try:
        current = playlist_items(info["playlist"])
    except Exception:  # noqa: BLE001 - not built yet
        current = {"movies": [], "shows": []}
    include = [{"key": r["key"], "title": r["title"], "year": r.get("year"), "rating": None}
               for r in rules if r["label"] == info["label"] and r["action"] == "add"]
    return dict(current, type="external", order=info.get("order", "release"), rules=rules,
                include={"movies": sorted(include, key=lambda m: m["title"].lower()), "shows": []},
                exclude=items_with_label(info["exclude"]))


def status():
    state = load_state()
    finished = last_kometa_finish()
    pending = [c for c in state["changes"] if c["ts"] > finished]
    now = time.time()
    next_run = next_kometa_run(now)
    copies = tunarr_copies().values()
    oldest_copy = min(((c.get("lastSyncedAt") or 0) / 1000 for c in copies), default=None)
    return {
        "pending": pending,
        "lastKometa": finished or None,
        "nextKometa": next_run,
        # Changes already in the playlists still have to be copied by Tunarr
        "tunarrBehind": bool(copies) and oldest_copy is not None and finished > oldest_copy,
        "nextTunarr": next_tunarr_copy(now) if TUNARR_URL else None,
        "nextTunarrAfterKometa": next_tunarr_copy(next_run) if TUNARR_URL else None,
        "run": run_status(),
    }


def last_kometa_finish():
    """When Kometa last finished a run (scheduled or from here), from its log."""
    path = os.path.join(CONFIG, "logs", "meta.log")
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 400_000))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return 0
    found = re.findall(r"Finished: (\d\d:\d\d:\d\d \d{4}-\d\d-\d\d)", text)
    if not found:
        return 0
    return datetime.datetime.strptime(found[-1], "%H:%M:%S %Y-%m-%d").timestamp()


def next_kometa_run(after):
    now = datetime.datetime.fromtimestamp(after)
    best = None
    for hhmm in KOMETA_TIMES.split(","):
        try:
            h, m = (int(x) for x in hhmm.strip().split(":"))
        except ValueError:
            continue
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if t <= now:
            t += datetime.timedelta(days=1)
        best = t if best is None or t < best else best
    return best.timestamp() if best else None


# ---------------------------------------------------------------- actions --

def target_label(info, target):
    """The label an edit goes to: a label list's own label; for an outside
    list, "include" (always include) or "exclude" (never include)."""
    if target == "exclude":
        if info["type"] != "external":
            raise ValueError("Only outside lists have a never-include list")
        return info["exclude"]
    return info["label"]


def add_items(name, items, target="include"):
    """Add movies, whole shows or episodes to a list (or to an outside list's
    always-include or never-include list)."""
    with lock:
        state = load_state()
        info = get_list(state, name)
    label = target_label(info, target)
    found = []
    for it in items:
        kind, key = it.get("kind"), int(it.get("key"))
        if info["type"] == "external" and kind != "movie":
            raise ValueError("Outside lists hold movies only")
        if info["type"] == "external" and target != "exclude" and info.get("order") == "list":
            raise ValueError("A list kept in its own order can't always-include titles (Kometa allows one source "
                             "per playlist). Switch it to release-date order to add titles.")
        item, desc = describe(kind, key)
        desc.pop("showKey", None)
        found.append((item, dict(desc, label=label, action="add", kind=kind, key=key)))
    if not found:
        return {"ok": True, "added": 0, "changed": 0}
    with lock:
        state = load_state()
        keys = {rule["key"] for _, rule in found}
        # One rule per label and item: the new one replaces the old. An item
        # can't be both always and never included.
        other = info["exclude"] if info["type"] == "external" and target != "exclude" else (
            info["label"] if target == "exclude" else None)
        drop = {label, other}
        state["rules"] = [r for r in state["rules"] if not (r["label"] in drop and r["key"] in keys)]
        state["rules"] += [rule for _, rule in found]
        first = rule_name(found[0][1]).split(": ", 2)[-1].rsplit(" [", 1)[0]
        verb = {"exclude": "never include", "include": "added" if info["type"] != "external" else "always include"}[target]
        note_change(state, f"{name}: {verb} " + (first if len(found) == 1 else f"{len(found)} items"))
        save_state(state)
    changed = 0
    for item, rule in found:
        changed += apply_in_plex(item, rule["kind"], label, True)
        if other:
            apply_in_plex(item, rule["kind"], other, False)
    return {"ok": True, "added": len(found), "changed": changed}


def remove_item(name, kind, key, target="include"):
    """Take an item off a list. A rule that only added it here is dropped;
    otherwise a "keep out" rule stops the automatic rules adding it back."""
    key = int(key)
    item, desc = describe(kind, key)
    with lock:
        state = load_state()
        info = get_list(state, name)
        label = target_label(info, target)
        mine = [r for r in state["rules"] if r["label"] == label and r["action"] == "add" and (
            r["key"] == key or (kind == "show" and r["kind"] == "episode" and r.get("show") == desc["show"]))]
        covered_by_show = kind == "episode" and any(
            r["label"] == label and r["kind"] == "show" and r["action"] == "add" and r["key"] == desc["showKey"]
            for r in state["rules"])
        state["rules"] = [r for r in state["rules"] if r not in mine and not (r["label"] == label and r["key"] == key)]
        if info.get("auto") or covered_by_show or (not mine and info["type"] != "external"):
            desc.pop("showKey", None)
            state["rules"].append(dict(desc, label=label, action="remove", kind=kind, key=key))
        what = desc["title"] if kind != "episode" else f"{desc['show']} S{desc.get('season') or 0:02}E{desc.get('episode') or 0:02}"
        verb = {"exclude": "allowed back", "include": "removed" if info["type"] != "external" else "stopped always including"}[target]
        note_change(state, f"{name}: {verb} {what}")
        save_state(state)
    changed = apply_in_plex(item, kind, label, False)
    return {"ok": True, "changed": changed}


def undo_keep_out(name, key):
    """Drop a "keep out" rule: the automatic rules may add the item again."""
    with lock:
        state = load_state()
        label = get_list(state, name)["label"]
        state["rules"] = [r for r in state["rules"]
                          if not (r["label"] == label and r["key"] == int(key) and r["action"] == "remove")]
        note_change(state, f"{name}: allowed an item back")
        save_state(state)
    return {"ok": True}


def check_new_name(state, name, titles):
    if not NAME_RE.match(name):
        raise ValueError("Name: letters, numbers, spaces and - _ . ' & only, up to 50 characters")
    taken = set(kometa_titles()) | {p.title for p in plex().playlists(playlistType="video")}
    if name in all_lists(state) or any(t in taken for t in titles):
        raise ValueError(f"A list or playlist called {name} already exists")


def parse_source(source):
    stype = (source or {}).get("type")
    if stype not in SOURCES:
        raise ValueError("Choose where the list comes from")
    return {"type": stype, "value": SOURCES[stype]["value"](str((source or {}).get("value") or ""))}


def parse_order(order):
    if order not in ("release", "list"):
        raise ValueError("Order must be release or list")
    return order


def create_list(name, list_type="label", source=None, order="release", group=None):
    name = (name or "").strip()
    with lock:
        state = load_state()
        if list_type == "external":
            check_new_name(state, name, [name])
            state["lists"][name] = {"type": "external", "label": f"List-{name}", "exclude": f"Exclude-{name}",
                                    "playlist": name, "source": parse_source(source),
                                    "order": parse_order(order or "release")}
        else:
            movies, episodes = f"{name} Movies", f"{name} Episodes"
            check_new_name(state, name, [movies, episodes])
            state["lists"][name] = {"label": f"List-{name}", "movies": movies, "episodes": episodes}
        if group:
            state["lists"][name]["group"] = group
        note_change(state, f"New list {name}")
        save_state(state)
    return {"ok": True, "name": name}


def change_source(name, source, order=None):
    with lock:
        state = load_state()
        info = get_list(state, name)
        if info["type"] != "external":
            raise ValueError("Only outside lists have a source")
        state["lists"][name]["source"] = parse_source(source)
        if order:
            state["lists"][name]["order"] = parse_order(order)
        note_change(state, f"{name}: now built from the {SOURCES[state['lists'][name]['source']['type']]['name']}")
        save_state(state)
    return {"ok": True}


def delete_list(name):
    """Delete a list made here: its rules, its labels in Plex and its playlists.
    Tunarr keeps its last copy of a deleted playlist."""
    with lock:
        state = load_state()
        info = get_list(state, name)
        if info["builtin"]:
            raise ValueError(f"{name} is set up in kometa/{info['defined_in']}, so it can't be deleted here")
        if info.get("auto"):
            raise ValueError(f"{name} is also filled by {info['auto']}, so it can't be deleted here")
        users = [r["holiday"] for r in state["rotation"] if name in (r.get("main"), r.get("kids"))]
        if users:
            raise ValueError(f"{name} feeds the holiday rotation ({', '.join(users)}). "
                             "Choose another list there, or remove the holiday, first.")
        labels = list_labels(info)
        del state["lists"][name]
        state["rules"] = [r for r in state["rules"] if r["label"] not in labels]
        note_change(state, f"Deleted list {name}")
        save_state(state)
    unlabelled = 0
    for label in labels:
        items = items_with_label(label)
        keys = [m["key"] for m in items["movies"]] + [e["key"] for s in items["shows"] for e in s["episodes"]]
        for key in keys:
            plex().fetchItem(key).removeLabel(label)
            unlabelled += 1
    deleted = []
    for title in list_playlists(info):
        try:
            plex().playlist(title).delete()
            deleted.append(title)
        except Exception:  # noqa: BLE001 - never built
            pass
    return {"ok": True, "unlabelled": unlabelled, "deleted": deleted}


def copy_list(source, source_type, name):
    """Make a new label list holding what a list or playlist holds right now."""
    if source_type == "list":
        info = get_list(load_state(), source)
        contents = playlist_items(info["playlist"]) if info["type"] == "external" else items_with_label(info["label"])
    else:
        contents = playlist_items(source)
    create_list(name)
    items = [{"kind": "movie", "key": m["key"]} for m in contents["movies"]]
    items += [{"kind": "episode", "key": e["key"]} for s in contents["shows"] for e in s["episodes"]]
    result = add_items(name, items) if items else {"added": 0}
    return {"ok": True, "name": name, "added": result["added"]}


def rotation_view():
    state = load_state()
    lists = all_lists(state)
    today = datetime.date.today()
    now = next((r["holiday"] for r in state["rotation"]
                if r.get("on", True) and (today.month, today.day) in window_days(r)), None)
    choices = sorted((n for n, i in lists.items() if i["type"] == "label"),
                     key=lambda n: ({"Holidays": 0, "Kids Holidays": 1}.get(lists[n]["group"], 2), n.lower()))
    return {"rows": state["rotation"], "now": now, "lists": choices}


def save_rotation(rows):
    """Replace the holiday rotation after checking it."""
    state = load_state()
    lists = all_lists(state)
    clean, seen = [], {}
    for row in rows or []:
        name = str(row.get("holiday") or "").strip()
        if not NAME_RE.match(name):
            raise ValueError(f"Holiday name {name!r}: letters, numbers, spaces and - _ . ' & only")
        if name in seen:
            raise ValueError(f"{name} is in the rotation twice")
        r = {"holiday": name, "on": bool(row.get("on", True))}
        for key in ("from", "to"):
            v = str(row.get(key) or "").strip()
            try:
                m, d = md(v)
            except (ValueError, TypeError):
                raise ValueError(f"{name}: '{v}' isn't a date (use MM-DD, e.g. 12-25)") from None
            r[key] = f"{m:02}-{d:02}"
        for feed in ("main", "kids"):
            v = row.get(feed) or None
            if v and (v not in lists or lists[v]["type"] != "label"):
                raise ValueError(f"{name}: there's no list called {v}")
            r[feed] = v
        if r["on"]:
            days = window_days(r)
            for other, odays in seen.items():
                if odays and days & odays:
                    raise ValueError(f"{name} and {other} overlap. Each day can belong to one holiday only.")
            seen[name] = days
        else:
            seen[name] = set()
        clean.append(r)
    with lock:
        state = load_state()
        state["rotation"] = clean
        note_change(state, "Holiday rotation changed")
        save_state(state)
    return {"ok": True}


def make_holiday_lists(holiday):
    """Lists for a new holiday: <holiday> and Kids <holiday> (if missing)."""
    holiday = str(holiday or "").strip()
    made = []
    for name, group in ((holiday, "Holidays"), (f"Kids {holiday}", "Kids Holidays")):
        if name not in all_lists(load_state()):
            create_list(name, group=group)
            made.append(name)
    return {"ok": True, "made": made, "main": holiday, "kids": f"Kids {holiday}"}


def seed_kids(tag, words):
    """What the old kids' rotation picked for a holiday: movies with the holiday
    label and a kids' rating (or PG with a Family/Animation genre), and episodes
    of kids' shows whose titles mention the holiday."""
    lib = library()
    label = f"Holiday-{tag}"
    items = [{"kind": "movie", "key": m["key"]} for m in lib["movies"] if label in m["labels"] and (
        m["rating"] in KIDS_MOVIE_RATINGS or (m["rating"] == "PG" and KIDS_GENRES & set(m["genres"])))]
    kids_shows = {s["key"] for s in lib["shows"] if s["rating"] in KIDS_SHOW_RATINGS and KIDS_GENRES & set(s["genres"])}
    eps = {}
    for word in words:
        for e in plex().library.section(TV).search(libtype="episode", title=word, maxresults=1000):
            if e.grandparentRatingKey in kids_shows:
                eps[e.ratingKey] = {"kind": "episode", "key": e.ratingKey}
    return items + list(eps.values())


def defined_in_playlists_yml(title):
    try:
        with open(os.path.join(CONFIG, "playlists.yml")) as f:
            return title in ((yaml.safe_load(f) or {}).get("playlists") or {})
    except OSError:
        return False


def migrate():
    """One-time steps for lists that used to be built another way."""
    with lock:
        state = load_state()
        todo = "kids-animated-movies-label" not in state["done"]
    if todo:
        # Kids Animated Movies was a Plex search; give what's in it now the label,
        # so the playlist doesn't change when it switches to the label.
        label = BUILTIN_LISTS["Kids Animated Movies"]["label"]
        try:
            items = plex().playlist("Kids Animated Movies").items()
        except Exception:  # noqa: BLE001 - no playlist yet: the rule will fill it
            items = []
        n = sum(apply_in_plex(i, "movie", label, True) for i in items if i.TYPE == "movie")
        print(f"Migration: labelled {n} Kids Animated Movies with {label}", flush=True)
        with lock:
            state = load_state()
            state["done"].append("kids-animated-movies-label")
            save_state(state)
    with lock:
        state = load_state()
        # Marvel Movies moves from playlists.yml to the app as an outside list
        # (TMDb's MCU keyword), once playlists.yml no longer defines it
        if ("marvel-outside-list" not in state["done"] and "Marvel Movies" not in state["lists"]
                and not defined_in_playlists_yml("Marvel Movies")):
            state["lists"]["Marvel Movies"] = {
                "type": "external", "label": "List-Marvel Movies", "exclude": "Exclude-Marvel Movies",
                "playlist": "Marvel Movies", "source": {"type": "tmdb_keyword", "value": 180547},
                "order": "release"}
            state["done"].append("marvel-outside-list")
            save_state(state)
            print("Migration: Marvel Movies is now an outside list in the app", flush=True)
    with lock:
        state = load_state()
        # The holidays move from playlists.yml to the app, once playlists.yml no
        # longer defines them: the holiday lists (same labels and playlist names),
        # a kids list per holiday, and the rotation with the same windows.
        todo = ("holidays-in-app" not in state["done"] and not state["rotation"]
                and not defined_in_playlists_yml("Christmas Movies"))
        if todo:
            for name, tag, frm, to, words in HOLIDAYS_SEED:
                state["lists"].setdefault(name, {"label": f"Holiday-{tag}", "movies": f"{name} Movies",
                                                 "episodes": f"{name} Episodes", "auto": HOLIDAY_AUTO,
                                                 "group": "Holidays"})
                state["lists"].setdefault(f"Kids {name}", {"label": f"Kids-{tag}", "movies": f"Kids {name} Movies",
                                                           "episodes": f"Kids {name} Episodes",
                                                           "group": "Kids Holidays"})
                state["rotation"].append({"holiday": name, "from": frm, "to": to, "main": name,
                                          "kids": f"Kids {name}", "on": True})
            save_state(state)
    if todo:
        for name, tag, frm, to, words in HOLIDAYS_SEED:
            items = seed_kids(tag, words)
            n = add_items(f"Kids {name}", items)["added"] if items else 0
            print(f"Migration: Kids {name} starts with {n} items", flush=True)
        with lock:
            state = load_state()
            state["done"].append("holidays-in-app")
            state["changes"] = [c for c in state["changes"] if not c["text"].startswith("Kids ")]
            note_change(state, "Holidays moved into the app, with a kids list for each")
            save_state(state)


# ---------------------------------------------------------------- channels -

def import_channels():
    """Describe every Tunarr channel in the app (replacing what was imported
    before). Only the app's own record changes."""
    defs = channels.import_channels(tunarr)
    with lock:
        state = load_state()
        state["channels"] = defs
        note_change(state, f"Imported {len(defs)} channels from Tunarr")
        save_state(state)
    return {"ok": True, "count": len(defs)}


def channels_view():
    state = load_state()
    if not state["channels"] and TUNARR_URL:
        import_channels()
        state = load_state()
    live, _, _ = channels.read_tunarr(tunarr) if TUNARR_URL else ({}, None, None)
    playlists = {pl.title: pl.leafCount for pl in plex().playlists(playlistType="video")}
    list_of = {}
    for name, info in all_lists(state).items():
        for title in list_playlists(info):
            list_of[title] = name
    for _, prefix in ROTATIONS:
        for part in ("Movies", "Episodes"):
            list_of[f"{prefix} {part}"] = "Holiday rotation"
    # Remember each channel's Tunarr id, so renaming or renumbering it later
    # changes that channel instead of making a new one
    if not PREVIEW and any(not c.get("id") and c["number"] in live for c in state["channels"]):
        with lock:
            state = load_state()
            for c in state["channels"]:
                if not c.get("id") and c["number"] in live:
                    c["id"] = live[c["number"]]["id"]
            save_state(state)
    out = channels.view(state["channels"], live, library(), playlists, state["rotation"], list_of)
    out["preview"] = PREVIEW
    return out


# The test copy builds its playlists under this prefix, beside the real ones
TEST_PREFIX = "TEST – "


def playlist_prefix():
    return TEST_PREFIX if PREVIEW else ""


def build_playlists(only=None):
    """Create or update the show and franchise playlists the channels play."""
    defs = load_state()["channels"]
    return playlists.build_all(plex(), defs, MOVIES, TV, prefix=playlist_prefix(), only=only,
                               log=lambda line: print(line, flush=True))


def compare_playlists():
    return {"prefix": playlist_prefix(),
            "playlists": playlists.compare(plex(), load_state()["channels"], MOVIES, TV, playlist_prefix())}


def apply_channels(only=None, force=False):
    """Make Tunarr's channels match the app's (the test copy: its own hidden
    test channels, from the TEST playlists)."""
    log = lambda line: print(line, flush=True)  # noqa: E731
    with lock:
        state = load_state()
    applied = dict(state.get("applied") or {})
    frames = dict(state.get("offline_frames") or {})
    if not frames:
        try:
            with open(FRAMES_IMPORT) as f:
                frames = json.load(f)
        except (OSError, ValueError):
            pass
    # The show and franchise playlists these channels play must exist first
    wanted = playlists.wanted([c for c in state["channels"] if not only or c["number"] in only])
    if wanted:
        playlists.build_all(plex(), state["channels"], MOVIES, TV, prefix=playlist_prefix(),
                            only=set(wanted), log=log)
    results = channels.apply_channels(tunarr, state["channels"], applied, test_prefix=playlist_prefix(),
                                      only=only, force=force, log=log, upload=tunarr_upload,
                                      tunarr_url=TUNARR_URL, frames=frames, rotation=state["rotation"])
    with lock:
        state = load_state()
        state["applied"] = applied
        state["offline_frames"] = frames
        by_number = {c["number"]: c for c in state["channels"]}
        for r in results:
            real = r["number"] - channels.TEST_FIRST + 1 if PREVIEW else r["number"]
            ch = by_number.get(real)
            if ch and not r.get("error"):
                ch.pop("pending", None)
                if not PREVIEW:
                    ch["id"] = r["id"]
        save_state(state)
    out = {"channels": results}
    # New lineups, channels, names, numbers or logos: Plex's guide is stale until reloaded
    if any(r.get("programs") or r.get("created") or r.get("updated") for r in results):
        out["plex"] = update_plex()
    return out


# ---------------------------------------------------------------- editing --

MD_RE = re.compile(r"^\d\d-\d\d$")


def _int(v, what, lo, hi):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a whole number") from None
    if not lo <= n <= hi:
        raise ValueError(f"{what} must be between {lo} and {hi}")
    return n


def clean_channel(d, state, original=None):
    """Check a channel sent by the editor and return the definition to keep."""
    name = str(d.get("name") or "").strip()
    if not name or len(name) > 50:
        raise ValueError("Give the channel a name (up to 50 characters)")
    number = _int(d.get("number"), "Channel number", 1, 999)
    for c in state["channels"]:
        if c["number"] == number and c["number"] != original:
            raise ValueError(f"Channel {number} is already {c['name']}")
    mix = d.get("mix") or "weighted"
    if mix not in channels.MIXES:
        raise ValueError("Choose how the channel mixes its sources")
    out = {"number": number, "name": name, "mix": mix}
    if d.get("order"):
        if d["order"] not in channels.ORDERS:
            raise ValueError(f"Unknown order {d['order']}")
        out["order"] = d["order"]
    out["pad_minutes"] = _int(d.get("pad_minutes", 5), "Start programs every … minutes", 0, 60)
    season = d.get("season") or None
    if season and season != "rotation":
        if isinstance(season, dict) and "holiday" in season:
            if not any(r["holiday"] == season["holiday"] for r in state["rotation"]):
                raise ValueError(f"There's no holiday called {season['holiday']} in the rotation")
            season = {"holiday": season["holiday"]}
        else:
            ranges = season if isinstance(season, list) else [season]
            clean = []
            for r in ranges:
                for key in ("from", "to"):
                    v = str((r or {}).get(key) or "").strip()
                    try:
                        md(v)
                    except (ValueError, TypeError):
                        raise ValueError(f"“{v}” isn't a date: use month-day, like 10-01") from None
                    if not MD_RE.match(v):
                        raise ValueError(f"Write dates as MM-DD, like 10-01 (not {v})")
                clean.append({"from": r["from"].strip(), "to": r["to"].strip()})
            if not clean:
                raise ValueError("Add the dates the channel is on")
            season = clean
    if season:
        out["season"] = season
    lib = library()
    shows = {s["title"] for s in lib["shows"]}
    plex_lists = {pl.title for pl in plex().playlists(playlistType="video")}
    # A list's playlist appears in Plex once something is in it: allow it before
    for info in all_lists(state).values():
        plex_lists.update(list_playlists(info))

    def clean_sources(given):
        sources = []
        for src in given or []:
            kind = src.get("type")
            if kind == "show":
                if src.get("show") not in shows:
                    raise ValueError(f"There's no show called {src.get('show')} in Plex")
                c = {"type": "show", "show": src["show"]}
            elif kind == "franchise":
                fname = str(src.get("name") or "").strip()
                movies = [p.strip() for p in src.get("movies") or [] if str(p).strip()]
                episodes = [p.strip() for p in src.get("episodes") or [] if str(p).strip()]
                if not fname:
                    raise ValueError("Give the franchise a name")
                if not movies and not episodes:
                    raise ValueError(f"{fname}: say what the film or show titles start with")
                c = {"type": "franchise", "name": fname, "movies": movies, "episodes": episodes}
                # One playlist per franchise name: another channel's franchise of
                # the same name must pick the same titles
                for other in state["channels"]:
                    if other["number"] == original:
                        continue
                    for o in channels.all_sources(other):
                        if o["type"] == "franchise" and o["name"] == fname and \
                                (o.get("movies") or [], o.get("episodes") or []) != (movies, episodes):
                            raise ValueError(f"Channel {other['number']} has a franchise called {fname} that picks "
                                             "different titles. Use the same beginnings, or another name.")
            elif kind == "playlist":
                if src.get("playlist") not in plex_lists:
                    raise ValueError(f"There's no playlist called {src.get('playlist')} in Plex")
                c = {"type": "playlist", "playlist": src["playlist"]}
            else:
                raise ValueError("Each source is a show, a franchise or a list")
            if src.get("order"):
                if src["order"] not in channels.ORDERS:
                    raise ValueError(f"Unknown order {src['order']}")
                c["order"] = src["order"]
            if src.get("weight") not in (None, ""):
                c["weight"] = _int(src["weight"], "Weight", 1, 100000)
            if kind != "playlist" and src.get("skip"):
                c["skip"] = sorted({str(k) for k in src["skip"]
                                    if re.match(r"^(movie|show|season|episode):.", str(k))})
            sources.append(c)
        return sources

    if d.get("calendar"):
        rows = []
        for r in d["calendar"]:
            rname = str(r.get("name") or "").strip()
            if not rname or len(rname) > 40:
                raise ValueError("Give each set of dates a name, like Christmas (up to 40 characters)")
            row = {"name": rname}
            for key in ("from", "to"):
                v = str(r.get(key) or "").strip()
                try:
                    md(v)
                except (ValueError, TypeError):
                    raise ValueError(f"{rname}: “{v}” isn't a date: use month-day, like 10-01") from None
                if not MD_RE.match(v):
                    raise ValueError(f"{rname}: write dates as MM-DD, like 10-01 (not {v})")
                row[key] = v
            row["sources"] = clean_sources(r.get("sources"))
            if not row["sources"]:
                raise ValueError(f"{rname}: add something for the channel to play then")
            rows.append(row)
        out.pop("season", None)
        out["calendar"] = rows
        out["sources"] = []
        if d.get("logo"):
            out["logo"] = str(d["logo"])
        return out
    sources = clean_sources(d.get("sources"))
    if not sources:
        raise ValueError("Add at least one show, franchise or list for the channel to play")
    out["sources"] = sources
    if d.get("logo"):
        out["logo"] = str(d["logo"])
    return out


def rotation_to_calendars(main, kids, drop=(), log=print):
    """One-off: the holiday rotation becomes the calendars of channels
    `main` and `kids` (each holiday's list for its window); channels in
    `drop` are deleted (their holiday is in the calendar now); the rotation
    is emptied, so Kometa stops building the Holiday Season playlists.
    Apply the two channels afterwards."""
    with lock:
        state = load_state()
        lists = all_lists(state)

        def rows(feed):
            out = []
            for r in state["rotation"]:
                info = lists.get(r.get(feed) or "")
                if not r.get("on", True) or not info:
                    continue
                titles = list_playlists(info)
                out.append({"name": r[feed], "from": r["from"], "to": r["to"], "sources": [
                    dict({"type": "playlist", "playlist": t},
                         **({"weight": 80 if t.endswith(" Movies") else 20} if len(titles) > 1 else {}))
                    for t in titles]})
            return out

        for ch in state["channels"]:
            if ch["number"] in (main, kids):
                ch["calendar"] = rows("main" if ch["number"] == main else "kids")
                ch["sources"] = []
                ch.pop("season", None)
                ch["pending"] = True
                log(f"{ch['number']} {ch['name']}: " + ", ".join(
                    f"{r['name']} {r['from']}–{r['to']}" for r in ch["calendar"]))
        state["rotation"] = []
        note_change(state, "Holiday rotation moved into the Holiday channels' calendars")
        save_state(state)
        write_yaml(state)
    for number in drop:
        delete_channel(number)
        log(f"Deleted channel {number}")


def _without_skips(ch):
    keep = {k: v for k, v in ch.items() if k not in ("pending", "id", "imported")}
    keep.setdefault("pad_minutes", 5)
    keep["sources"] = [{k: v for k, v in s.items() if k != "skip"} for s in ch["sources"]]
    if ch.get("calendar"):
        keep["calendar"] = [dict(r, sources=[{k: v for k, v in s.items() if k != "skip"} for s in r["sources"]])
                            for r in ch["calendar"]]
    return keep


def save_channel(channel, original=None):
    """Keep an edited (or new) channel. It reaches Tunarr when applied, but
    when only what's left out changed, its playlists are updated straight
    away instead (the lineup carries on)."""
    with lock:
        state = load_state()
        clean = clean_channel(channel or {}, state, original)
        old = next((c for c in state["channels"] if original is not None and c["number"] == original), None)
        if old:
            for key in ("id", "imported"):
                if key in old:
                    clean[key] = old[key]
            state["channels"][state["channels"].index(old)] = clean
        else:
            state["channels"].append(clean)
        state["channels"].sort(key=lambda c: c["number"])
        skips_only = bool(old) and _without_skips(old) == _without_skips(clean)
        clean["pending"] = bool(old.get("pending")) if skips_only else True
        # Channels sharing a show or franchise share its playlist, so what's
        # left out is the same for all of them
        changed_titles, also = set(), set()
        old_all = channels.all_sources(old) if old else []
        for i, src in enumerate(channels.all_sources(clean)):
            title = playlists.playlist_title(src)
            if not title:
                continue
            before = old_all[i].get("skip") if skips_only else None
            if skips_only and (before or []) != (src.get("skip") or []):
                changed_titles.add(title)
            for other in state["channels"]:
                if other is clean:
                    continue
                for o in channels.all_sources(other):
                    if playlists.playlist_title(o) == title and (o.get("skip") or []) != (src.get("skip") or []):
                        if src.get("skip"):
                            o["skip"] = list(src["skip"])
                        else:
                            o.pop("skip", None)
                        changed_titles.add(title)
                        also.add(f"{other['number']} {other['name']}")
        note_change(state, f"Channel {clean['number']} {clean['name']} {'changed' if old else 'added'}")
        save_state(state)
    if skips_only and changed_titles:
        threading.Thread(target=_update_playlists, args=(sorted(changed_titles),), daemon=True).start()
    return {"ok": True, "number": clean["number"], "playlists_now": skips_only and bool(changed_titles),
            "also": sorted(also)}


def _update_playlists(titles):
    log = lambda line: print(line, flush=True)  # noqa: E731
    try:
        build_playlists(only=set(titles))
        channels.recopy(tunarr, [playlist_prefix() + t for t in titles], log)
    except Exception as e:  # noqa: BLE001 - the jobs loop tries again
        log(f"Updating {', '.join(titles)}: {type(e).__name__}: {e}")


def apply_one(number):
    number = int(number)
    out = apply_channels(only=[number])
    errors = [r["error"] for r in out["channels"] if r.get("error")]
    if errors:
        raise ValueError(errors[0])
    return out


def delete_channel(number):
    """Delete a channel: from Tunarr (so from Plex too) and from the app."""
    number = int(number)
    with lock:
        state = load_state()
        ch = next((c for c in state["channels"] if c["number"] == number), None)
    if not ch:
        raise ValueError(f"There's no channel {number}")
    live_number = channels.TEST_FIRST + number - 1 if PREVIEW else number
    live = next((c for c in tunarr("GET", "/api/channels") or []
                 if (not PREVIEW and ch.get("id") and c["id"] == ch["id"]) or c["number"] == live_number), None)
    if live:
        channels.delete_channel(tunarr, live["id"], log=lambda line: print(line, flush=True))
    with lock:
        state = load_state()
        state["channels"] = [c for c in state["channels"] if c["number"] != number]
        note_change(state, f"Deleted channel {number} {ch['name']}")
        save_state(state)
    return {"ok": True, "plex": update_plex() if live else None}


def upload_logo(data_url, filename="logo"):
    """A logo picked in the editor: stored in Tunarr as a PNG; returns the
    address Plex can load it from (the public proxy)."""
    import base64
    import io
    from PIL import Image
    m = re.match(r"^data:image/[\w.+-]+;base64,(.+)$", data_url or "", re.S)
    if not m:
        raise ValueError("Choose a picture file (PNG, JPEG, WebP or GIF)")
    try:
        img = Image.open(io.BytesIO(base64.b64decode(m.group(1))))
        img.load()
    except Exception:  # noqa: BLE001
        raise ValueError("That file isn't a picture the app can read") from None
    img = img.convert("RGBA")
    img.thumbnail((1024, 1024))
    out = io.BytesIO()
    img.save(out, "PNG")
    stem = re.sub(r"[^A-Za-z0-9-]+", "-", os.path.splitext(filename)[0])[:40] or "logo"
    name = tunarr_upload(f"{'TEST-' if PREVIEW else ''}logo-{stem}.png", out.getvalue(), "image/png")
    base = TUNARR_LOGO_URL.rstrip("/") + "/" if TUNARR_LOGO_URL else f"{TUNARR_URL}/images/uploads/"
    return {"ok": True, "logo": base + name}


_full = {"at": 0, "lib": None}
_full_lock = threading.Lock()


def full_library(max_age=600):
    """Every movie and episode (about 12 seconds to read), kept for the
    editor's contents view."""
    with _full_lock:
        if _full["lib"] is None or time.time() - _full["at"] > max_age:
            _full.update(lib=playlists.Library(plex(), MOVIES, TV), at=time.time())
        return _full["lib"]


def source_contents(src):
    """What a source plays: a show or franchise with what's left out, or a
    list or playlist's items."""
    src = src or {}
    if src.get("type") in ("show", "franchise"):
        out = full_library().outline(src)
        out.update(kind="built", playlist=playlist_prefix() + playlists.playlist_title(src))
        return out
    if src.get("type") == "playlist":
        title = src.get("playlist")
        pl = next((p for p in plex().playlists(playlistType="video") if p.title == title), None)
        if pl is None:
            return {"kind": "playlist", "missing": True, "items": []}
        items = []
        for x in pl.items()[:3000]:
            if x.TYPE == "episode":
                items.append({"title": x.grandparentTitle, "sub": f"S{x.parentIndex or 0:02d}E{x.index or 0:02d} {x.title}"})
            else:
                items.append({"title": x.title, "sub": str(x.year or "")})
        state = load_state()
        owner = next((name for name, info in all_lists(state).items() if title in list_playlists(info)), None)
        if not owner and any(title == f"{p} {part}" for _, p in ROTATIONS for part in ("Movies", "Episodes")):
            owner = "rotation"
        return {"kind": "playlist", "items": items, "count": pl.leafCount, "list": owner,
                "kometa": title in kometa_titles()}
    raise ValueError("Unknown source")


def catalog():
    """What the source picker offers: shows, and lists and playlists."""
    state = load_state()
    lib = library()
    own = set(playlists.wanted(state["channels"]))
    counts = {pl.title: pl.leafCount for pl in plex().playlists(playlistType="video")}
    lists = []
    seen = set()
    for name, info in sorted(all_lists(state).items(), key=lambda kv: kv[0].lower()):
        for title in list_playlists(info):
            if title in counts:
                lists.append({"title": title, "count": counts[title], "group": info.get("group", "Lists"),
                              "list": name})
                seen.add(title)
    for _, prefix in ROTATIONS:
        for part in ("Movies", "Episodes"):
            title = f"{prefix} {part}"
            if title in counts:
                lists.append({"title": title, "count": counts[title], "group": "Holiday rotation",
                              "list": "Holiday rotation"})
                seen.add(title)
    for title in sorted(counts, key=str.lower):
        if title not in seen and title not in own and not title.startswith(TEST_PREFIX) \
                and title != "Kometa Labels placeholder":
            lists.append({"title": title, "count": counts[title], "group": "Other playlists", "list": None})
    # Holiday lists, with the holiday's usual dates, for a calendar's quick add
    dates = {name: (frm, to) for name, _, frm, to, _ in HOLIDAYS_SEED}
    dates.update({r["holiday"]: (r["from"], r["to"]) for r in state["rotation"]})
    for c in state["channels"]:
        for r in c.get("calendar") or []:
            dates.setdefault(r["name"], (r["from"], r["to"]))
    holiday_lists = []
    for name, info in sorted(all_lists(state).items()):
        if info.get("group") not in ("Holidays", "Kids Holidays"):
            continue
        holiday = name[5:] if name.startswith("Kids ") else name
        frm, to = dates.get(holiday, ("", ""))
        holiday_lists.append({"list": name, "holiday": holiday, "from": frm, "to": to,
                              "playlists": list_playlists(info)})
    return {"holiday_lists": holiday_lists, "rotation": bool(state["rotation"]),
            "shows": [{"title": s["title"], "year": s["year"], "count": s.get("count")} for s in lib["shows"]],
            "lists": lists, "holidays": [r["holiday"] for r in state["rotation"]],
            "next_number": max([c["number"] for c in state["channels"]] + [0]) + 1}


def franchise_preview(movies, episodes):
    lib = library()
    mp = [p for p in (movies or "").split("|") if p.strip()]
    ep = [p for p in (episodes or "").split("|") if p.strip()]
    films = [f"{m['title']} ({m['year']})" for m in lib["movies"] if any(m["title"].startswith(p) for p in mp)]
    shows = [{"title": s["title"], "count": s.get("count")} for s in lib["shows"]
             if any(s["title"].startswith(p) for p in ep)]
    return {"films": films, "shows": shows, "total": len(films) + sum(s["count"] or 0 for s in shows)}


def update_plex():
    """Show the channels in Plex with their logos, and reload its guide. The
    test copy only reports what it would do."""
    return plexdvr.update_plex(PLEX_URL, PLEX_TOKEN, tunarr, TUNARR_URL, TUNARR_LOGO_URL, dry_run=PREVIEW,
                               log=lambda line: print(line, flush=True))


# ---------------------------------------------------------------- daily jobs
#
# What cron and memory used to do, every JOBS_EVERY seconds:
#   - bring the show and franchise playlists up to date, and have Tunarr
#     re-copy any that changed now (a converted episode gets a new Plex ID;
#     Tunarr would otherwise copy it at its next scan, up to 12 hours away)
#   - after a Kometa run, have Tunarr re-copy the Kometa playlists channels
#     play (lists, holidays)
#   - once a day from SEASON_TIME, switch seasonal channels on or off and
#     update Plex (was: cron, tunarr_channels.py --seasons-only at 4:15)
# The test copy does the first for its TEST playlists only, and just
# reports the rest.

JOBS_FILE = os.path.join(CONFIG, "channel_jobs.json")
JOBS_EVERY = int(os.environ.get("JOBS_EVERY", "600"))
SEASON_TIME = os.environ.get("SEASON_TIME", "04:15")
_jobs_lock = threading.Lock()


def _load_jobs():
    try:
        with open(JOBS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"log": []}


def run_jobs(now=None, recopy_all=False):
    """One pass of the daily jobs. Returns what it did.
    recopy_all: have Tunarr re-copy every playlist the channels play, Kometa's
    too (after Cleanup deleted something)."""
    if not _jobs_lock.acquire(blocking=False):
        raise ValueError("The channel jobs are already running")
    try:
        return _run_jobs(now or datetime.datetime.now(), recopy_all)
    finally:
        _jobs_lock.release()


def _run_jobs(now, recopy_all=False):
    refresh_playlist_file()
    jobs = _load_jobs()
    lines = []
    log = lambda line: (lines.append(line), print(line, flush=True))  # noqa: E731
    state = load_state()
    defs = state["channels"]
    if not defs or not TUNARR_URL:
        return {"log": ["No channels yet"]}
    # 1. Playlists the app builds
    built = playlists.build_all(plex(), defs, MOVIES, TV, prefix=playlist_prefix(), log=log)
    changed = [r["title"] for r in built["playlists"]
               if any(r.get(k) for k in ("created", "added", "removed", "moved"))]
    if changed:
        channels.recopy(tunarr, changed, log)
    kometa_lists = sorted({s["playlist"] for c in defs for s in channels.all_sources(c) if s["type"] == "playlist"})
    if recopy_all:
        rest = [t for t in kometa_lists if t not in changed]
        if PREVIEW:
            log(f"(would have Tunarr re-copy {len(rest)} Kometa playlists after Cleanup)")
        elif rest:
            channels.recopy(tunarr, rest, log)
    # A source with nothing left in Plex (Cleanup deleted the last of it)
    jobs["empty"] = empty_sources(defs)
    for e in jobs["empty"]:
        log(f"! Channel {e['channel']}: {e['source']} has nothing left in Plex")
    # 2. After a Kometa run: its playlists
    finished = last_kometa_finish()
    if finished and finished > jobs.get("kometa_seen", 0):
        titles = kometa_lists
        if PREVIEW:
            log(f"(would have Tunarr re-copy {len(titles)} Kometa playlists after Kometa's run)")
        else:
            channels.recopy(tunarr, titles, log)
        jobs["kometa_seen"] = finished
    # 3. Seasons, once a day
    h, m = (int(x) for x in SEASON_TIME.split(":"))
    today = now.date().isoformat()
    if (now.hour, now.minute) >= (h, m) and jobs.get("season_day") != today:
        switched = channels.apply_seasons(tunarr, defs, state["rotation"], now.date(), dry_run=PREVIEW, log=log)
        if switched and not PREVIEW:
            update_plex()
        if not switched:
            log("Seasons: no channel to switch today")
        # Calendar channels: play today's dates (unchanged ones are left alone)
        cal = [c["number"] for c in defs if c.get("calendar")]
        if cal:
            try:
                for r in apply_channels(only=cal)["channels"]:
                    what = ("hidden: none of its dates is today" if r.get("off") else
                            f"now playing {r['programs']} programs" if r.get("programs") else "no change")
                    log(f"Calendar {r['number']} {r['name']}: " + (f"! {r['error']}" if r.get("error") else what))
            except Exception as e:  # noqa: BLE001 - tried again tomorrow; Apply works meanwhile
                log(f"Calendar channels: {type(e).__name__}: {e}")
        jobs["season_day"] = today
    jobs["last_run"] = time.time()
    jobs["log"] = (jobs.get("log") or []) + [{"ts": time.time(), "text": l} for l in lines]
    del jobs["log"][:-200]
    write_atomic(JOBS_FILE, json.dumps(jobs, indent=1))
    return {"log": lines, "playlists_changed": changed, "seconds": built["seconds"]}


def source_playlist(src):
    """The Plex playlist a channel source plays."""
    if src["type"] == "playlist":
        return src.get("playlist")
    title = playlists.playlist_title(src)
    return playlist_prefix() + title if title else None


def empty_sources(defs):
    """Sources of the channels (not their calendar dates, which come and go)
    whose Plex playlist is empty or gone: [{channel, source}]."""
    have = {p["title"]: p.get("leafCount") or 0
            for p in CLEANUP.plex("/playlists?playlistType=video").get("Metadata") or []}
    out = []
    for ch in defs:
        for src in ch.get("sources") or []:
            title = source_playlist(src)
            if title and not have.get(title):
                out.append({"channel": f"{ch['number']} {ch['name']}".strip(),
                            "source": title + ("" if title in have else " (no playlist)")})
    return out


def jobs_status():
    jobs = _load_jobs()
    return {"last_run": jobs.get("last_run"), "season_day": jobs.get("season_day"), "empty": jobs.get("empty") or [],
            "cleanup_time": CLEANUP_TIME,
            "every": JOBS_EVERY, "season_time": SEASON_TIME, "log": (jobs.get("log") or [])[-50:]}


def _jobs_forever():
    time.sleep(60)          # let Plex and Tunarr settle after a restart
    while True:
        try:
            run_jobs()
        except Exception as e:  # noqa: BLE001
            print(f"Channel jobs failed: {type(e).__name__}: {e}", flush=True)
        time.sleep(JOBS_EVERY)


# --------------------------------------------------------------- downloads --
# Keeps downloads/completed nearly empty and frees stuck download slots
# (downloads.py). The test copy only records what it would do.
DOWNLOADS = downloads.Manager(CONFIG, preview=PREVIEW)
DOWNLOADS_EVERY = int(os.environ.get("DOWNLOADS_EVERY", "300"))


def _downloads_forever():
    time.sleep(90)
    while True:
        try:
            if not DOWNLOADS.set_up():
                r = DOWNLOADS.run()
                if r.get("last_error"):
                    print(f"Downloads check failed: {r['last_error']}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"Downloads check failed: {type(e).__name__}: {e}", flush=True)
        time.sleep(DOWNLOADS_EVERY)


def downloads_view():
    return {**DOWNLOADS.view(), "every": DOWNLOADS_EVERY}


# ------------------------------------------------------------------- music --
# New artists from what's played in Plexamp, once a week, and albums added
# one at a time (music.py). The test copy only shows who it would add.
MUSIC = music.Manager(CONFIG, PLEX_URL, PLEX_TOKEN, preview=PREVIEW)


def _music_forever():
    time.sleep(300)
    while True:
        try:
            if MUSIC.due() and not PREVIEW:
                v = MUSIC.run()
                print(f"Music: added {len([a for a in v['added'] if time.time() - a['at'] < 600])} artist(s)"
                      + (f"; {v['last_error']}" if v.get("last_error") else ""), flush=True)
            if MUSIC.mix_due():
                mix = MUSIC.build_mix().get("mix") or {}
                print(f"Music: {mix.get('name')} rebuilt with {mix.get('count')} songs"
                      + (f"; {mix['error']}" if mix.get("error") else ""), flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"Music run failed: {type(e).__name__}: {e}", flush=True)
        time.sleep(3600)


# ----------------------------------------------------------------- cleanup --
# Deletes what's been watched, by the rule set on each title (cleanup.py).
# The test copy only records what it would delete.
CLEANUP = cleanup.Manager(CONFIG, PLEX_URL, PLEX_TOKEN, os.environ.get("ARR_HOST", "127.0.0.1"),
                          os.environ.get("ARR_CONFIGS", "/import/arr"), preview=PREVIEW)


CLEANUP_TIME = os.environ.get("CLEANUP_TIME", "04:00")


def cleanup_view():
    return {**CLEANUP.view(), "time": CLEANUP_TIME}


def cleanup_run():
    result = CLEANUP.run()
    if result["deleted"]:
        print(f"Cleanup: deleted {result['deleted']} file(s)", flush=True)
        threading.Thread(target=_sync_after_cleanup, daemon=True).start()
    _channel_use["at"] = 0
    return {**cleanup_view(), "result": result}


def _sync_after_cleanup():
    """Plex drops the deleted files with its scan; then every playlist the
    channels play is brought up to date and Tunarr re-copies them all, so no
    channel goes on to a deleted file."""
    time.sleep(120)
    for _ in range(20):
        try:
            run_jobs(recopy_all=True)
            return
        except ValueError:          # the channel jobs are running: wait for them
            time.sleep(30)
        except Exception as e:  # noqa: BLE001
            print(f"Channel jobs after cleanup: {type(e).__name__}: {e}", flush=True)
            return


def next_cleanup(after):
    """CLEANUP_TIME's next stroke after `after` (a datetime)."""
    h, m = (int(x) for x in CLEANUP_TIME.split(":"))
    t = after.replace(hour=h, minute=m, second=0, microsecond=0)
    return t if t > after else t + datetime.timedelta(days=1)


def _cleanup_forever():
    """Once a night at CLEANUP_TIME: before the seasons switch (SEASON_TIME)
    and Kometa runs (KOMETA_TIMES), so the deletions, the playlists and the
    channels are all brought up to date together while nobody is watching."""
    while True:
        due = next_cleanup(datetime.datetime.now())
        while datetime.datetime.now() < due:
            time.sleep(min(300, max(1, (due - datetime.datetime.now()).total_seconds())))
        try:
            cleanup_run()
        except Exception as e:  # noqa: BLE001
            print(f"Cleanup failed: {type(e).__name__}: {e}", flush=True)


_channel_use = {"at": 0, "data": {}}


def channel_use():
    """{Plex key of a show or movie: [channels that play it]}, from the
    playlists the channels play (kept for 10 minutes)."""
    if time.time() - _channel_use["at"] < 600:
        return _channel_use["data"]
    wanted = {}
    for ch in load_state()["channels"]:
        label = f"{ch['number']} {ch['name']}".strip()
        for src in channels.all_sources(ch):
            title = source_playlist(src)
            if title:
                wanted.setdefault(title, set()).add(label)
    keys = {p["title"]: p["ratingKey"] for p in CLEANUP.plex("/playlists?playlistType=video").get("Metadata") or []}
    data = {}
    for title, labels in wanted.items():
        rk = keys.get(title) or keys.get(title[len(playlist_prefix()):] if title.startswith(playlist_prefix()) else "")
        if not rk:
            continue
        for i in CLEANUP.plex(f"/playlists/{rk}/items").get("Metadata") or []:
            k = i.get("grandparentRatingKey") if i.get("type") == "episode" else i.get("ratingKey")
            if k:
                data.setdefault(str(k), set()).update(labels)
    data = {k: sorted(v, key=lambda x: (len(x.split()[0]), x)) for k, v in data.items()}
    _channel_use.update(at=time.time(), data=data)
    return data


# ----------------------------------------------------------------- seasons --
# Shows fetched a season at a time, ahead of their people (seasons.py).
SEASONS = seasons.Manager(CONFIG, CLEANUP, CLEANUP.arr["show"], os.environ.get("TRANSCODE_QUEUE_DIR", "/transcode-queue"),
                          os.environ.get("SEERR_URL", ""), os.environ.get("SEERR_CONFIG", "/import/seerr"), preview=PREVIEW)
SEASONS_EVERY = int(os.environ.get("SEASONS_EVERY", "600"))


def _seasons_forever():
    time.sleep(240)
    while True:
        try:
            r = SEASONS.run()
            if r.get("error"):
                print(f"Seasons check failed: {r['error']}", flush=True)
            elif r.get("started"):
                print(f"Seasons: fetching {r['started']['title']} season {r['started']['season']}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"Seasons check failed: {type(e).__name__}: {e}", flush=True)
        # while a season is being fetched, look every 2 minutes: a search that found nothing frees the slot
        time.sleep(120 if SEASONS.load().get("inflight") else SEASONS_EVERY)


def seasons_run():
    result = SEASONS.run()
    return {**SEASONS.view(), "result": result}


def cleanup_library():
    lib = CLEANUP.library()
    try:
        asked = SEASONS.requesters()
    except (OSError, ValueError) as e:
        print(f"Couldn't read Seerr's requests: {e}", flush=True)
        asked = {}
    for item in lib["items"]:
        if item.get("tvdb"):
            item["requested_by"] = asked.get(item["tvdb"], [])
    try:
        use = channel_use()
    except (OSError, ValueError) as e:
        print(f"Cleanup: couldn't read the channels' playlists: {e}", flush=True)
        use = {}
    for item in lib["items"]:
        item["channels"] = use.get(str(item["key"]), [])
    return lib


def delete_test_playlists():
    if not PREVIEW:
        raise ValueError("Only the test copy deletes test playlists")
    return {"ok": True, "deleted": playlists.delete_prefixed(plex(), TEST_PREFIX)}


# ---------------------------------------------------------------- kometa ---

run = {"running": False, "started": None, "finished": None, "code": None, "log": deque(maxlen=400)}


def kometa_busy():
    """The scheduled Kometa writes meta.log as it goes: recent writes = busy."""
    try:
        return time.time() - os.path.getmtime(os.path.join(CONFIG, "logs", "meta.log")) < 90
    except OSError:
        return False


def start_run(force=False):
    with lock:
        if run["running"]:
            raise ValueError("An update is already running")
        if kometa_busy() and not force:
            raise ValueError("Kometa wrote to its log in the last 90 seconds, so it may be running. "
                             "Wait a minute, or run anyway.")
        run.update(running=True, started=time.time(), finished=None, code=None)
        run["log"].clear()
    threading.Thread(target=_run_kometa, daemon=True).start()
    return {"ok": True}


def _run_kometa():
    py = "/.venv/bin/python3"
    steps = [[py, "/kometa.py", "--run", "--collections-only", "--run-files", RULE_FILES],
             [py, "/kometa.py", "--run", "--playlists-only"]]
    code = 0
    try:
        for cmd in steps:
            run["log"].append("$ " + " ".join(cmd[1:]))
            proc = subprocess.Popen(cmd, cwd="/", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, bufsize=1)
            for line in proc.stdout:
                run["log"].append(line.rstrip())
            code = proc.wait()
            if code:
                break
        if code == 0:
            _sync_tunarr()
    except Exception as e:  # noqa: BLE001 - report anything to the page
        run["log"].append(f"Error: {e}")
        code = -1
    run.update(running=False, finished=time.time(), code=code)


def _sync_tunarr():
    """Have Tunarr re-copy every Plex playlist its channels use, now."""
    if not TUNARR_URL:
        return
    copies = tunarr_copies().values()
    run["log"].append(f"Tunarr: re-copying {len(copies)} playlist(s)")
    for c in copies:
        try:
            tunarr("POST", f"/api/custom-shows/{c['id']}/sync")
            run["log"].append(f"  {c['name']}: copied")
        except (OSError, ValueError) as e:
            run["log"].append(f"  {c['name']}: failed ({e})")
    try:
        run["log"].extend(fit_slots())
    except Exception as e:  # noqa: BLE001
        run["log"].append(f"Tunarr slot check failed: {e}")


def run_status():
    return {k: (list(v) if k == "log" else v) for k, v in run.items()}


# ---------------------------------------------------------------- http -----

# What the test copy may do: change its own record, and make playlists in
# Plex whose titles start with TEST_PREFIX (and delete them again)
PREVIEW_ALLOWED = {"/api/channels/import", "/api/channels/playlists/build", "/api/channels/playlists/delete-test",
                   "/api/channels/apply", "/api/channels/plex", "/api/channels/jobs/run",
                   "/api/channels/save", "/api/channels/apply-one", "/api/channels/delete", "/api/channels/logo",
                   "/api/channels/contents", "/api/downloads/settings", "/api/downloads/run",
                   "/api/music/settings", "/api/music/preview", "/api/music/run", "/api/music/album",
                   "/api/music/mix", "/api/cleanup/settings", "/api/cleanup/rule", "/api/cleanup/run",
                   "/api/seasons/settings", "/api/seasons/show", "/api/seasons/run"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def handle_safely(self, fn):
        try:
            self.send(200, fn())
        except ValueError as e:
            self.send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            global _plex
            _plex = None     # reconnect next time (Plex restarted, etc.)
            self.send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if path == "/health":
            return self.send(200, {"ok": True})
        m = re.match(r"^/static/fonts/([A-Za-z0-9-]+\.(ttf|woff2))$", path)
        if m:
            try:
                with open(os.path.join(STATIC, "fonts", m.group(1)), "rb") as f:
                    data = f.read()
            except OSError:
                return self.send(404, {"error": "not found"})
            self.send_response(200)
            self.send_header("Content-Type", "font/ttf" if m.group(2) == "ttf" else "font/woff2")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            return self.wfile.write(data)
        routes = {
            "/api/overview": overview,
            "/api/list": lambda: list_contents(q["name"]),
            "/api/playlist": lambda: playlist_items(q["title"]),
            "/api/library": library,
            "/api/episodes/search": lambda: episode_search(q.get("q")),
            "/api/episodes": lambda: show_episodes(q["key"], get_list(load_state(), q["name"])["label"]),
            "/api/status": status,
            "/api/rotation": rotation_view,
            "/api/channels": channels_view,
            "/api/channels/playlists/compare": compare_playlists,
            "/api/channels/jobs": jobs_status,
            "/api/channels/catalog": catalog,
            "/api/channels/franchise": lambda: franchise_preview(q.get("movies"), q.get("episodes")),
            "/api/downloads": downloads_view,
            "/api/music": MUSIC.view,
            "/api/music/search": lambda: MUSIC.search(q.get("q")),
            "/api/cleanup": cleanup_view,
            "/api/cleanup/search": lambda: CLEANUP.search(q.get("q")),
            "/api/cleanup/users": lambda: {"users": CLEANUP.users()},
            "/api/cleanup/library": cleanup_library,
            "/api/seasons": SEASONS.view,
            "/api/seasons/shows": SEASONS.shows_list,
        }
        if path in routes:
            return self.handle_safely(routes[path])
        self.send(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self.send(400, {"error": "bad JSON"})
        routes = {
            "/api/add": lambda: add_items(body.get("name"), body.get("items") or [], body.get("target") or "include"),
            "/api/remove": lambda: remove_item(body.get("name"), body.get("kind"), body.get("key"),
                                               body.get("target") or "include"),
            "/api/keepout/undo": lambda: undo_keep_out(body.get("name"), body.get("key")),
            "/api/lists": lambda: create_list(body.get("name"), body.get("type") or "label", body.get("source"),
                                              body.get("order") or "release"),
            "/api/source": lambda: change_source(body.get("name"), body.get("source"), body.get("order")),
            "/api/delete": lambda: delete_list(body.get("name")),
            "/api/rotation": lambda: save_rotation(body.get("rows")),
            "/api/rotation/lists": lambda: make_holiday_lists(body.get("holiday")),
            "/api/copy": lambda: copy_list(body.get("source"), body.get("sourceType"), body.get("name")),
            "/api/run": lambda: start_run(bool(body.get("force"))),
            "/api/channels/import": import_channels,
            "/api/channels/playlists/build": lambda: build_playlists(body.get("only")),
            "/api/channels/playlists/delete-test": delete_test_playlists,
            "/api/channels/apply": lambda: apply_channels(body.get("only"), bool(body.get("force"))),
            "/api/channels/plex": update_plex,
            "/api/channels/jobs/run": run_jobs,
            "/api/channels/save": lambda: save_channel(body.get("channel"), body.get("original")),
            "/api/channels/apply-one": lambda: apply_one(body.get("number")),
            "/api/channels/delete": lambda: delete_channel(body.get("number")),
            "/api/channels/logo": lambda: upload_logo(body.get("data"), body.get("filename") or "logo"),
            "/api/channels/contents": lambda: source_contents(body.get("source")),
            "/api/downloads/settings": lambda: DOWNLOADS.save_settings(body.get("settings") or {}),
            "/api/downloads/run": lambda: (DOWNLOADS.run(), downloads_view())[1],
            "/api/music/settings": lambda: MUSIC.save_settings(body.get("settings") or {}),
            "/api/music/preview": lambda: MUSIC.run(add=False),
            "/api/music/run": lambda: MUSIC.run(),
            "/api/music/album": lambda: MUSIC.add_album(body.get("id")),
            "/api/music/mix": MUSIC.build_mix,
            "/api/cleanup/settings": lambda: {**CLEANUP.save_settings(body.get("settings") or {}), "time": CLEANUP_TIME},
            "/api/cleanup/rule": lambda: {**CLEANUP.set_rule(body.get("key"), body.get("rule")), "time": CLEANUP_TIME},
            "/api/cleanup/run": cleanup_run,
            "/api/seasons/settings": lambda: SEASONS.save_settings(body.get("settings") or {}),
            "/api/seasons/show": lambda: SEASONS.set_show(body.get("tvdb"), body.get("title"), body.get("ahead"),
                                                          body.get("fill"), body.get("people")),
            "/api/seasons/run": seasons_run,
        }
        path = urlparse(self.path).path
        if PREVIEW and path in routes and path not in PREVIEW_ALLOWED:
            return self.send(400, {"error": "This is the test copy: it doesn't change lists, Plex, Kometa or Tunarr."})
        if path in routes:
            return self.handle_safely(routes[path])
        self.send(404, {"error": "not found"})


def main():
    with lock:
        save_state(load_state())     # make sure the generated files exist
    try:
        if not PREVIEW:
            migrate()
    except Exception as e:  # noqa: BLE001 - Plex may still be starting; retried next start
        print(f"Migration skipped: {e}", flush=True)
    # Read the library now (the picker's, and every episode for the channel
    # editor's contents view), so the first page load doesn't wait
    threading.Thread(target=lambda: (refresh_playlist_file(), library(), full_library()), daemon=True).start()
    if not PREVIEW:
        threading.Thread(target=_fit_slots_forever, daemon=True).start()
    threading.Thread(target=_jobs_forever, daemon=True).start()
    threading.Thread(target=_downloads_forever, daemon=True).start()
    threading.Thread(target=_music_forever, daemon=True).start()
    threading.Thread(target=_cleanup_forever, daemon=True).start()
    threading.Thread(target=_seasons_forever, daemon=True).start()
    print(f"Plex Channel Creator on port {PORT}{' (PREVIEW: changes nothing)' if PREVIEW else ''}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
