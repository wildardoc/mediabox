#!/usr/bin/env python3
"""Tests for picking new artists (no Plex, Lidarr or ListenBrainz needed)."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import music  # noqa: E402


class Picking(unittest.TestCase):
    def test_names_match_across_spellings(self):
        self.assertEqual(music.norm("Trans‐Siberian Orchestra"), music.norm("Trans-Siberian Orchestra"))
        self.assertEqual(music.norm("The Oak Ridge Boys"), music.norm("Oak Ridge Boys"))
        self.assertEqual(music.norm("Brooks & Dunn"), music.norm("Brooks and Dunn"))

    def test_seeds_skip_various_artists_and_soften_heavy_play(self):
        w = music.seed_scores({"Various Artists": 400, "A": 400, "B": 4}, {"B": 25})
        self.assertNotIn("Various Artists", w)
        self.assertEqual(w["A"], 20)                 # sqrt(400)
        self.assertEqual(w["B"], 2 + 2 * 5)          # sqrt(4) + 2 * sqrt(25)

    def test_suggested_by_several_ranks_first_and_known_ones_are_left_out(self):
        seeds = {"s1": ("Alabama", 10.0), "s2": ("Toby Keith", 10.0)}
        similar = {"s1": [{"artist_mbid": "x", "name": "X", "score": 100}, {"artist_mbid": "y", "name": "Y", "score": 90},
                          {"artist_mbid": "have", "name": "H", "score": 100}],
                   "s2": [{"artist_mbid": "y", "name": "Y", "score": 100}, {"artist_mbid": "gone", "name": "G", "score": 100}]}
        ranked = music.rank_candidates(seeds, similar, have={"have"}, never={"gone"})
        self.assertEqual([r[2] for r in ranked], ["Y", "X"])
        self.assertEqual(ranked[0][3], ["Toby Keith", "Alabama"])

    def test_genre_is_one_of_the_top_three(self):
        self.assertTrue(music.in_genre(["Country", "Pop"], "country"))
        self.assertTrue(music.in_genre(["Pop", "Rock", "Contemporary Country"], "country"))
        self.assertFalse(music.in_genre(["Pop", "Teen Pop", "Dance-Pop", "Country"], "country"))
        self.assertTrue(music.in_genre(["Pop"], ""))

    def test_albums_profile_keeps_albums_and_soundtracks(self):
        self.assertTrue(music.fits_albums_profile({"albumType": "Album", "secondaryTypes": ["Soundtrack"]}))
        self.assertFalse(music.fits_albums_profile({"albumType": "Album", "secondaryTypes": ["Compilation"]}))
        self.assertFalse(music.fits_albums_profile({"albumType": "Single", "secondaryTypes": []}))

    def test_first_start_waits_a_week(self):
        d = tempfile.mkdtemp()
        m = music.Manager(d, "http://plex", "t")
        self.assertFalse(m.due(now=1000.0))
        self.assertFalse(m.due(now=1000.0 + 6 * music.DAY))
        self.assertTrue(m.due(now=1000.0 + 7 * music.DAY))


if __name__ == "__main__":
    unittest.main()
