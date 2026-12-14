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


class FakeRescanApp:
    """Radarr or Sonarr whose rescan unmonitors (the "unmonitor deleted" setting)."""

    def __init__(self, app, monitored=True, has_file=True):
        self.app = app
        self.parent, self.parent_param = ('movie', 'movieId') if app == 'radarr' else ('series', 'seriesId')
        self.monitored, self.has_file, self.calls = monitored, has_file, []
        self.eps = {1: True, 2: True, 3: False}        # episode id -> monitored
        self.rescanned = False

    def call(self, method, path, body=None, **query):
        self.calls.append((method, path, body))
        if path in ('movie', 'series'):
            return [{'id': 7, 'title': 'T', 'path': '/movies/T', 'monitored': self.monitored}]
        if path == 'command':
            self.rescanned = True
            self.monitored = False                      # the app unmonitors on the "missing" old file
            self.eps = {k: False for k in self.eps}
            return {'id': 99, 'status': 'queued'}
        if path == 'command/99':
            return {'id': 99, 'status': 'completed'}
        if path == 'movie/7':
            return {'id': 7, 'monitored': self.monitored, 'hasFile': self.has_file}
        if path == 'episode':
            return [{'id': k, 'monitored': v, 'hasFile': k != 2} for k, v in self.eps.items()]
        return {}


class RescanTest(unittest.TestCase):
    def rescan(self, fake):
        saved = arr_client.app_for
        arr_client.app_for = lambda *a, **k: fake
        try:
            return arr_client.rescan('movies/T/t.mp4', sleep=lambda s: None)
        finally:
            arr_client.app_for = saved

    def test_converted_movie_stays_monitored(self):
        fake = FakeRescanApp('radarr')
        out = self.rescan(fake)
        self.assertIn(('PUT', 'movie/editor', {'movieIds': [7], 'monitored': True}), fake.calls)
        self.assertIn('kept monitored', out)

    def test_deleted_meanwhile_stays_unmonitored(self):
        fake = FakeRescanApp('radarr', has_file=False)
        self.rescan(fake)
        self.assertNotIn('movie/editor', [p for _, p, _ in fake.calls])

    def test_unmonitored_movie_left_alone(self):
        fake = FakeRescanApp('radarr', monitored=False)
        self.rescan(fake)
        self.assertNotIn('movie/editor', [p for _, p, _ in fake.calls])

    def test_episodes_monitored_before_with_files_come_back(self):
        fake = FakeRescanApp('sonarr')
        out = self.rescan(fake)
        puts = [b for m, p, b in fake.calls if p == 'episode/monitor']
        self.assertEqual(puts, [{'episodeIds': [1], 'monitored': True}])   # 2 has no file, 3 wasn't monitored
        self.assertIn('kept 1 episode monitored', out)


if __name__ == '__main__':
    unittest.main()
