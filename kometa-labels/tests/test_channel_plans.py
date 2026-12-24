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


class KeepPlaceTest(unittest.TestCase):
    """A rebuild starts an in-order show where the channel had got to, not
    at episode 1 (Tunarr always restarts it)."""

    def setUp(self):
        self.sched = {"slots": [{"customShowId": "ge", "order": "next"},
                                {"customShowId": "mix", "order": "shuffle"}]}
        # Channel started at 0; 10-minute episodes
        M = self.M = 60_000
        self.channel = {"startTime": 0}
        self.prog = {"lineup": [{"id": "a", "duration": 10 * M, "customShowId": "ge"},
                                {"id": "x", "duration": 10 * M, "customShowId": "mix"},
                                {"id": "b", "duration": 10 * M, "customShowId": "ge"},
                                {"id": "c", "duration": 10 * M, "customShowId": "ge"}],
                     "startTimeOffsets": [0, 10 * M, 20 * M, 30 * M]}

    def test_due_from_the_episode_on_now(self):
        M = self.M
        due = channels.resume_points(self.channel, self.prog, self.sched, 25 * M)
        self.assertEqual(due, {"ge": ["b", "c"]})     # b is on now
        due = channels.resume_points(self.channel, self.prog, self.sched, 29 * M + 30_000)
        self.assertEqual(due, {"ge": ["c"]})          # b all but over
        due = channels.resume_points(self.channel, self.prog, self.sched, -M)
        self.assertEqual(due, {"ge": ["a", "b", "c"]})

    def test_rotate(self):
        ps = [{"id": i} for i in "abcd"]
        self.assertEqual([p["id"] for p in channels.rotate(ps, ["c"])], list("cdab"))
        self.assertIsNone(channels.rotate(ps, ["a"]))
        self.assertEqual([p["id"] for p in channels.rotate(ps, ["gone", "b"])], list("bcda"))
        self.assertIsNone(channels.rotate(ps, ["gone"]))

    def test_apply_turns_the_show_then_puts_it_back(self):
        prog, puts = self.prog, []
        show = {"id": "ge", "name": "Good Eats Episodes", "syncExternalPlaylistId": "9",
                "syncMediaSourceId": "src", "syncMediaSourceType": "plex"}
        programs = [{"id": i, "duration": 10} for i in "abc"]

        class T:
            def call(self, m, p, body=None):
                if m == "PUT":
                    puts.append(([x["id"] for x in body["programs"]], body["syncExternalPlaylistId"]))
                    return None
                if p == "/api/channels/ch":
                    return {"startTime": -100_000_000}
                if p.endswith("/programming") and m == "GET":
                    return {"lineup": [dict(prog["lineup"][3])], "startTimeOffsets": [100_000_000]}
                if p == "/api/custom-shows/ge":
                    return show
                if p == "/api/custom-shows/ge/programs":
                    return programs
                if p.endswith("/schedule-slots"):
                    self.order = list(puts[-1][0]) if puts else None
                    return {"lineup": [{"id": "c"}], "seed": [1], "discardCount": 0}
                return None
        t = T()
        said = []
        channels.apply_schedule(t, "ch", self.sched, now_ms=1, log=said.append)
        self.assertEqual(t.order, ["c", "a", "b"])            # built from the turned list
        self.assertEqual(puts, [(["c", "a", "b"], "9"), (["a", "b", "c"], "9")])
        self.assertTrue(any("keeps its place" in s for s in said))
