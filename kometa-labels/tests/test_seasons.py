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
    def eps(self, low_mon=True):
        """Season 1 all on disk, episodes 1-3 below the cutoff; season 2 fine."""
        out = []
        for i in range(1, 6):
            out.append({"id": i, "seasonNumber": 1, "episodeNumber": i, "hasFile": True, "monitored": low_mon or i > 3,
                        "airDateUtc": PAST, "episodeFile": {"qualityCutoffNotMet": i <= 3}})
        for i in range(1, 4):
            out.append({"id": 10 + i, "seasonNumber": 2, "episodeNumber": i, "hasFile": True, "monitored": True,
                        "airDateUtc": PAST, "episodeFile": {"qualityCutoffNotMet": False}})
        return out

    def plan(self, table, **kw):
        return seasons.plan_show({"upgrade": True, **kw}, table, {}, kw.pop("tried", {}), None, NOW)

    def test_upgrade_searches_the_low_quality_episodes(self):
        w = self.plan(seasons.season_table(self.eps(), NOW))
        self.assertEqual([(x["season"], x["kind"], x["upgrade"]) for x in w], [(1, "upgrade", [1, 2, 3])])

    def test_only_monitored_episodes(self):
        self.assertEqual(self.plan(seasons.season_table(self.eps(low_mon=False), NOW)), [])

    def test_upgrades_come_after_fetching(self):
        eps = self.eps() + [{"id": 30, "seasonNumber": 3, "episodeNumber": 1, "hasFile": False,
                             "monitored": False, "airDateUtc": PAST}]
        w = self.plan(seasons.season_table(eps, NOW), fill=True)
        self.assertEqual([(x["season"], x["kind"]) for x in w], [(3, "fill"), (1, "upgrade")])

    def test_upgrade_retries_are_kept_apart_from_fetching(self):
        t = seasons.season_table(self.eps(), NOW)
        w = seasons.plan_show({"upgrade": True}, t, {}, {"1": NOW - 60}, None, NOW)
        self.assertEqual([x["kind"] for x in w], ["upgrade"])
        self.assertEqual(seasons.plan_show({"upgrade": True}, t, {}, {"u1": NOW - 60}, None, NOW), [])


if __name__ == "__main__":
    unittest.main()
