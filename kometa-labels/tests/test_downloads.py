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


GB = 1024 ** 3
VID = files(('Show.S01E01.mkv', 10 * GB))


def run_passes(hours_, rate, start_done=0, size=10 * GB, seen=None, s=dm.DEFAULTS, step=300, start=NOW, **kw):
    """decide() every `step` seconds for `hours_`, downloading at `rate` B/s."""
    seen = {} if seen is None else seen
    done, now, out = start_done, start, None
    for _ in range(int(hours_ * H / step) + 1):
        t = torrent(VID, total_done=done, total_wanted=size, total_size=size,
                    progress=100.0 * done / size, num_seeds=1, distributed_copies=2.0, num_peers=3, **kw)
        out = dm.decide(t, now, seen, APP, s)
        done, now = min(done + rate * step, size - 1), now + step
    return out, seen, now


class Slow(unittest.TestCase):
    def test_fast_enough_kept(self):
        (a, r, _), *_ = run_passes(3, 1024 * 1024)          # 1 MiB/s: under 3 h
        self.assertEqual((a, r), ('keep', 'downloading'))

    def test_slow_after_grace_looks(self):
        (a, r, x), *_ = run_passes(3, 20 * 1024)            # 20 KiB/s: about 6 days
        self.assertEqual(a, 'look')
        self.assertEqual(x, {'why': 'slow'})
        self.assertIn('slow', r)

    def test_not_judged_in_grace(self):
        (a, _, _), *_ = run_passes(1.5, 20 * 1024)
        self.assertEqual(a, 'keep')

    def test_queued_time_is_not_slow(self):
        (a, _, _), *_ = run_passes(10, 0, state='Queued')
        self.assertEqual(a, 'keep')

    def test_nearly_done_protected(self):
        # 80% done, 2 GB at 20 KiB/s is ~29 h: within 48 h, so left to finish
        (a, r, _), *_ = run_passes(3, 20 * 1024, start_done=8 * GB)
        self.assertEqual(a, 'keep')
        self.assertIn('letting it finish', r)

    def test_nearly_done_but_crawling_looks(self):
        (a, _, _), *_ = run_passes(3, 2 * 1024, start_done=8 * GB)
        self.assertEqual(a, 'look')

    def test_rechecked_after_12h_not_before(self):
        (a, _, _), seen, now = run_passes(3, 20 * 1024)
        seen['looked'] = now
        (a, r, _), seen, later = run_passes(1, 20 * 1024, seen=seen, start=now)
        self.assertEqual(a, 'keep')
        self.assertIn('searched', r)
        seen['looked'] = later - 13 * H
        (a, _, _), *_ = run_passes(0, 20 * 1024, seen=seen, start=later)
        self.assertEqual(a, 'look')

    def test_racing_kept(self):
        seen = {'race': {'protocol': 'usenet', 'title': 'Other', 'since': NOW, 'items': [1]}}
        (a, r, _), *_ = run_passes(3, 0, seen=seen)
        self.assertEqual(a, 'keep')
        self.assertIn('racing', r)

    def test_lidarr_left_alone(self):
        t = files(('Album/01.flac', 10 * GB))
        seen = {}
        for i in range(40):
            a, r, _ = dm.decide(torrent(t, label='lidarr', total_done=i, total_wanted=10 * GB, num_seeds=1),
                                NOW + i * 300, seen, APP)
        self.assertEqual(a, 'keep')


class CantFinish(unittest.TestCase):
    def passes(self, copies, hours_, peers=3):
        seen = {}
        for i in range(int(hours_ * 12) + 1):
            t = torrent(VID, total_done=GB + i * 25 * 1024 * 1024, total_wanted=10 * GB, num_seeds=0,
                        num_peers=peers, distributed_copies=copies)
            out = dm.decide(t, NOW + i * 300, seen, APP)
        return out

    def test_under_one_copy_a_day_looks(self):
        a, r, x = self.passes(0.6, 25)
        self.assertEqual((a, x), ('look', {'why': 'incomplete'}))
        self.assertIn("can't finish", r)

    def test_under_one_copy_briefly_kept(self):
        self.assertEqual(self.passes(0.6, 10)[0], 'keep')

    def test_nobody_connected_says_nothing(self):
        a, r, _ = self.passes(0.0, 25, peers=0)
        self.assertNotIn("can't finish", r)


def rel(title, protocol='torrent', seeders=None, rejections=(), full=False, h='', **kw):
    r = {'title': title, 'protocol': protocol, 'seeders': seeders, 'rejections': list(rejections),
         'fullSeason': full, 'infoHash': h, 'guid': title, 'indexerId': 1, 'downloadAllowed': True}
    r.update(kw)
    return r


Q = 'Release in queue already meets cutoff: Bluray-1080p v1'


class Alternatives(unittest.TestCase):
    def test_usenet_accepted_despite_queue_rejection(self):
        rs = [rel('Mine', seeders=8, rejections=[Q], h='ABC'),
              rel('Show S01E01 720p', seeders=40, rejections=[Q]),
              rel('Show.S01E01.WEB', 'usenet', rejections=[Q])]
        self.assertEqual(dm.pick_alternative(rs, 'abc', ['Mine'], 1, False)['title'], 'Show.S01E01.WEB')

    def test_real_rejection_counts(self):
        rs = [rel('Show.S01E01.WEB', 'usenet', rejections=[Q, 'Release is blocklisted']),
              rel('Show.S01E01.SD', 'usenet', rejections=['Existing file on disk is of equal or higher preference'])]
        self.assertIsNone(dm.pick_alternative(rs, 'abc', ['Mine'], 1, False))

    def test_torrent_needs_three_times_the_seeders(self):
        rs = [rel('Mine', seeders=8, rejections=[Q], h='abc'), rel('Other A', seeders=20), rel('Other B', seeders=24)]
        self.assertEqual(dm.pick_alternative(rs, 'abc', ['Mine'], 1, False)['title'], 'Other B')
        self.assertIsNone(dm.pick_alternative(rs[:2], 'abc', ['Mine'], 1, False))

    def test_itself_skipped_by_name_when_no_hash(self):
        rs = [rel('Good Witch S05E05 The Tea 1080p BluRay', 'usenet')]
        self.assertIsNone(dm.pick_alternative(rs, 'abc', ['www.UIndex.org - Good Witch S05E05 The Tea 1080p BluRay'], 0, False))

    def test_pack_wants_packs(self):
        rs = [rel('Show.S01E01', 'usenet'), rel('Show.S01', 'usenet', full=True)]
        self.assertEqual(dm.pick_alternative(rs, 'abc', ['Mine'], 0, True)['title'], 'Show.S01')
        self.assertEqual(dm.pick_alternative(rs, 'abc', ['Mine'], 0, False)['title'], 'Show.S01E01')


def qrec(dl, ep, added, state='downloading'):
    return {'downloadId': dl, 'episodeId': ep, 'added': added, 'trackedDownloadState': state, 'id': ep}


def imp(dl, ep, date):
    return {'downloadId': dl, 'episodeId': ep, 'date': date, 'eventType': 'downloadFolderImported'}


class Duplicates(unittest.TestCase):
    def test_imported_elsewhere_after_grab(self):
        q = [qrec('SLOW', 1, '2026-12-10T10:00:00Z'), qrec('NEW', 2, '2026-12-10T10:00:00Z')]
        out = dm.duplicates(q, [imp('FAST', 1, '2026-12-10T12:00:00Z')], 'episodeId')
        self.assertEqual([r['downloadId'] for r in out], ['SLOW'])

    def test_upgrade_grabbed_after_import_kept(self):
        q = [qrec('UPGRADE', 1, '2026-12-10T13:00:00Z')]
        self.assertEqual(dm.duplicates(q, [imp('OLD', 1, '2026-12-10T12:00:00Z')], 'episodeId'), [])

    def test_own_import_not_a_duplicate(self):
        q = [qrec('A', 1, '2026-12-10T10:00:00Z')]
        self.assertEqual(dm.duplicates(q, [imp('a', 1, '2026-12-10T12:00:00Z')], 'episodeId'), [])

    def test_pack_needs_every_episode(self):
        q = [qrec('PACK', 1, '2026-12-10T10:00:00Z'), qrec('PACK', 2, '2026-12-10T10:00:00Z')]
        one = [imp('X', 1, '2026-12-10T12:00:00Z')]
        self.assertEqual(dm.duplicates(q, one, 'episodeId'), [])
        both = one + [imp('Y', 2, '2026-12-10T12:30:00Z')]
        self.assertEqual(len(dm.duplicates(q, both, 'episodeId')), 1)

    def test_importing_left_alone(self):
        q = [qrec('B', 1, '2026-12-10T10:00:00Z', state='importing')]
        self.assertEqual(dm.duplicates(q, [imp('X', 1, '2026-12-10T12:00:00Z')], 'episodeId'), [])


class Parked(unittest.TestCase):
    def stuck(self, **kw):
        base = dict(total_done=GB, total_wanted=10 * GB, num_seeds=0, num_peers=3, distributed_copies=0.6)
        base.update(kw)
        return torrent(VID, **base)

    def test_searched_recently_nothing_better_parks(self):
        seen = {'short_since': NOW - 30 * H, 'looked': NOW - H}
        self.assertEqual(dm.decide(self.stuck(), NOW, seen, APP)[0], 'park')

    def test_search_due_looks_first(self):
        seen = {'short_since': NOW - 30 * H}
        self.assertEqual(dm.decide(self.stuck(), NOW, seen, APP)[0], 'look')

    def test_parked_waits_then_wakes(self):
        seen = {'short_since': NOW - 30 * H, 'looked': NOW, 'parked': NOW}
        a, r, _ = dm.decide(self.stuck(state='Paused'), NOW + 6 * H, seen, APP)
        self.assertEqual(a, 'keep')
        self.assertIn('waking it in', r)
        self.assertEqual(dm.decide(self.stuck(state='Paused'), NOW + 12 * H, seen, APP)[0], 'wake')

    def test_awake_for_an_hour_then_looks(self):
        seen = {'short_since': NOW - 40 * H, 'looked': NOW - 12 * H, 'woke': NOW}
        self.assertEqual(dm.decide(self.stuck(), NOW + 1800, seen, APP)[0], 'keep')
        self.assertEqual(dm.decide(self.stuck(), NOW + H + 300, seen, APP)[0], 'look')

    def test_full_copy_back_clears_it(self):
        seen = {'short_since': NOW - 40 * H, 'looked': NOW - 12 * H, 'woke': NOW}
        a, r, _ = dm.decide(self.stuck(distributed_copies=1.4, num_seeds=1), NOW + 1800, seen, APP)
        self.assertNotIn('short_since', seen)
        self.assertNotIn("can't finish", r)

    def test_resumed_by_hand_judged_afresh(self):
        seen = {'parked': NOW - H}
        dm.decide(self.stuck(distributed_copies=1.2), NOW, seen, APP)
        self.assertNotIn('parked', seen)

    def test_paused_by_hand_left_alone(self):
        a, r, _ = dm.decide(self.stuck(state='Paused', distributed_copies=0), NOW, {}, APP)
        self.assertEqual((a, r), ('keep', 'downloading'))


class RaceOverPassTest(unittest.TestCase):
    """A whole pass where a race has just ended (the other release failed)."""

    def test_race_over_pass_runs(self):
        import tempfile
        from unittest import mock

        class FakeDeluge:
            def call(self, method, *a):
                return {'h1': torrent(files(('a.mkv', 10)), name='Show S01E01')}

        class FakeApps:
            def __init__(self, *a):
                pass

            def view(self, label, h):
                return dict(APP)

            def queue(self, label):
                return []

            def history_since(self, *a):
                return []

            def waiting_titles(self):
                return set()

        m = dm.Manager(tempfile.mkdtemp(), preview=True)
        m.completed = '/nonexistent'
        data = m.load()
        data['seen']['h1'] = {'race': {'protocol': 'usenet', 'title': 'Other'}}
        with mock.patch.object(m, 'set_up', return_value=None), \
                mock.patch.object(m, '_deluge', return_value=FakeDeluge()), \
                mock.patch.object(dm, 'Apps', FakeApps), \
                mock.patch.object(m, '_settle_race', return_value=('race_over', 'the usenet release Other went', None)):
            m._pass(data)
        self.assertIn('race_over', [e['action'] for e in data['events']])


class Deobfuscate(unittest.TestCase):
    """NZB downloads whose video has a scrambled name and no extension."""

    def setUp(self):
        import tempfile
        self.root = tempfile.mkdtemp()
        self.folder = os.path.join(self.root, 'Series', 'Show.S18E01.720p.WEB')
        os.makedirs(self.folder)

    def write(self, name, head, size=dm.OBFUSCATED_MIN + 1):
        p = os.path.join(self.folder, name)
        with open(p, 'wb') as f:
            f.write(head)
            f.truncate(size)
        return p

    def test_mkv_without_extension_gets_folder_name(self):
        p = self.write('a8f3c9e1d2', b'\x1a\x45\xdf\xa3' + b'\0' * 12)
        self.write('RARBG.txt', b'hello', size=5)
        self.assertEqual(dm.obfuscated(self.folder), [(p, self.folder + '/Show.S18E01.720p.WEB.mkv')])

    def test_mp4_and_avi_are_recognised(self):
        self.assertEqual(dm.video_kind(self.write('x', b'\0\0\0\x20ftypisom', 100)), 'mp4')
        self.assertEqual(dm.video_kind(self.write('y', b'RIFF\0\0\0\0AVI LIST', 100)), 'avi')

    def test_small_or_not_video_or_named_files_are_left(self):
        self.write('tiny', b'\x1a\x45\xdf\xa3', size=1000)
        self.write('junk', b'PK\x03\x04' + b'\0' * 12)
        self.write('fine.mkv', b'\x1a\x45\xdf\xa3' + b'\0' * 12)
        self.assertEqual(dm.obfuscated(self.folder), [])

    def test_app_path_maps_to_container(self):
        self.assertEqual(dm.local_path('/data/completed/Series/X', '/downloads/completed'),
                         '/downloads/completed/Series/X')
        self.assertIsNone(dm.local_path('/elsewhere/X', '/downloads/completed'))

    def queue_pass(self, rec, seen=None):
        from unittest import mock

        class FakeDeluge:
            def call(self, method, *a):
                return {}

        class FakeApps:
            def __init__(self, *a):
                pass

            def queue(self, label):
                return [rec] if label == 'tv-sonarr' else []

            def waiting_titles(self):
                return set()

        m = dm.Manager(self.root, preview=True)
        m.completed = self.root
        data = m.load()
        data['seen'].update(seen or {})
        with mock.patch.object(m, 'set_up', return_value=None), \
                mock.patch.object(m, '_deluge', return_value=FakeDeluge()), \
                mock.patch.object(dm, 'Apps', FakeApps):
            m._pass(data)
        return data

    def rec(self, state='importPending', status='warning'):
        return {'id': 7, 'downloadId': 'abc', 'downloadClient': 'NZBGet', 'title': 'Show.S18E01.720p.WEB',
                'trackedDownloadState': state, 'trackedDownloadStatus': status,
                'outputPath': '/data/completed/Series/Show.S18E01.720p.WEB'}

    def test_stuck_import_with_hidden_video_is_fixed(self):
        self.write('a8f3c9e1d2', b'\x1a\x45\xdf\xa3' + b'\0' * 12)
        data = self.queue_pass(self.rec())
        self.assertEqual([e['action'] for e in data['events']], ['deobfuscate'])

    def test_waiting_or_downloading_is_never_given_up(self):
        old = {'queue:tv-sonarr:abc': {'since': NOW - 100 * H}}
        for state, status in (('downloading', 'ok'), ('importPending', 'ok')):
            data = self.queue_pass(self.rec(state, status), seen=old)
            self.assertEqual(data['events'], [])
            self.assertNotIn('queue:tv-sonarr:abc', data['seen'])


if __name__ == '__main__':
    unittest.main()
