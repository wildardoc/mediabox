"""cache_forget: entries go, then the cache file when empty, then an empty folder."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cache_forget  # noqa: E402
from media_database import MediaDatabase, CACHE_FILENAME  # noqa: E402


class ForgetTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.show = os.path.join(self.dir, 'Show', 'Season 01')
        os.makedirs(self.show)
        for name in ('e1.mp4', 'e2.mp4'):
            open(os.path.join(self.show, name), 'w').close()
        db = MediaDatabase()
        self.keys = {n: db.get_file_fingerprint(os.path.join(self.show, n))['hash'] for n in ('e1.mp4', 'e2.mp4')}
        with open(os.path.join(self.show, CACHE_FILENAME), 'w') as f:
            json.dump({h: {'file_name': n} for n, h in self.keys.items()}, f)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_entry_then_file_then_folder(self):
        db = MediaDatabase()
        os.remove(os.path.join(self.show, 'e1.mp4'))
        self.assertEqual(cache_forget.forget(db, os.path.join(self.show, 'e1.mp4')), 1)
        with open(os.path.join(self.show, CACHE_FILENAME)) as f:
            self.assertEqual(list(json.load(f)), [self.keys['e2.mp4']])        # only that entry went
        os.remove(os.path.join(self.show, 'e2.mp4'))
        cache_forget.forget(db, os.path.join(self.dir, 'Show'))
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'Show')))   # cache file, then empty folders
        self.assertTrue(os.path.isdir(self.dir))


if __name__ == '__main__':
    unittest.main()
