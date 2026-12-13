"""arr_client.reject with a fake app (no Sonarr/Radarr needed)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import arr_client  # noqa: E402


class FakeRadarr:
    app, parent, parent_param, files, import_event = 'radarr', 'movie', 'movieId', 'moviefile', 'downloadFolderImported'

    def __init__(self, grabbed):
        self.calls, self.grabbed = [], grabbed

    def call(self, method, path, body=None, **query):
        self.calls.append((method, path, body))
        if path == 'movie':
            return [{'id': 7, 'title': 'Ella Enchanted', 'path': '/movies/Ella'}]
        if path == 'moviefile':
            return [{'id': 70, 'path': '/movies/Ella/e.mp4'}]
        if path == 'history/movie':
            if not self.grabbed:
                return []
            return [{'id': 1, 'eventType': 'grabbed', 'downloadId': 'd', 'sourceTitle': 'Ella RUS', 'date': '1'},
                    {'id': 2, 'eventType': 'downloadFolderImported', 'downloadId': 'd', 'date': '2',
                     'data': {'importedPath': '/movies/Ella/e.mp4'}}]
        if path == 'config/downloadclient':
            return {'autoRedownloadFailed': True}
        return {}


class RejectTest(unittest.TestCase):
    def run_reject(self, grabbed):
        fake = FakeRadarr(grabbed)
        saved = arr_client.app_for
        arr_client.app_for = lambda *a, **k: fake
        try:
            out = arr_client.reject('movies/Ella/e.mp4', 'no English audio', delete=True)
        finally:
            arr_client.app_for = saved
        return out, [(m, p) for m, p, _ in fake.calls if m != 'GET'], fake.calls

    def test_deleted_file_stays_monitored_and_is_searched(self):
        out, writes, calls = self.run_reject(True)
        self.assertEqual(writes, [('DELETE', 'moviefile/70'), ('POST', 'history/failed/1'),
                                  ('PUT', 'movie/editor'), ('POST', 'command')])
        self.assertIn({'movieIds': [7], 'monitored': True}, [b for _, p, b in calls if p == 'movie/editor'])
        self.assertIn('searching', out)

    def test_hand_imported_file_is_still_replaced(self):
        out, writes, _ = self.run_reject(False)
        self.assertEqual(writes, [('DELETE', 'moviefile/70'), ('PUT', 'movie/editor'), ('POST', 'command')])
        self.assertIn('no grab to blocklist', out)


if __name__ == '__main__':
    unittest.main()
