#!/usr/bin/env python3
"""Tests for the cleanup decisions (no Plex, Sonarr or Radarr needed)."""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cleanup  # noqa: E402

DAY = cleanup.DAY
NOW = datetime.datetime(2026, 12, 10, 12).timestamp()
SETTINGS = dict(cleanup.DEFAULTS)


def eps(*specs):
    """(season, number, file id or None) -> Sonarr-style episodes."""
    return [{"id": i + 1, "season": s, "number": n, "file": f} for i, (s, n, f) in enumerate(specs)]


def rule(typ, users=(), deadline=None):
    return {"type": typ, "kind": "show", "users": [{"id": u, "name": u} for u in users], "deadline": deadline}


class Watched(unittest.TestCase):
    def test_each_episode_goes_once_everyone_watched_it_and_the_wait_passed(self):
        e = eps((1, 1, 10), (1, 2, 11), (1, 3, 12))
        watched = {"mom": {(1, 1): NOW - 2 * DAY, (1, 2): NOW - 2 * DAY, (1, 3): NOW - 3600},
                   "dad": {(1, 1): NOW - 2 * DAY}}
        plan = cleanup.plan_show(rule("watched", ["mom", "dad"]), e, watched, NOW, SETTINGS)
        self.assertEqual(list(plan["files"]), [10])          # 2: dad hasn't; 3: watched an hour ago
        self.assertEqual(plan["episodes"], [1])
        self.assertFalse(plan["finished"])

    def test_nothing_is_deleted_while_it_plays(self):
        e = eps((1, 1, 10))
        plan = cleanup.plan_show(rule("watched", ["mom"]), e, {"mom": {(1, 1): NOW - 5 * DAY}}, NOW, SETTINGS,
                                 playing={(1, 1)})
        self.assertEqual(plan["files"], {})

    def test_a_double_episode_file_waits_for_both_episodes(self):
        e = eps((1, 1, 10), (1, 2, 10))
        plan = cleanup.plan_show(rule("watched", ["mom"]), e, {"mom": {(1, 1): NOW - 5 * DAY}}, NOW, SETTINGS)
        self.assertEqual(plan["files"], {})
        plan = cleanup.plan_show(rule("watched", ["mom"]), e, {"mom": {(1, 1): NOW - 5 * DAY, (1, 2): NOW - 5 * DAY}},
                                 NOW, SETTINGS)
        self.assertEqual(plan["files"], {10: ["S01E01", "S01E02"]})

    def test_movie(self):
        r = dict(rule("watched", ["mom"]), kind="movie")
        self.assertFalse(cleanup.plan_movie(r, True, {}, NOW, SETTINGS))
        self.assertTrue(cleanup.plan_movie(r, True, {"mom": NOW - 2 * DAY}, NOW, SETTINGS))
        self.assertFalse(cleanup.plan_movie(r, True, {"mom": NOW - 2 * DAY}, NOW, SETTINGS, playing=True))

    def test_waiting_line_says_who_has_what_left(self):
        e = eps((1, 1, 10), (1, 2, 11))
        text = cleanup.waiting_text(rule("watched", ["mom"]), e, {"mom": {(1, 1): NOW}}, {"mom": "Mom"})
        self.assertEqual(text, "Mom: 1 to watch")


class Rolling(unittest.TestCase):
    def test_season_goes_when_the_next_has_two_episodes(self):
        e = eps((0, 1, 5), (1, 1, 10), (1, 2, 11), (2, 1, 20), (2, 2, None), (2, 3, None))
        plan = cleanup.plan_show(rule("rolling"), e, {}, NOW, SETTINGS)
        self.assertEqual(plan["files"], {})
        e[4]["file"] = 21
        plan = cleanup.plan_show(rule("rolling"), e, {}, NOW, SETTINGS)
        self.assertEqual(sorted(plan["files"]), [10, 11])     # specials stay
        self.assertEqual(plan["seasons"], [1])

    def test_a_one_episode_season_counts_when_it_is_there(self):
        e = eps((1, 1, 10), (2, 1, 20))
        self.assertEqual(cleanup.plan_show(rule("rolling"), e, {}, NOW, SETTINGS)["seasons"], [1])

    def test_an_announced_season_with_nothing_yet_does_not_count(self):
        e = eps((1, 1, 10), (2, 1, None))
        self.assertEqual(cleanup.plan_show(rule("rolling"), e, {}, NOW, SETTINGS)["files"], {})


class Deadline(unittest.TestCase):
    def test_everything_left_goes_on_the_date(self):
        e = eps((1, 1, 10), (1, 2, None), (2, 1, 20))
        before = cleanup.plan_show(rule("watched", ["mom"], "2026-12-11"), e, {}, NOW, SETTINGS)
        self.assertEqual(before["files"], {})
        on = cleanup.plan_show(rule("watched", ["mom"], "2026-12-10"), e, {}, NOW, SETTINGS)
        self.assertEqual(sorted(on["files"]), [10, 20])
        self.assertTrue(on["finished"])

    def test_deadline_waits_for_whatever_is_playing(self):
        e = eps((1, 1, 10), (1, 2, 11))
        on = cleanup.plan_show(rule("deadline", deadline="2026-12-01"), e, {}, NOW, SETTINGS, playing={(1, 2)})
        self.assertEqual(list(on["files"]), [10])
        self.assertFalse(on["finished"])

    def test_movie_deadline(self):
        r = dict(rule("deadline", deadline="2026-12-10"), kind="movie")
        self.assertTrue(cleanup.plan_movie(r, True, {}, NOW, SETTINGS))
        self.assertFalse(cleanup.plan_movie(r, False, {}, NOW, SETTINGS))


class PlexOnlyShow(unittest.TestCase):
    """A show Sonarr doesn't have: watched episodes deleted through Plex, one by one,
    with a note for the workers to drop the folder's cache."""

    def test_watched_episodes_go_through_plex(self):
        import json as _json
        import tempfile
        qdir = tempfile.mkdtemp()
        os.makedirs(os.path.join(qdir, "arr"))
        m = object.__new__(cleanup.Manager)
        m.queue_dir, calls = qdir, []
        leaves = [{"ratingKey": str(k), "parentIndex": 1, "index": k,
                   "Media": [{"Part": [{"file": f"/data/tv/Hand Show/Season 01/e{k}.mp4"}]}]} for k in (1, 2)]

        def plex(path, method="GET"):
            calls.append((method, path))
            return {"Metadata": leaves} if path.endswith("/allLeaves") else {}
        m.plex = plex
        m.rescan = lambda item: None
        rule = {"key": "900", "title": "Hand Show", "type": "watched", "users": [{"id": "1", "name": "A"}]}
        old = NOW - 3 * DAY
        hist = {"1": ({"900": {(1, 1): old}}, {})}
        data, said = {}, []
        n, status = m._plex_show(data, rule, {}, hist, {"1": "A"}, NOW, {"wait_days": 1}, True, set(), said.append)
        self.assertEqual(n, 1)
        self.assertIn(("DELETE", "/library/metadata/1"), calls)
        self.assertNotIn(("DELETE", "/library/metadata/2"), calls)
        notes = [_json.load(open(os.path.join(qdir, "arr", f))) for f in os.listdir(os.path.join(qdir, "arr"))]
        self.assertEqual([(x["kind"], x["rel_path"]) for x in notes], [("forget", "tv/Hand Show/Season 01")])
        self.assertIn("1 episode on disk", status)


if __name__ == "__main__":
    unittest.main()
