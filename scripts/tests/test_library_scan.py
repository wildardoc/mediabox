import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import library_scan as ls  # noqa: E402


class FirstRoundTest(unittest.TestCase):
    """Files that play badly on the channels (10-bit) are queued before the
    rest, wherever they sit in the library."""

    def run_scan(self, files, room):
        queued = []
        self.extras = []
        argv = ['library_scan.py', '--enqueue', str(room)]
        with mock.patch.object(sys, 'argv', argv), \
             mock.patch.object(ls, 'library_dirs', return_value=['/m']), \
             mock.patch.object(ls, 'media_files', return_value=list(files)), \
             mock.patch.object(ls, 'check', side_effect=lambda db, p: (files[p], None)), \
             mock.patch.object(ls, 'leave_alone', return_value=None), \
             mock.patch.object(ls, 'library_jobs_waiting', return_value=0), \
             mock.patch.object(ls, 'MediaDatabase'), \
             mock.patch.object(ls.tq, 'queue_dir', return_value='/q'), \
             mock.patch.object(ls.tq, 'ensure_dirs'), \
             mock.patch.object(ls.tq, 'QueueIndex'), \
             mock.patch.object(ls.tq, 'to_rel', side_effect=lambda p: p), \
             mock.patch.object(ls, 'prune', return_value=0), \
             mock.patch.object(ls.tq, 'enqueue', side_effect=lambda rel, **kw: (queued.append(rel), self.extras.append(kw['extra']), ('queued', None))[2]), \
             mock.patch('builtins.print'):
            ls.main()
        return queued

    def test_priority_tiers(self):
        files = {'subs.mp4': ['non_english_subtitles'],
                 'tenbit.mp4': ['10bit_needs_conversion'],
                 'por.mp4': ['unconvertible (no English audio (only: por))'],
                 'tag.mp4': ['audio_not_english_tagged', 'audio_tracks_not_2ch'],
                 'fine.mp4': [],
                 'hevc.mp4': ['not_h264_codec', 'audio_not_aac'],
                 'dv.mp4': ['unconvertible (Dolby Vision profile 5 with no HDR10/SDR base layer)']}
        self.assertEqual(self.run_scan(files, 10),
                         ['hevc.mp4', 'dv.mp4', 'por.mp4', 'tag.mp4', 'tenbit.mp4', 'subs.mp4'])
        self.assertEqual(self.run_scan(files, 3), ['hevc.mp4', 'dv.mp4', 'por.mp4'])
        self.assertEqual([e['tier'] for e in self.extras], [1, 1, 2])
        self.assertTrue(all(e['priority'] == 'low' for e in self.extras))

    def test_tier(self):
        self.assertEqual(ls.tier(['10bit_needs_conversion', 'audio_not_english_tagged']), 2)
        self.assertEqual(ls.tier(['audio_tracks_not_6_2ch']), 4)


class PruneTest(unittest.TestCase):
    """Waiting repairs whose file is gone or already fine are dropped."""

    def test_prune(self):
        import shutil
        import tempfile
        root = tempfile.mkdtemp()
        try:
            qdir = os.path.join(root, '.transcode-queue')
            ls.tq.ensure_dirs(qdir)
            for name in ('broken.mp4', 'fixed.mp4'):
                open(os.path.join(root, name), 'w').close()
            with mock.patch.dict(os.environ, {'TRANSCODE_MEDIA_ROOT': root}):
                ids = {}
                for name in ('broken.mp4', 'fixed.mp4', 'gone.mp4'):
                    _, p = ls.tq.enqueue(name, qdir=qdir, source=ls.SOURCE, extra={'priority': 'low'})
                    ids[name] = ls.tq.read_json(p)['id']
                ls.tq.enqueue('import.mp4', qdir=qdir, source='sonarr')     # not ours: kept
                fine = {os.path.join(root, 'fixed.mp4')}
                with mock.patch.object(ls, 'check', side_effect=lambda db, p: ([] if p in fine else ['x'], None)), \
                     mock.patch('builtins.print'):
                    self.assertEqual(ls.prune(None, qdir), 2)
                left = sorted(ls.tq.read_json(p)['rel_path'] for _, p in ls.tq.list_dir(qdir, 'pending'))
                self.assertEqual(left, ['broken.mp4', 'import.mp4'])
                self.assertEqual(ls.tq.list_dir(qdir, 'running'), [])
        finally:
            shutil.rmtree(root)


if __name__ == '__main__':
    unittest.main()
