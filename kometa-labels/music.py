"""
Music: new artists picked from what you play in Plexamp, and albums added one
at a time (the Downloads page).

New artists (once a week): the artists you played most in the last year and
the ones whose tracks you rated 4-5 stars are the starting points, keeping to
one genre (setting, default country: an artist's top three genres in Lidarr
must include it, for your artists and for the suggestions). For each,
ListenBrainz's "similar artists" data (free, no account, MusicBrainz ids like
Lidarr's) suggests others; an artist suggested by several of yours, or close
to the ones you play most, ranks first. The best few not already in Lidarr
are added with only their latest album monitored, plus anything they release
from now on. Each addition is listed with the artists it came from; one you
remove from Lidarr is never suggested again.

Discover Mix (a Plexamp playlist, rebuilt nightly): about half songs you rated
4-5 stars, the rest songs you've never played by your favourite artists and
artists like them already in the library, and popular songs from albums added
in the last 60 days; one copy of each song, new ones spread among the liked,
no Christmas music.

Albums: Lidarr's album search. Adding one adds its artist with nothing else
monitored (no back catalogue, no new releases), so you get just that album.
"""

import json
import datetime
import math
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DAY = 86400
DEFAULTS = {"on": True, "per_week": 5, "genre": "country",
            "mix_on": True, "mix_name": "Discover Mix", "mix_size": 100}
LOOKUPS = 100                 # suggestions checked for genre per pass
LIMITS = {"per_week": (0, 25), "mix_size": (20, 500)}
MIX_SHARES = (0.5, 0.3, 0.2)  # liked, unheard by similar artists, new albums
NEW_ALBUM_DAYS = 60
CHRISTMAS = re.compile(r"christmas|xmas|holiday|santa|jingle|noel|sleigh|rudolph|mistletoe|navidad|"
                       r"silent night|winter wonderland|let it snow|frosty|feliz", re.I)
SEEDS = 30                    # your artists used as starting points
SIMILAR = 30                  # suggestions read per starting point
HISTORY_DAYS = 365
LB = ("https://labs.api.listenbrainz.org/similar-artists/json?artist_mbids={}"
      "&algorithm=session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30")
ALBUM_TYPES = {"Album"}       # what the "Albums" metadata profile keeps
ALBUM_SECONDARY = {"Studio", "Soundtrack"}


def norm(name):
    """Artist names as Plex and Lidarr both spell them, near enough."""
    n = (name or "").casefold().replace("‐", "-").replace("&", "and")
    n = re.sub(r"^the ", "", n)
    return re.sub(r"[^0-9a-z]+", "", n)


def seed_scores(plays, liked):
    """{artist: weight} from play counts and highly rated track counts.
    Square roots, so one artist played on repeat doesn't drown the rest."""
    out = {}
    for a in set(plays) | set(liked):
        if not a or norm(a) in ("variousartists", "unknownartist"):
            continue
        out[a] = math.sqrt(plays.get(a, 0)) + 2 * math.sqrt(liked.get(a, 0))
    return out


def rank_candidates(seeds, similar, have, never):
    """seeds: {mbid: (name, weight)}; similar: {seed mbid: [LB entries]};
    have/never: mbids to leave out. Returns [(score, mbid, name, [seed names])]."""
    cand = {}
    for smbid, entries in similar.items():
        if not entries:
            continue
        sname, w = seeds[smbid]
        top = max(e.get("score", 0) for e in entries) or 1
        for e in entries[:SIMILAR]:
            m = e.get("artist_mbid")
            if not m or m in have or m in never or m in seeds:
                continue
            c = cand.setdefault(m, [0.0, e.get("name") or m, []])
            c[0] += w * e.get("score", 0) / top
            c[2].append((w * e.get("score", 0) / top, sname))
    ranked = [(s, m, n, [x for _, x in sorted(src, reverse=True)][:3]) for m, (s, n, src) in cand.items()]
    return sorted(ranked, key=lambda r: -r[0])


def in_genre(genres, genre):
    """Whether genre is among an artist's top three (Lidarr's order)."""
    g = (genre or "").strip().casefold()
    return not g or any(g in x.casefold() for x in (genres or [])[:3])


def song_key(t):
    """Same song on several albums (compilations, deluxe editions): one key."""
    title = re.sub(r"\s*[\(\[].*?[\)\]]", "", t.get("title") or "")
    return norm(t.get("originalTitle") or t.get("grandparentTitle")), norm(title)


def is_christmas(t):
    return bool(CHRISTMAS.search(f"{t.get('title', '')} {t.get('parentTitle', '')}"))


def pick_mix(tracks, similar_artists, size, now, rng):
    """tracks: Plex track dicts; similar_artists: {norm(name): weight} for your
    favourites and artists like them. Returns ratingKeys in play order."""
    seen, liked, unheard, fresh = set(), [], [], []
    for t in sorted(tracks, key=lambda t: -(t.get("ratingCount") or 0)):
        if is_christmas(t) or (t.get("userRating") or 0) and t["userRating"] < 6:
            continue          # Christmas has its own playlists; 1-2 stars: not wanted
        k = song_key(t)
        if k in seen:
            continue
        seen.add(k)
        artist = k[0]
        if (t.get("userRating") or 0) >= 8:
            liked.append(t)
        elif not t.get("viewCount") and now - t.get("addedAt", 0) < NEW_ALBUM_DAYS * DAY:
            fresh.append(t)
        elif not t.get("viewCount") and artist in similar_artists:
            unheard.append(t)

    def per_artist(pool, n, limit, weight=None):
        out, count = [], {}
        if weight:   # better-matched artists first, then each artist's popular songs
            pool = sorted(pool, key=lambda t: -weight.get(song_key(t)[0], 0))
        for t in pool:
            a = song_key(t)[0]
            if count.get(a, 0) < limit:
                out.append(t)
                count[a] = count.get(a, 0) + 1
            if len(out) >= n:
                break
        return out

    n_new = round(size * MIX_SHARES[2])
    new = per_artist(fresh, n_new, 3)
    n_unheard = size - round(size * MIX_SHARES[0]) - len(new)
    picks_u = per_artist(unheard, n_unheard * 3, 2, similar_artists)
    rng.shuffle(picks_u)
    others = new + picks_u[:n_unheard]
    rng.shuffle(liked)
    mine = liked[:size - len(others)]
    # Spread the new ones evenly among the liked
    out, step = [], (len(mine) + 1) / (len(others) + 1) if others else 0
    i = 0
    for j, t in enumerate(mine):
        while i < len(others) and (i + 1) * step <= j + 1:
            out.append(others[i])
            i += 1
        out.append(t)
    out += others[i:]
    return [t["ratingKey"] for t in out], {"liked": len(mine), "unheard": len(others) - len(new), "new": len(new)}


def fits_albums_profile(album):
    return album.get("albumType") in ALBUM_TYPES and set(album.get("secondaryTypes") or []) <= ALBUM_SECONDARY


class Lidarr:
    def __init__(self, host, config_dir):
        self.base = f"http://{host}:8686/api/v1"
        try:
            m = re.search(r"<ApiKey>([^<]+)", open(os.path.join(config_dir, "lidarr", "config.xml")).read())
            self.key = m.group(1) if m else None
        except OSError:
            self.key = None

    def call(self, method, path, body=None, timeout=120):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base}/{path}", data=data, method=method,
                                     headers={"X-Api-Key": self.key or "", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read()[:300].decode(errors="replace")
            raise ValueError(f"Lidarr said {e.code}: {detail}") from e
        return json.loads(raw) if raw else None

    def defaults(self, profile="Albums"):
        root = self.call("GET", "rootfolder")[0]
        profiles = {p["name"]: p["id"] for p in self.call("GET", "metadataprofile")}
        return {"rootFolderPath": root["path"], "qualityProfileId": root["defaultQualityProfileId"],
                "metadataProfileId": profiles.get(profile, root["defaultMetadataProfileId"])}


class Manager:
    def __init__(self, config_dir, plex_url, plex_token, preview=False):
        self.file = os.path.join(config_dir, "music.json")
        self.plex_url, self.plex_token = plex_url.rstrip("/"), plex_token
        self.preview = preview
        self.arr_host = os.environ.get("ARR_HOST", "")
        self.arr_configs = os.environ.get("ARR_CONFIGS", "/import/arr")
        self.lock = threading.Lock()

    def lidarr(self):
        lid = Lidarr(self.arr_host, self.arr_configs)
        if not self.arr_host or not lid.key:
            raise ValueError("Lidarr isn't reachable from the app (ARR_HOST or its config.xml missing)")
        return lid

    # -- stored data
    def load(self):
        try:
            with open(self.file) as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
        data["settings"] = {**DEFAULTS, **data.get("settings", {})}
        data.setdefault("added", [])        # artists this added: {mbid, name, because, at}
        data.setdefault("albums", [])       # albums added from the page: {title, artist, at}
        return data

    def save(self, data):
        tmp = self.file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.file)

    def save_settings(self, new):
        with self.lock:
            data = self.load()
            s = dict(data["settings"])
            if "on" in new:
                s["on"] = bool(new["on"])
            if "mix_on" in new:
                s["mix_on"] = bool(new["mix_on"])
            if "mix_name" in new:
                name = str(new["mix_name"] or "").strip()[:60]
                if not name:
                    raise ValueError("The playlist needs a name")
                s["mix_name"] = name
            if new.get("mix_size") not in (None, ""):
                try:
                    v = int(new["mix_size"])
                except (TypeError, ValueError):
                    raise ValueError("Songs in the playlist must be a whole number")
                lo, hi = LIMITS["mix_size"]
                if not lo <= v <= hi:
                    raise ValueError(f"Songs in the playlist must be between {lo} and {hi}")
                s["mix_size"] = v
            if "genre" in new:
                s["genre"] = str(new["genre"] or "").strip()[:40]
            if new.get("per_week") not in (None, ""):
                try:
                    v = int(new["per_week"])
                except (TypeError, ValueError):
                    raise ValueError("New artists a week must be a whole number")
                lo, hi = LIMITS["per_week"]
                if not lo <= v <= hi:
                    raise ValueError(f"New artists a week must be between {lo} and {hi}")
                s["per_week"] = v
            data["settings"] = s
            self.save(data)
            return s

    def view(self):
        data = self.load()
        return {"settings": data["settings"], "limits": LIMITS, "preview": self.preview,
                "last_run": data.get("last_run"), "last_error": data.get("last_error"),
                "next": data.get("next", []), "added": data["added"][-60:][::-1],
                "albums": data["albums"][-30:][::-1], "seeds": data.get("seeds", []),
                "next_run": (data["last_run"] + 7 * DAY) if data.get("last_run") else None,
                "mix": data.get("mix")}

    # -- what you listen to
    def plex(self, path, method="GET"):
        sep = "&" if "?" in path else "?"
        req = urllib.request.Request(f"{self.plex_url}{path}{sep}X-Plex-Token={self.plex_token}", method=method,
                                     headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=300) as r:
            raw = r.read()
        return (json.loads(raw).get("MediaContainer") or {}) if raw else {}

    def music_sections(self):
        return [d["key"] for d in self.plex("/library/sections").get("Directory", []) if d["type"] == "artist"]

    def listening(self):
        """({artist: plays in the last year}, {artist: tracks rated 4-5 stars})."""
        sections = self.music_sections()
        plays, liked = {}, {}
        since = int(time.time() - HISTORY_DAYS * DAY)
        for key in sections:
            hist = self.plex(f"/status/sessions/history/all?librarySectionID={key}&viewedAt>={since}")
            for h in hist.get("Metadata", []):
                a = h.get("grandparentTitle")
                plays[a] = plays.get(a, 0) + 1
            rated = self.plex(f"/library/sections/{key}/all?type=10&userRating>>=7")
            for t in rated.get("Metadata", []):
                a = t.get("originalTitle") or t.get("grandparentTitle")
                liked[a] = liked.get(a, 0) + 1
        return plays, liked

    @staticmethod
    def similar(mbid):
        req = urllib.request.Request(LB.format(mbid), headers={"User-Agent": "plex-channel-creator/1"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    # -- the weekly pass
    def due(self, now=None):
        data = self.load()
        now = now or time.time()
        if data.get("last_run") is None and not self.preview:
            # First start: wait a week (or for "Add them now") rather than adding at once
            data["last_run"] = now
            self.save(data)
            return False
        return data["settings"]["on"] and now - data["last_run"] >= 7 * DAY

    def suggest(self, lid, data):
        artists = lid.call("GET", "artist")
        by_name = {norm(a["artistName"]): a for a in artists}
        have = {a["foreignArtistId"] for a in artists}
        never = {x["mbid"] for x in data["added"]}          # added before (removed since: stay out)
        never |= set(data.get("skipped", []))
        plays, liked = self.listening()
        weights = seed_scores(plays, liked)
        seeds = {}
        genre = data["settings"].get("genre", "")
        for name, w in sorted(weights.items(), key=lambda kv: -kv[1]):
            a = by_name.get(norm(name))
            if a and a["foreignArtistId"] not in seeds and in_genre(a.get("genres"), genre):
                seeds[a["foreignArtistId"]] = (a["artistName"], w)
            if len(seeds) >= SEEDS:
                break
        similar = {}
        for m in seeds:
            try:
                similar[m] = self.similar(m)
            except Exception:  # noqa: BLE001 - one missing list doesn't spoil the rest
                similar[m] = []
            time.sleep(0.5)
        data["seeds"] = [n for n, _ in sorted(seeds.values(), key=lambda s: -s[1])]
        # Your favourites and the library artists most like them, for the mix
        library = {a["foreignArtistId"]: a for a in artists}
        alike = {norm(n): w for n, w in seeds.values()}
        for score, m, n, _ in rank_candidates(seeds, similar, set(), set()):
            if m in library and in_genre(library[m].get("genres"), genre):
                alike.setdefault(norm(library[m]["artistName"]), score)
        data["alike"] = alike
        data["alike_at"] = time.time()
        ranked = rank_candidates(seeds, similar, have, never)
        if not genre:
            return ranked
        kept = []
        for r in ranked[:LOOKUPS]:
            try:
                found = lid.call("GET", "artist/lookup?term=" + urllib.parse.quote(f"lidarr:{r[1]}"))
            except Exception:  # noqa: BLE001
                continue
            if found and in_genre(found[0].get("genres"), genre):
                kept.append(r)
        return kept

    def add_artist(self, lid, mbid):
        found = lid.call("GET", "artist/lookup?term=" + urllib.parse.quote(f"lidarr:{mbid}"))
        if not found:
            raise ValueError("Lidarr couldn't find this artist")
        body = dict(found[0], **lid.defaults(), monitored=True, monitorNewItems="all",
                    addOptions={"monitor": "latest", "searchForMissingAlbums": True})
        return lid.call("POST", "artist", body)

    def run(self, add=True):
        """One weekly pass: work out the next artists and (unless the test copy,
        switched off, or add=False) add them to Lidarr."""
        if not self.lock.acquire(blocking=False):
            raise ValueError("Already looking for new artists")
        try:
            data = self.load()
            try:
                lid = self.lidarr()
                ranked = self.suggest(lid, data)
                n = int(data["settings"]["per_week"])
                picks = ranked[:n]
                acting = add and data["settings"]["on"] and not self.preview
                added = []
                for score, mbid, name, because in picks:
                    if acting:
                        try:
                            self.add_artist(lid, mbid)
                        except Exception as e:  # noqa: BLE001
                            data.setdefault("skipped", []).append(mbid)
                            print(f"Music: couldn't add {name}: {e}", flush=True)
                            continue
                    added.append({"mbid": mbid, "name": name, "because": because,
                                  "at": time.time(), "score": round(score, 2)})
                if acting:
                    data["added"] += added
                    data["last_run"] = time.time()
                # What the next pass would add, for the page
                taken = {a["mbid"] for a in added} if acting else set()
                data["next"] = [{"mbid": m, "name": nm, "because": b, "score": round(s, 2)}
                                for s, m, nm, b in ranked if m not in taken][:max(n, 5)]
                data["last_error"] = None
            except Exception as e:  # noqa: BLE001
                data["last_error"] = f"{type(e).__name__}: {e}"
            self.save(data)
            return self.view()
        finally:
            self.lock.release()

    # -- the Discover Mix playlist
    def mix_due(self, now=None):
        """Once a day, after 4 AM (Plex's own maintenance is 2-6, but this is light)."""
        data = self.load()
        if not data["settings"]["mix_on"] or self.preview:
            return False
        now = datetime.datetime.fromtimestamp(now or time.time())
        last = (data.get("mix") or {}).get("at")
        return now.hour >= 4 and (not last or datetime.datetime.fromtimestamp(last).date() < now.date())

    def write_playlist(self, title, keys):
        mid = self.plex("/")["machineIdentifier"]
        uri = urllib.parse.quote(f"server://{mid}/com.plexapp.plugins.library/library/metadata/{','.join(keys)}")
        mine = [p for p in self.plex("/playlists?playlistType=audio").get("Metadata", [])
                if p.get("title") == title and not p.get("smart")]
        if mine:
            pid = mine[0]["ratingKey"]       # same playlist (keeps its place in Plexamp), new songs
            self.plex(f"/playlists/{pid}/items", "DELETE")
            self.plex(f"/playlists/{pid}/items?uri={uri}", "PUT")
        else:
            self.plex(f"/playlists?type=audio&smart=0&title={urllib.parse.quote(title)}&uri={uri}", "POST")

    def build_mix(self):
        if not self.lock.acquire(blocking=False):
            raise ValueError("Already busy with the music")
        try:
            data = self.load()
            s = data["settings"]
            try:
                if not data.get("alike") or time.time() - data.get("alike_at", 0) > 7 * DAY:
                    self.suggest(self.lidarr(), data)         # works out who's alike
                tracks = []
                for key in self.music_sections():
                    tracks += self.plex(f"/library/sections/{key}/all?type=10").get("Metadata", [])
                keys, counts = pick_mix(tracks, data["alike"], int(s["mix_size"]), time.time(), random.Random())
                if not keys:
                    raise ValueError("No songs to put in it (rate some songs in Plexamp)")
                if not self.preview:
                    self.write_playlist(s["mix_name"], keys)
                data["mix"] = {"at": time.time(), "name": s["mix_name"], "count": len(keys), **counts,
                               "written": not self.preview, "error": None}
            except Exception as e:  # noqa: BLE001
                data["mix"] = {**(data.get("mix") or {}), "error": f"{type(e).__name__}: {e}"}
            self.save(data)
            return self.view()
        finally:
            self.lock.release()

    # -- albums, one at a time
    def search(self, q):
        q = (q or "").strip()
        if len(q) < 2:
            return []
        lid = self.lidarr()
        out = []
        for a in lid.call("GET", "album/lookup?term=" + urllib.parse.quote(q))[:20]:
            ar = a.get("artist") or {}
            cover = next((i.get("remoteUrl") or i.get("url") for i in a.get("images") or []
                          if i.get("coverType") == "cover"), None)
            stats = a.get("statistics") or {}
            if a.get("id") and not stats:
                try:   # the lookup leaves out what's on disk: ask for the album itself
                    full = lid.call("GET", f"album/{a['id']}")
                    stats, a["monitored"] = full.get("statistics") or {}, full.get("monitored")
                except Exception:  # noqa: BLE001
                    pass
            out.append({"id": a.get("foreignAlbumId"), "title": a.get("title"), "artist": ar.get("artistName"),
                        "year": (a.get("releaseDate") or "")[:4], "type": a.get("albumType"),
                        "secondary": a.get("secondaryTypes") or [], "cover": cover,
                        "in_lidarr": bool(a.get("id")), "monitored": bool(a.get("id")) and a.get("monitored"),
                        "have": stats.get("trackFileCount", 0), "tracks": stats.get("totalTrackCount", 0)})
        return out

    def add_album(self, foreign_id):
        if self.preview:
            raise ValueError("This is the test copy: it doesn't add albums")
        lid = self.lidarr()
        found = [a for a in lid.call("GET", "album/lookup?term=" + urllib.parse.quote(f"lidarr:{foreign_id}"))
                 if a.get("foreignAlbumId") == foreign_id]
        if not found:
            raise ValueError("Lidarr couldn't find that album any more; search again")
        album = found[0]
        artist = album.get("artist") or {}
        name = f"{album.get('title')} ({artist.get('artistName')})"
        if album.get("id"):
            # Already listed in Lidarr: make sure it's wanted, accept any edition, and search
            full = lid.call("GET", f"album/{album['id']}")
            full.update(monitored=True, anyReleaseOk=True)
            lid.call("PUT", f"album/{album['id']}", full)
            lid.call("POST", "command", {"name": "AlbumSearch", "albumIds": [album["id"]]})
            result = f"{name} is in Lidarr already: searching for it now"
        elif artist.get("id"):
            if not fits_albums_profile(album):
                raise ValueError(f"{artist.get('artistName')} is in Lidarr with albums and soundtracks only, "
                                 f"and this is a {album.get('albumType', '').lower()}; add it in Lidarr")
            body = dict(album, monitored=True, anyReleaseOk=True, artistId=artist["id"],
                        addOptions={"searchForNewAlbum": True})
            lid.call("POST", "album", body)
            result = f"Added {name}; searching for it"
        else:
            # New artist: only this album is wanted, nothing else and nothing new
            profile = "Albums" if fits_albums_profile(album) else "Standard"
            body = dict(album, monitored=True, anyReleaseOk=True, addOptions={"searchForNewAlbum": True})
            body["artist"] = dict(artist, **lid.defaults(profile), monitored=True, monitorNewItems="none",
                                  addOptions={"monitor": "none", "searchForMissingAlbums": False})
            lid.call("POST", "album", body)
            result = f"Added {name}; searching for it"
        with self.lock:
            data = self.load()
            data["albums"].append({"title": album.get("title"), "artist": artist.get("artistName"),
                                   "at": time.time()})
            self.save(data)
        return {"ok": True, "message": result, **self.view()}
