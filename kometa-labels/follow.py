"""
Follow: catch a show's new listing in Sonarr.

When a show is relaunched (Doctor Who's 2023 "Season 1"), TheTVDB gives it
a new entry, and Sonarr, which only follows the entries it has, never
notices. Follow searches Sonarr once a week for each followed name and adds
a new listing that is really the show:

- it wasn't there when the name was first checked (nothing that already
  exists is ever added; the first check only notes what's there),
- it's the main show: titled exactly the name, or the name and a year
  ("Doctor Who (2027)"). For a show with spin-offs on (chosen per show),
  "<name>: anything" too,
- it comes from a TV network one of your copies of the show comes from
  (Doctor Who: BBC One). YouTube, podcasts and listings with no network
  never count, so fan films and audio dramas stay out.

It's added monitored with the quality profile and folder of your newest
copy of the show, and searched for. Other new listings under the name that
have a network (a spin-off, or the show on another network) are listed on
the page to add by hand.

State: follow.json in the config folder.
"""
import json
import os
import re
import threading
import time

CHECK_EVERY = 7 * 86400
DEFAULT_FOLLOWS = ["Doctor Who", "Star Trek", "NCIS"]
NOT_TV = re.compile(r"youtube|podcast|vimeo|twitch", re.I)
LOG_KEEP = 100


def main_title(title, name):
    return re.fullmatch(re.escape(name) + r"(?: \(\d{4}\))?", title.strip(), re.I) is not None


def spinoff_title(title, name):
    return title.strip().lower().startswith(name.lower() + ":")


def of_name(title, name):
    return main_title(title, name) or spinoff_title(title, name)


def real_network(network):
    return bool(network) and not NOT_TV.search(network)


def judge(found, name, mine, spinoffs, known):
    """What to do with Sonarr's search results for a followed name.
    found: lookup results; mine: library series that are this show;
    known: tvdb ids seen before. Returns (add, list_only)."""
    networks = {s.get("network") for s in mine if real_network(s.get("network"))}
    have = {s.get("tvdbId") for s in mine}
    add, other = [], []
    for s in found:
        tvdb = s.get("tvdbId")
        if not tvdb or s.get("id") or tvdb in have or tvdb in known:
            continue
        title = s.get("title") or ""
        if not of_name(title, name) or not real_network(s.get("network")):
            continue
        wanted = main_title(title, name) or (spinoffs and spinoff_title(title, name))
        (add if wanted and s.get("network") in networks else other).append(s)
    return add, other


def summary(s, name):
    return {"tvdb": s.get("tvdbId"), "title": s.get("title"), "year": s.get("year"),
            "network": s.get("network"), "first_aired": (s.get("firstAired") or "")[:10],
            "status": s.get("status"), "follow": name,
            "kind": "show" if main_title(s.get("title") or "", name) else "spin-off"}


class Follower:
    def __init__(self, config_dir, sonarr, preview=False):
        self.file = os.path.join(config_dir, "follow.json")
        self.sonarr, self.preview = sonarr, preview
        self.lock = threading.Lock()

    # -- state
    def load(self):
        try:
            with open(self.file) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data.setdefault("follows", [{"name": n, "since": None} for n in DEFAULT_FOLLOWS])
        # Spin-offs are chosen per show now (the old switch was for all)
        every = (data.pop("settings", None) or {}).get("spinoffs", False)
        for f in data["follows"]:
            f.setdefault("spinoffs", bool(every))
        data.setdefault("known", {})
        data.setdefault("added", [])
        data.setdefault("found", [])
        data.setdefault("log", [])
        data.setdefault("joins", [])
        return data

    def save(self, data):
        tmp = self.file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.file)

    def note(self, data, text):
        data["log"] = ([{"at": time.time(), "text": text}] + data["log"])[:LOG_KEEP]

    # -- settings
    def save_settings(self, settings):
        with self.lock:
            data = self.load()
            if "follows" in settings:
                names, spin, seen = [], {}, set()
                for x in settings["follows"] or []:
                    # {"name", "spinoffs"}, or just a name
                    n = x.get("name") if isinstance(x, dict) else x
                    n = re.sub(r"\s+", " ", str(n or "")).strip()
                    if n and n.lower() not in seen and len(n) <= 100:
                        seen.add(n.lower())
                        names.append(n)
                        spin[n.lower()] = bool(x.get("spinoffs")) if isinstance(x, dict) else False
                old = {f["name"].lower(): f for f in data["follows"]}
                data["follows"] = [dict(old.get(n.lower(), {"name": n, "since": None}), spinoffs=spin[n.lower()])
                                   for n in names]
                for gone in set(data["known"]) - {n.lower() for n in names}:
                    data["known"].pop(gone, None)
                data["found"] = [f for f in data["found"] if f["follow"].lower() in {n.lower() for n in names}]
            self.save(data)
        return self.view()

    # -- checking
    def due(self, now=None):
        data = self.load()
        now = now or time.time()
        return any(not f.get("since") for f in data["follows"]) or now - (data.get("last_check") or 0) >= CHECK_EVERY

    def run(self, now=None):
        with self.lock:
            return self._run(now or time.time())

    def _run(self, now):
        data = self.load()
        try:
            library = self.sonarr.call("GET", "series") or []
        except Exception as e:  # noqa: BLE001
            data["last_error"] = f"Sonarr: {type(e).__name__}: {e}"
            self.save(data)
            return {"error": data["last_error"]}
        added, errors = [], []
        for f in data["follows"]:
            name = f["name"]
            try:
                found = self.sonarr.call("GET", "series/lookup?term=" + urllib_quote(name)) or []
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {type(e).__name__}: {e}")
                continue
            known = set(data["known"].get(name.lower()) or [])
            mine = [s for s in library if of_name(s.get("title") or "", name)]
            if not f.get("since"):
                # First look: what exists now is never added
                f["since"] = now
                data["known"][name.lower()] = sorted({s["tvdbId"] for s in found if s.get("tvdbId")} | known)
                others = sum(1 for s in found if not s.get("id"))
                self.note(data, f"Following {name}: {len(mine)} in your library; {others} other "
                                f"{'listing' if others == 1 else 'listings'} noted, never to be added")
                continue
            add, other = judge(found, name, mine, f.get("spinoffs"), known)
            for s in add:
                try:
                    if not self.preview:
                        self.add(s, mine)
                    added.append(summary(s, name))
                    data["added"] = ([dict(summary(s, name), at=now, preview=self.preview)] + data["added"])[:LOG_KEEP]
                    self.note(data, ("Would add " if self.preview else "Added ") +
                              f"{s.get('title')} ({s.get('network')}): a new listing of {name}")
                    if not self.preview:
                        data["joins"].append({"tvdb": s["tvdbId"], "title": s.get("title"), "follow": name, "at": now})
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{s.get('title')}: {type(e).__name__}: {e}")
                    continue
                known.add(s["tvdbId"])
            for s in other:
                if not any(x["tvdb"] == s["tvdbId"] for x in data["found"]):
                    data["found"].append(dict(summary(s, name), at=now))
                    self.note(data, f"New under {name}, not added: {s.get('title')} ({s.get('network')})")
                known.add(s["tvdbId"])
            data["known"][name.lower()] = sorted(known)
        data["last_check"] = now
        data["last_error"] = "; ".join(errors) or None
        self.save(data)
        return {"added": added, "error": data["last_error"]}

    def add(self, s, mine):
        """Add a lookup result to Sonarr like your newest copy of the show."""
        like = max(mine, key=lambda x: x.get("year") or 0) if mine else None
        if like:
            root = os.path.dirname(like["path"].rstrip("/"))
            profile = like["qualityProfileId"]
        else:
            folders = self.sonarr.call("GET", "rootfolder") or []
            profiles = self.sonarr.call("GET", "qualityprofile") or []
            if not folders or not profiles:
                raise ValueError("Sonarr has no root folder or quality profile")
            root = folders[0]["path"]
            profile = next((p["id"] for p in profiles if p["name"] == "Any"), profiles[0]["id"])
        body = dict(s, qualityProfileId=profile, rootFolderPath=root, monitored=True, seasonFolder=True,
                    seriesType=(like or {}).get("seriesType") or s.get("seriesType") or "standard",
                    addOptions={"monitor": "all", "searchForMissingEpisodes": True})
        body.pop("id", None)
        return self.sonarr.call("POST", "series", body)

    def add_found(self, tvdb):
        """Add one of the listed (not added) titles."""
        with self.lock:
            data = self.load()
            f = next((x for x in data["found"] if x["tvdb"] == tvdb), None)
            if not f:
                raise ValueError("That title isn't in the list any more")
            found = self.sonarr.call("GET", f"series/lookup?term=tvdb:{int(tvdb)}") or []
            s = next((x for x in found if x.get("tvdbId") == tvdb), None)
            if not s:
                raise ValueError(f"Sonarr can't find {f['title']} now")
            library = self.sonarr.call("GET", "series") or []
            if not self.preview:
                self.add(s, [x for x in library if of_name(x.get("title") or "", f["follow"])])
            data["found"].remove(f)
            if not self.preview:
                data["joins"].append({"tvdb": tvdb, "title": f["title"], "follow": f["follow"], "at": time.time()})
            data["added"] = ([dict(f, at=time.time(), by_hand=True, preview=self.preview)] + data["added"])[:LOG_KEEP]
            self.note(data, f"Added {f['title']} by hand")
            self.save(data)
        return self.view()

    # -- channels: a show added here joins the channels that play the show
    # it follows, once Plex has it (app.py does the joining)
    def joins(self):
        return list(self.load()["joins"])

    def joined(self, tvdb, text=None):
        with self.lock:
            data = self.load()
            data["joins"] = [j for j in data["joins"] if j["tvdb"] != tvdb]
            if text:
                self.note(data, text)
            self.save(data)

    def dismiss(self, tvdb):
        with self.lock:
            data = self.load()
            data["found"] = [x for x in data["found"] if x["tvdb"] != tvdb]
            self.save(data)
        return self.view()

    def view(self):
        data = self.load()
        return {"follows": [{"name": f["name"], "spinoffs": bool(f.get("spinoffs"))} for f in data["follows"]],
                "waiting": [f["name"] for f in data["follows"] if not f.get("since")],
                "added": data["added"][:20], "joins": data["joins"], "found": data["found"], "log": data["log"][:30],
                "last_check": data.get("last_check"), "last_error": data.get("last_error"),
                "every_days": CHECK_EVERY // 86400, "preview": self.preview}


def urllib_quote(s):
    from urllib.parse import quote
    return quote(s)
