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
             mock.patch.object(ls.tq, 'enqueue', side_effect=lambda rel, **kw: (queued.append(rel), ('queued', None))[1]), \
             mock.patch('builtins.print'):
            ls.main()
        return queued

    def test_ten_bit_first(self):
        files = {'a.mp4': ['audio_not_english_tagged'], 'b.mp4': [], 'c.mp4': ['10bit_needs_conversion'],
                 'd.mp4': ['not_aac_codec'], 'e.mp4': ['10bit_needs_conversion', 'not_aac_codec']}
        self.assertEqual(self.run_scan(files, 2), ['c.mp4', 'e.mp4'])
        self.assertEqual(self.run_scan(files, 3), ['c.mp4', 'e.mp4', 'a.mp4'])
        self.assertEqual(self.run_scan(files, 10), ['c.mp4', 'e.mp4', 'a.mp4', 'd.mp4'])

    def test_no_english_audio_first(self):
        files = {'a.mp4': ['10bit_needs_conversion'], 'b.mp4': ['non_english_subtitles'],
                 'c.mp4': ['unconvertible (no English audio (only: por))']}
        self.assertEqual(self.run_scan(files, 2), ['a.mp4', 'c.mp4'])


if __name__ == '__main__':
    unittest.main()
