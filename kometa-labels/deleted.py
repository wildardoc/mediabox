"""
Titles deleted outside this app get the same tidy-up as a delete rule.

Deleting a whole show or movie in Sonarr, Radarr or Plex left its Cleanup
rule and Seasons settings behind (and, from Plex, its media cache and a
monitored entry in Sonarr/Radarr that could fetch it again).

- Sonarr/Radarr: their "series/movie deleted" event runs scripts/import.sh,
  which posts here (title_deleted). When the files were deleted too, the
  title's Cleanup rule and Seasons settings go at once. (import.sh already
  drops the media cache.)
- Plex has no deletion event, so sweep() runs every few minutes: a title
  with a rule or Seasons settings that Plex had and no longer has is
  checked again on the next sweep (Sonarr/Radarr are asked to rescan
  first). Still gone, and Sonarr/Radarr have no files for it: the rule and
  settings go, it's unmonitored there, and the media cache entry, the empty
  cache file and the empty folder are removed. Still has files: it's left
  alone (Plex lost track of it; nothing was deleted).

A sweep does nothing when Plex doesn't answer or seems to be missing much
of its library at once (more than MAX_GONE_SHARE of what's tracked).

State: deleted.json in the config folder.
"""
import json
import os
import threading
import time

from cleanup import PLEX_MEDIA_ROOT

CONFIRM_AFTER = 300         # seconds between seeing a title missing and acting on it
MAX_GONE_SHARE = 0.25
LOG_KEEP = 200
FOLDERS_PER_SWEEP = 40      # Plex lookups to fill in rule folders, per sweep
ARR_ROOTS = {"/tv/": "tv/", "/movies/": "movies/"}


def ids_of(item):
    return {g["id"].split("://")[0]: g["id"].split("://")[1] for g in item.get("Guid") or [] if "://" in g["id"]}


def arr_to_plex_path(path):
    for root, rel in ARR_ROOTS.items():
        if path and path.startswith(root):
            return f"{PLEX_MEDIA_ROOT}/{rel}{path[len(root):]}"
    return None


class Watcher:
    def __init__(self, config_dir, cleanup, seasons, preview=False):
        self.file = os.path.join(config_dir, "deleted.json")
        self.cleanup, self.seasons, self.preview = cleanup, seasons, preview
        self.lock = threading.Lock()

    # -- state
    def load(self):
        try:
            with open(self.file) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data.setdefault("missing", {})      # "kind:key" -> {first, title, ids, folder, kind, key}
        data.setdefault("left", {})         # "kind:key" -> note already logged (still has files)
        data.setdefault("log", [])
        return data

    def save(self, data):
        data["log"] = data["log"][-LOG_KEEP:]
        tmp = self.file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.file)

    def view(self):
        data = self.load()
        return {"missing": list(data["missing"].values()), "log": data["log"][-50:][::-1],
                "last_sweep": data.get("last_sweep"), "last_error": data.get("last_error")}

    # -- what Plex has
    def inventory(self):
        """{rating key: {kind, title, ids, folder}} for the TV and movie
        libraries, or None when Plex didn't answer properly."""
        secs = self.cleanup.sections()
        if not {"show", "movie"} <= set(secs):
            return None
        out = {}
        for kind, typ in (("show", 2), ("movie", 1)):
            items = self.cleanup.plex(f"/library/sections/{secs[kind]}/all?type={typ}&includeGuids=1").get("Metadata")
            if not items:
                return None                 # an empty library is Plex having trouble, not a mass delete
            for m in items:
                folder = None
                if kind == "movie":
                    try:
                        folder = os.path.dirname(m["Media"][0]["Part"][0]["file"])
                    except (KeyError, IndexError):
                        pass
                out[m["ratingKey"]] = {"kind": kind, "title": m.get("title"), "ids": ids_of(m), "folder": folder}
        return out

    # -- *arr lookups
    def arr_item(self, kind, ids):
        """The Sonarr series / Radarr movie for these ids, or None."""
        arr = self.cleanup.arr[kind]
        if kind == "show" and ids.get("tvdb"):
            found = arr.call("GET", f"series?tvdbId={ids['tvdb']}") or []
        elif kind == "movie" and ids.get("tmdb"):
            found = arr.call("GET", f"movie?tmdbId={ids['tmdb']}") or []
        else:
            return None
        return found[0] if found else None

    @staticmethod
    def has_files(kind, item):
        if kind == "show":
            return (item.get("statistics") or {}).get("episodeFileCount", 0) > 0
        return bool(item.get("hasFile"))

    def rescan(self, kind, item):
        if kind == "show":
            self.cleanup.arr[kind].call("POST", "command", {"name": "RescanSeries", "seriesId": item["id"]})
        else:
            self.cleanup.arr[kind].call("POST", "command", {"name": "RescanMovie", "movieId": item["id"]})

    def unmonitor(self, kind, item):
        if kind == "show":
            item = self.cleanup.arr[kind].call("GET", f"series/{item['id']}")
            item["monitored"] = False
            for s in item.get("seasons") or []:
                s["monitored"] = False
            self.cleanup.arr[kind].call("PUT", f"series/{item['id']}", item)
        else:
            self.cleanup.arr[kind].call("PUT", "movie/editor", {"movieIds": [item["id"]], "monitored": False})

    # -- forgetting
    def forget_rules(self, kind, ids=None, key=None, title=None, year=None):
        """Drop Cleanup rules for a title (by Plex key, ids, or title and
        year when the rule predates ids). Returns the rules removed."""
        removed = []
        with self.cleanup.lock:
            data = self.cleanup.load()
            for k, r in list(data["rules"].items()):
                if r.get("kind") != kind:
                    continue
                rids = r.get("ids") or {}
                match = (key and k == key) or (ids and any(rids.get(n) and rids.get(n) == ids.get(n)
                                                           for n in ("tvdb", "tmdb", "imdb")))
                if not match and not rids and title:
                    match = r.get("title", "").lower() == title.lower() and (not year or not r.get("year")
                                                                            or str(r["year"]) == str(year))
                if match:
                    removed.append(data["rules"].pop(k))
            if removed:
                self.cleanup.save(data)
        return removed

    def note(self, data, title, text):
        data["log"].append({"at": time.time(), "title": title, "text": text, "done": True})

    # -- Sonarr/Radarr told us
    def title_deleted(self, app, tvdb=None, tmdb=None, imdb=None, title=None, year=None, deleted_files=True):
        kind = {"sonarr": "show", "radarr": "movie"}.get((app or "").lower())
        if not kind:
            raise ValueError("app must be sonarr or radarr")
        if not deleted_files:
            return {"removed": 0, "why": "files kept: rules stay"}
        ids = {k: str(v) for k, v in (("tvdb", tvdb), ("tmdb", tmdb), ("imdb", imdb)) if v}
        if self.preview:
            return {"removed": 0, "why": "preview"}
        removed = self.forget_rules(kind, ids=ids, title=title, year=year)
        if kind == "show" and ids.get("tvdb"):
            self.seasons.forget_shows([ids["tvdb"]])
        with self.lock:
            data = self.load()
            for k in [k for k, m in data["missing"].items() if m.get("ids") and any(
                    m["ids"].get(n) == ids.get(n) for n in ids)]:
                data["missing"].pop(k)
            self.note(data, title or "?", f"Deleted in {app.title()}: "
                      + ("Cleanup rule and season settings removed" if removed else "season settings removed"
                         if kind == "show" else "nothing to remove"))
            self.save(data)
        return {"removed": len(removed)}

    # -- Plex sweep
    def sweep(self, now=None):
        now = now or time.time()
        with self.lock:
            data = self.load()
            try:
                result = self._sweep(data, now)
                data["last_error"] = None
            except Exception as e:  # noqa: BLE001
                result = {"error": f"{type(e).__name__}: {e}"}
                data["last_error"] = result["error"]
            data["last_sweep"] = now
            self.save(data)
        return result

    def _tracked(self):
        """What has rules or settings: {"kind:key" or "show:tvdb:<id>": entry}."""
        rules = self.cleanup.load()["rules"]
        out = {f"{r['kind']}:{k}": {"kind": r["kind"], "key": k, "title": r.get("title"), "ids": r.get("ids") or {},
                                    "folder": r.get("folder")} for k, r in rules.items()}
        return rules, out

    def _sweep(self, data, now):
        inv = self.inventory()
        if inv is None:
            return {"skipped": "Plex didn't list its libraries"}
        rules, tracked = self._tracked()
        # fill in what rules didn't record: ids (all at once) and folders (a few per sweep)
        filled, lookups = {}, 0
        for k, r in rules.items():
            if k not in inv:
                continue
            upd = {}
            if not r.get("ids") and inv[k]["ids"]:
                upd["ids"] = inv[k]["ids"]
            if inv[k]["folder"] and r.get("folder") != inv[k]["folder"]:
                upd["folder"] = inv[k]["folder"]     # moved or renamed (Radarr/Sonarr): follow Plex
            elif not r.get("folder"):
                folder = inv[k]["folder"]
                if not folder and lookups < FOLDERS_PER_SWEEP:
                    lookups += 1
                    try:
                        item = self.cleanup.plex_item(k)
                        folder = (item.get("Location") or [{}])[0].get("path") or self.cleanup.folder_of(item)
                    except Exception:  # noqa: BLE001
                        folder = None
                if folder:
                    upd["folder"] = folder
            if upd:
                filled[k] = upd
        if filled and not self.preview:
            with self.cleanup.lock:
                fresh = self.cleanup.load()
                for k, upd in filled.items():
                    if k in fresh["rules"]:
                        fresh["rules"][k].update(upd)
                self.cleanup.save(fresh)
        # Seasons shows Plex has had: remember them; a remembered one that's gone counts too
        tvdb_in_plex = {m["ids"]["tvdb"]: k for k, m in inv.items() if m["kind"] == "show" and m["ids"].get("tvdb")}
        sdata = self.seasons.load()
        seen = data.setdefault("seasons_seen", {})
        for tvdb, cfg in sdata["shows"].items():
            if tvdb in tvdb_in_plex:
                seen[tvdb] = {"key": tvdb_in_plex[tvdb], "title": cfg.get("title")}
        for tvdb, s in list(seen.items()):
            if tvdb not in sdata["shows"]:
                seen.pop(tvdb)
            elif tvdb not in tvdb_in_plex and f"show:{s['key']}" not in tracked:
                tracked[f"show:tvdb:{tvdb}"] = {"kind": "show", "key": s["key"], "title": s.get("title"),
                                               "ids": {"tvdb": tvdb}, "folder": None}
        # same title under a new key (Plex re-matched it): moved, not deleted
        by_id = {(m["kind"], n, v): k for k, m in inv.items() for n, v in m["ids"].items()}
        titles = {}
        for k, m in inv.items():
            titles.setdefault((m["kind"], (m["title"] or "").lower()), []).append(k)
        rekey = {}
        for t, e in tracked.items():
            if e["key"] not in inv:
                new = next((by_id[(e["kind"], n, v)] for n, v in e["ids"].items() if (e["kind"], n, v) in by_id), None)
                same = titles.get((e["kind"], (e["title"] or "").lower()), [])
                if not new and not e["ids"] and len(same) == 1:
                    new = same[0]           # a rule from before ids were kept: one title by that name
                if new:
                    e["moved_to"] = new
                    if t.count(":") == 1:
                        rekey[e["key"]] = new
        if rekey and not self.preview:
            with self.cleanup.lock:
                fresh = self.cleanup.load()
                for old, new in rekey.items():
                    if old in fresh["rules"] and new not in fresh["rules"]:
                        fresh["rules"][new] = {**fresh["rules"].pop(old), "key": new}
                        if inv[new].get("folder"):
                            fresh["rules"][new]["folder"] = inv[new]["folder"]
                self.cleanup.save(fresh)
        gone = {t: e for t, e in tracked.items() if e["key"] not in inv and not e.get("moved_to")}
        if len(gone) > max(5, MAX_GONE_SHARE * len(tracked)):
            return {"skipped": f"Plex is missing {len(gone)} of {len(tracked)} tracked titles: not trusting it"}
        for t in [t for t in data["missing"] if t not in gone]:
            data["missing"].pop(t)          # back in Plex (or its rule was removed meanwhile)
        acted = []
        for t, e in gone.items():
            seen_at = data["missing"].get(t)
            item = None
            try:
                item = self.arr_item(e["kind"], e["ids"])
            except Exception:  # noqa: BLE001 - can't ask: try again next sweep
                continue
            if not seen_at:
                data["missing"][t] = {**e, "first": now}
                if item and not self.preview:
                    try:
                        self.rescan(e["kind"], item)
                    except Exception:  # noqa: BLE001
                        pass
                continue
            if now - seen_at["first"] < CONFIRM_AFTER:
                continue
            if item and self.has_files(e["kind"], item):
                if t not in data["left"]:
                    data["left"][t] = now
                    self.note(data, e["title"], f"Gone from Plex but {'Sonarr' if e['kind'] == 'show' else 'Radarr'} "
                                                "still has its files: left alone")
                continue
            if self.preview:
                continue
            self._finish(data, e, item)
            data["missing"].pop(t)
            data["left"].pop(t, None)
            acted.append(e["title"])
        return {"deleted": acted, "missing": len(data["missing"])}

    def _finish(self, data, e, item):
        """Deleted in Plex: what a finished delete rule does."""
        done = []
        if self.forget_rules(e["kind"], ids=e["ids"], key=e["key"]):
            done.append("Cleanup rule removed")
        tvdb = e["ids"].get("tvdb") or (item or {}).get("tvdbId")
        if e["kind"] == "show" and tvdb and str(tvdb) in self.seasons.load()["shows"]:
            self.seasons.forget_shows([str(tvdb)])
            done.append("season settings removed")
        if item:
            try:
                self.unmonitor(e["kind"], item)
                done.append(f"unmonitored in {'Sonarr' if e['kind'] == 'show' else 'Radarr'}")
            except Exception as ex:  # noqa: BLE001
                done.append(f"couldn't unmonitor ({ex})")
        folder = e.get("folder") or arr_to_plex_path((item or {}).get("path"))
        if folder:
            self.cleanup.forget(folder)
            done.append("media cache cleared")
        self.note(data, e["title"], "Deleted in Plex: " + (", ".join(done) or "nothing left to tidy"))
