"""A repair never changes what's wanted: held, replaced and restored items
stay monitored even though Sonarr/Radarr unmonitor a file that went missing."""
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import audio_repair  # noqa: E402


class FakeArr:
    def __init__(self, releases=None):
        self.calls, self.releases = [], releases or []

    def call(self, method, path, body=None, timeout=120, **query):
        self.calls.append((method, path, body))
        if path == '/release':
            return self.releases
        if path == '/queue':
            return {'records': []}
        return {}

    def command(self, name, wait=True, **params):
        self.calls.append(('CMD', name, params))
        return {'status': 'completed'}


class KeepMonitoredTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.lib = os.path.join(self.tmp, 'tv')
        self.path = os.path.join(self.lib, 'Show', 'Season 01', 'Show - S01E01.mp4')
        os.makedirs(os.path.dirname(self.path))
        open(self.path, 'w').close()
        self.item = {'kind': 'tv', 'arr_id': 7, 'season': 1, 'episode_ids': [70], 'title': 'Show',
                     'size': 1, 'status': 'pending'}
        self.state = {'items': {self.path: self.item}}
        self.args = types.SimpleNamespace(dry_run=False, max_items=10, max_gb=100, retry_days=7, hold_days=4)
        patches = [mock.patch.object(audio_repair, 'library_dir', return_value=self.lib),
                   mock.patch.object(audio_repair, 'save_state'),
                   mock.patch.object(audio_repair, 'log'),
                   mock.patch.object(audio_repair.transcode_queue, 'QueueIndex', side_effect=OSError),
                   mock.patch.object(audio_repair.transcode_queue, 'is_busy', return_value=False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def monitors(self, arr):
        return [c for c in arr.calls if c[1] == '/episode/monitor' and c[2] == {'episodeIds': [70], 'monitored': True}]

    def test_hold_monitors_after_the_rescan_and_before_the_search(self):
        arr = FakeArr(releases=[{'rejections': []}])
        audio_repair.start_batch(self.state, {'tv': arr}, {}, self.args)
        order = [c[1] for c in arr.calls if c[0] in ('CMD', 'PUT')]
        self.assertEqual(order, ['RescanSeries', '/episode/monitor', 'EpisodeSearch'])
        self.assertEqual(self.item['status'], 'held')

    def test_restored_file_is_monitored_again(self):
        held = audio_repair.hold_path(self.path, 'tv')
        os.makedirs(os.path.dirname(held))
        os.rename(self.path, held)
        self.item.update(status='held', held_path=held, held_at=time.time() - 10 * 86400)
        arr = FakeArr()
        with mock.patch.object(audio_repair, 'current_file', return_value=None):
            audio_repair.check_held(self.state, {'tv': arr}, self.args)
        self.assertTrue(os.path.exists(self.path))
        self.assertEqual(len(self.monitors(arr)), 1)

    def test_replaced_file_is_monitored_again(self):
        held = audio_repair.hold_path(self.path, 'tv')
        os.makedirs(os.path.dirname(held))
        os.rename(self.path, held)
        self.item.update(status='held', held_path=held, held_at=time.time())
        arr = FakeArr()
        with mock.patch.object(audio_repair, 'current_file', return_value=self.path), \
                mock.patch.object(audio_repair, 'audio_channels', return_value=[6, 2]), \
                mock.patch.object(audio_repair, 'is_damaged', return_value=False):
            open(self.path, 'w').close()
            audio_repair.check_held(self.state, {'tv': arr}, self.args)
        self.assertEqual(self.item['status'], 'done')
        self.assertEqual(len(self.monitors(arr)), 1)


if __name__ == '__main__':
    unittest.main()
