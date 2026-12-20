"""The Plex playlists channels play from, built by the app itself.

Show and franchise sources (see channels.py) each get a playlist the app
keeps in step with Plex; lists made in the app stay with Kometa. The app
builds these instead of Kometa because:
  - a franchise mixes films and episodes as one timeline, across the Movies
    and TV Shows libraries, in release order (Kometa sorts per library)
  - a series' Specials that are copies of the franchise's films are left
    out, so the films don't play twice (Good Witch)
  - it can run whenever Plex changes (a converted episode gets a new ID),
    not only at Kometa's daily run

A playlist is updated in place, never deleted and re-made: Tunarr follows
it by its Plex ID.

Order: release date. An episode without one takes the date of the episode
before it, so it stays where it belongs in its season; Specials go where
they aired.
"""
import re
import time

SHOW_SUFFIX = " Episodes"
BATCH = 100        # items per request: Plex takes them as one long URL


def _none():
    return set()


# Plex keys (rating keys or plex:// guids) kept out of every playlist: what
# Cleanup is taking off the channels before deleting it, and files the repair
# found gone (app.py sets this).
leaving = _none


def without_leaving(items):
    out = leaving()
    if not out:
        return items
    return [i for i in items if str(i.ratingKey) not in out and (getattr(i, "guid", None) or "") not in out]


def playlist_title(src):
    """The playlist a show or franchise source plays from (None for others).
    Shows keep the names Kometa used ("NCIS Episodes"), so channels already
    reading them carry on."""
    if src["type"] == "show":
        return src["show"] + SHOW_SUFFIX
    if src["type"] == "franchise":
        if src.get("playlist"):
            return src["playlist"]
        return src["name"] + (" (Films and Series)" if src.get("movies") else " (All Series)")
    return None


def wanted(defs):
    """{playlist title: source} for every show and franchise source."""
    out = {}
    for ch in defs:
        for src in list(ch["sources"]) + [x for r in ch.get("calendar") or [] for x in r["sources"]]:
            title = playlist_title(src)
            if title:
                out.setdefault(title, src)
    return out


# Items left out of a show or franchise source (its "skip" list) are named,
# not numbered: a converted file gets a new Plex ID but keeps its name.
#   movie:<title> (<year>)   show:<show>   season:<show>|<n>   episode:<show>|<s>|<e>

def movie_key(m):
    return f"movie:{m.title} ({m.year})"


def episode_key(e):
    return f"episode:{e.grandparentTitle}|{e.parentIndex or 0}|{e.index or 0}"


def is_skipped(x, skip):
    if not skip:
        return False
    if x.TYPE == "movie":
        return movie_key(x) in skip
    return (episode_key(x) in skip or f"show:{x.grandparentTitle}" in skip
            or f"season:{x.grandparentTitle}|{x.parentIndex or 0}" in skip)


def _norm(title):
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())


class Library:
    """Every movie and episode, read once per build (two Plex requests)."""

    def __init__(self, plex, movies_lib, tv_lib):
        self.plex = plex
        self.movies = plex.library.section(movies_lib).all()
        eps = plex.library.section(tv_lib).search(libtype="episode")
        self.shows = {}
        for e in eps:
            self.shows.setdefault(e.grandparentTitle, []).append(e)
        for title, items in self.shows.items():
            items.sort(key=lambda e: (e.parentIndex if e.parentIndex is not None else 0, e.index or 0))
            # Undated episodes take the date before them (specials sort apart, so not theirs)
            last = {}
            for e in items:
                key = "s" if e.parentIndex == 0 else "r"
                d = e.originallyAvailableAt
                e._mb_date = d or last.get(key)
                if d:
                    last[key] = d

    def show_items(self, title):
        eps = self.shows.get(title, [])
        return sorted(eps, key=lambda e: (e._mb_date is None, e._mb_date or 0, e.parentIndex or 0, e.index or 0))

    def franchise_items(self, src):
        films = [m for m in self.movies if any(m.title.startswith(p) for p in src.get("movies") or [])]
        film_titles = {_norm(m.title) for m in films}
        eps = []
        for show, items in self.shows.items():
            if any(show.startswith(p) for p in src.get("episodes") or []):
                # A Special that is one of the films: play the film only
                eps += [e for e in items if not (e.parentIndex == 0 and _norm(e.title) in film_titles)]
        for m in films:
            m._mb_date = m.originallyAvailableAt
        both = films + eps
        return sorted(both, key=lambda x: (x._mb_date is None, x._mb_date or 0, x.TYPE != "movie",
                                           getattr(x, "grandparentTitle", "") or "",
                                           getattr(x, "parentIndex", 0) or 0, getattr(x, "index", 0) or 0))

    def all_items(self, src):
        return self.show_items(src["show"]) if src["type"] == "show" else self.franchise_items(src)

    def items(self, src):
        """What the source's playlist holds: everything it matches, in order,
        less what's left out."""
        skip = set(src.get("skip") or [])
        return [x for x in self.all_items(src) if not is_skipped(x, skip)]

    def outline(self, src):
        """Everything a source matches, for the editor: films, then shows
        by season, each marked if it's left out."""
        skip = set(src.get("skip") or [])
        films, shows = [], {}
        for x in self.all_items(src):
            date = x._mb_date.isoformat()[:10] if x._mb_date else None
            if x.TYPE == "movie":
                films.append({"key": movie_key(x), "title": x.title, "year": x.year, "date": date,
                              "skipped": is_skipped(x, skip)})
                continue
            show = shows.setdefault(x.grandparentTitle, {"title": x.grandparentTitle, "seasons": {}})
            show["seasons"].setdefault(x.parentIndex or 0, []).append({
                "key": episode_key(x), "s": x.parentIndex or 0, "e": x.index or 0, "title": x.title, "date": date,
                "skipped": is_skipped(x, skip)})
        out = []
        for show in sorted(shows.values(), key=lambda s: s["title"]):
            seasons = [{"n": n, "episodes": sorted(eps, key=lambda e: e["e"] or 0)}
                       for n, eps in sorted(show["seasons"].items(), key=lambda kv: (kv[0] == 0, kv[0]))]
            out.append({"title": show["title"], "seasons": seasons})
        return {"films": films, "shows": out}


def summary_for(src):
    if src["type"] == "show":
        what = f"Every episode of {src['show']}, in air-date order"
    else:
        parts = []
        if src.get("movies"):
            parts.append("films starting " + " / ".join(src["movies"]))
        if src.get("episodes"):
            parts.append("shows starting " + " / ".join(src["episodes"]))
        what = f"{src['name']}: " + " and ".join(parts) + ", in release order"
    return what + ". Kept up to date by Plex Channel Creator for its channels; edits here are undone."


def sync_playlist(plex, title, items, summary=None, existing=None):
    """Make the Plex playlist `title` hold exactly `items`, in order, keeping
    the playlist itself (its ID) when it already exists. Returns a dict of
    what changed."""
    items = without_leaving(items)
    want = [i.ratingKey for i in items]
    if not items:
        # Nothing left (a show Cleanup deleted, say): empty the playlist so
        # Tunarr's copy doesn't go on to files that are gone
        if existing is not None:
            have = existing.items()
            for start in range(0, len(have), BATCH):
                existing.removeItems(have[start:start + BATCH])
            if have:
                return {"title": title, "removed": len(have), "emptied": True}
        return {"title": title, "skipped": "nothing matches"}
    pl = existing
    if pl is None:
        pl = plex.createPlaylist(title, items=items[:BATCH])
        for start in range(BATCH, len(items), BATCH):
            pl.addItems(items[start:start + BATCH])
        if summary:
            try:
                pl.editSummary(summary)
            except Exception:  # noqa: BLE001 - cosmetic
                pass
        return {"title": title, "created": True, "count": len(items)}
    have = pl.items()
    keys = {i.ratingKey for i in have}
    wanted_keys = set(want)
    gone = [i for i in have if i.ratingKey not in wanted_keys]
    # A playlist may hold the same item twice; keep the first
    seen, dupes = set(), []
    for i in have:
        if i.ratingKey in seen:
            dupes.append(i)
        seen.add(i.ratingKey)
    for start in range(0, len(gone + dupes), BATCH):
        pl.removeItems((gone + dupes)[start:start + BATCH])
    new = [i for i in items if i.ratingKey not in keys]
    for start in range(0, len(new), BATCH):
        pl.addItems(new[start:start + BATCH])
    moved = 0
    if gone or dupes or new or [i.ratingKey for i in have] != want:
        pl = plex.fetchItem(pl.ratingKey)     # plexapi caches a playlist's items
        current = pl.items()
        by_key = {i.ratingKey: i for i in current}
        # Keep the longest run already in the right order; move only the rest
        where = {key: pos for pos, key in enumerate(want)}
        keep = _in_order([where[i.ratingKey] for i in current if i.ratingKey in where], want)
        for pos, key in enumerate(want):
            if key in keep:
                continue
            pl.moveItem(by_key[key], after=by_key[want[pos - 1]] if pos else None)
            moved += 1
    if summary and (pl.summary or "") != summary:
        try:
            pl.editSummary(summary)
        except Exception:  # noqa: BLE001
            pass
    return {"title": title, "count": len(want), "added": len(new), "removed": len(gone) + len(dupes),
            "moved": moved}


def _in_order(positions, want):
    """Keys of the longest increasing run of positions (patience sorting)."""
    import bisect
    tails, tails_at, prev = [], [], [None] * len(positions)
    for i, p in enumerate(positions):
        j = bisect.bisect_left(tails, p)
        if j == len(tails):
            tails.append(p)
            tails_at.append(i)
        else:
            tails[j], tails_at[j] = p, i
        prev[i] = tails_at[j - 1] if j else None
    keep, i = set(), tails_at[-1] if tails_at else None
    while i is not None:
        keep.add(want[positions[i]])
        i = prev[i]
    return keep


def build_all(plex, defs, movies_lib, tv_lib, prefix="", only=None, log=print):
    """Bring every show and franchise playlist the channels use up to date.
    prefix: put in front of every title (the test copy uses "TEST – ")."""
    started = time.time()
    lib = Library(plex, movies_lib, tv_lib)
    existing = {pl.title: pl for pl in plex.playlists(playlistType="video")}
    results = []
    for title, src in sorted(wanted(defs).items()):
        if only and title not in only:
            continue
        full = prefix + title
        try:
            r = sync_playlist(plex, full, lib.items(src), summary_for(src), existing.get(full))
        except Exception as e:  # noqa: BLE001 - report and carry on
            r = {"title": full, "error": f"{type(e).__name__}: {e}"}
        results.append(r)
        if r.get("created") or r.get("added") or r.get("removed") or r.get("moved") or r.get("error"):
            log(f"Playlist {full}: " + ", ".join(f"{k} {v}" for k, v in r.items() if k != "title"))
    return {"seconds": round(time.time() - started, 1), "playlists": results}


def compare(plex, defs, movies_lib, tv_lib, prefix):
    """How each built playlist (prefix + title) differs from what the channel
    plays from today: the Kometa playlist of the same name, if there is one."""
    lists = {pl.title: pl for pl in plex.playlists(playlistType="video")}
    out = []
    for title, src in sorted(wanted(defs).items()):
        built = lists.get(prefix + title)
        if not built:
            out.append({"title": title, "built": False})
            continue
        mine = built.items()
        row = {"title": title, "built": True, "count": len(mine)}
        ref = lists.get(title) if prefix else None
        if ref:
            theirs = ref.items()
            a, b = [i.ratingKey for i in mine], [i.ratingKey for i in theirs]
            row.update(reference=title, reference_count=len(b),
                       only_new=[_label(i) for i in mine if i.ratingKey not in set(b)][:8],
                       only_old=[_label(i) for i in theirs if i.ratingKey not in set(a)][:8],
                       same_order=[k for k in a if k in set(b)] == [k for k in b if k in set(a)])
        else:
            row["first"] = [_label(i) for i in mine[:3]]
            row["last"] = [_label(i) for i in mine[-2:]]
        out.append(row)
    return out


def _label(i):
    if i.TYPE == "movie":
        return f"{i.title} ({i.year})"
    return f"{i.grandparentTitle} S{i.parentIndex or 0:02}E{i.index or 0:02} {i.title}"


def delete_prefixed(plex, prefix):
    """Delete every playlist whose title starts with prefix (test playlists)."""
    if not prefix:
        raise ValueError("No prefix given")
    gone = []
    for pl in plex.playlists(playlistType="video"):
        if pl.title.startswith(prefix):
            pl.delete()
            gone.append(pl.title)
    return gone
