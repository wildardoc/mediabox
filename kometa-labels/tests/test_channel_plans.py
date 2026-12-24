#!/usr/bin/env python3
"""Reading what Tunarr's channels can still play (channels.planned / in_use)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import channels  # noqa: E402

MIN = 60_000


def prog(pid, rk, guid, title):
    return {"type": "content", "id": pid, "duration": 30 * MIN,
            "program": {"sourceType": "plex", "externalId": rk, "title": title,
                        "identifiers": [{"type": "plex-guid", "id": guid}, {"type": "plex", "id": rk}]}}


class FakeTunarr:
    def __init__(self, start):
        self.start = start
        lineup = [{"type": "custom", "customShowId": "cs1", "id": p, "duration": 30 * MIN, "index": i}
                  for i, p in enumerate(["a", "b", "c"])]
        self.prog = {"channels": [{"id": "ch1", "number": 1, "name": "One ", "startTime": start},
                                  {"id": "test", "number": 91, "name": "TEST – One", "startTime": start}],
                     "ch1": {"lineup": lineup, "startTimeOffsets": [0, 30 * MIN, 60 * MIN],
                             "programs": {"a": prog("a", "11", "plex://episode/a", "A"),
                                          "b": prog("b", "12", "plex://episode/b", "B"),
                                          "c": prog("c", "13", "plex://episode/c", "C")},
                             "schedule": {"slots": [{"customShowId": "cs1"}]}}}

    def __call__(self, method, path, body=None):
        if path == "/api/channels":
            return self.prog["channels"]
        if path == "/api/channels/ch1/programming":
            return self.prog["ch1"]
        if path == "/api/custom-shows/cs1/programs":
            return [{"type": "custom", "program": prog("d", "14", "plex://episode/d", "D")}]
        raise AssertionError(f"unexpected {method} {path}")


class Planned(unittest.TestCase):
    def test_what_already_aired_is_left_out_and_test_channels_are_skipped(self):
        t = FakeTunarr(start=0)
        plan = channels.planned(t, now_ms=40 * MIN)
        self.assertEqual([c["number"] for c in plan], [1])
        self.assertEqual([i["title"] for i in plan[0]["items"]], ["B", "C"])
        self.assertEqual(plan[0]["items"][0]["start"], 30 * MIN)
        self.assertEqual(plan[0]["shows"], {"cs1"})

    def test_a_plan_that_ran_out_loops(self):
        t = FakeTunarr(start=0)
        plan = channels.planned(t, now_ms=100 * MIN)
        self.assertEqual(len(plan[0]["items"]), 3)
        self.assertEqual(plan[0]["items"][0]["start"], 90 * MIN)

    def test_in_use_has_the_plan_and_the_custom_shows_by_key_and_guid(self):
        keys = channels.in_use(FakeTunarr(start=0), now_ms=40 * MIN)
        self.assertEqual(keys, {"12", "13", "14", "plex://episode/b", "plex://episode/c", "plex://episode/d"})


class ProgramKeys(unittest.TestCase):
    def test_an_episode_counts_only_its_own_keys_not_its_show_or_season(self):
        # An episode carries its show's and season's keys too; they have no file
        # of their own, so counting them made every episode look deleted.
        ep = prog("e", "5", "plex://episode/e", "E")
        ep["program"]["show"] = {"sourceType": "plex", "externalId": "1", "identifiers": [{"type": "plex", "id": "1"}]}
        ep["program"]["season"] = {"sourceType": "plex", "externalId": "2"}
        self.assertEqual(channels.program_keys(ep), {"5", "plex://episode/e"})
        self.assertEqual(channels.program_keys({"type": "custom", "program": ep}), {"5", "plex://episode/e"})


if __name__ == "__main__":
    unittest.main()


class DuplicateSourceTest(unittest.TestCase):
    def test_same_show_twice_gets_one_slot(self):
        class T:
            def custom_show(self, title, name, sync=False, log=print):
                return "cs-" + title, 10
        ch = {"name": "Capers", "sources": [{"type": "show", "show": "The A-Team"},
                                            {"type": "show", "show": "Leverage"},
                                            {"type": "show", "show": "The A-Team"}]}
        said = []
        schedule, _ = channels.build_schedule(ch, T(), log=said.append)
        self.assertEqual(len(schedule["slots"]), 2)
        self.assertTrue(any("twice" in s for s in said))
