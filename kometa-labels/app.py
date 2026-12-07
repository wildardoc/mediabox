"""Kometa Lists: a small web UI for the playlists Kometa builds.

Every Plex playlist shows up in one of three groups:
  - Lists you edit here. Each is a Plex label (List-<name>, or Holiday-<name>
    for the holiday lists); its playlists hold everything with the label
    ("<name> Movies" / "<name> Episodes"). Some lists are also filled by
    automatic Kometa rules; what you remove here stays out.
  - Kometa playlists built from rules or outside lists (Marvel, Star Trek
    Movies, ...): shown read-only for now.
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

PLEX_URL = os.environ["KOMETA_MB_PLEX_URL"]
PLEX_TOKEN = os.environ["KOMETA_MB_PLEX_TOKEN"]
TUNARR_URL = os.environ.get("TUNARR_URL", "").rstrip("/")
KOMETA_TIMES = os.environ.get("KOMETA_TIMES", "05:00")
MOVIES = os.environ.get("MOVIES_LIBRARY", "Movies")
TV = os.environ.get("TV_LIBRARY", "TV Shows")
CONFIG = os.environ.get("CONFIG_DIR", "/config")
PORT = int(os.environ.get("PORT", "8383"))
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

STATE_FILE = os.path.join(CONFIG, "labeler.json")
MOVIES_FILE = os.path.join(CONFIG, "manual_labels_movies.yml")
TV_FILE = os.path.join(CONFIG, "manual_labels_tv.yml")
PLAYLISTS_FILE = os.path.join(CONFIG, "manual_playlists.yml")
KOMETA_PLAYLIST_FILES = [os.path.join(CONFIG, "playlists.yml"), PLAYLISTS_FILE]
# Rule files a run processes (Kometa matches on file name)
RULE_FILES = "holiday_labels_movies|holiday_labels_tv|list_rules_movies|manual_labels_movies|manual_labels_tv"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '&._-]{0,49}$")

HOLIDAY_AUTO = "Kometa's holiday rules (IMDb and MDBList lists, IMDb keywords, holiday words in titles)"
# Lists whose playlists are defined in playlists.yml (by hand). Lists made in
# the app are added to the state file and their playlists generated.
BUILTIN_LISTS = {
    **{name: {"label": f"Holiday-{tag}", "movies": f"{name} Movies", "episodes": f"{name} Episodes",
              "auto": HOLIDAY_AUTO, "defined_in": "playlists.yml", "group": "Holidays"}
       for name, tag in [("New Year's", "NewYears"), ("Valentine's Day", "Valentines"), ("Easter", "Easter"),
                         ("Fourth of July", "July4th"), ("Halloween", "Halloween"),
                         ("Thanksgiving", "Thanksgiving"), ("Christmas", "Christmas")]},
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
    # Labels made by the first version of the app become lists
    for label, info in state.pop("labels", {}).items():
        name = info.get("playlist") or label
        state["lists"].setdefault(name, {"label": label, "movies": f"{name} Movies",
                                         "episodes": f"{name} Episodes"})
    return state


def all_lists(state):
    lists = {}
    for name, info in BUILTIN_LISTS.items():
        lists[name] = dict(info, name=name, builtin=True)
    for name, info in state["lists"].items():
        lists[name] = dict(info, name=name, builtin=False, auto=None,
                           defined_in="manual_playlists.yml", group="Lists")
    return lists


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


HEADER = """## GENERATED by Kometa Lists (http://<server>:{port}) - do not edit by hand:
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


def playlist_file(lists):
    playlists = {}
    for name, info in sorted(lists.items()):
        label = info["label"]
        if info.get("movies"):
            playlists[info["movies"]] = {
                "summary": f"{name}: movies (Kometa Lists, label {label})",
                "sync_mode": "sync",
                "libraries": MOVIES,
                # validate: false - a new label isn't in Plex until something has it
                "plex_search": {"all": {"label": label}, "sort_by": "release.asc", "validate": False},
            }
        if info.get("episodes"):
            playlists[info["episodes"]] = {
                "summary": f"{name}: TV episodes (Kometa Lists, label {label})",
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
                         what="Playlists for lists made in the app (<name> Movies / <name> Episodes).")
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
    write_atomic(PLAYLISTS_FILE, playlist_file(state["lists"]))


# ---------------------------------------------------------------- plex -----

def movie_info(m):
    return {"key": m.ratingKey, "title": m.title, "year": m.year, "rating": m.contentRating}


def episode_info(e):
    return {"key": e.ratingKey, "title": e.title, "show": e.grandparentTitle,
            "showKey": e.grandparentRatingKey, "season": e.parentIndex, "episode": e.index}


def group_items(movies, episodes):
    shows = {}
    for e in episodes:
        s = shows.setdefault(e.grandparentRatingKey, {"show": e.grandparentTitle,
                                                       "showKey": e.grandparentRatingKey, "episodes": []})
        s["episodes"].append(episode_info(e))
    for s in shows.values():
        s["episodes"].sort(key=lambda x: (x["season"] or 0, x["episode"] or 0))
    return {"movies": sorted((movie_info(m) for m in movies), key=lambda m: (m["title"].lower(), m["year"] or 0)),
            "shows": sorted(shows.values(), key=lambda s: s["show"].lower())}


def items_with_label(label):
    p = plex()
    movies = p.library.section(MOVIES).search(filters={"label": label})
    eps = p.library.section(TV).search(libtype="episode", filters={"episode.label": label})
    return group_items(movies, eps)


def playlist_items(title):
    items = plex().playlist(title).items()
    return group_items([i for i in items if i.TYPE == "movie"], [i for i in items if i.TYPE == "episode"])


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

def tunarr(method, path):
    if not TUNARR_URL:
        return None
    req = urllib.request.Request(TUNARR_URL + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        # Tunarr's playlist sync works but fails to serialize its reply
        if e.code == 500 and b"FST_ERR_RESPONSE_SERIALIZATION" in e.read()[:500]:
            return None
        raise
    return json.loads(raw) if raw else None


def tunarr_copies():
    """Tunarr's copies of Plex playlists, by Plex playlist ratingKey."""
    try:
        shows = tunarr("GET", "/api/custom-shows") or []
    except (OSError, ValueError):
        return {}
    return {str(s["syncExternalPlaylistId"]): s for s in shows if s.get("syncExternalPlaylistId")}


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


def overview():
    """Every list and Plex playlist, grouped for the page."""
    state = load_state()
    lists = all_lists(state)
    playlists = {pl.title: pl for pl in plex().playlists(playlistType="video")}
    copies = tunarr_copies()
    used = set()

    def pl_info(title):
        pl = playlists.get(title)
        if not pl:
            return {"title": title, "exists": False}
        used.add(title)
        copy = copies.get(str(pl.ratingKey))
        return {"title": title, "exists": True, "count": pl.leafCount,
                "tunarr": {"name": copy["name"], "synced": (copy.get("lastSyncedAt") or 0) / 1000} if copy else None}

    out = {"lists": [], "kometa": [], "plex": []}
    for name, info in sorted(lists.items(), key=lambda kv: (kv[1]["group"] != "Lists", kv[0].lower())):
        out["lists"].append({"name": name, "label": info["label"], "group": info["group"],
                             "auto": info.get("auto"), "builtin": info["builtin"],
                             "playlists": [pl_info(t) for t in (info.get("movies"), info.get("episodes")) if t]})
    kometa = kometa_titles()
    for title in sorted(playlists, key=str.lower):
        if title in used or title == "Kometa Labels placeholder":
            continue
        out["kometa" if title in kometa else "plex"].append(pl_info(title))
    return out


def list_contents(name):
    state = load_state()
    info = get_list(state, name)
    contents = items_with_label(info["label"])
    rules = [r for r in state["rules"] if r["label"] == info["label"]]
    return dict(contents, rules=rules)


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

def add_items(name, items):
    """Add movies, whole shows or episodes to a list."""
    with lock:
        state = load_state()
        info = get_list(state, name)
    label = info["label"]
    found = []
    for it in items:
        kind, key = it.get("kind"), int(it.get("key"))
        item, desc = describe(kind, key)
        desc.pop("showKey", None)
        found.append((item, dict(desc, label=label, action="add", kind=kind, key=key)))
    if not found:
        return {"ok": True, "added": 0, "changed": 0}
    with lock:
        state = load_state()
        keys = {rule["key"] for _, rule in found}
        # One rule per label and item: the new one replaces the old
        state["rules"] = [r for r in state["rules"] if not (r["label"] == label and r["key"] in keys)]
        state["rules"] += [rule for _, rule in found]
        first = rule_name(found[0][1]).split(": ", 2)[-1].rsplit(" [", 1)[0]
        note_change(state, f"{name}: added " + (first if len(found) == 1 else f"{len(found)} items"))
        save_state(state)
    changed = sum(apply_in_plex(item, rule["kind"], label, True) for item, rule in found)
    return {"ok": True, "added": len(found), "changed": changed}


def remove_item(name, kind, key):
    """Take an item off a list. A rule that only added it here is dropped;
    otherwise a "keep out" rule stops the automatic rules adding it back."""
    key = int(key)
    item, desc = describe(kind, key)
    with lock:
        state = load_state()
        info = get_list(state, name)
        label = info["label"]
        mine = [r for r in state["rules"] if r["label"] == label and r["action"] == "add" and (
            r["key"] == key or (kind == "show" and r["kind"] == "episode" and r.get("show") == desc["show"]))]
        covered_by_show = kind == "episode" and any(
            r["label"] == label and r["kind"] == "show" and r["action"] == "add" and r["key"] == desc["showKey"]
            for r in state["rules"])
        state["rules"] = [r for r in state["rules"] if r not in mine and not (r["label"] == label and r["key"] == key)]
        if info.get("auto") or covered_by_show or not mine:
            desc.pop("showKey", None)
            state["rules"].append(dict(desc, label=label, action="remove", kind=kind, key=key))
        what = desc["title"] if kind != "episode" else f"{desc['show']} S{desc.get('season') or 0:02}E{desc.get('episode') or 0:02}"
        note_change(state, f"{name}: removed {what}")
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


def create_list(name):
    name = (name or "").strip()
    if not NAME_RE.match(name):
        raise ValueError("Name: letters, numbers, spaces and - _ . ' & only, up to 50 characters")
    with lock:
        state = load_state()
        lists = all_lists(state)
        taken = set(kometa_titles()) | {p.title for p in plex().playlists(playlistType="video")}
        movies, episodes = f"{name} Movies", f"{name} Episodes"
        if name in lists or movies in taken or episodes in taken:
            raise ValueError(f"A list or playlist called {name} already exists")
        state["lists"][name] = {"label": f"List-{name}", "movies": movies, "episodes": episodes}
        note_change(state, f"New list {name}")
        save_state(state)
    return {"ok": True, "name": name}


def copy_list(source, source_type, name):
    """Make a new list holding what a list or playlist holds right now."""
    if source_type == "list":
        with lock:
            contents = items_with_label(get_list(load_state(), source)["label"])
    else:
        contents = playlist_items(source)
    create_list(name)
    items = [{"kind": "movie", "key": m["key"]} for m in contents["movies"]]
    items += [{"kind": "episode", "key": e["key"]} for s in contents["shows"] for e in s["episodes"]]
    result = add_items(name, items) if items else {"added": 0}
    return {"ok": True, "name": name, "added": result["added"]}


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


def run_status():
    return {k: (list(v) if k == "log" else v) for k, v in run.items()}


# ---------------------------------------------------------------- http -----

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
        routes = {
            "/api/overview": overview,
            "/api/list": lambda: list_contents(q["name"]),
            "/api/playlist": lambda: playlist_items(q["title"]),
            "/api/library": library,
            "/api/episodes/search": lambda: episode_search(q.get("q")),
            "/api/episodes": lambda: show_episodes(q["key"], get_list(load_state(), q["name"])["label"]),
            "/api/status": status,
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
            "/api/add": lambda: add_items(body.get("name"), body.get("items") or []),
            "/api/remove": lambda: remove_item(body.get("name"), body.get("kind"), body.get("key")),
            "/api/keepout/undo": lambda: undo_keep_out(body.get("name"), body.get("key")),
            "/api/lists": lambda: create_list(body.get("name")),
            "/api/copy": lambda: copy_list(body.get("source"), body.get("sourceType"), body.get("name")),
            "/api/run": lambda: start_run(bool(body.get("force"))),
        }
        path = urlparse(self.path).path
        if path in routes:
            return self.handle_safely(routes[path])
        self.send(404, {"error": "not found"})


def main():
    with lock:
        save_state(load_state())     # make sure the generated files exist
    try:
        migrate()
    except Exception as e:  # noqa: BLE001 - Plex may still be starting; retried next start
        print(f"Migration skipped: {e}", flush=True)
    # Build the picker's library now, so the first page load doesn't wait
    threading.Thread(target=lambda: library(), daemon=True).start()
    print(f"Kometa Lists on port {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
