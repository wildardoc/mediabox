"""Tests for the Whisper subtitle job's file handling (no Whisper needed)."""
import os
import shutil
import sys
import tempfile
import time
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import subtitle_whisper as sw  # noqa: E402
import subtitle_worker as swk  # noqa: E402


def srt(n):
    return ''.join(f"{i}\n00:00:{i % 60:02},000 --> 00:00:{i % 60:02},500\nline {i}\n\n" for i in range(1, n + 1))


class SubtitleFiles(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.video = os.path.join(self.dir, 'Film (2014) Bluray-1080p.mp4')
        open(self.video, 'w').close()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def put(self, suffix, text=''):
        p = os.path.join(self.dir, 'Film (2014) Bluray-1080p' + suffix)
        with open(p, 'w') as f:
            f.write(text)
        return p

    def test_sidecar_kinds(self):
        self.put('.en.srt', srt(800))
        self.put('.en.forced.srt', srt(40))
        self.put('.forced.eng.sup')
        self.put('.fr.srt', srt(800))
        have = sw.existing_subs(self.video, probe_streams=[])
        self.assertEqual(len(have['full']), 1)
        self.assertEqual(len(have['forced']), 2)
        self.assertEqual(have['mislabeled_forced'], [])

    def test_embedded_tracks(self):
        streams = [{'codec_name': 'mov_text', 'tags': {'language': 'eng'}, 'disposition': {'forced': 1}},
                   {'codec_name': 'mov_text', 'tags': {'language': 'eng'}, 'disposition': {'forced': 0}},
                   {'codec_name': 'mov_text', 'tags': {'language': 'spa'}, 'disposition': {'forced': 1}}]
        have = sw.existing_subs(self.video, probe_streams=streams)
        self.assertEqual(len(have['forced']), 1)
        self.assertEqual(len(have['full']), 1)

    def test_full_subtitle_labeled_forced_is_removed_when_a_full_one_exists(self):
        self.put('.en.srt', srt(839))
        bad = self.put('.en.forced.srt', srt(839))
        have = sw.existing_subs(self.video, probe_streams=[])
        self.assertEqual(have['mislabeled_forced'], [bad])
        self.assertTrue(sw.fix_mislabeled(self.video, have, log=lambda *_: None))
        self.assertFalse(os.path.exists(bad))

    def test_full_subtitle_labeled_forced_becomes_the_full_one(self):
        bad = self.put('.en.forced.srt', srt(500))
        have = sw.existing_subs(self.video, probe_streams=[])
        sw.fix_mislabeled(self.video, have, log=lambda *_: None)
        self.assertFalse(os.path.exists(bad))
        self.assertTrue(os.path.exists(os.path.join(self.dir, 'Film (2014) Bluray-1080p.en.srt')))

    def test_short_forced_without_full_is_kept(self):
        self.put('.en.forced.srt', srt(30))
        have = sw.existing_subs(self.video, probe_streams=[])
        self.assertEqual(len(have['forced']), 1)


class Cues(unittest.TestCase):
    def seg(self, start, end, text, words=None):
        return types.SimpleNamespace(start=start, end=end, text=text, words=words)

    def word(self, start, end, w):
        return types.SimpleNamespace(start=start, end=end, word=w)

    def test_short_segment_kept_with_offset(self):
        cues = sw.cues_from_segments([self.seg(1.0, 3.0, ' Hello there. ')], offset=600)
        self.assertEqual(cues, [(601.0, 603.0, 'Hello there.')])

    def test_long_segment_split_at_words(self):
        words = [self.word(i, i + 0.9, f" w{i}") for i in range(14)]
        cues = sw.cues_from_segments([self.seg(0, 14, ' '.join(f'w{i}' for i in range(14)), words)])
        self.assertGreater(len(cues), 1)
        self.assertTrue(all(b - a <= sw.CUE_MAX_SECONDS + 1 for a, b, _ in cues))

    def test_hallucinations_dropped(self):
        self.assertEqual(sw.cues_from_segments([self.seg(0, 2, 'Thanks for watching!')]), [])

    def test_srt_output(self):
        d = tempfile.mkdtemp()
        try:
            p = os.path.join(d, 'x.en.forced.srt')
            sw.write_srt(p, [(3725.5, 3727.0, 'A line long enough that it has to be wrapped onto two lines')])
            text = open(p).read()
            self.assertIn('01:02:05,500 --> 01:02:07,000', text)
            self.assertEqual(text.split('\n\n')[0].count('\n'), 3)   # number, time, two text lines
        finally:
            shutil.rmtree(d)


class Scan(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.video = os.path.join(self.dir, 'Show - S01E01.mp4')
        open(self.video, 'w').close()
        old = time.time() - 10 * 86400
        os.utime(self.video, (old, old))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_new_file_needs_check_and_recorded_one_does_not(self):
        now = time.time()
        self.assertEqual(swk.needs_check(self.video, {}, now), 'new')
        swk.save_result(self.video, {'forced': 'none', 'full': 'had'})
        self.assertIsNone(swk.needs_check(self.video, swk.load_marker(self.dir), now))

    def test_waiting_full_subtitle_comes_due(self):
        swk.save_result(self.video, {'forced': 'none', 'full': 'waiting'})
        self.assertEqual(swk.needs_check(self.video, swk.load_marker(self.dir), time.time()), 'full due')

    def test_changed_file_is_checked_again(self):
        swk.save_result(self.video, {'forced': 'none', 'full': 'had'})
        with open(self.video, 'w') as f:
            f.write('new')
        old = time.time() - 2 * 86400
        os.utime(self.video, (old, old))
        self.assertEqual(swk.needs_check(self.video, swk.load_marker(self.dir), time.time()), 'new')

    def test_brand_new_file_waits_an_hour(self):
        os.utime(self.video, None)
        self.assertIsNone(swk.needs_check(self.video, {}, time.time()))


if __name__ == '__main__':
    unittest.main()
