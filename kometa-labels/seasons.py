"""
Seasons: fetch shows a season at a time (the Cleanup page's "Downloading").

Big blocks of episodes back up the conversion queue, so instead of a whole
series a show gets one season more than its people need:

  ahead   when someone on the show's list starts a season (plays any episode
          of it, which for most people is episode 1), the next season is
          fetched. Until anyone starts, only the first season is. Gaps in the
          season they're in are fetched too.
  specials a season's holiday specials (season 0, shown after it started and
          before the next season; named for a holiday or shown Dec 15-Jan 6)
          are fetched with it: British shows file Christmas specials there.
  fill    (a switch per show) when the server is quiet, fetch the show's
          missing seasons one at a time, earliest first. Not with a delete
          rule: it would bring back what Cleanup deletes.
  upgrade (one switch for everything, on by default) Sonarr and Radarr decide
          what needs upgrading: their "cutoff unmet" lists (monitored episodes
          and movies below their quality profile's cutoff), for profiles that
          allow upgrades. This only paces their own searches: a show's season
          at a time (earliest first) or one movie at a time, taking turns
          between shows and movies, last in line. (On their own they only
          upgrade from new releases in their feeds, and "Search All" would
          queue everything at once.) To keep a show or movie as it is, change
          it in Sonarr/Radarr: unmonitor it or give it a profile without
          upgrades.

Every show Sonarr adds from now on starts like this: "ahead" on, its people
the ones who asked for it in Seerr, only its first season monitored. (Seerr's
"prevent search" is on, so Sonarr adds a requested show without searching it.)
The people can be changed on the page.

One season at a time, for the whole server: the next is only started once the
last has downloaded (or nothing more turned up) and the conversion queue has
fewer than `max_waiting` normal jobs waiting (the library scan's low-priority
ones don't count) and Sonarr has no more than `max_downloads` episodes
downloading (0: nothing). A season already in Sonarr's queue isn't searched again. First seasons of new
shows go first, then next seasons, then gaps, then fill-ins, then upgrades.

"Watched" is Plex's play history, as for Cleanup: plays through the Tunarr
channels don't count. A season that couldn't be found is tried again a week
later, then after 2, 4, 8 weeks and at most every 3 months while it keeps
turning up nothing. A search that grabbed nothing frees the slot as soon as
Sonarr's search ends. In the test copy, or switched off, it only records what it would do.
State: seasons.json in the config folder.
"""

import datetime
import glob
import json
import os
import threading
import time
import urllib.request

DAY = 86400
DEFAULTS = {"on": True, "upgrade": True, "max_waiting": 10, "max_downloads": 0}
LIMITS = {"max_waiting": (0, 200), "max_downloads": (0, 500)}
RETRY = 7 * DAY         # a season that couldn't be (fully) found: try again after a week,
MAX_RETRY = 90 * DAY    # then 2, 4, 8 weeks... at most every 3 months
SETTLE = 1800           # after a search, nothing grabbed for 30 minutes: done
GIVE_UP = DAY           # still downloading after a day: let the next one start
ACTIVE = {"downloading", "queued", "delay"}
LOG_KEEP = 300
PRIORITY = {"first": 0, "next": 1, "gap": 2, "fill": 3, "upgrade": 4}


def tried_key(kind, season):
    """tried/misses key: upgrades of a season are tracked apart from fetching it."""
    return f"u{season}" if kind == "upgrade" else str(season)


# ------------------------------------------------------- the decisions ----

def _aired(e, now):
    d = e.get("airDateUtc")
    if not d:
        return False
    return datetime.datetime.fromisoformat(d.replace("Z", "+00:00")).timestamp() <= now


HOLIDAY_WORDS = ("christmas", "xmas", "holiday", "new year", "hogmanay", "halloween", "easter")


def is_holiday_special(e):
    """A special named for a holiday, or shown over Christmas and New Year."""
    if any(w in (e.get("title") or "").lower() for w in HOLIDAY_WORDS):
        return True
    d = (e.get("airDate") or (e.get("airDateUtc") or "")[:10])
    return len(d) == 10 and (d[5:7] == "12" and d[8:] >= "15" or d[5:7] == "01" and d[8:] <= "06")


def season_table(episodes, now):
    """{season: {aired, have, monitored, missing, missing_monitored, ids,
    extra, extra_monitored}} from Sonarr's episode list, regular seasons only.
    extra: the holiday specials (season 0) shown after the season started and
    before the next one, missing a file: British shows file Christmas
    specials there."""
    out = {}
    for e in episodes:
        s = e["seasonNumber"]
        if s < 1:
            continue
        t = out.setdefault(s, {"aired": 0, "have": 0, "monitored": False, "missing": [],
                               "missing_monitored": [], "ids": []})
        t["ids"].append(e["id"])
        t["monitored"] = t["monitored"] or bool(e.get("monitored"))
        if e.get("hasFile"):
            t["have"] += 1
        if _aired(e, now):
            t["aired"] += 1
            if not e.get("hasFile"):
                t["missing"].append(e["id"])
                if e.get("monitored"):
                    t["missing_monitored"].append(e["id"])
    starts = sorted((min((e.get("airDateUtc") or "9999") for e in episodes if e["seasonNumber"] == s), s) for s in out)
    for t in out.values():
        t["extra"], t["extra_monitored"], t["extra_numbers"] = [], [], {}
    for e in episodes:
        if e["seasonNumber"] != 0 or e.get("hasFile") or not _aired(e, now) or not is_holiday_special(e):
            continue
        before = [s for start, s in starts if start <= e["airDateUtc"]]
        if before:
            t = out[before[-1]]
            t["extra"].append(e["id"])
            t["extra_numbers"][e["id"]] = e["episodeNumber"]
            if e.get("monitored"):
                t["extra_monitored"].append(e["id"])
    return out


def furthest(watched):
    """The highest season someone has played an episode of, or None.
    watched: {(season, episode): viewedAt}."""
    seasons = [s for (s, _e) in watched if s and s >= 1]
    return max(seasons) if seasons else None


def retry_after(misses):
    """How long to wait before trying a season again after `misses` fruitless tries."""
    return min(RETRY * 2 ** max(misses - 1, 0), MAX_RETRY)


def plan_show(cfg, table, watched, tried, cleanup_type, now, misses=None):
    """What this show would like fetched, best first:
    [{season, kind, why, monitor, missing}]. watched: {person name: {(s, e): ts}}.

    Downloading only looks for what's monitored and missing. Unmonitored
    means someone decided it isn't wanted (Cleanup unmonitors what it deletes),
    so it's left alone. The one exception is a season nothing was ever kept of
    (no file, nothing monitored) that a rule here asks for: "a season ahead"
    past the last season kept, or "fill in" on a show without a delete rule.
    That whole season is turned on (monitor) and then searched."""
    aired = sorted(s for s, t in table.items() if t["aired"])
    if not aired:
        return []
    deleting = cleanup_type not in (None, "keep")
    last_kept = max((s for s in aired if table[s]["monitored"] or table[s]["have"]), default=0)
    seen = {e for w in watched.values() for (s0, e) in w if s0 == 0}
    want = {}

    def untouched(season):
        return not table[season]["monitored"] and not table[season]["have"]

    def add(season, kind, why, turn_on=False):
        if season not in table or not table[season]["aired"]:
            return
        t = table[season]
        turn_on = turn_on and untouched(season)
        missing = t["missing"] if turn_on else t["missing_monitored"]
        if turn_on:
            extra = t["extra"]
        elif deleting:
            extra = t["extra_monitored"]
        else:   # a holiday special of a season being watched that nobody has seen yet
            extra = [i for i in t["extra"] if i in t["extra_monitored"] or t["extra_numbers"][i] not in seen]
        if not missing and not extra:
            return
        if season in want and PRIORITY[want[season]["kind"]] <= PRIORITY[kind]:
            return
        want[season] = {"season": season, "kind": kind, "why": why, "monitor": turn_on,
                        "missing": len(missing) + len(extra), "specials": list(extra), "episodes": bool(missing)}

    if cfg.get("ahead"):
        started = {name: furthest(w) for name, w in watched.items()}
        started = {n: s for n, s in started.items() if s}
        if not started and not any(table[s]["have"] for s in aired):
            # a new show: the season Sonarr was told to start with, else the first
            mon = [s for s in aired if table[s]["monitored"]]
            if mon or not deleting:
                first = mon[0] if mon else aired[0]
                add(first, "first", f"season {first}: nobody has started yet", True)
        for name, s in sorted(started.items(), key=lambda x: -x[1]):
            add(s + 1, "next", f"{name} started season {s}", s + 1 > last_kept)
            add(s, "gap", f"{name} is in season {s}")
    if cfg.get("fill") and not deleting:
        for s in aired:
            add(s, "fill", f"filling in season {s}", True)
    for s in aired:     # anything else monitored and missing
        if table[s]["missing_monitored"] or table[s]["extra_monitored"]:
            add(s, "fill", f"season {s} is monitored but missing episodes")
    misses = misses or {}
    out = [w for w in want.values()
           if now - tried.get(str(w["season"]), 0) >= retry_after(misses.get(str(w["season"]), 1))]
    return sorted(out, key=lambda w: (PRIORITY[w["kind"]], w["season"]))


def plan_upgrades(cutoff, series, upgradable, tried, misses, turns, now):
    """Upgrade wishes from Sonarr's cutoff-unmet records: one per show (its
    earliest season with any, specials last), the show whose turn it is
    (least recently upgraded) first. series: {series id: Sonarr series};
    upgradable: profile ids that allow upgrades; tried/misses: per tvdb id."""
    groups = {}
    for r in cutoff:
        s = series.get(r.get("seriesId"))
        if not s or not s.get("monitored") or not r.get("monitored", True) or s.get("qualityProfileId") not in upgradable:
            continue
        groups.setdefault((s["id"], r["seasonNumber"]), []).append(r["id"])
    out = []
    for (sid, season), ids in groups.items():
        s = series[sid]
        tvdb = str(s.get("tvdbId") or "")
        key = tried_key("upgrade", season)
        if now - (tried.get(tvdb) or {}).get(key, 0) < retry_after((misses.get(tvdb) or {}).get(key, 1)):
            continue
        name = "the specials" if season == 0 else f"season {season}"
        out.append({"season": season, "kind": "upgrade", "why": f"better copies of {name}", "monitor": False,
                    "missing": len(ids), "specials": [], "episodes": False, "upgrade": sorted(ids),
                    "tvdb": tvdb, "title": s["title"], "series_id": sid, "turn": turns.get(tvdb, 0)})
    first = {}
    for w in sorted(out, key=lambda w: w["season"] or 10 ** 6):
        first.setdefault(w["tvdb"], w)
    return sorted(first.values(), key=lambda w: (w["turn"], w["title"].lower()))


def movie_key(tmdb):
    """tried/misses/upgraded key of a movie (shows use their tvdb id)."""
    return f"tmdb:{tmdb}"


def plan_movie_upgrades(cutoff, upgradable, tried, misses, turns, now):
    """Upgrade wishes from Radarr's cutoff-unmet movies (monitored, a profile
    that allows upgrades, not tried too recently), whose turn it is first."""
    out = []
    for m in cutoff:
        if not m.get("monitored") or not m.get("hasFile") or m.get("qualityProfileId") not in upgradable:
            continue
        key = movie_key(m.get("tmdbId"))
        if now - (tried.get(key) or {}).get("u", 0) < retry_after((misses.get(key) or {}).get("u", 1)):
            continue
        out.append({"season": None, "kind": "upgrade", "app": "radarr", "why": "a better copy of the movie",
                    "monitor": False, "missing": 1, "specials": [], "episodes": False, "movie_id": m["id"],
                    "tvdb": key, "title": m["title"], "turn": turns.get(key, 0)})
    return sorted(out, key=lambda w: (w["turn"], w["title"].lower()))


def label(cur):
    """What an in-flight fetch or upgrade is, for the page: "Season 2", "The movie"."""
    if cur.get("app") == "radarr":
        return "The movie"
    return "Specials" if cur["season"] == 0 else f"Season {cur['season']}"


def first_monitoring(table, now, asked=()):
    """For a newly added show: the one season to keep monitored, the first
    season asked for in Seerr that has aired (else the first monitored one),
    or None to leave it as it is."""
    aired = sorted(s for s, t in table.items() if t["aired"])
    if not aired:
        return None
    for pick in ([s for s in aired if s in set(asked)], [s for s in aired if table[s]["monitored"]], aired):
        if pick:
            return pick[0]


def seasons_text(table):
    """"1-3, 5" for the seasons that are complete on disk."""
    have = [s for s, t in sorted(table.items()) if t["aired"] and not t["missing"]]
    runs, start = [], None
    for i, s in enumerate(have):
        if start is None:
            start = s
        if i + 1 == len(have) or have[i + 1] != s + 1:
            runs.append(str(start) if start == s else f"{start}-{s}")
            start = None
    return ", ".join(runs)


# ----------------------------------------------------------- the manager ----

class Manager:
    def __init__(self, config_dir, cleanup_mgr, sonarr, queue_dir, seerr_url, seerr_config, preview=False):
        self.file = os.path.join(config_dir, "seasons.json")
        self.cleanup, self.sonarr, self.queue_dir = cleanup_mgr, sonarr, queue_dir
        self.radarr = (getattr(cleanup_mgr, "arr", None) or {}).get("movie")    # movie upgrades
        self.seerr_url, self.seerr_config, self.preview = (seerr_url or "").rstrip("/"), seerr_config, preview
        self.lock = threading.Lock()
        self.running = threading.Lock()
        self._req = {"at": 0, "data": {}, "seasons": {}}
        self._queue = None      # Sonarr's queue, read once a pass
        self._mqueue = None     # Radarr's

    # -- state
    def load(self):
        try:
            with open(self.file) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data["settings"] = {**DEFAULTS, **data.get("settings", {})}
        data.setdefault("since", time.time())   # shows Sonarr adds after this start staggered
        data.setdefault("shows", {})            # tvdb id -> {title, ahead, fill, people, set_at, status}
        data.setdefault("upgraded", {})         # tvdb id (or "tmdb:<id>" for a movie) -> when its last upgrade search started
        data.setdefault("tried", {})            # tvdb id -> {season (or "u<season>" for upgrades): when}; "tmdb:<id>" -> {"u": when}
        data.setdefault("misses", {})           # tvdb id -> {season: fruitless tries in a row}
        data.setdefault("inflight", None)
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
        if not os.path.exists(self.file):
            with self.lock:
                self.save(data)
        return {"settings": data["settings"], "limits": LIMITS, "preview": self.preview,
                "shows": data["shows"], "inflight": data["inflight"], "gate": data.get("gate"),
                "log": data["log"][-80:][::-1], "last_run": data.get("last_run"),
                "last_error": data.get("last_error")}

    def save_settings(self, new):
        with self.lock:
            data = self.load()
            s = dict(data["settings"])
            if "on" in new:
                s["on"] = bool(new["on"])
            if "upgrade" in new:
                s["upgrade"] = bool(new["upgrade"])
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

    def set_show(self, tvdb, title, ahead, fill, people):
        tvdb = str(tvdb or "")
        if not tvdb.isdigit():
            raise ValueError("That show has no TVDB id, so Sonarr can't be matched")
        names = self.cleanup.accounts()
        chosen = [{"id": str(p), "name": names[str(p)]} for p in people or [] if str(p) in names]
        with self.lock:
            data = self.load()
            old = data["shows"].get(tvdb, {})
            data["shows"][tvdb] = {**old, "title": title or old.get("title") or tvdb, "ahead": bool(ahead),
                                   "fill": bool(fill), "people": chosen, "set_at": time.time()}
            self.save(data)
        return self.view()

    def forget_shows(self, tvdbs):
        """Shows deleted for good (Cleanup finished them, or Sonarr no longer has
        them): drop their settings so nothing fetches them again."""
        tvdbs = {str(t) for t in tvdbs if t}
        if not tvdbs:
            return
        with self.lock:
            data = self.load()
            for t in tvdbs:
                cfg = data["shows"].pop(t, None)
                for k in ("tried", "misses", "upgraded"):
                    data[k].pop(t, None)
                if cfg:
                    data["log"].append({"at": time.time(), "title": cfg.get("title") or t,
                                        "text": "Deleted: its season settings were removed", "done": True})
            if data["inflight"] and data["inflight"]["tvdb"] in tvdbs:
                data["inflight"] = None
            self.save(data)

    def shows_list(self):
        """Every show in Sonarr, for the Seasons page: what's on disk, who
        asked for it, and its settings here."""
        data = self.load()
        try:
            asked = self.requesters()
        except (OSError, ValueError):
            asked = {}
        plex = self._plex_shows()
        rules = self.cleanup.load()["rules"]
        low = {}
        all_series = self.sonarr.call("GET", "series") or []
        try:
            for r in self.cutoff_unmet({s["id"]: s for s in all_series}):
                low[r["seriesId"]] = low.get(r["seriesId"], 0) + 1
        except Exception:  # noqa: BLE001 - only a count on the page
            pass
        out = []
        for s in all_series:
            tvdb = str(s.get("tvdbId") or "")
            if not tvdb:
                continue
            table = {}
            numbers = [x["seasonNumber"] for x in s.get("seasons") or [] if (x.get("statistics") or {}).get("totalEpisodeCount")]
            last = max(numbers, default=0)
            for x in s.get("seasons") or []:
                n, st = x["seasonNumber"], x.get("statistics") or {}
                # Sonarr only dates monitored seasons: any season before the last has aired
                aired = st.get("previousAiring") or (st.get("totalEpisodeCount") and (n < last or s.get("status") == "ended"))
                if n < 1 or not aired:
                    continue
                need = st.get("episodeCount", 0) if x.get("monitored") else st.get("totalEpisodeCount", 0)
                have = st.get("episodeFileCount", 0)
                table[n] = {"aired": max(need, have, 1), "have": have, "missing": [1] if have < need or not have else []}
            cfg = data["shows"].get(tvdb, {})
            rule = rules.get(plex.get(tvdb)) or {}
            out.append({"tvdb": tvdb, "title": s["title"], "year": s.get("year"), "ended": s.get("status") == "ended",
                        "seasons": len(table), "complete": seasons_text(table),
                        "incomplete": sorted(n for n, t in table.items() if t["missing"]),
                        "requested_by": asked.get(tvdb, []), "people": cfg.get("people"),
                        "ahead": bool(cfg.get("ahead")), "fill": bool(cfg.get("fill")), "status": cfg.get("status"),
                        "low_quality": low.get(s["id"], 0),
                        "rule": rule.get("type"), "added": _ts(s.get("added"))})
        return {"shows": sorted(out, key=lambda x: x["title"].lower())}

    # -- outside
    def requesters(self):
        """{tvdb id: [{id, name}]}: who asked for each show in Seerr, as Plex accounts."""
        return self._seerr()[0]

    def asked_seasons(self):
        """{tvdb id: [season numbers asked for in Seerr]}."""
        return self._seerr()[1]

    def _seerr(self):
        if time.time() - self._req["at"] < 600:
            return self._req["data"], self._req["seasons"]
        try:
            with open(os.path.join(self.seerr_config, "settings.json")) as f:
                key = json.load(f)["main"]["apiKey"]
        except (OSError, ValueError, KeyError):
            return {}, {}
        accounts = {v.lower(): k for k, v in self.cleanup.accounts().items()}
        out, asked, skip = {}, {}, 0
        while self.seerr_url:
            req = urllib.request.Request(f"{self.seerr_url}/api/v1/request?take=100&skip={skip}&filter=all&sort=added",
                                         headers={"X-Api-Key": key})
            with urllib.request.urlopen(req, timeout=60) as r:
                page = json.load(r)
            for q in page.get("results") or []:
                tvdb = (q.get("media") or {}).get("tvdbId")
                who = (q.get("requestedBy") or {}).get("plexUsername") or ""
                acct = accounts.get(who.lower())
                if q.get("type") == "tv" and tvdb:
                    asked.setdefault(str(tvdb), set()).update(x["seasonNumber"] for x in q.get("seasons") or [])
                if q.get("type") == "tv" and tvdb and acct:
                    people = out.setdefault(str(tvdb), [])
                    if all(p["id"] != acct for p in people):
                        people.append({"id": acct, "name": self.cleanup.accounts()[acct]})
            skip += 100
            if skip >= (page.get("pageInfo") or {}).get("results", 0):
                break
        asked = {k: sorted(v) for k, v in asked.items()}
        self._req.update(at=time.time(), data=out, seasons=asked)
        return out, asked

    def waiting_jobs(self):
        """Normal-priority conversion jobs waiting (the library scan's don't count)."""
        n = 0
        for path in glob.glob(os.path.join(self.queue_dir, "pending", "*.json")):
            try:
                with open(path) as f:
                    if json.load(f).get("priority") != "low":
                        n += 1
            except (OSError, ValueError):
                continue
        return n

    def downloading(self):
        """Sonarr's queue items still downloading (each one episode)."""
        if self._queue is None:
            recs = (self.sonarr.call("GET", "queue?pageSize=1000&includeEpisode=true") or {}).get("records") or []
            self._queue = [r for r in recs if (r.get("status") or "").lower() in ACTIVE]
        return self._queue

    def episodes(self, series_id):
        return self.sonarr.call("GET", f"episode?seriesId={series_id}") or []

    def upgradable_profiles(self):
        return {p["id"] for p in self.sonarr.call("GET", "qualityprofile") or [] if p.get("upgradeAllowed")}

    def cutoff_unmet(self, series_by_id):
        """Sonarr's cutoff-unmet episodes it would upgrade: monitored episodes of
        monitored shows whose profile allows upgrades."""
        ok = self.upgradable_profiles()
        recs = (self.sonarr.call("GET", "wanted/cutoff?pageSize=100000&monitored=true") or {}).get("records") or []
        return [r for r in recs if (s := series_by_id.get(r.get("seriesId"))) and s.get("monitored")
                and r.get("monitored", True) and s.get("qualityProfileId") in ok]

    def still_low(self, series_id, ids):
        """Which of these episodes are still below the cutoff."""
        eps = self.sonarr.call("GET", f"episode?seriesId={series_id}&includeEpisodeFile=true") or []
        want = set(ids)
        return [e["id"] for e in eps if e["id"] in want and e.get("hasFile")
                and (e.get("episodeFile") or {}).get("qualityCutoffNotMet")]

    def movies_downloading(self):
        """Radarr's queue items still downloading."""
        if not self.radarr:
            return []
        if self._mqueue is None:
            recs = (self.radarr.call("GET", "queue?pageSize=1000") or {}).get("records") or []
            self._mqueue = [r for r in recs if (r.get("status") or "").lower() in ACTIVE]
        return self._mqueue

    def movie_cutoff_unmet(self):
        """Radarr's monitored movies below their profile's cutoff, and the
        profiles that allow upgrades."""
        if not self.radarr:
            return [], set()
        ok = {p["id"] for p in self.radarr.call("GET", "qualityprofile") or [] if p.get("upgradeAllowed")}
        recs = (self.radarr.call("GET", "wanted/cutoff?pageSize=100000&monitored=true") or {}).get("records") or []
        return recs, ok

    def movie_still_low(self, movie_id):
        try:
            m = self.radarr.call("GET", f"movie/{movie_id}") or {}
        except Exception:  # noqa: BLE001 - deleted meanwhile: nothing left to upgrade
            return False
        return bool(m.get("hasFile") and (m.get("movieFile") or {}).get("qualityCutoffNotMet"))

    def monitor(self, series_id, seasons, on, new_items=None):
        s = self.sonarr.call("GET", f"series/{series_id}")
        for x in s["seasons"]:
            if x["seasonNumber"] in seasons:
                x["monitored"] = on
        if new_items:
            s["monitorNewItems"] = new_items
        self.sonarr.call("PUT", f"series/{series_id}", s)
        ids = [e["id"] for e in self.episodes(series_id) if e["seasonNumber"] in seasons]
        if ids:
            self.sonarr.call("PUT", "episode/monitor", {"episodeIds": ids, "monitored": on})

    # -- one pass
    def run(self, now=None):
        if not self.running.acquire(blocking=False):
            raise ValueError("Seasons is already running")
        try:
            return self._run(now or time.time())
        finally:
            self.running.release()

    def _run(self, now):
        self._queue = self._mqueue = None
        data = self.load()
        act = data["settings"]["on"] and not self.preview
        log = []

        def say(title, text):
            if not act and any(x["title"] == title and x["text"] == text for x in data["log"][-100:]):
                return
            log.append({"at": now, "title": title, "text": text, "done": act})

        error, started = None, None
        try:
            series = {str(s["tvdbId"]): s for s in self.sonarr.call("GET", "series") or [] if s.get("tvdbId")}
            self._register(data, series, now, act, say)
            self._check_inflight(data, series, now, act, say)
            wanted = self._plan(data, series, now)
            data["gate"] = self._gate(data)
            if not wanted and not data["inflight"] and not data["gate"] and data["settings"]["upgrade"]:
                by_id = {s["id"]: s for s in series.values()}
                wanted = plan_upgrades(self.cutoff_unmet(by_id), by_id, self.upgradable_profiles(),
                                       data["tried"], data["misses"], data["upgraded"], now)
                recs, ok = self.movie_cutoff_unmet()
                wanted = sorted(wanted + plan_movie_upgrades(recs, ok, data["tried"], data["misses"],
                                                             data["upgraded"], now),
                                key=lambda w: (w["turn"], w["title"].lower()))
            if wanted and not data["inflight"] and not data["gate"]:
                started = self._start(data, series, wanted[0], now, act, say)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
        with self.lock:
            fresh = self.load()
            for tvdb, cfg in data["shows"].items():      # keep edits made on the page meanwhile
                if tvdb not in fresh["shows"] or fresh["shows"][tvdb].get("set_at") == cfg.get("set_at"):
                    fresh["shows"][tvdb] = cfg
                else:
                    fresh["shows"][tvdb]["status"] = cfg.get("status")
            for k in ("tried", "misses", "inflight", "gate", "since", "upgraded"):
                fresh[k] = data[k] if k in data else fresh.get(k)
            fresh["log"] += log
            fresh["last_run"], fresh["last_error"] = now, error
            self.save(fresh)
        if act and data.get("gone"):
            self.forget_shows(data["gone"])
        return {"started": started, "error": error}

    def _register(self, data, series, now, act, say):
        """Shows Sonarr added since this started: stagger them."""
        new = [s for tvdb, s in series.items() if tvdb not in data["shows"]
               and _ts(s.get("added")) > data["since"]]
        if not new:
            return
        self._req["at"] = 0           # a show just requested: read Seerr afresh
        asked, asked_seasons = self._seerr()
        for s in new:
            tvdb = str(s["tvdbId"])
            table = season_table(self.episodes(s["id"]), now)
            keep = first_monitoring(table, now, asked_seasons.get(tvdb, ()))
            people = asked.get(tvdb, [])
            data["shows"][tvdb] = {"title": s["title"], "ahead": True, "fill": False, "people": people,
                                   "set_at": now, "added": True}
            queued = {(r.get("episode") or {}).get("seasonNumber") for r in self.downloading() if r.get("seriesId") == s["id"]}
            # Only seasons with nothing on disk and nothing downloading wait their turn
            others = [n for n, t in table.items() if n != keep and t["monitored"] and not t["have"] and n not in queued]
            latest = max((n for n, t in table.items() if t["aired"]), default=None)
            who = ", ".join(p["name"] for p in people) or "nobody yet (Seerr didn't say)"
            if keep is None or not others:
                say(s["title"], f"New show: a season ahead of {who}")
                continue
            if act:
                self.monitor(s["id"], set(others), False, new_items="none")
            many = len(others) > 1
            say(s["title"], f"New show: season{'s' if many else ''} {', '.join(map(str, sorted(others)))} "
                            f"wait{'' if many else 's'} {'their' if many else 'its'} turn; a season ahead of {who}")

    def _check_inflight(self, data, series, now, act, say):
        cur = data["inflight"]
        if not cur:
            return
        upgrade = cur.get("kind") == "upgrade"
        if cur.get("app") == "radarr":
            if not self.radarr:
                data["inflight"] = None
                return
            missing = [cur["movie_id"]] if self.movie_still_low(cur["movie_id"]) else []
            busy = any(r.get("movieId") == cur["movie_id"] for r in self.movies_downloading())
            searched = self._searches_done(cur.get("commands") or [], self.radarr)
        else:
            s = series.get(cur["tvdb"])
            if not s:
                data["inflight"] = None
                return
            if upgrade:
                missing = self.still_low(s["id"], cur.get("upgrade", []))
            else:
                t = season_table(self.episodes(s["id"]), now).get(cur["season"], {})
                missing = (t.get("missing_monitored") or []) + [i for i in t.get("extra_monitored") or [] if i in cur.get("specials", [])]
            busy = any(r.get("seriesId") == s["id"] for r in self.downloading())
            searched = self._searches_done(cur.get("commands") or [])
        label = globals()["label"](cur)
        none_found = (f"{label}: no better copies found" if upgrade else f"{label}: nothing found")
        some_left = (f"{label}: {cur.get('missing', 0) - len(missing)} upgraded, "
                     f"{len(missing)} without a better copy" if upgrade
                     else f"{label}: {len(missing)} episode(s) not found")
        done = None
        if not missing:
            done = f"{label}: " + (("upgraded" if cur.get("app") == "radarr" else "all upgraded") if upgrade else "downloaded")
        elif not busy and searched and now - cur["started"] > 120:
            done = none_found if len(missing) >= cur.get("missing", 0) else some_left
        elif now - cur["started"] > GIVE_UP:
            done = (f"{label}: still not all here after a day ({len(missing)} "
                    f"{'not upgraded' if upgrade else 'missing'}); moving on")
        elif not busy and now - cur["started"] > SETTLE:
            done = none_found if len(missing) >= cur.get("missing", 0) else some_left
        if done:
            key = "u" if cur.get("app") == "radarr" else tried_key(cur.get("kind"), cur["season"])
            miss = data["misses"].setdefault(cur["tvdb"], {})
            if missing:
                data["tried"].setdefault(cur["tvdb"], {})[key] = now
                miss[key] = miss.get(key, 0) + 1 if len(missing) >= cur.get("missing", 0) else 1
                days = round(retry_after(miss[key]) / DAY)
                done += f"; trying again in {days} days"
            else:
                miss.pop(key, None)
                # finished: not again right away, even if something still looks
                # missing (a guard against fetching the same season in a loop)
                data["tried"].setdefault(cur["tvdb"], {})[key] = now
            say(cur["title"], done)
            data["inflight"] = None

    def _plan(self, data, series, now):
        """Every show's wish list (best first, across shows), and its status line."""
        hist, skip, gone = {}, None, []
        cleanup_rules = self.cleanup.load()["rules"]
        plex_shows = self._plex_shows()
        out = []
        for tvdb, cfg in data["shows"].items():
            if not (cfg.get("ahead") or cfg.get("fill")):
                cfg["status"] = None
                continue
            s = series.get(tvdb)
            if not s:
                if series:                  # Sonarr answered: the show was deleted there
                    gone.append(tvdb)
                else:
                    cfg["status"] = "Not in Sonarr"
                continue
            table = season_table(self.episodes(s["id"]), now)
            queued = {(r.get("episode") or {}).get("seasonNumber") for r in self.downloading() if r.get("seriesId") == s["id"]}
            plex_key = plex_shows.get(tvdb)
            watched = {}
            if cfg.get("ahead") and plex_key:
                if skip is None:
                    skip = self.cleanup.tunarr_devices()
                for p in cfg.get("people") or []:
                    if p["id"] not in hist:
                        hist[p["id"]] = self.cleanup.history(p["id"], skip)[0]
                    watched[p["name"]] = hist[p["id"]].get(plex_key, {})
            rule = cleanup_rules.get(plex_key) if plex_key else None
            wish = plan_show(cfg, table, watched, data["tried"].get(tvdb, {}), (rule or {}).get("type"), now,
                             data["misses"].get(tvdb, {}))
            downloading = sorted(w["season"] for w in wish if w["season"] in queued)
            wish = [w for w in wish if w["season"] not in queued]
            cfg["status"] = self._status(cfg, table, watched, wish, data["inflight"], tvdb, downloading)
            for w in wish:
                out.append({**w, "tvdb": tvdb, "title": cfg["title"], "series_id": s["id"],
                            "latest": max((n for n, t in table.items() if t["aired"]), default=0)})
        data["gone"] = gone
        return sorted(out, key=lambda w: (PRIORITY[w["kind"]], w["title"].lower(), w["season"]))

    def _status(self, cfg, table, watched, wish, inflight, tvdb, downloading=()):
        have = seasons_text(table)
        aired = len([1 for t in table.values() if t["aired"]])
        bits = [f"Has season{'s' if '-' in have or ',' in have else ''} {have} of {aired}" if have else f"No full season yet of {aired}"]
        where = [f"{n} in season {furthest(w)}" for n, w in watched.items() if furthest(w)]
        if where:
            bits.append(", ".join(where).replace(" in season", " is in season", 1) if len(where) == 1 else ", ".join(where))
        if downloading:
            bits.append(f"Season {', '.join(map(str, downloading))} downloading in Sonarr")
        if inflight and inflight["tvdb"] == tvdb:
            bits.append(f"{'Upgrading' if inflight.get('kind') == 'upgrade' else 'Fetching'} season {inflight['season']} now")
        elif wish:
            w = wish[0]
            what = (f"season {w['season']}" if w["episodes"] else
                    f"season {w['season']}'s holiday special{'s' if len(w['specials']) > 1 else ''}")
            if w["episodes"] and w["specials"]:
                what += " and its holiday special" + ("s" if len(w["specials"]) > 1 else "")
            bits.append(f"Next: {what} when the server is free")
        return ". ".join(bits)

    def _gate(self, data):
        """Why nothing can start now, or None."""
        if data["inflight"]:
            cur = data["inflight"]
            what = cur["title"] if cur.get("app") == "radarr" else f"{cur['title']} season {cur['season']}"
            return f"Waiting for {what} to download"
        n = self.waiting_jobs()
        if n >= data["settings"]["max_waiting"]:
            return f"Waiting: {n} conversions in the queue (starts below {data['settings']['max_waiting']})"
        d = self.downloading() + self.movies_downloading()
        if len(d) > data["settings"]["max_downloads"]:
            return (f"Waiting: Sonarr/Radarr are downloading {len(d)} item(s)"
                    + (f" (starts at {data['settings']['max_downloads']} or fewer)" if data["settings"]["max_downloads"] else ""))
        return None

    def _start(self, data, series, w, now, act, say):
        if w.get("app") == "radarr":
            say(w["title"], f"{'Searching' if act else 'Would search'} for {w['why']} (below the quality cutoff)")
            if not act:
                return None
            data["upgraded"][w["tvdb"]] = now
            c = self.radarr.call("POST", "command", {"name": "MoviesSearch", "movieIds": [w["movie_id"]]})
            data["inflight"] = {"tvdb": w["tvdb"], "title": w["title"], "season": None, "started": now,
                                "missing": 1, "why": w["why"], "specials": [], "kind": "upgrade", "app": "radarr",
                                "movie_id": w["movie_id"], "commands": [c["id"]] if c and c.get("id") else []}
            return data["inflight"]
        if w["kind"] == "upgrade":
            verb = "Searching" if act else "Would search"
            say(w["title"], f"{verb} for {w['why']} ({w['missing']} episode(s) below the quality cutoff)")
            if not act:
                return None
            data["upgraded"][w["tvdb"]] = now
            c = self.sonarr.call("POST", "command", {"name": "EpisodeSearch", "episodeIds": w["upgrade"]})
            data["inflight"] = {"tvdb": w["tvdb"], "title": w["title"], "season": w["season"], "started": now,
                                "missing": w["missing"], "why": w["why"], "specials": [], "kind": "upgrade",
                                "upgrade": w["upgrade"], "commands": [c["id"]] if c and c.get("id") else []}
            return data["inflight"]
        verb = "Fetching" if act else "Would fetch"
        sp = f", with {len(w['specials'])} holiday special(s)" if w["specials"] else ""
        say(w["title"], f"{verb} season {w['season']} ({w['missing']} episode(s){sp}): {w['why']}")
        if not act:
            return None
        if w["monitor"]:
            seasons = {w["season"]}
            latest = w["season"] >= w["latest"]
            if latest:       # caught up: upcoming seasons too, and new ones as they're announced
                seasons |= {n["seasonNumber"] for n in series[w["tvdb"]]["seasons"] if n["seasonNumber"] > w["season"]}
            self.monitor(w["series_id"], seasons, True, new_items="all" if latest else None)
        commands = []
        if w["episodes"]:
            commands.append(self.sonarr.call("POST", "command", {"name": "SeasonSearch", "seriesId": w["series_id"],
                                                                 "seasonNumber": w["season"]}))
        if w["specials"]:       # its holiday specials, filed under Specials
            self.sonarr.call("PUT", "episode/monitor", {"episodeIds": w["specials"], "monitored": True})
            commands.append(self.sonarr.call("POST", "command", {"name": "EpisodeSearch", "episodeIds": w["specials"]}))
        data["inflight"] = {"tvdb": w["tvdb"], "title": w["title"], "season": w["season"], "started": now,
                            "missing": w["missing"], "why": w["why"], "specials": w["specials"],
                            "commands": [c["id"] for c in commands if c and c.get("id")]}
        return data["inflight"]

    def _searches_done(self, ids, arr=None):
        """Have Sonarr's (or arr's) searches finished (whatever they found)?"""
        if not ids:
            return False
        for i in ids:
            try:
                c = (arr or self.sonarr).call("GET", f"command/{i}") or {}
            except Exception:  # noqa: BLE001 - Sonarr forgets old commands: treat as finished
                continue
            if c.get("status") in ("queued", "started"):
                return False
        return True

    def _plex_shows(self):
        """{tvdb id: Plex rating key} for the TV library."""
        secs = self.cleanup.sections()
        out = {}
        if "show" in secs:
            for m in self.cleanup.plex(f"/library/sections/{secs['show']}/all?type=2&includeGuids=1").get("Metadata") or []:
                for g in m.get("Guid") or []:
                    if g["id"].startswith("tvdb://"):
                        out[g["id"][7:]] = m["ratingKey"]
        return out


def _ts(iso):
    if not iso:
        return 0
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0
