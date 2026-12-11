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


class Mix(unittest.TestCase):
    NOW = 1_000_000_000.0

    def track(self, key, artist, title, rating=None, plays=0, popular=0, added=0, album="Album"):
        return {"ratingKey": str(key), "grandparentTitle": artist, "title": title, "userRating": rating,
                "viewCount": plays, "ratingCount": popular, "addedAt": added or self.NOW - 400 * music.DAY,
                "parentTitle": album}

    def test_mix_has_liked_unheard_and_new_without_repeats_or_christmas(self):
        import random
        t = [self.track(i, "Alabama", f"Liked {i}", rating=10, plays=3) for i in range(60)]
        alike = ["Travis Tritt", "Merle Haggard", "Hank Williams", "Randy Travis"]
        t += [self.track(100 + i, alike[i % 4], f"Unheard {i}", popular=100 - i) for i in range(20)]
        t += [self.track(200 + i, "Nobody Alike", f"Other {i}") for i in range(10)]
        t += [self.track(300 + i, ["Jake Owen", "Brett Eldredge"][i % 2], f"New {i}", popular=50 - i,
                         added=self.NOW - 5 * music.DAY) for i in range(10)]
        t += [self.track(400, "Alabama", "Liked 1 (Remastered)", rating=10, album="Greatest Hits"),   # same song
              self.track(401, "Alabama", "Christmas in Dixie", rating=10),
              self.track(402, "Alabama", "Bad one", rating=2)]
        keys, counts = music.pick_mix(t, {"alabama": 10, "travistritt": 5, "merlehaggard": 4, "hankwilliams": 3, "randytravis": 2}, 20, self.NOW, random.Random(1))
        self.assertEqual(len(keys), 20)
        self.assertEqual(len(set(keys)), 20)
        self.assertEqual(counts, {"liked": 10, "unheard": 6, "new": 4})
        self.assertTrue(all(k not in keys for k in ("401", "402")))
        self.assertTrue(all(not 200 <= int(k) < 300 for k in keys))          # artist not alike
        new = [i for i, k in enumerate(keys) if int(k) >= 100]
        self.assertLess(max(b - a for a, b in zip(new, new[1:])), 4)         # spread out, not bunched

    def test_most_popular_new_songs_first_and_few_per_artist(self):
        import random
        t = [self.track(i, "Jake Owen", f"New {i}", popular=i, added=self.NOW - music.DAY) for i in range(10)]
        keys, counts = music.pick_mix(t, {}, 10, self.NOW, random.Random(1))
        self.assertEqual(counts["new"], 2)            # 20% of 10, max 3 per artist
        self.assertEqual(sorted(keys), ["8", "9"])


if __name__ == "__main__":
    unittest.main()
