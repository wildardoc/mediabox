import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import follow  # noqa: E402


def show(tvdb, title, network, **kw):
    return dict(tvdbId=tvdb, title=title, network=network, year=kw.pop("year", 2027), **kw)


class FakeSonarr:
    def __init__(self, library, found):
        self.library, self.found, self.posted = library, found, []

    def call(self, method, path, body=None):
        if method == "POST":
            self.posted.append(body)
            return body
        if path == "series":
            return self.library
        if path.startswith("series/lookup"):
            return self.found
        return []


class JudgeTest(unittest.TestCase):
    mine = [show(1, "Doctor Who (2005)", "BBC One", path="/tv/Doctor Who (2005)", qualityProfileId=6, year=2005),
            show(2, "Doctor Who (2023)", "BBC One", path="/tv/Doctor Who (2023)", qualityProfileId=7, year=2024)]

    def test_titles(self):
        self.assertTrue(follow.main_title("Doctor Who (2027)", "Doctor Who"))
        self.assertTrue(follow.main_title("doctor who", "Doctor Who"))
        self.assertFalse(follow.main_title("Doctor Who: Unleashed", "Doctor Who"))
        self.assertTrue(follow.spinoff_title("Doctor Who: Unleashed", "Doctor Who"))
        self.assertFalse(follow.of_name("Doctor Whom", "Doctor Who"))

    def test_main_only_by_default(self):
        found = [show(3, "Doctor Who (2027)", "BBC One"),
                 show(4, "Doctor Who: Unleashed", "BBC One"),
                 show(5, "Doctor Who: Lockdown", "YouTube"),
                 show(6, "Doctor Who: Audio", None),
                 show(7, "Doctor Who (2028)", "ITV"),
                 dict(show(2, "Doctor Who (2023)", "BBC One"), id=245)]
        add, other = follow.judge(found, "Doctor Who", self.mine, False, set())
        self.assertEqual([s["tvdbId"] for s in add], [3])
        self.assertEqual(sorted(s["tvdbId"] for s in other), [4, 7])    # listed, not added
        add, _ = follow.judge(found, "Doctor Who", self.mine, True, set())
        self.assertEqual(sorted(s["tvdbId"] for s in add), [3, 4])
        add, other = follow.judge(found, "Doctor Who", self.mine, True, {3, 4, 7})
        self.assertEqual((add, other), ([], []))


class RunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.son = FakeSonarr(JudgeTest.mine, [show(9, "Doctor Who (2009)", "BBC One")])
        self.f = follow.Follower(self.dir, self.son)
        self.f.save_settings({"follows": ["Doctor Who"]})

    def test_first_check_only_notes(self):
        self.f.run(now=100)
        self.assertEqual(self.son.posted, [])
        self.assertFalse(self.f.due(now=200))
        self.assertTrue(self.f.due(now=100 + follow.CHECK_EVERY))
        # Seen at the first check: never added later
        self.f.run(now=100 + follow.CHECK_EVERY)
        self.assertEqual(self.son.posted, [])

    def test_new_listing_added_like_the_newest_copy(self):
        self.f.run(now=100)
        self.son.found = self.son.found + [show(10, "Doctor Who (2027)", "BBC One"),
                                           show(11, "Doctor Who: Unleashed", "BBC Three")]
        r = self.f.run(now=200)
        self.assertEqual([a["title"] for a in r["added"]], ["Doctor Who (2027)"])
        body = self.son.posted[0]
        self.assertEqual((body["qualityProfileId"], body["rootFolderPath"], body["monitored"]), (7, "/tv", True))
        v = self.f.view()
        self.assertEqual([x["title"] for x in v["found"]], ["Doctor Who: Unleashed"])
        self.assertEqual([j["tvdb"] for j in v["joins"]], [10])
        # Nothing twice
        self.f.run(now=300)
        self.assertEqual(len(self.son.posted), 1)
        self.f.joined(10)
        self.assertEqual(self.f.view()["joins"], [])

    def test_preview_adds_nothing(self):
        f = follow.Follower(self.dir, self.son, preview=True)
        f.run(now=100)
        self.son.found = self.son.found + [show(10, "Doctor Who (2027)", "BBC One")]
        r = f.run(now=200)
        self.assertEqual(len(r["added"]), 1)
        self.assertEqual(self.son.posted, [])

    def test_follow_list_edits(self):
        v = self.f.save_settings({"follows": ["Doctor Who", {"name": " doctor who "},
                                             {"name": "Blue  Bloods", "spinoffs": True}, ""]})
        self.assertEqual(v["follows"], [{"name": "Doctor Who", "spinoffs": False},
                                        {"name": "Blue Bloods", "spinoffs": True}])

    def test_spinoffs_per_show(self):
        self.f.save_settings({"follows": [{"name": "Doctor Who", "spinoffs": False},
                                          {"name": "NCIS", "spinoffs": True}]})
        self.f.run(now=100)
        self.son.library = JudgeTest.mine + [show(20, "NCIS", "CBS", path="/tv/NCIS", qualityProfileId=7, year=2003)]
        self.son.found = [show(11, "Doctor Who: Unleashed", "BBC One"), show(21, "NCIS: Tokyo", "CBS")]
        r = self.f.run(now=200)
        self.assertEqual([a["title"] for a in r["added"]], ["NCIS: Tokyo"])
        self.assertEqual([x["title"] for x in self.f.view()["found"]], ["Doctor Who: Unleashed"])

    def test_old_switch_becomes_per_show(self):
        import json
        with open(self.f.file) as fh:
            data = json.load(fh)
        data["settings"] = {"spinoffs": True}
        for f in data["follows"]:
            f.pop("spinoffs", None)
        with open(self.f.file, "w") as fh:
            json.dump(data, fh)
        self.assertEqual(self.f.view()["follows"], [{"name": "Doctor Who", "spinoffs": True}])
