#!/usr/bin/env python3
"""Tests for calendar channels' On Air playlists (onair.py)."""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import onair  # noqa: E402


def row(name, start, end, *lists, weights=(80, 20)):
    return {"name": name, "from": start, "to": end,
            "sources": [{"type": "playlist", "playlist": p, "weight": w} for p, w in zip(lists, weights)]}


CH = {"number": 4, "name": "Kids Holiday", "calendar": [
    row("Kids Christmas", "11-29", "12-25", "Xmas Movies", "Xmas Episodes"),
    row("Kids New Year's", "12-26", "01-04", "NY Movies", "NY Episodes"),
    row("Kids Valentine's Day", "02-01", "02-14", "Val Movies", "Val Episodes"),
]}
ITEMS = {"Xmas Movies": ["m1", "m2"], "Xmas Episodes": ["e1"], "NY Movies": ["n1"], "NY Episodes": [],
         "Val Movies": ["v1"], "Val Episodes": ["w1"]}


def items_of(src):
    return list(ITEMS[src["playlist"]])


class Shape(unittest.TestCase):
    def test_same_layout_plays_on_air(self):
        self.assertEqual(onair.shape(CH), [(80, None), (20, None)])
        self.assertEqual([s["playlist"] for s in onair.sources(CH)],
                         ["Kids Holiday On Air 1", "Kids Holiday On Air 2"])
        self.assertEqual(onair.sources(CH, "TEST – ")[0]["playlist"], "TEST – Kids Holiday On Air 1")

    def test_different_layouts_keep_rebuilding(self):
        ch = dict(CH, calendar=CH["calendar"] + [row("Odd", "03-01", "03-02", "A", weights=(100,))])
        self.assertIsNone(onair.shape(ch))
        self.assertIsNone(onair.shape({"name": "x", "sources": []}))


class Contents(unittest.TestCase):
    def test_a_day_plays_its_holiday(self):
        got = onair.contents(CH, datetime.date(2026, 12, 25), items_of)
        self.assertEqual(got, {0: ["m1", "m2"], 1: ["e1"]})

    def test_empty_slot_plays_the_others(self):
        got = onair.contents(CH, datetime.date(2026, 12, 26), items_of)
        self.assertEqual(got, {0: ["n1"], 1: ["n1"]})

    def test_between_holidays_carries_the_next_one(self):
        got = onair.contents(CH, datetime.date(2027, 1, 20), items_of)
        self.assertEqual(got, {0: ["v1"], 1: ["w1"]})

    def test_nothing_at_all_leaves_it(self):
        self.assertEqual(onair.contents(CH, datetime.date(2026, 12, 1), lambda s: []), {})


class Timing(unittest.TestCase):
    def test_plan_end_is_start_plus_duration(self):
        start = datetime.datetime(2026, 12, 23, 4, 20)
        live = {"startTime": int(start.timestamp() * 1000), "duration": 72 * 3600 * 1000}
        self.assertEqual(onair.plan_end(live), datetime.datetime(2026, 12, 26, 4, 20))
        self.assertIsNone(onair.plan_end(None))

    def test_misaligned(self):
        def at(h, m):
            return {"startTime": int(datetime.datetime(2026, 12, 17, h, m).timestamp() * 1000)}
        self.assertTrue(onair.misaligned(at(14, 19), 4 * 60 + 15))
        self.assertFalse(onair.misaligned(at(4, 40), 4 * 60 + 15))
        self.assertFalse(onair.misaligned(at(3, 50), 4 * 60 + 15))
        self.assertFalse(onair.misaligned(None, 255))


if __name__ == '__main__':
    unittest.main()
