"""
Cleanup: delete what's been watched, by a rule set on each title (the Cleanup page).

Nothing is ever deleted from a title without a rule. A rule is one of:

  watched   each episode (or the movie) is deleted once every chosen Plex user
            has watched it, and a wait (default 1 day) has passed
  rolling   (shows) a season is deleted once the next season has its first
            episodes on disk (default 2, or all of a shorter season); specials stay
  deadline  only a date
  keep      nothing is deleted: marks it as decided, so it's off the "no rule yet" list

Any rule can have a deadline: on that date whatever is left is deleted and the
rule is finished.

"Watched" means Plex's play history (played to the end). Plays through
Tunarr's channels come from devices named tunarr-*, and don't count. Nothing
being played right now (Tunarr included) is deleted. Deleting goes through
Sonarr or Radarr, which delete the file; the episode, season or movie is
unmonitored there so it isn't downloaded again. Plex then rescans the folder
(and empties its trash, as set in Plex), and app.py has the channels re-copied.

Something a channel can still play (in a planned lineup, about three days
ahead, or in what the channels add new days from) isn't deleted yet: it's
"leaving the channels". It's left out of every playlist the channels play
(playlists.leaving) so no new day adds it, and it's deleted on the first
night no channel has it planned. Tunarr can't take one planned program out,
and a planned program whose file is gone plays its error screen.

Runs nightly at CLEANUP_TIME (04:00) from app.py. In the test copy, or with cleanup switched off, every
decision is only recorded as "would". State: cleanup.json in the config folder.
"""

import datetime
import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

PLEX_MEDIA_ROOT = os.environ.get("PLEX_MEDIA_ROOT", "/data")   # Plex's path for the media root
DAY = 86400


class _Everything:
    """Stands in for the channels' contents when Tunarr can't be read."""

    def __contains__(self, key):
        return True


EVERYTHING = _Everything()
DEFAULTS = {"on": True, "wait_days": 1, "next_season_eps": 2}
LIMITS = {"wait_days": (0, 60), "next_season_eps": (1, 10)}
TYPES = ("watched", "rolling", "deadline", "keep")
ARR = {"show": ("sonarr", 8989), "movie": ("radarr", 7878)}
SECTIONS = {"show": "TV Shows", "movie": "Movies"}
LOG_KEEP = 300


# ------------------------------------------------------- the decisions ----

def deadline_passed(rule, today):
    return bool(rule.get("deadline")) and today.isoformat() >= rule["deadline"]


def all_watched(views, users, now, wait):
    """views: {user id: viewedAt} for one episode or movie. True when every
    chosen user has watched it and the latest of them was `wait` seconds ago."""
    if not users or any(u not in views for u in users):
        return False
    return now - max(views[u] for u in users) >= wait


def plan_show(rule, episodes, watched, now, settings, playing=()):
    """What to delete from a show now.

    episodes: Sonarr's, as {id, season, number, file} (file: episode file id or None)
    watched:  {user id: {(season, number): viewedAt}}
    playing:  {(season, number)} being played right now
    Returns {"files": {file id: [labels]}, "episodes": [ids to unmonitor],
             "seasons": [seasons to unmonitor], "finished": bool}.
    """
    today = datetime.date.fromtimestamp(now)
    with_file = [e for e in episodes if e.get("file")]
    pick = []
    finished = False
    if deadline_passed(rule, today):
        pick, finished = with_file, True
    elif rule["type"] == "watched":
        users = [str(u["id"]) for u in rule.get("users") or []]
        wait = settings["wait_days"] * DAY
        for e in with_file:
            views = {u: watched.get(u, {}).get((e["season"], e["number"])) for u in users}
            views = {u: v for u, v in views.items() if v}
            if all_watched(views, users, now, wait):
                pick.append(e)
    elif rule["type"] == "rolling":
        need = settings["next_season_eps"]
        seasons = sorted({e["season"] for e in episodes if e["season"]})
        for s, nxt in zip(seasons, seasons[1:]):
            total = [e for e in episodes if e["season"] == nxt]
            have = [e for e in total if e.get("file")]
            if have and len(have) >= min(need, len(total)):
                pick += [e for e in with_file if e["season"] == s]
    # A file can hold several episodes: only if all of them go, and none is playing
    by_file = {}
    for e in with_file:
        by_file.setdefault(e["file"], []).append(e)
    chosen = {e["id"] for e in pick}
    files, unmonitor = {}, []
    for fid, eps in by_file.items():
        if all(e["id"] in chosen for e in eps) and not any((e["season"], e["number"]) in playing for e in eps):
            files[fid] = [f"S{e['season']:02d}E{e['number']:02d}" for e in eps]
            unmonitor += [e["id"] for e in eps]
    seasons = []
    if rule["type"] == "rolling" and not finished:
        seasons = sorted({e["season"] for e in pick if e["file"] in files})
    if finished and any(fid not in files for fid in by_file):
        finished = False          # something was playing: next time
    return {"files": files, "episodes": unmonitor, "seasons": seasons, "finished": finished}


def on_channels(keys, busy):
    """True when a channel can still play something with one of these Plex keys."""
    return busy is EVERYTHING or any(k in busy for k in keys if k)


def hold_back(plan, episodes, keys_of, busy):
    """Take the files a channel can still play out of plan_show's `plan` (in
    place): they leave the channels first. keys_of(episode) -> its Plex keys.
    Returns [{"keys", "what"}] for what was held back."""
    held = []
    for fid in list(plan["files"]):
        eps = [e for e in episodes if e.get("file") == fid]
        keys = set().union(*(keys_of(e) for e in eps)) - {None, ""} if eps else set()
        if on_channels(keys, busy):
            held.append({"keys": sorted(keys), "what": short_list(plan["files"].pop(fid))})
            ids = {e["id"] for e in eps}
            plan["episodes"] = [i for i in plan["episodes"] if i not in ids]
            plan["seasons"] = [n for n in plan["seasons"] if n not in {e["season"] for e in eps}]
    if held:
        plan["finished"] = False
    return held


def leaving_text(held):
    eps = [h["what"] for h in held if h["what"] != "the movie"]
    return ("Leaving the channels first" + (f" ({short_list(eps)})" if eps else "")
            + ": deleted once no channel has it planned (up to 3 days)")


def plan_movie(rule, has_file, views, now, settings, playing=False):
    """True when the movie's file should be deleted now."""
    if not has_file or playing:
        return False
    if deadline_passed(rule, datetime.date.fromtimestamp(now)):
        return True
    if rule["type"] == "watched":
        users = [str(u["id"]) for u in rule.get("users") or []]
        return all_watched(views, users, now, settings["wait_days"] * DAY)
    return False


def waiting_text(rule, episodes, watched, names):
    """A short line for the page: what this rule is waiting for."""
    if rule["type"] != "watched":
        return None
    users = [str(u["id"]) for u in rule.get("users") or []]
    left = {}
    for e in episodes:
        if e.get("file"):
            for u in users:
                if (e["season"], e["number"]) not in watched.get(u, {}):
                    left[u] = left.get(u, 0) + 1
    if not left:
        return None
    return ", ".join(f"{names.get(u, u)}: {n} to watch" for u, n in left.items())


# ------------------------------------------------------------- the apps ---

class Gone(ValueError):
    """The title is gone from Plex: its rule has nothing left to do."""


class Arr:
    def __init__(self, app, port, host, config_dir):
        self.app, self.base = app, f"http://{host}:{port}/api/v3/"
        try:
            m = re.search(r"<ApiKey>([^<]+)", open(os.path.join(config_dir, app, "config.xml")).read())
            self.key = m.group(1) if m else None
        except OSError:
            self.key = None

    def call(self, method, path, body=None):
        if not self.key:
            raise ValueError(f"No API key for {self.app.title()}")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
        return json.loads(raw) if raw else None


class Manager:
    def __init__(self, config_dir, plex_url, plex_token, arr_host, arr_config_dir, preview=False):
        self.file = os.path.join(config_dir, "cleanup.json")
        self.plex_url, self.plex_token, self.preview = plex_url.rstrip("/"), plex_token, preview
        self.arr = {k: Arr(app, port, arr_host, arr_config_dir) for k, (app, port) in ARR.items()}
        self.queue_dir = os.environ.get("TRANSCODE_QUEUE_DIR", "/transcode-queue")
        self.on_show_gone = None    # called with [tvdb ids] of shows Cleanup finished (Seasons forgets them)
        self.in_use = None          # () -> Plex keys a channel can still play (app.py: channels.in_use)
        self._leaving = (None, set())
        self.lock = threading.Lock()      # the state file
        self.running = threading.Lock()   # one pass at a time

    # -- state
    def load(self):
        try:
            with open(self.file) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data["settings"] = {**DEFAULTS, **data.get("settings", {})}
        data.setdefault("rules", {})     # plex rating key -> rule
        data.setdefault("log", [])       # {at, title, text, done}
        data.setdefault("leaving", [])   # {keys, title, what, since}: held until off the channels
        return data

    def leaving_keys(self):
        """Plex keys of everything leaving the channels (for playlists.leaving)."""
        try:
            mtime = os.path.getmtime(self.file)
        except OSError:
            return set()
        if self._leaving[0] != mtime:
            self._leaving = (mtime, {k for x in self.load()["leaving"] for k in x["keys"]})
        return self._leaving[1]

    def save(self, data):
        data["log"] = data["log"][-LOG_KEEP:]
        tmp = self.file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.file)

    def view(self):
        data = self.load()
        rules = sorted(data["rules"].values(), key=lambda r: (r["kind"], r["title"].lower()))
        return {"settings": data["settings"], "limits": LIMITS, "preview": self.preview,
                "rules": rules, "log": data["log"][-80:][::-1], "last_run": data.get("last_run"),
                "leaving": data["leaving"],
                "last_error": data.get("last_error")}

    def save_settings(self, new):
        with self.lock:
            data = self.load()
            s = dict(data["settings"])
            if "on" in new:
                s["on"] = bool(new["on"])
            for k, (lo, hi) in LIMITS.items():
                if new.get(k) not in (None, ""):
                    try:
                        v = int(new[k])
                    except (TypeError, ValueError):
                        raise ValueError(f"{k.replace('_', ' ')} must be a whole number") from None
                    if not lo <= v <= hi:
                        raise ValueError(f"{k.replace('_', ' ')} must be {lo}-{hi}")
                    s[k] = v
            data["settings"] = s
            self.save(data)
        return self.view()

    def set_rule(self, key, rule):
        """rule None removes it."""
        key = str(key or "")
        if not key.isdigit():
            raise ValueError("Pick a show or movie")
        with self.lock:
            data = self.load()
            if rule is None:
                old = data["rules"].pop(key, None)
                if old:
                    self.note(data, old["title"], "Rule removed", True)
                self.save(data)
                return self.view()
        item = self.plex_item(key)
        kind = {"show": "show", "movie": "movie"}.get(item.get("type"))
        if not kind:
            raise ValueError("Only shows and movies can have a rule")
        typ = rule.get("type")
        if typ not in TYPES or (typ == "rolling" and kind == "movie"):
            raise ValueError("Pick what the rule does")
        names = self.accounts()
        users = [{"id": str(u), "name": names[str(u)]} for u in rule.get("users") or [] if str(u) in names]
        if typ == "watched" and not users:
            raise ValueError("Pick who has to watch it")
        deadline = (rule.get("deadline") or None) if typ != "keep" else None
        if deadline:
            try:
                datetime.date.fromisoformat(deadline)
            except ValueError:
                raise ValueError("The date isn't valid") from None
        elif typ == "deadline":
            raise ValueError("Pick the date")
        new = {"key": key, "kind": kind, "title": item["title"], "year": item.get("year"), "type": typ,
               "users": users if typ == "watched" else [], "deadline": deadline,
               "thumb": item.get("thumb"), "set_at": time.time()}
        with self.lock:
            data = self.load()
            data["rules"][key] = {**data["rules"].get(key, {}), **new}
            self.note(data, new["title"], "Rule set: " + describe(new), True)
            self.save(data)
        return self.view()

    @staticmethod
    def note(data, title, text, done):
        data["log"].append({"at": time.time(), "title": title, "text": text, "done": done})

    # -- Plex
    def plex(self, path, method="GET"):
        sep = "&" if "?" in path else "?"
        req = urllib.request.Request(f"{self.plex_url}{path}{sep}X-Plex-Token={self.plex_token}", method=method,
                                     headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
        return json.loads(raw).get("MediaContainer", {}) if raw else {}

    def accounts(self):
        """{account id: name} of everyone with access (not the empty system one)."""
        return {str(a["id"]): a["name"] for a in self.plex("/accounts").get("Account", []) if a.get("name")}

    def users(self):
        return [{"id": k, "name": v} for k, v in sorted(self.accounts().items(), key=lambda x: x[1].lower())]

    def plex_item(self, key):
        items = self.plex(f"/library/metadata/{key}?includeGuids=1").get("Metadata") or []
        if not items:
            raise Gone("Plex doesn't have that title any more")
        return items[0]

    def sections(self):
        return {d["type"]: d["key"] for d in self.plex("/library/sections").get("Directory", [])
                if d["title"] in SECTIONS.values()}

    def search(self, q):
        q = (q or "").strip()
        if len(q) < 2:
            return {"results": []}
        rules = self.load()["rules"]
        out = []
        for kind, sid in self.sections().items():
            found = self.plex(f"/library/sections/{sid}/all?title={urllib.parse.quote(q)}").get("Metadata") or []
            for m in found[:15]:
                out.append({"key": m["ratingKey"], "kind": kind, "title": m["title"], "year": m.get("year"),
                            "thumb": m.get("thumb"), "rule": rules.get(m["ratingKey"])})
        return {"results": out}

    def library(self):
        """Every show and movie, with when it (or a show's newest episode) was added
        and its rule, for the page's list."""
        rules = self.load()["rules"]
        secs = self.sections()
        newest = {}
        if "show" in secs:
            for e in self.plex(f"/library/sections/{secs['show']}/all?type=4&sort=addedAt:desc"
                               "&X-Plex-Container-Start=0&X-Plex-Container-Size=3000").get("Metadata") or []:
                k = e.get("grandparentRatingKey")
                if k and k not in newest and e.get("addedAt"):
                    newest[k] = (e["addedAt"], f"S{e.get('parentIndex') or 0:02d}E{e.get('index') or 0:02d}")
        out = []
        for kind, sid in secs.items():
            for m in self.plex(f"/library/sections/{sid}/all?type={2 if kind == 'show' else 1}&includeGuids=1").get("Metadata") or []:
                added, ep = m.get("addedAt") or 0, None
                if m["ratingKey"] in newest and newest[m["ratingKey"]][0] > added + DAY:
                    added, ep = newest[m["ratingKey"]]
                out.append({"key": m["ratingKey"], "kind": kind, "title": m["title"], "year": m.get("year"),
                            "added": added, "episode": ep, "episodes": m.get("leafCount"),
                            "rule": rules.get(m["ratingKey"]),
                            "tvdb": next((g["id"][7:] for g in m.get("Guid") or [] if g["id"].startswith("tvdb://")), None)})
        return {"items": out}

    def tunarr_devices(self):
        return {d["id"] for d in self.plex("/devices").get("Device", [])
                if (d.get("name") or "").lower().startswith("tunarr")}

    def history(self, account, skip_devices):
        """{show key: {(season, episode): viewedAt}} and {movie key: viewedAt}."""
        shows, movies = {}, {}
        for h in self.plex(f"/status/sessions/history/all?accountID={account}").get("Metadata") or []:
            if h.get("deviceID") in skip_devices:
                continue
            if h.get("type") == "episode" and h.get("grandparentKey"):
                k = h["grandparentKey"].rsplit("/", 1)[-1]
                ep = (h.get("parentIndex"), h.get("index"))
                d = shows.setdefault(k, {})
                d[ep] = max(d.get(ep, 0), h["viewedAt"])
            elif h.get("type") == "movie" and h.get("ratingKey"):    # none: since deleted from Plex
                movies[h["ratingKey"]] = max(movies.get(h["ratingKey"], 0), h["viewedAt"])
        return shows, movies

    def playing(self):
        """What's being played right now: {show key: {(s, e)}} and {movie keys}."""
        shows, movies = {}, set()
        for s in self.plex("/status/sessions").get("Metadata") or []:
            if s.get("type") == "episode" and s.get("grandparentRatingKey"):
                shows.setdefault(s["grandparentRatingKey"], set()).add((s.get("parentIndex"), s.get("index")))
            elif s.get("type") == "movie":
                movies.add(s.get("ratingKey"))
        return shows, movies

    def rescan(self, item):
        """Have Plex scan the title's folder (it then empties its trash)."""
        sid = item.get("librarySectionID")
        loc = (item.get("Location") or [{}])[0].get("path")
        if not loc and item.get("Media"):
            loc = os.path.dirname(item["Media"][0]["Part"][0]["file"])
        if sid and loc:
            self.plex(f"/library/sections/{sid}/refresh?path={urllib.parse.quote(loc)}")

    def forget(self, plex_path):
        """After Plex deleted files: ask a transcode worker to drop the media
        cache (.mediabox_cache.json) for that folder and remove it if it's left
        empty. (Sonarr/Radarr deletions do this through import.sh.)"""
        if not plex_path or not plex_path.startswith(PLEX_MEDIA_ROOT + "/"):
            return
        rel = plex_path[len(PLEX_MEDIA_ROOT) + 1:]
        jid = hashlib.sha1(rel.encode()).hexdigest()[:16]
        req = {"id": jid, "rel_path": rel, "kind": "forget", "requested_by": None,
               "requested_at": time.time(), "attempts": 0}
        path = os.path.join(self.queue_dir, "arr", f"{jid}.forget.json")
        try:
            with open(path + ".tmp", "w") as f:
                json.dump(req, f)
            os.replace(path + ".tmp", path)
        except OSError:
            pass                    # the folder's cache stays until the library scan tidies it

    def plex_delete(self, key, folder):
        self.plex(f"/library/metadata/{key}", method="DELETE")
        self.forget(folder)

    def leaf_keys(self, show_key):
        """{(season, episode): {its Plex rating key and guid}} of a show in Plex."""
        out = {}
        for e in self.plex(f"/library/metadata/{show_key}/allLeaves").get("Metadata") or []:
            out.setdefault((e.get("parentIndex") or 0, e.get("index") or 0), set()).update(
                k for k in (e.get("ratingKey"), e.get("guid")) if k)
        return out

    @staticmethod
    def folder_of(item):
        loc = (item.get("Location") or [{}])[0].get("path")
        if not loc and item.get("Media"):
            loc = os.path.dirname(item["Media"][0]["Part"][0]["file"])
        return loc

    # -- one pass
    def run(self, now=None):
        if not self.running.acquire(blocking=False):
            raise ValueError("Cleanup is already running")
        try:
            return self._run(now or time.time())
        finally:
            self.running.release()

    def _run(self, now):
        data = self.load()
        settings = data["settings"]
        act = settings["on"] and not self.preview
        deleted = 0
        error = None
        try:
            names = self.accounts()
            skip = self.tunarr_devices()
            hist = {}
            for r in data["rules"].values():
                for u in r.get("users") or []:
                    if u["id"] not in hist:
                        hist[u["id"]] = self.history(u["id"], skip)
            playing_shows, playing_movies = self.playing()
            busy = set()
            if self.in_use:
                try:
                    busy = self.in_use()
                except Exception as e:  # noqa: BLE001 - nothing a channel might play is deleted
                    busy = EVERYTHING
                    error = f"Couldn't read Tunarr's channels, so nothing was deleted: {type(e).__name__}: {e}"
            data["busy"], data["leaving_now"] = busy, []
            arr_cache = {}
            for key, rule in list(data["rules"].items()):
                try:
                    n, status = self._one(data, rule, hist, names, now, settings, act, arr_cache,
                                          playing_shows.get(key, set()), key in playing_movies)
                    deleted += n
                    rule["status"] = status
                except Gone:
                    # deleted from Plex some other way: the rule goes with it
                    rule["status"] = "Gone from Plex"
                    if act:
                        data.setdefault("finished", []).append(key)
                        data.setdefault("new_log", []).append({"at": now, "title": rule["title"], "done": True,
                                                               "text": "Gone from Plex: rule removed"})
                except Exception as e:  # noqa: BLE001 - one title's trouble doesn't stop the rest
                    rule["status"] = f"Couldn't check: {type(e).__name__}: {e}"
            data["looped"] = True
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
        before = {k for x in data["leaving"] for k in x["keys"]}
        leaving = data["leaving"]
        if act and data.get("looped"):
            since = {tuple(sorted(x["keys"])): x.get("since") for x in data["leaving"]}
            leaving = [dict(x, since=since.get(tuple(sorted(x["keys"]))) or now) for x in data["leaving_now"]]
        after = {k for x in leaving for k in x["keys"]}
        with self.lock:
            fresh = self.load()
            fresh["leaving"] = leaving
            # keep rules changed or removed on the page meanwhile; take this pass's results
            for key, rule in data["rules"].items():
                if key in fresh["rules"] and fresh["rules"][key].get("set_at") == rule.get("set_at"):
                    fresh["rules"][key] = rule
            for key in data.get("finished", []):
                if key in fresh["rules"] and fresh["rules"][key].get("set_at") == data["rules"][key].get("set_at"):
                    fresh["rules"].pop(key)
            fresh["log"] += data.get("new_log", [])
            fresh["last_run"], fresh["last_error"] = now, error
            self.save(fresh)
        if data.get("gone_shows") and self.on_show_gone:
            try:
                self.on_show_gone(data["gone_shows"])
            except Exception as e:  # noqa: BLE001
                error = error or f"Seasons couldn't forget the deleted shows: {e}"
        return {"deleted": deleted, "error": error, "acted": act, "leaving": len(leaving),
                "leaving_changed": before != after}

    def _one(self, data, rule, hist, names, now, settings, act, arr_cache, playing_eps, playing_movie):
        """Check one rule; delete what's due. Returns (files deleted, status line)."""
        if rule["type"] == "keep":
            return 0, None
        arr = self.arr[rule["kind"]]
        item = self.plex_item(rule["key"])
        ids = {g["id"].split("://")[0]: g["id"].split("://")[1] for g in item.get("Guid") or []}
        log = data.setdefault("new_log", [])
        busy = data.get("busy", set())

        def say(text, once=False):
            # "would" repeats every hour, and a hold every night: note it once
            if (once or not act) and any(x["title"] == rule["title"] and x["text"] == text for x in data["log"]):
                return
            log.append({"at": now, "title": rule["title"], "text": text, "done": act})

        def leaving(held):
            for h in held:
                data.setdefault("leaving_now", []).append({**h, "title": rule["title"], "rule": rule["key"]})
            if held:
                say(leaving_text(held), once=True)
        if rule["kind"] == "show":
            series = next((s for s in self._all(arr, "series", arr_cache)
                           if str(s.get("tvdbId")) == ids.get("tvdb")), None)
            if not series:
                return self._plex_show(data, rule, item, hist, names, now, settings, act, playing_eps, say)
            episodes = [{"id": e["id"], "season": e["seasonNumber"], "number": e["episodeNumber"],
                         "file": e.get("episodeFileId") or None}
                        for e in arr.call("GET", f"episode?seriesId={series['id']}")]
            watched = {u["id"]: hist.get(u["id"], ({}, {}))[0].get(rule["key"], {}) for u in rule.get("users") or []}
            plan = plan_show(rule, episodes, watched, now, settings, playing_eps)
            held = []
            if plan["files"]:
                leaves = self.leaf_keys(rule["key"])
                held = hold_back(plan, episodes, lambda e: leaves.get((e["season"], e["number"]), set()), busy)
                leaving(held)
            if plan["files"]:
                labels = sorted(sum(plan["files"].values(), []))
                if act:
                    for fid in plan["files"]:
                        arr.call("DELETE", f"episodefile/{fid}")
                    arr.call("PUT", "episode/monitor", {"episodeIds": plan["episodes"], "monitored": False})
                    if plan["seasons"]:
                        s = arr.call("GET", f"series/{series['id']}")
                        for season in s["seasons"]:
                            if season["seasonNumber"] in plan["seasons"]:
                                season["monitored"] = False
                        arr.call("PUT", f"series/{series['id']}", s)
                    self.rescan(item)
                say(("Deleted " if act else "Would delete ") + short_list(labels)
                    + (" (season " + ", ".join(map(str, plan["seasons"])) + " unmonitored)" if plan["seasons"] else ""))
            if plan["finished"]:
                if act:
                    arr.call("PUT", "series/editor", {"seriesIds": [series["id"]], "monitored": False})
                    data.setdefault("finished", []).append(rule["key"])
                    data.setdefault("gone_shows", []).append(str(series.get("tvdbId")))
                say(("Deadline reached: " if act else "Deadline reached (would): ") + "show unmonitored, rule finished")
            left = sum(1 for e in episodes if e["file"]) - sum(len(v) for v in plan["files"].values())
            wait = waiting_text(rule, [e for e in episodes if e["file"] and e["id"] not in plan["episodes"]],
                                watched, names)
            users = [u["id"] for u in rule.get("users") or []]
            held = sum(1 for e in episodes if e["file"] and e["id"] not in plan["episodes"] and users
                       and all((e["season"], e["number"]) in watched.get(u, {}) for u in users))
            status = f"{left} episode{'s' if left != 1 else ''} on disk" + (f"; {wait}" if wait else "") \
                + (f"; {held} watched, deleted after the wait" if held else "")
            if not act and plan["files"]:
                status += f"; would delete {len(plan['files'])} file{'s' if len(plan['files']) != 1 else ''} now"
            if held:
                status += f"; {len(held)} leaving the channels first"
            return (len(plan["files"]) if act else 0), status
        movie = next((m for m in self._all(arr, "movie", arr_cache) if str(m.get("tmdbId")) == ids.get("tmdb")), None)
        if not movie:
            # not Radarr's to delete (added by hand): Plex deletes its files
            has = bool(item.get("Media"))
            views = {u["id"]: hist.get(u["id"], ({}, {}))[1].get(rule["key"]) for u in rule.get("users") or []}
            views = {u: v for u, v in views.items() if v}
            if plan_movie(rule, has, views, now, settings, playing_movie):
                if on_channels({rule["key"], item.get("guid")}, busy):
                    leaving([{"keys": sorted(k for k in {rule["key"], item.get("guid")} if k), "what": "the movie"}])
                    return 0, "Leaving the channels first: deleted once no channel has it planned"
                if act:
                    self.plex_delete(rule["key"], self.folder_of(item))
                    self.rescan(item)
                    data.setdefault("finished", []).append(rule["key"])
                say(("Deleted" if act else "Would delete") + " the movie through Plex (not in Radarr), rule finished")
                return (1 if act else 0), "Deleted" if act else "Would be deleted now (through Plex)"
            return 0, "Not in Radarr: deleted through Plex when due" if has else "No file on disk"
        mf = movie.get("movieFile")
        views = {u["id"]: hist.get(u["id"], ({}, {}))[1].get(rule["key"]) for u in rule.get("users") or []}
        views = {u: v for u, v in views.items() if v}
        if plan_movie(rule, bool(mf), views, now, settings, playing_movie):
            if on_channels({rule["key"], item.get("guid")}, busy):
                leaving([{"keys": sorted(k for k in {rule["key"], item.get("guid")} if k), "what": "the movie"}])
                return 0, "Leaving the channels first: deleted once no channel has it planned"
            if act:
                arr.call("DELETE", f"moviefile/{mf['id']}")
                arr.call("PUT", "movie/editor", {"movieIds": [movie["id"]], "monitored": False})
                self.rescan(item)
                data.setdefault("finished", []).append(rule["key"])
            say(("Deleted" if act else "Would delete") + " the movie; unmonitored in Radarr, rule finished")
            return (1 if act else 0), "Deleted" if act else "Would be deleted now"
        if not mf:
            return 0, "No file on disk"
        missing = [u["name"] for u in rule.get("users") or [] if u["id"] not in views]
        return 0, ("Waiting for " + ", ".join(missing)) if missing else "Watched; deleted after the wait"

    def _plex_show(self, data, rule, item, hist, names, now, settings, act, playing_eps, say):
        """A show Sonarr doesn't have (added by hand): the same rules, with
        Plex's episodes, deleted through Plex one by one."""
        leaves = self.plex(f"/library/metadata/{rule['key']}/allLeaves").get("Metadata") or []
        episodes = [{"id": e["ratingKey"], "season": e.get("parentIndex") or 0, "number": e.get("index") or 0,
                     "file": e["ratingKey"] if e.get("Media") else None, "guid": e.get("guid"),
                     "folder": os.path.dirname(e["Media"][0]["Part"][0]["file"]) if e.get("Media") else None}
                    for e in leaves]
        watched = {u["id"]: hist.get(u["id"], ({}, {}))[0].get(rule["key"], {}) for u in rule.get("users") or []}
        plan = plan_show(rule, episodes, watched, now, settings, playing_eps)
        held = hold_back(plan, episodes, lambda e: {e["id"], e.get("guid")}, data.get("busy", set()))
        for h in held:
            data.setdefault("leaving_now", []).append({**h, "title": rule["title"], "rule": rule["key"]})
        if held:
            say(leaving_text(held), once=True)
        if plan["files"]:
            labels = [x for v in plan["files"].values() for x in v]
            if act:
                folders = set()
                for fid in plan["files"]:
                    self.plex(f"/library/metadata/{fid}", method="DELETE")
                    folders |= {e["folder"] for e in episodes if e["file"] == fid}
                for f in folders:
                    self.forget(f)
                self.rescan(item)
            say(("Deleted " if act else "Would delete ") + short_list(labels) + " through Plex (not in Sonarr)")
        if plan["finished"]:
            if act:
                data.setdefault("finished", []).append(rule["key"])
            say("Deadline reached" + ("" if act else " (would)") + ": rule finished")
        left = sum(1 for e in episodes if e["file"]) - len(plan["files"])
        wait = waiting_text(rule, [e for e in episodes if e["file"] and e["file"] not in plan["files"]], watched, names)
        status = f"{left} episode{'s' if left != 1 else ''} on disk (not in Sonarr: deleted through Plex)" \
            + (f"; {wait}" if wait else "")
        if not act and plan["files"]:
            status += f"; would delete {len(plan['files'])} now"
        if held:
            status += f"; {len(held)} leaving the channels first"
        return (len(plan["files"]) if act else 0), status

    @staticmethod
    def _all(arr, what, cache):
        if what not in cache:
            cache[what] = arr.call("GET", what)
        return cache[what]


def short_list(labels):
    return ", ".join(labels) if len(labels) <= 6 else ", ".join(labels[:5]) + f" and {len(labels) - 5} more"


def describe(rule):
    if rule["type"] == "watched":
        text = "delete each " + ("episode" if rule["kind"] == "show" else "movie") + " once watched by " + \
               " and ".join(u["name"] for u in rule["users"])
    elif rule["type"] == "rolling":
        text = "keep the latest season"
    elif rule["type"] == "keep":
        return "keep"
    else:
        return "delete on " + rule["deadline"]
    return text + (f", everything left by {rule['deadline']}" if rule.get("deadline") else "")
