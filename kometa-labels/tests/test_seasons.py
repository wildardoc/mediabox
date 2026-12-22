"""Tests for the season-at-a-time decisions (no Plex or Sonarr needed)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seasons  # noqa: E402

NOW = 1_800_000_000
PAST, FUTURE = "2020-01-01T00:00:00Z", "2099-01-01T00:00:00Z"


def show(spec):
    """spec: {season: (episodes, on disk, monitored, aired)}"""
    eps, i = [], 0
    for s, (n, have, mon, aired) in spec.items():
        for e in range(1, n + 1):
            i += 1
            eps.append({"id": i, "seasonNumber": s, "episodeNumber": e, "hasFile": e <= have,
                        "monitored": mon, "airDateUtc": PAST if aired else FUTURE})
    return seasons.season_table(eps, NOW)


def plan(table, watched=None, ahead=True, fill=False, rule=None, tried=None, misses=None):
    return seasons.plan_show({"ahead": ahead, "fill": fill}, table, watched or {}, tried or {}, rule, NOW, misses)


class AheadTest(unittest.TestCase):
    def test_new_show_gets_its_first_season_before_anyone_watches(self):
        t = show({1: (10, 0, True, True), 2: (10, 0, False, True)})
        w = plan(t, {"Isabelle": {}})
        self.assertEqual([(x["season"], x["kind"]) for x in w], [(1, "first")])

    def test_starting_a_season_fetches_the_next(self):
        t = show({1: (10, 10, True, True), 2: (10, 0, False, True), 3: (10, 0, False, True)})
        w = plan(t, {"DawnS": {(1, 1): NOW}})
        self.assertEqual([(x["season"], x["kind"], x["monitor"]) for x in w], [(2, "next", True)])

    def test_furthest_person_decides(self):
        t = show({1: (5, 5, True, True), 2: (5, 5, True, True), 3: (5, 0, False, True)})
        w = plan(t, {"A": {(1, 3): NOW}, "B": {(2, 1): NOW}})
        self.assertEqual(w[0]["season"], 3)

    def test_nothing_past_the_last_aired_season(self):
        t = show({1: (5, 5, True, True), 2: (5, 0, False, False)})
        self.assertEqual(plan(t, {"A": {(1, 1): NOW}}), [])

    def test_gap_in_current_season_but_not_what_cleanup_unmonitored(self):
        t = show({1: (5, 2, False, True), 2: (5, 5, True, True)})
        # season 1's missing episodes were deleted and unmonitored by Cleanup
        self.assertEqual(plan(t, {"A": {(1, 5): NOW}}), [])

    def test_tried_recently_waits_a_week(self):
        t = show({1: (5, 5, True, True), 2: (5, 0, False, True)})
        self.assertEqual(plan(t, {"A": {(1, 1): NOW}}, tried={"2": NOW - 3600}), [])
        self.assertEqual(len(plan(t, {"A": {(1, 1): NOW}}, tried={"2": NOW - 8 * 86400})), 1)


class SpecialsTest(unittest.TestCase):
    def eps(self):
        e = [{"id": i, "seasonNumber": 1, "episodeNumber": i, "hasFile": True, "monitored": True,
              "airDateUtc": f"2020-0{i}-01T00:00:00Z"} for i in range(1, 4)]
        e += [{"id": 10 + i, "seasonNumber": 2, "episodeNumber": i, "hasFile": False, "monitored": False,
               "airDateUtc": f"2021-0{i}-01T00:00:00Z"} for i in range(1, 4)]
        e += [{"id": 20, "seasonNumber": 0, "episodeNumber": 1, "hasFile": False, "monitored": False,
               "title": "Christmas Special", "airDateUtc": "2020-12-25T21:00:00Z"},
              {"id": 21, "seasonNumber": 0, "episodeNumber": 2, "hasFile": False, "monitored": False,
               "title": "The Snowmen", "airDate": "2021-12-25", "airDateUtc": "2021-12-25T18:00:00Z"},
              {"id": 22, "seasonNumber": 0, "episodeNumber": 3, "hasFile": False, "monitored": False,
               "title": "Behind the Scenes", "airDateUtc": "2021-06-01T00:00:00Z"}]
        return seasons.season_table(e, NOW)

    def test_holiday_specials_belong_to_the_season_before(self):
        t = self.eps()
        self.assertEqual(t[1]["extra"], [20])
        self.assertEqual(t[2]["extra"], [21])      # aired at Christmas: counts though not named for it

    def test_next_season_brings_its_specials(self):
        w = plan(self.eps(), {"DawnS": {(1, 1): NOW}})
        self.assertEqual([(x["season"], x["kind"], x["specials"]) for x in w], [(2, "next", [21]), (1, "gap", [20])])

    def test_season_theyre_in_gets_its_special_unless_watched(self):
        w = plan(self.eps(), {"DawnS": {(2, 1): NOW}})
        self.assertEqual([(x["season"], x["kind"], x["specials"]) for x in w], [(2, "gap", [21])])
        self.assertEqual(plan(self.eps(), {"DawnS": {(2, 1): NOW, (0, 2): NOW}}), [])

    def test_a_complete_season_still_fetches_its_missing_special(self):
        w = plan(self.eps(), ahead=False, fill=True)
        self.assertEqual((w[0]["season"], w[0]["specials"], w[0]["episodes"]), (1, [20], False))


class BackoffTest(unittest.TestCase):
    def test_retry_doubles_up_to_three_months(self):
        self.assertEqual([seasons.retry_after(n) // 86400 for n in (1, 2, 3, 4, 5, 9)], [7, 14, 28, 56, 90, 90])

    def test_season_that_keeps_missing_waits_longer(self):
        t = show({1: (5, 5, True, True), 2: (5, 0, False, True)})
        w = {"A": {(1, 1): NOW}}
        self.assertEqual(len(plan(t, w, tried={"2": NOW - 10 * 86400})), 1)
        self.assertEqual(plan(t, w, tried={"2": NOW - 10 * 86400}, misses={"2": 2}), [])


class FillTest(unittest.TestCase):
    def test_fill_takes_the_earliest_missing_season(self):
        t = show({1: (5, 5, True, True), 2: (5, 0, False, True), 3: (5, 0, False, True)})
        w = plan(t, ahead=False, fill=True)
        self.assertEqual([(x["season"], x["kind"]) for x in w][0], (2, "fill"))

    def test_fill_moves_past_a_season_that_couldnt_be_found(self):
        t = show({1: (5, 5, True, True), 2: (5, 4, True, True), 3: (5, 0, False, True)})
        w = plan(t, ahead=False, fill=True, tried={"2": NOW - 3600})
        self.assertEqual([(x["season"], x["kind"]) for x in w], [(3, "fill")])

    def test_no_fill_with_a_delete_rule(self):
        t = show({1: (5, 0, False, True), 2: (5, 5, True, True)})
        self.assertEqual(plan(t, ahead=False, fill=True, rule="rolling"), [])

    def test_first_monitoring_and_text(self):
        t = show({1: (5, 0, True, True), 2: (5, 0, True, True), 3: (5, 0, True, False)})
        self.assertEqual(seasons.first_monitoring(t, NOW), 1)
        # asked for seasons 2-3 in Seerr: start with 2 (3 hasn't aired)
        self.assertEqual(seasons.first_monitoring(t, NOW, [2, 3]), 2)
        t = show({1: (5, 5, True, True), 2: (5, 5, True, True), 3: (5, 1, True, True), 4: (5, 5, True, True)})
        self.assertEqual(seasons.seasons_text(t), "1-2, 4")


class UpgradeTest(unittest.TestCase):
    SERIES = {1: {"id": 1, "tvdbId": 100, "title": "Good Eats", "monitored": True, "qualityProfileId": 1},
              2: {"id": 2, "tvdbId": 200, "title": "Nova", "monitored": True, "qualityProfileId": 1},
              3: {"id": 3, "tvdbId": 300, "title": "Kept", "monitored": True, "qualityProfileId": 4},
              4: {"id": 4, "tvdbId": 400, "title": "Off", "monitored": False, "qualityProfileId": 1}}

    def recs(self):
        r = lambda i, sid, s: {"id": i, "seriesId": sid, "seasonNumber": s, "monitored": True}
        return [r(1, 1, 0), r(2, 1, 2), r(3, 1, 2), r(4, 1, 1), r(5, 2, 3), r(6, 3, 1), r(7, 4, 1)]

    def plan(self, tried=None, misses=None, turns=None):
        return seasons.plan_upgrades(self.recs(), self.SERIES, {1}, tried or {}, misses or {}, turns or {}, NOW)

    def test_earliest_season_per_show_specials_last(self):
        self.assertEqual([(w["title"], w["season"], w["upgrade"]) for w in self.plan()],
                         [("Good Eats", 1, [4]), ("Nova", 3, [5])])

    def test_sonarr_decides_profile_and_monitoring(self):
        titles = {w["title"] for w in self.plan()}
        self.assertNotIn("Kept", titles)     # profile without upgrades
        self.assertNotIn("Off", titles)      # unmonitored show

    def test_shows_take_turns(self):
        self.assertEqual(self.plan(turns={"100": NOW - 60})[0]["title"], "Nova")

    def test_a_season_with_nothing_better_waits(self):
        w = self.plan(tried={"100": {"u1": NOW - 60}})
        self.assertEqual([(x["title"], x["season"]) for x in w], [("Good Eats", 2), ("Nova", 3)])
        # kept apart from fetching the season itself
        w = self.plan(tried={"100": {"1": NOW - 60}})
        self.assertEqual(w[0]["season"], 1)


class MovieUpgradeTest(unittest.TestCase):
    """Movies join the same upgrade queue: Radarr's cutoff list, one movie at a time."""

    def recs(self):
        m = lambda i, tmdb, title, prof=1, mon=True, file=True: {
            "id": i, "tmdbId": tmdb, "title": title, "qualityProfileId": prof, "monitored": mon, "hasFile": file}
        return [m(1, 11, "Frozen"), m(2, 22, "Annie"), m(3, 33, "Kept", prof=4), m(4, 44, "Off", mon=False),
                m(5, 55, "No File", file=False)]

    def test_radarr_decides_profile_and_monitoring(self):
        w = seasons.plan_movie_upgrades(self.recs(), {1}, {}, {}, {}, NOW)
        self.assertEqual([(x["title"], x["movie_id"], x["app"]) for x in w],
                         [("Annie", 2, "radarr"), ("Frozen", 1, "radarr")])

    def test_movies_take_turns_and_wait_after_a_miss(self):
        w = seasons.plan_movie_upgrades(self.recs(), {1}, {}, {}, {"tmdb:22": NOW - 60}, NOW)
        self.assertEqual(w[0]["title"], "Frozen")
        w = seasons.plan_movie_upgrades(self.recs(), {1}, {"tmdb:11": {"u": NOW - 60}}, {}, {}, NOW)
        self.assertEqual([x["title"] for x in w], ["Annie"])

    def test_a_movie_upgrade_runs_and_finishes(self):
        import tempfile

        class Arr:
            def __init__(self):
                self.calls, self.low = [], True

            def call(self, method, path, body=None):
                self.calls.append((method, path, body))
                if path == "command":
                    return {"id": 9}
                if path.startswith("command/"):
                    return {"status": "completed"}
                if path.startswith("movie/"):
                    return {"hasFile": True, "movieFile": {"qualityCutoffNotMet": self.low}}
                if path.startswith("queue"):
                    return {"records": []}
                if path == "qualityprofile":
                    return [{"id": 1, "upgradeAllowed": True}]
                if path.startswith("wanted/cutoff"):
                    return {"records": [{"id": 1, "tmdbId": 11, "title": "Frozen", "qualityProfileId": 1,
                                         "monitored": True, "hasFile": True}]}
                return []

        radarr = Arr()
        d = tempfile.mkdtemp()
        m = seasons.Manager(d, type("C", (), {"arr": {"movie": radarr}})(), None, d, "", d)
        with m.lock:
            data = m.load()
        said = []
        recs, ok = m.movie_cutoff_unmet()
        w = seasons.plan_movie_upgrades(recs, ok, {}, {}, {}, NOW)
        m._start(data, {}, w[0], NOW, True, lambda t, x: said.append(x))
        self.assertIn(("POST", "command", {"name": "MoviesSearch", "movieIds": [1]}), radarr.calls)
        self.assertEqual(data["inflight"]["app"], "radarr")
        self.assertEqual(m._gate(data), "Waiting for Frozen to download")
        radarr.low = False                      # the better copy arrived
        m._check_inflight(data, {}, NOW + 300, True, lambda t, x: said.append(x))
        self.assertIsNone(data["inflight"])
        self.assertEqual(said[-1], "The movie: upgraded")
        self.assertEqual(data["tried"]["tmdb:11"]["u"], NOW + 300)


class ForgetTest(unittest.TestCase):
    def test_deleted_show_loses_its_settings(self):
        import tempfile
        d = tempfile.mkdtemp()
        m = seasons.Manager(d, None, None, d, "", d)
        with m.lock:
            data = m.load()
            data["shows"] = {"1": {"title": "Gone"}, "2": {"title": "Kept"}}
            data["tried"] = {"1": {"3": 5}}
            data["inflight"] = {"tvdb": "1", "season": 3}
            m.save(data)
        m.forget_shows(["1"])
        data = m.load()
        self.assertEqual(list(data["shows"]), ["2"])
        self.assertEqual(data["tried"], {})
        self.assertIsNone(data["inflight"])


class PartlyMonitoredTest(unittest.TestCase):
    """Downloading only fetches what's monitored: unmonitored episodes were
    decided against (Cleanup unmonitors what it deletes) and stay that way."""

    def ctm(self, s16=None):
        # Call the Midwife: S1-14 and S15E1-7 watched and deleted, S15E8 on disk
        eps = [{"id": s * 100 + i, "seasonNumber": s, "episodeNumber": i, "airDateUtc": PAST,
                "hasFile": s == 15 and i == 8, "monitored": s == 15 and i == 8}
               for s in range(1, 16) for i in range(1, 9)]
        if s16 is not None:
            eps.append({"id": 1601, "seasonNumber": 16, "episodeNumber": 1, "airDateUtc": PAST,
                        "hasFile": False, "monitored": s16})
        return seasons.season_table(eps, NOW)

    def test_unmonitored_episodes_are_left_alone(self):
        for rule in (None, "watched"):
            self.assertEqual(seasons.plan_show({"ahead": True}, self.ctm(), {}, {}, rule, NOW), [])
            self.assertEqual(seasons.plan_show({"ahead": True}, self.ctm(), {"Amanda": {(15, 8): 1}}, {}, rule, NOW), [])

    def test_fill_never_brings_back_deletions(self):
        self.assertEqual(seasons.plan_show({"fill": True}, self.ctm(), {}, {}, "watched", NOW), [])

    def test_next_season_ahead_of_the_last_one_kept(self):
        w = seasons.plan_show({"ahead": True}, self.ctm(False), {"Amanda": {(15, 8): 1}}, {}, "watched", NOW)
        self.assertEqual([(x["season"], x["kind"], x["monitor"]) for x in w], [(16, "next", True)])

    def test_a_monitored_season_is_fetched_without_play_history(self):
        w = seasons.plan_show({"ahead": True}, self.ctm(True), {}, {}, "watched", NOW)
        self.assertEqual([(x["season"], x["monitor"]) for x in w], [(16, False)])
        self.assertEqual(seasons.plan_show({"ahead": True}, self.ctm(False), {}, {}, "watched", NOW), [])


if __name__ == "__main__":
    unittest.main()
