"""
Lists in Plex without Kometa: labels, outside lists, playlists and the
seasonal collections.

One sync (lists_sync in app.py runs it after every change, after Kometa's
daily run and every few hours) does, in order:

  1. labels   the app's hand-picked rules (add / remove a label on a movie,
              show or episode), the built-in automatic rules (Kids Animated
              Movies), and outside lists from TMDb (collections, companies,
              keywords, lists): what's on the list gets its label, what fell
              off loses it (unless it was added by hand). Hand-picked removes
              win over everything.
  2. playlists every list's playlists, from the labels, in release order (an
              outside list less its never-include label; a TMDb list can keep
              its own order instead).
  3. seasonal the holiday collections in the Movies library, each only
              during its dates: a smart collection of the holiday's label.

Kometa still applies the holiday labels from IMDb lists and keywords (IMDb
has no API) and outside lists from IMDb, Letterboxd and MDBList; the
playlists for those are built here like any other.

With act=False nothing is written: the result says what would change.
"""

import datetime
import json
import os
import time
import urllib.parse
import urllib.request

from playlists import sync_playlist

DAY = 86400
TMDB_TYPES = {"tmdb_collection", "tmdb_company", "tmdb_keyword", "tmdb_list"}
REFRESH = 30 * DAY            # look a movie up on TMDb again after this long
REFRESH_PER_SYNC = 60         # ...at most this many per sync

# The holiday collections Kometa's "seasonal" defaults used to make, with
# the dates set in kometa/config.yml: (title, label, from, to)
SEASONAL = [
    ("New Year's Day Movies", "Holiday-NewYears", "12-26", "01-04"),
    ("Easter Movies", "Holiday-Easter", "03-20", "04-30"),
    ("Independence Day Movies", "Holiday-July4th", "06-23", "07-11"),
    ("Halloween Movies", "Holiday-Halloween", "10-01", "10-31"),
    ("Thanksgiving Movies", "Holiday-Thanksgiving", "11-01", "11-30"),
    ("Christmas Movies", "Holiday-Christmas", "11-15", "01-06"),
]
SEASONAL_LABEL = "Seasonal"
MANAGED_LABEL = "Plex Channel Creator"     # set up by this app (not Kometa's any more)


# ------------------------------------------------------------------ TMDb --
class Tmdb:
    """Per-movie TMDb facts (collection, companies, keywords), cached on disk."""

    def __init__(self, key, cache_file):
        self.key, self.file = key, cache_file
        try:
            with open(cache_file) as f:
                self.cache = json.load(f)
        except (OSError, ValueError):
            self.cache = {}
        self.fetched = 0

    def _get(self, path, **params):
        params["api_key"] = self.key
        url = f"https://api.themoviedb.org/3/{path}?{urllib.parse.urlencode(params)}"
        for attempt in range(4):
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code != 429 or attempt == 3:
                    raise
                time.sleep(2 * (attempt + 1))
        return None

    def movie(self, tmdb_id):
        c = self.cache.get(str(tmdb_id))
        if c is None:
            c = self._fetch(tmdb_id)
        return c

    def _fetch(self, tmdb_id):
        d = self._get(f"movie/{tmdb_id}", append_to_response="keywords") or {}
        c = {"t": time.time(), "c": (d.get("belongs_to_collection") or {}).get("id"),
             "co": [x["id"] for x in d.get("production_companies") or []],
             "k": [x["id"] for x in (d.get("keywords") or {}).get("keywords") or []]}
        self.cache[str(tmdb_id)] = c
        self.fetched += 1
        return c

    def warm(self, ids, now=None):
        """Look up movies not seen yet, and refresh a few old ones."""
        from concurrent.futures import ThreadPoolExecutor
        now = now or time.time()
        todo = [i for i in ids if str(i) not in self.cache]
        old = sorted((c["t"], k) for k, c in self.cache.items() if now - c["t"] > REFRESH)
        todo += [int(k) for _, k in old[:REFRESH_PER_SYNC]]
        with ThreadPoolExecutor(8) as pool:      # TMDb allows ~40 requests a second
            list(pool.map(self._fetch, todo))

    def list_ids(self, list_id):
        """A TMDb list's movies, in its order."""
        out, page = [], 1
        while True:
            d = self._get(f"list/{list_id}", page=page) or {}
            out += [x["id"] for x in d.get("items") or [] if x.get("media_type", "movie") == "movie"]
            if page >= (d.get("total_pages") or 1):
                return out
            page += 1

    def save(self):
        tmp = self.file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.cache, f)
        os.replace(tmp, self.file)


def ids_of(value):
    vals = value if isinstance(value, list) else str(value).split(",")
    return {int(v) for v in vals if str(v).strip()}


def outside_members(source, tmdb, library_ids):
    """TMDb ids on an outside list, in the list's order where it has one."""
    kind, ids = source["type"], ids_of(source["value"]) if source["type"] != "tmdb_list" else None
    if kind == "tmdb_list":
        return tmdb.list_ids(source["value"])
    field = {"tmdb_collection": "c", "tmdb_company": "co", "tmdb_keyword": "k"}[kind]

    def hit(i):
        v = tmdb.movie(i)[field]
        return (v in ids) if field == "c" else bool(ids & set(v))
    return [i for i in sorted(library_ids) if hit(i)]


# ------------------------------------------------------------ the library --
def tmdb_id(item):
    for g in getattr(item, "guids", None) or []:
        if g.id.startswith("tmdb://"):
            try:
                return int(g.id[7:])
            except ValueError:
                return None
    return None


def release_key(x):
    d = x.originallyAvailableAt
    return (d is None, d or datetime.datetime.min, (getattr(x, "titleSort", None) or x.title or "").lower())


def episode_key(e):
    d = e.originallyAvailableAt
    return (d is None, d or datetime.datetime.min, e.grandparentTitle or "", e.parentIndex or 0, e.index or 0)


def kids_animated_rule(movies_by_key, animated_keys, ratings, title_not):
    """The built-in rule for Kids Animated Movies: animated, a kids' rating,
    no holiday word in the title."""
    out = []
    for k in animated_keys:
        m = movies_by_key.get(k)
        if m is None or (m.contentRating or "") not in ratings:
            continue
        t = (m.title or "").lower()
        if any(w in t for w in title_not):
            continue
        out.append(k)
    return out


# ------------------------------------------------------------- the plan --
def plan_movie_labels(have, rules_add, rules_remove, outside, auto_adds):
    """What to change on movies. All arguments by Plex ratingKey:
      have:          {key: set(labels)} now
      rules_add:     {label: set(keys)} hand-picked adds
      rules_remove:  {label: set(keys)} hand-picked removes (win)
      outside:       {label: set(keys)} each outside list's members now
                     (its label comes off what isn't a member or hand-added)
      auto_adds:     {label: set(keys)} automatic rules (add only)
    Returns ({key: set(add)}, {key: set(remove)})."""
    want_add, want_rm = {}, {}
    for source in (rules_add, auto_adds, outside):
        for label, keys in source.items():
            for k in keys:
                want_add.setdefault(k, set()).add(label)
    for label, members in outside.items():
        keep = members | rules_add.get(label, set())
        for k, labels in have.items():
            if label in labels and k not in keep:
                want_rm.setdefault(k, set()).add(label)
    for label, keys in rules_remove.items():
        for k in keys:
            want_rm.setdefault(k, set()).add(label)
            want_add.get(k, set()).discard(label)
    adds = {k: v - have.get(k, set()) for k, v in want_add.items()}
    rms = {k: v & have.get(k, set()) for k, v in want_rm.items()}
    return ({k: v for k, v in adds.items() if v}, {k: v for k, v in rms.items() if v})


def in_season(today, start, end):
    """today (date) within MM-DD start..end, the range wrapping the new year."""
    md = (today.month, today.day)
    a = tuple(int(x) for x in start.split("-"))
    b = tuple(int(x) for x in end.split("-"))
    return a <= md <= b if a <= b else (md >= a or md <= b)


# -------------------------------------------------------------- the sync --
class Sync:
    def __init__(self, plex, movies_lib, tv_lib, tmdb, act=True, log=print):
        self.plex, self.tmdb, self.act, self.log = plex, tmdb, act, log
        self.mv = plex.library.section(movies_lib)
        self.tv = plex.library.section(tv_lib)
        self.changed_playlists = []
        self.counts = {"labels_added": 0, "labels_removed": 0}

    # -- reading
    def read(self):
        self.movies = {m.ratingKey: m for m in self.mv.all(includeGuids=1)}
        self.have = {k: {l.tag for l in m.labels} for k, m in self.movies.items()}
        self.by_tmdb = {}
        for k, m in self.movies.items():
            t = tmdb_id(m)
            if t:
                self.by_tmdb.setdefault(t, []).append(k)

    def resolve(self, rule):
        """The Plex items a hand-picked rule is about (by key, else by title)."""
        kind = rule["kind"]
        if kind == "movie" and str(rule.get("key", "")).isdigit() and int(rule["key"]) in self.movies:
            return [self.movies[int(rule["key"])]]
        try:
            item = self.plex.fetchItem(int(rule["key"]))
            if item.TYPE == kind:
                return item.episodes() if kind == "show" else [item]
        except Exception:  # noqa: BLE001 - gone or replaced: find it by its titles
            pass
        try:
            if kind == "movie":
                return [m for m in self.movies.values()
                        if m.title == rule.get("title") and (not rule.get("year") or m.year == rule.get("year"))][:1]
            show = self.tv.get(rule.get("show") or rule.get("title"))
            if kind == "show":
                return show.episodes()
            return [show.episode(season=rule["season"], episode=rule["episode"])]
        except Exception:  # noqa: BLE001
            return []

    # -- writing
    def _label(self, item, label, add):
        if add:
            self.counts["labels_added"] += 1
        else:
            self.counts["labels_removed"] += 1
        if self.act:
            (item.addLabel if add else item.removeLabel)(label)

    def labels(self, lists, rules, kids_rule=None):
        """Step 1. lists: all lists (app.all_lists); rules: hand-picked."""
        add, rm = {}, {}
        ep_add, ep_rm = [], []
        for r in rules:
            items = self.resolve(r)
            for it in items:
                if it.TYPE == "movie":
                    (add if r["action"] == "add" else rm).setdefault(r["label"], set()).add(it.ratingKey)
                else:
                    (ep_add if r["action"] == "add" else ep_rm).append((it, r["label"]))
            if not items:
                self.log(f"Not in Plex any more: {r.get('show') or r.get('title')} ({r['label']})")
        auto = {}
        if kids_rule:
            animated = {m.ratingKey for m in self.mv.search(filters={"genre": "Animation"})}
            auto[kids_rule["label"]] = set(kids_animated_rule(self.movies, animated, kids_rule["ratings"],
                                                              kids_rule["title_not"]))
        outside, self.order = {}, {}
        tmdb_lists = [i for i in lists.values() if i.get("type") == "external" and i["source"]["type"] in TMDB_TYPES]
        if tmdb_lists:
            self.tmdb.warm(self.by_tmdb)
        for info in tmdb_lists:
            try:
                ids = outside_members(info["source"], self.tmdb, set(self.by_tmdb))
            except Exception as e:  # noqa: BLE001 - leave this list as it is
                self.log(f"{info['name']}: couldn't read TMDb ({type(e).__name__}: {e}); left as it was")
                continue
            keys = [k for i in ids for k in self.by_tmdb.get(i, [])]
            outside[info["label"]] = set(keys)
            self.order[info["name"]] = keys
        adds, rms = plan_movie_labels(self.have, add, rm, outside, auto)
        for k, labels in adds.items():
            for label in sorted(labels):
                self._label(self.movies[k], label, True)
                self.have[k].add(label)
        for k, labels in rms.items():
            for label in sorted(labels):
                self._label(self.movies[k], label, False)
                self.have[k].discard(label)
        removed = {(e.ratingKey, label) for e, label in ep_rm}
        for e, label in ep_add:
            if (e.ratingKey, label) not in removed and label not in {l.tag for l in e.labels}:
                self._label(e, label, True)
        for e, label in ep_rm:
            if label in {l.tag for l in e.labels}:
                self._label(e, label, False)
        if self.tmdb and self.tmdb.fetched:
            self.tmdb.save()

    # -- step 2
    def movies_with(self, label, without=None):
        out = [self.movies[k] for k, labels in self.have.items()
               if label in labels and not (without and without in labels)]
        return sorted(out, key=release_key)

    def episodes_with(self, label):
        return sorted(self.tv.search(libtype="episode", filters={"episode.label": label}), key=episode_key)

    def playlists(self, lists, prefix=""):
        existing = {pl.title: pl for pl in self.plex.playlists(playlistType="video")}
        wanted = []
        for name, info in sorted(lists.items()):
            label = info["label"]
            if info.get("type") == "external":
                if info.get("order") == "list" and info["source"]["type"] == "tmdb_list" and name in self.order:
                    excl = info.get("exclude")
                    items = [self.movies[k] for k in self.order[name] if not (excl and excl in self.have[k])]
                else:
                    items = self.movies_with(label, info.get("exclude"))
                wanted.append((info["playlist"], items, f"{name}: outside list (Plex Channel Creator)"))
                continue
            if info.get("movies"):
                wanted.append((info["movies"], self.movies_with(label),
                               f"{name}: movies (Plex Channel Creator, label {label})"))
            if info.get("episodes"):
                wanted.append((info["episodes"], self.episodes_with(label),
                               f"{name}: TV episodes (Plex Channel Creator, label {label})"))
        results = []
        for title, items, summary in wanted:
            full = prefix + title
            pl = existing.get(full)
            if not self.act:
                have = [i.ratingKey for i in pl.items()] if pl is not None else []
                if have != [i.ratingKey for i in items] and (items or have):
                    results.append({"title": full, "would": f"{len(have)} -> {len(items)} items"})
                continue
            try:
                r = sync_playlist(self.plex, full, items, summary, pl)
            except Exception as e:  # noqa: BLE001 - report and carry on
                r = {"title": full, "error": f"{type(e).__name__}: {e}"}
            if any(r.get(k) for k in ("created", "added", "removed", "moved", "error")):
                results.append(r)
                if not r.get("error"):
                    self.changed_playlists.append(full)
        return results

    # -- step 3
    def seasonal(self, today=None):
        today = today or datetime.date.today()
        current = {c.title: c for c in self.mv.collections()}
        out = []
        for title, label, start, end in SEASONAL:
            c = current.get(title)
            ours = c is not None and SEASONAL_LABEL in {l.tag for l in c.labels}
            if in_season(today, start, end):
                if c is not None and not ours:
                    continue                    # someone else's collection: leave it
                if c is not None and MANAGED_LABEL in {l.tag for l in c.labels}:
                    continue                    # a smart collection: Plex keeps it current
                if not self.act:
                    out.append(f"would {'update' if c else 'make'} {title}")
                    continue
                if c is None:
                    c = self.mv.createCollection(title, smart=True, libtype="movie",
                                                 filters={"label": label}, sort="originallyAvailableAt")
                    c.editSortTitle(f"!00_{title}")
                    out.append(f"made {title}")
                else:                           # Kometa's: keep it (and its poster), take it over
                    if c.smart:
                        c.updateFilters(libtype="movie", filters={"label": label}, sort="originallyAvailableAt")
                    else:
                        c.addItems(self.movies_with(label))
                    out.append(f"took over {title}")
                c.addLabel([SEASONAL_LABEL, MANAGED_LABEL])
                if "Kometa" in {l.tag for l in c.reload().labels}:
                    c.removeLabel("Kometa")
                try:
                    v = c.visibility()
                    v.promoteHome()
                    v.promoteShared()
                except Exception:  # noqa: BLE001 - cosmetic
                    pass
            elif ours:
                if self.act:
                    c.delete()
                out.append(f"{'removed' if self.act else 'would remove'} {title} (out of season)")
        return out
