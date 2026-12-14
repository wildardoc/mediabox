"""Titles deleted in Plex, Sonarr or Radarr lose their rules like a finished delete rule."""
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import deleted  # noqa: E402

T0 = 1_800_000_000


class FakeArr:
    def __init__(self, items):
        self.items, self.calls = items, []      # items: {"tvdb:1" or "tmdb:2": record}

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and "?" in path:
            name, value = path.split("?")[1].split("=")
            rec = self.items.get(f"{name[:4]}:{value}")
            return [rec] if rec else []
        if method == "GET" and path.startswith("series/"):
            return {"id": int(path.split("/")[1]), "monitored": True, "seasons": [{"seasonNumber": 1, "monitored": True}]}
        return {}


class FakeCleanup:
    def __init__(self, rules, inv, arr):
        self.data = {"rules": rules, "log": []}
        self.inv, self.arr, self.forgotten = inv, arr, []
        self.lock = threading.Lock()

    def load(self):
        return {"rules": {k: dict(v) for k, v in self.data["rules"].items()}, "log": []}

    def save(self, data):
        self.data["rules"] = data["rules"]

    def sections(self):
        return {"show": "1", "movie": "2"}

    def plex(self, path):
        kind = "show" if "/sections/1/" in path else "movie"
        return {"Metadata": [m for m in self.inv if m["kind"] == kind]}

    def plex_item(self, key):
        return {"Location": [{"path": f"/data/tv/{key}"}]}

    @staticmethod
    def folder_of(item):
        return None

    def forget(self, folder):
        self.forgotten.append(folder)


class FakeSeasons:
    def __init__(self, shows):
        self.shows, self.forgot = shows, []

    def load(self):
        return {"shows": dict(self.shows)}

    def forget_shows(self, tvdbs):
        self.forgot += list(tvdbs)
        for t in tvdbs:
            self.shows.pop(t, None)


def movie(key, tmdb, title="M"):
    return {"kind": "movie", "ratingKey": key, "title": title, "Guid": [{"id": f"tmdb://{tmdb}"}],
            "Media": [{"Part": [{"file": f"/data/movies/{title}/{title}.mp4"}]}]}


def show(key, tvdb, title="S"):
    return {"kind": "show", "ratingKey": key, "title": title, "Guid": [{"id": f"tvdb://{tvdb}"}]}


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def make(self, rules, inv, arr_items=None, kind_arr=None, shows=None):
        self.radarr = FakeArr(arr_items or {})
        self.sonarr = FakeArr(kind_arr or {})
        self.cu = FakeCleanup(rules, inv, {"movie": self.radarr, "show": self.sonarr})
        self.se = FakeSeasons(shows or {})
        return deleted.Watcher(self.dir, self.cu, self.se)

    def rule(self, key, kind="movie", title="M"):
        return {"key": key, "kind": kind, "title": title, "type": "watched"}

    def test_movie_deleted_in_plex_goes_after_a_second_look(self):
        others = [movie(f"o{k}", 900 + k, f"O{k}") for k in range(10)] + [show("s", 1)]
        w = self.make({"5": self.rule("5"), **{m["ratingKey"]: self.rule(m["ratingKey"], title=m["title"]) for m in others if m["kind"] == "movie"}},
                      [movie("5", 50)] + others, {"tmdb:50": {"id": 7, "hasFile": True, "path": "/movies/M"}})
        w.sweep(T0)                                        # learns the ids while it's there
        self.assertEqual(self.cu.data["rules"]["5"]["ids"], {"tmdb": "50"})
        self.cu.inv = others                               # deleted in Plex
        self.radarr.items["tmdb:50"]["hasFile"] = False
        w.sweep(T0 + 60)                                   # seen missing: rescan, wait
        self.assertIn("5", self.cu.data["rules"])
        self.assertIn(("POST", "command", {"name": "RescanMovie", "movieId": 7}), self.radarr.calls)
        w.sweep(T0 + 60 + deleted.CONFIRM_AFTER)
        self.assertNotIn("5", self.cu.data["rules"])
        self.assertIn(("PUT", "movie/editor", {"movieIds": [7], "monitored": False}), self.radarr.calls)
        self.assertEqual(self.cu.forgotten, ["/data/movies/M"])

    def test_gone_from_plex_with_files_on_disk_is_left_alone(self):
        others = [movie(f"o{k}", 900 + k) for k in range(10)] + [show("s", 1)]
        w = self.make({"5": {**self.rule("5"), "ids": {"tmdb": "50"}}}, others,
                      {"tmdb:50": {"id": 7, "hasFile": True}})
        w.sweep(T0)
        w.sweep(T0 + deleted.CONFIRM_AFTER + 1)
        self.assertIn("5", self.cu.data["rules"])
        self.assertNotIn(("PUT", "movie/editor", {"movieIds": [7], "monitored": False}), self.radarr.calls)

    def test_plex_trouble_does_nothing(self):
        w = self.make({"5": {**self.rule("5"), "ids": {"tmdb": "50"}}}, [show("1", 1)])   # no movies listed
        self.assertIn("skipped", w.sweep(T0))
        rules = {str(k): {**self.rule(str(k)), "ids": {"tmdb": str(k)}} for k in range(20)}
        w = self.make(rules, [movie("100", 100), show("1", 1)])                          # 20 of 20 missing
        self.assertIn("skipped", w.sweep(T0))

    def test_rematched_title_keeps_its_rule(self):
        others = [movie(f"o{k}", 900 + k) for k in range(10)] + [show("s", 1)]
        w = self.make({"5": {**self.rule("5"), "ids": {"tmdb": "50"}}}, others + [movie("55", 50)])
        w.sweep(T0)
        self.assertIn("55", self.cu.data["rules"])
        self.assertNotIn("5", self.cu.data["rules"])

    def test_moved_title_rule_follows_the_new_folder(self):
        others = [movie(f"o{k}", 900 + k) for k in range(10)] + [show("s", 1)]
        old = {**self.rule("5", title="Mickey"), "ids": {"tmdb": "50"}, "folder": "/data/movies/Mickey Old (2001)"}
        w = self.make({"5": old}, others + [movie("55", 50, "Mickey")])     # Radarr moved it; Plex re-keyed
        w.sweep(T0)
        self.assertEqual(self.cu.data["rules"]["55"]["folder"], "/data/movies/Mickey")

    def test_renamed_folder_is_followed_without_rekey(self):
        others = [movie(f"o{k}", 900 + k) for k in range(10)] + [show("s", 1)]
        old = {**self.rule("5", title="Mickey"), "ids": {"tmdb": "50"}, "folder": "/data/movies/Mickey Old (2001)"}
        w = self.make({"5": old}, others + [movie("5", 50, "Mickey")])
        w.sweep(T0)
        self.assertEqual(self.cu.data["rules"]["5"]["folder"], "/data/movies/Mickey")

    def test_rule_without_ids_follows_its_title(self):
        others = [movie(f"o{k}", 900 + k) for k in range(10)] + [show("s", 1)]
        w = self.make({"5": self.rule("5", title="Ella Enchanted")}, others + [movie("77", 70, "Ella Enchanted")])
        w.sweep(T0)
        self.assertEqual(list(self.cu.data["rules"]), ["77"])

    def test_seasons_show_deleted_in_plex(self):
        others = [show(f"o{k}", 900 + k) for k in range(10)] + [movie("m", 1)]
        w = self.make({}, others + [show("3", 30, "Darby")], kind_arr={"tvdb:30": {
            "id": 4, "statistics": {"episodeFileCount": 0}, "path": "/tv/Darby"}}, shows={"30": {"title": "Darby"}})
        w.sweep(T0)                         # seen in Plex
        self.cu.inv = others
        w.sweep(T0 + 1)
        w.sweep(T0 + 2 + deleted.CONFIRM_AFTER)
        self.assertEqual(self.se.forgot, ["30"])
        self.assertTrue(any(c[0] == "PUT" and c[1] == "series/4" and c[2]["monitored"] is False
                            for c in self.sonarr.calls))
        self.assertEqual(self.cu.forgotten, ["/data/tv/Darby"])

    def test_new_seasons_show_not_yet_in_plex_is_kept(self):
        w = self.make({}, [show("1", 1), movie("m", 1)], shows={"30": {"title": "New"}})
        w.sweep(T0)
        w.sweep(T0 + deleted.CONFIRM_AFTER + 1)
        self.assertEqual(self.se.forgot, [])

    def test_sonarr_delete_removes_rule_and_settings(self):
        w = self.make({"3": {**self.rule("3", "show", "Darby"), "ids": {"tvdb": "30"}},
                       "4": self.rule("4", "show", "Old Rule")}, [], shows={"30": {}})
        self.assertEqual(w.title_deleted("sonarr", tvdb="30", title="Darby")["removed"], 1)
        self.assertEqual(self.se.forgot, ["30"])
        self.assertEqual(w.title_deleted("sonarr", tvdb="99", title="Old Rule")["removed"], 1)   # no ids yet: by title
        self.assertEqual(self.cu.data["rules"], {})

    def test_files_kept_keeps_rules(self):
        w = self.make({"3": {**self.rule("3", "show"), "ids": {"tvdb": "30"}}}, [])
        w.title_deleted("sonarr", tvdb="30", deleted_files=False)
        self.assertIn("3", self.cu.data["rules"])


if __name__ == "__main__":
    unittest.main()
