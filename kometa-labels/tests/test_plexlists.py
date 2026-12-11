#!/usr/bin/env python3
"""Tests for the label plan, seasons and outside lists (no Plex or TMDb needed)."""

import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import plexlists as pl  # noqa: E402


class Plan(unittest.TestCase):
    def test_hand_picked_add(self):
        adds, rms = pl.plan_movie_labels({1: set(), 2: {"L"}}, {"L": {1, 2}}, {}, {}, {})
        self.assertEqual((adds, rms), ({1: {"L"}}, {}))

    def test_remove_wins_over_automatic(self):
        adds, rms = pl.plan_movie_labels({1: {"A"}}, {}, {"A": {1}}, {}, {"A": {1}})
        self.assertEqual((adds, rms), ({}, {1: {"A"}}))

    def test_outside_list_drops_what_fell_off_but_not_hand_added(self):
        have = {1: {"List-X"}, 2: {"List-X"}, 3: {"List-X"}, 4: set()}
        adds, rms = pl.plan_movie_labels(have, {"List-X": {3}}, {}, {"List-X": {1, 4}}, {})
        self.assertEqual(adds, {4: {"List-X"}})
        self.assertEqual(rms, {2: {"List-X"}})

    def test_outside_list_leaves_other_labels(self):
        adds, rms = pl.plan_movie_labels({1: {"Holiday-Christmas"}}, {}, {}, {"List-X": set()}, {})
        self.assertEqual((adds, rms), ({}, {}))

    def test_automatic_only_adds(self):
        adds, rms = pl.plan_movie_labels({1: {"K"}, 2: set()}, {}, {}, {}, {"K": {2}})
        self.assertEqual((adds, rms), ({2: {"K"}}, {}))


class Seasons(unittest.TestCase):
    def test_plain_range(self):
        self.assertTrue(pl.in_season(datetime.date(2026, 10, 31), "10-01", "10-31"))
        self.assertFalse(pl.in_season(datetime.date(2026, 11, 1), "10-01", "10-31"))

    def test_range_over_new_year(self):
        for d in (datetime.date(2026, 11, 15), datetime.date(2026, 12, 31), datetime.date(2027, 1, 6)):
            self.assertTrue(pl.in_season(d, "11-15", "01-06"), d)
        self.assertFalse(pl.in_season(datetime.date(2027, 1, 7), "11-15", "01-06"))
        self.assertFalse(pl.in_season(datetime.date(2026, 11, 14), "11-15", "01-06"))


class M:
    def __init__(self, title, rating):
        self.title, self.contentRating = title, rating


class KidsAnimated(unittest.TestCase):
    def test_rating_and_holiday_words(self):
        movies = {1: M("Toy Story", "G"), 2: M("Shrek", "PG"), 3: M("Akira", "R"),
                  4: M("A Charlie Brown Christmas", "G"), 5: M("Not animated", "G")}
        got = pl.kids_animated_rule(movies, {1, 2, 3, 4}, {"G", "PG"}, ["christmas"])
        self.assertEqual(sorted(got), [1, 2])


class FakeTmdb:
    movies = {10: {"c": 9332, "co": [2], "k": [180547]}, 11: {"c": None, "co": [3], "k": []},
              12: {"c": 86066, "co": [2, 7], "k": [5]}}

    def movie(self, i):
        return self.movies[i]

    def list_ids(self, list_id):
        return [12, 99, 10]


class Outside(unittest.TestCase):
    def test_collection_company_keyword(self):
        t, lib = FakeTmdb(), {10, 11, 12}
        self.assertEqual(pl.outside_members({"type": "tmdb_collection", "value": [9332, 86066]}, t, lib), [10, 12])
        self.assertEqual(pl.outside_members({"type": "tmdb_company", "value": "3, 7"}, t, lib), [11, 12])
        self.assertEqual(pl.outside_members({"type": "tmdb_keyword", "value": 180547}, t, lib), [10])

    def test_list_keeps_its_order(self):
        self.assertEqual(pl.outside_members({"type": "tmdb_list", "value": 5}, FakeTmdb(), {10, 12}), [12, 99, 10])


if __name__ == '__main__':
    unittest.main()
