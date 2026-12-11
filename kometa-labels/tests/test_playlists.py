"""sync_playlist when nothing is left to play."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import playlists  # noqa: E402


class Item:
    def __init__(self, key):
        self.ratingKey = key


class Playlist:
    def __init__(self, keys):
        self.held = [Item(k) for k in keys]

    def items(self):
        return list(self.held)

    def removeItems(self, items):
        gone = {i.ratingKey for i in items}
        self.held = [i for i in self.held if i.ratingKey not in gone]


class EmptyTest(unittest.TestCase):
    def test_gone_show_empties_its_playlist(self):
        pl = Playlist([1, 2, 3])
        r = playlists.sync_playlist(None, "Gone Episodes", [], existing=pl)
        self.assertEqual(pl.items(), [])
        self.assertEqual(r["removed"], 3)
        self.assertTrue(r["emptied"])

    def test_no_playlist_and_nothing_to_add(self):
        r = playlists.sync_playlist(None, "Never Built", [])
        self.assertEqual(r["skipped"], "nothing matches")

    def test_already_empty(self):
        r = playlists.sync_playlist(None, "Empty", [], existing=Playlist([]))
        self.assertEqual(r["skipped"], "nothing matches")


if __name__ == "__main__":
    unittest.main()
