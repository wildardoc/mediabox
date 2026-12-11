#!/usr/bin/env python3
"""Tests for checking audio languages by ear (no Whisper needed)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import detect_language as dl  # noqa: E402
from ffmpeg_probe import apply_heard, select_audio_source, streams_to_hear, unconvertible_reason  # noqa: E402


def probe(*tracks):
    """tracks: (language or None, title) -> an ffprobe-style probe with a video stream first."""
    streams = [{'index': 0, 'codec_type': 'video'}]
    for i, (lang, title) in enumerate(tracks, 1):
        tags = {k: v for k, v in (('language', lang), ('title', title)) if v}
        streams.append({'index': i, 'codec_type': 'audio', 'channels': 2, 'tags': tags})
    return {'streams': streams}


class Voting(unittest.TestCase):
    def test_two_of_three_spots_decide(self):
        self.assertEqual(dl.vote([('pt', 0.97), ('pt', 0.9), ('es', 0.7)]), 'por')
        self.assertEqual(dl.vote([('en', 0.9), ('en', 0.95), ('en', 0.99)]), 'eng')

    def test_unsure_spots_do_not_count(self):
        self.assertEqual(dl.vote([('pt', 0.3), ('en', 0.4), ('en', 0.9)]), '')   # one sure spot isn't enough
        self.assertEqual(dl.vote([('pt', 0.9), ('en', 0.9), ('es', 0.9)]), '')   # no majority
        self.assertEqual(dl.vote([]), '')

    def test_eight_spots_after_a_retry(self):
        # 3 unsure + 5 more: 4 confident Portuguese of 5 confident decide it
        heard = [('pt', 0.3), ('en', 0.4), ('pt', 0.5), ('pt', 0.9), ('pt', 0.8), ('en', 0.7), ('pt', 0.95), ('pt', 0.9)]
        self.assertEqual(dl.vote(heard), 'por')


class Retagging(unittest.TestCase):
    def test_nothing_to_hear_when_a_track_is_tagged_english(self):
        self.assertEqual(streams_to_hear(probe(('en-US', None), (None, None))), [])
        self.assertEqual(streams_to_hear(probe((None, None), ('por', None), ('eng', 'Commentary'))), [1, 2])

    def test_untagged_portuguese_dub_is_rejected(self):
        p = probe((None, None))
        self.assertIsNotNone(select_audio_source(p))          # unheard: assumed English
        apply_heard(p, {1: {'lang': 'por'}})
        self.assertIn('no English audio', unconvertible_reason(p))

    def test_english_mistagged_as_portuguese_is_kept(self):
        p = probe(('por', None), ('spa', None))
        self.assertIsNotNone(unconvertible_reason(p))
        changes = apply_heard(p, {1: {'lang': 'eng'}, 2: {'lang': 'spa'}})
        self.assertIsNone(unconvertible_reason(p))
        self.assertEqual(select_audio_source(p)['index'], 1)
        self.assertEqual(changes, ['stream 1: tagged por, sounds eng'])

    def test_not_sure_leaves_the_tags_alone(self):
        p = probe((None, None))
        self.assertEqual(apply_heard(p, {1: {'lang': ''}}), [])
        self.assertIsNone(unconvertible_reason(p))


if __name__ == '__main__':
    unittest.main()
