#!/usr/bin/env python3
"""Tests for the download manager's decisions (no Deluge or *arr needed).

    python3 -m unittest discover -s kometa-labels/tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import downloads as dm  # noqa: E402

H = dm.HOUR
NOW = 1_000_000.0


def files(*specs):
    return [{'index': i, 'path': p, 'size': s} for i, (p, s) in enumerate(specs)]


def torrent(fl, label='tv-sonarr', progress=50.0, state='Downloading', **kw):
    t = {'name': 'X', 'label': label, 'progress': progress, 'state': state, 'files': fl,
         'file_priorities': [1] * len(fl), 'total_done': 100, 'num_seeds': 0, 'time_added': NOW - H,
         'ratio': 0.0, 'completed_time': 0}
    t.update(kw)
    return t


APP = {'known': True, 'imported': False, 'queue': {'id': 7}}


class Junk(unittest.TestCase):
    def test_exe_only_is_junk(self):
        a, r, _ = dm.decide(torrent(files(('Show.S01E01/setup.exe', 900))), NOW, {}, APP)
        self.assertEqual(a, 'give_up')
        self.assertIn('no video', r)

    def test_iso_bigger_than_video_is_junk(self):
        fl = files(('a/movie.iso', 4_000_000_000), ('a/movie.mkv', 1_000))
        self.assertEqual(dm.decide(torrent(fl, label='radarr'), NOW, {}, APP)[0], 'give_up')

    def test_archives_only_is_junk(self):
        _, r, _ = dm.decide(torrent(files(('a/a.rar', 5000), ('a/a.r00', 5000))), NOW, {}, APP)
        self.assertIn('archives', r)

    def test_rarbg_marker_is_not_junk(self):
        fl = files(('N/RARBG_DO_NOT_MIRROR.exe', 100), ('N/n.mkv', 2_000_000_000))
        a, _, extra = dm.decide(torrent(fl), NOW, {}, APP)
        self.assertEqual((a, extra), ('skip_files', [0]))

    def test_sample_is_skipped_not_counted(self):
        fl = files(('S/s.mkv', 2_000_000_000), ('S/Sample/s-sample.mkv', 50_000_000))
        self.assertEqual(dm.decide(torrent(fl), NOW, {}, APP)[2], [1])

    def test_sample_only_is_junk(self):
        fl = files(('S/Sample/s-sample.mkv', 50_000_000))
        self.assertEqual(dm.decide(torrent(fl), NOW, {}, APP)[0], 'give_up')

    def test_lidarr_wants_audio(self):
        fl = files(('A/01.flac', 30_000_000), ('A/cover.jpg', 300_000))
        self.assertEqual(dm.decide(torrent(fl, label='lidarr'), NOW, {}, APP)[0], 'keep')
        fl = files(('A/concert.mkv', 3_000_000_000))
        self.assertEqual(dm.decide(torrent(fl, label='lidarr'), NOW, {}, APP)[0], 'give_up')

    def test_non_english_subtitles_skipped(self):
        fl = files(('S/s.mkv', 2_000_000_000), ('S/s.en.srt', 50_000), ('S/s.ger.sup', 30_000_000),
                   ('S/Subs/2_English.srt', 50_000), ('S/Subs/3_Spanish.srt', 50_000),
                   ('S/s.fr.forced.srt', 5_000), ('S/s.srt', 50_000), ('S/s.en.sdh.srt', 50_000))
        self.assertEqual(dm.decide(torrent(fl), NOW, {}, APP)[2], [2, 4, 5])

    def test_already_skipped_files_not_flagged_again(self):
        fl = files(('N/x.exe', 100), ('N/n.mkv', 2_000_000_000))
        t = torrent(fl, file_priorities=[0, 1])
        self.assertEqual(dm.decide(t, NOW, {}, APP)[0], 'keep')


class Stalls(unittest.TestCase):
    def test_no_progress_no_seeds_six_hours(self):
        seen = {}
        t = torrent(files(('a.mkv', 10)))
        self.assertEqual(dm.decide(t, NOW, seen, APP)[0], 'keep')
        self.assertEqual(dm.decide(t, NOW + 5 * H, seen, APP)[0], 'keep')
        self.assertEqual(dm.decide(t, NOW + 6 * H, seen, APP)[0], 'give_up')

    def test_progress_restarts_clock(self):
        seen = {}
        t = torrent(files(('a.mkv', 10)))
        dm.decide(t, NOW, seen, APP)
        t['total_done'] = 200
        self.assertEqual(dm.decide(t, NOW + 5 * H, seen, APP)[0], 'keep')
        self.assertEqual(dm.decide(t, NOW + 10 * H, seen, APP)[0], 'keep')
        self.assertEqual(dm.decide(t, NOW + 11 * H, seen, APP)[0], 'give_up')

    def test_seeds_present_not_stalled(self):
        seen = {}
        t = torrent(files(('a.mkv', 10)), num_seeds=2)
        dm.decide(t, NOW, seen, APP)
        self.assertEqual(dm.decide(t, NOW + 20 * H, seen, APP)[0], 'keep')

    def test_queued_time_does_not_count(self):
        seen = {}
        t = torrent(files(('a.mkv', 10)), state='Queued')
        dm.decide(t, NOW, seen, APP)
        self.assertEqual(dm.decide(t, NOW + 20 * H, seen, APP)[0], 'keep')
        t['state'] = 'Downloading'
        self.assertEqual(dm.decide(t, NOW + 21 * H, seen, APP)[0], 'keep')

    def test_no_metadata_after_an_hour_of_trying(self):
        seen = {}
        t = torrent([], total_done=0)
        dm.decide(t, NOW, seen, APP)
        self.assertEqual(dm.decide(t, NOW + 0.5 * H, seen, APP)[0], 'keep')
        a, r, _ = dm.decide(t, NOW + 1 * H, seen, APP)
        self.assertEqual(a, 'give_up')
        self.assertIn('file list', r)


class Finished(unittest.TestCase):
    def done(self, **kw):
        return torrent(files(('a.mkv', 10)), progress=100.0, state='Queued', completed_time=NOW, **kw)

    def test_imported_seeds_an_hour_then_removed(self):
        app = dict(APP, imported=True)
        self.assertEqual(dm.decide(self.done(), NOW + 0.5 * H, {}, app)[0], 'keep')
        self.assertEqual(dm.decide(self.done(), NOW + 1 * H, {}, app)[0], 'remove')

    def test_imported_ratio_reached_removed_early(self):
        app = dict(APP, imported=True)
        self.assertEqual(dm.decide(self.done(ratio=1.2), NOW + 60, {}, app)[0], 'remove')

    def test_not_imported_given_up_after_12h(self):
        q = {'id': 3, 'statusMessages': [{'title': 'x', 'messages': ['Has missing tracks']}]}
        app = {'known': True, 'imported': False, 'queue': q}
        self.assertEqual(dm.decide(self.done(), NOW + 11 * H, {}, app)[0], 'keep')
        a, r, _ = dm.decide(self.done(), NOW + 12 * H, {}, app)
        self.assertEqual(a, 'give_up')
        self.assertIn('Has missing tracks', r)

    def test_unlabelled_left_alone(self):
        self.assertEqual(dm.decide(self.done(label=''), NOW + 99 * H, {}, None)[0], 'keep')


class Settings(unittest.TestCase):
    def test_no_seeding_removes_at_once(self):
        s = dict(dm.DEFAULTS, seed_hours=0)
        t = torrent(files(('a.mkv', 10)), progress=100.0, completed_time=NOW)
        self.assertEqual(dm.decide(t, NOW, {}, dict(APP, imported=True), s)[0], 'remove')

    def test_shorter_stall(self):
        s = dict(dm.DEFAULTS, stall_hours=2)
        seen, t = {}, torrent(files(('a.mkv', 10)))
        dm.decide(t, NOW, seen, APP, s)
        self.assertEqual(dm.decide(t, NOW + 2 * H, seen, APP, s)[0], 'give_up')

    def test_saved_settings_checked(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            m = dm.Manager(d)
            self.assertEqual(m.save_settings({'seed_hours': '2', 'on': False})['seed_hours'], 2)
            self.assertFalse(m.load()['settings']['on'])
            with self.assertRaises(ValueError):
                m.save_settings({'stall_hours': 0})
            with self.assertRaises(ValueError):
                m.save_settings({'seed_ratio': 'lots'})
            self.assertEqual(m.load()['settings']['stall_hours'], 6)


if __name__ == '__main__':
    unittest.main()
