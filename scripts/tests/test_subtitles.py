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


class AudioPrep(unittest.TestCase):
    """Media extracts audio ahead; mercury (library over NFS) uses it first."""

    def setUp(self):
        import transcode_queue as tq
        self.tq = tq
        self.dir = tempfile.mkdtemp()
        self.qdir = os.path.join(self.dir, '.subtitle-queue')
        tq.ensure_dirs(self.qdir)
        self.w = object.__new__(swk.Worker)
        self.w.qdir, self.w.adir, self.w.host, self.w.stop = self.qdir, os.path.join(self.qdir, 'audio'), 'mercury', False
        self.w.models = types.SimpleNamespace(names={'translate': 'small'})
        self.w.wait_for_prep = False
        os.makedirs(self.w.adir)
        self.ids = []
        for i in range(3):
            jid = f"job{i}"
            self.ids.append(jid)
            self.tq.write_json_atomic(os.path.join(self.qdir, 'pending', jid + '.json'),
                                      {'id': jid, 'rel_path': f"tv/Show/e{i}.mkv", 'created_at': i})

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def prep_heartbeat(self):
        open(os.path.join(self.w.adir, '.prep-media'), 'w').close()

    def test_network_host_takes_jobs_with_audio_ready_first(self):
        self.w.remote = True
        self.prep_heartbeat()
        open(self.w.audio_file('job2'), 'w').close()
        running, job = self.w.next_job()
        self.assertEqual(job['id'], 'job2')
        running, job = self.w.next_job()          # nothing else ready: reads the video itself
        self.assertEqual(job['id'], 'job0')

    def test_slow_link_takes_only_jobs_with_audio_ready(self):
        self.w.remote = True
        self.w.wait_for_prep = True
        self.prep_heartbeat()
        self.assertEqual(self.w.next_job(), (None, None))
        open(self.w.audio_file('job1'), 'w').close()
        running, job = self.w.next_job()
        self.assertEqual(job['id'], 'job1')

    def test_network_host_reads_videos_itself_when_nobody_prepares_audio(self):
        self.w.remote = True
        self.w.wait_for_prep = True
        running, job = self.w.next_job()
        self.assertEqual(job['id'], 'job0')

    def test_local_host_prepares_audio_in_queue_order(self):
        self.w.host = 'media'
        orphan = os.path.join(self.w.adir, 'gone.ogg')
        open(orphan, 'w').close()
        os.utime(orphan, (0, 0))
        made = []
        old = (sw.needs_audio, sw.prepare_audio, swk.tq.to_abs, os.path.exists)
        try:
            sw.needs_audio = lambda video, days: not video.endswith('e1.mkv')
            sw.prepare_audio = lambda video, out: (made.append(video), open(out, 'w').close())
            swk.tq.to_abs = lambda rel: os.path.join(self.dir, rel)
            for i in range(3):
                os.makedirs(os.path.join(self.dir, 'tv', 'Show'), exist_ok=True)
                open(os.path.join(self.dir, 'tv', 'Show', f"e{i}.mkv"), 'w').close()
            self.w.prep_once()
        finally:
            sw.needs_audio, sw.prepare_audio, swk.tq.to_abs = old[:3]
        self.assertEqual([os.path.basename(v) for v in made], ['e0.mkv', 'e2.mkv'])
        self.assertTrue(os.path.exists(self.w.no_audio_mark('job1')))    # nothing to listen to
        self.assertFalse(os.path.exists(orphan))
        self.assertTrue(self.w.prep_alive())

    def test_finished_job_drops_its_audio(self):
        self.w.remote = False
        open(self.w.audio_file('job0'), 'w').close()
        running, job = self.w.next_job()
        self.w.finish(running, job)
        self.assertFalse(os.path.exists(self.w.audio_file('job0')))


if __name__ == '__main__':
    unittest.main()


class BazarrRescan(unittest.TestCase):
    series = [{'path': '/tv/Chuck', 'sonarrSeriesId': 8}, {'path': '/tv/Chuck Norris', 'sonarrSeriesId': 9}]
    movies = [{'path': '/movies/Lucy (2014)/Lucy (2014) Bluray-1080p.mp4', 'radarrId': 5}]

    def test_episode_maps_to_its_series(self):
        self.assertEqual(swk.bazarr_target('tv/Chuck Norris/Season 01/x.mkv', self.series, self.movies), ('series', 9))
        self.assertEqual(swk.bazarr_target('tv/Chuck/Season 05/x.mp4', self.series, self.movies), ('series', 8))

    def test_movie_maps_by_folder(self):
        self.assertEqual(swk.bazarr_target('movies/Lucy (2014)/Lucy (2014) Remux.mkv', self.series, self.movies),
                         ('movie', 5))
        self.assertIsNone(swk.bazarr_target('movies/Other (2000)/x.mkv', self.series, self.movies))

    def worker(self):
        import threading
        w = object.__new__(swk.Worker)
        w.stop, w.bazarr_todo, w.bazarr_lock = False, set(), threading.Lock()
        return w

    def test_one_rescan_per_show(self):
        w = self.worker()
        w.bazarr_todo = {'tv/Chuck/Season 01/S01E01.mkv', 'tv/Chuck/Season 01/S01E02.mkv', 'tv/Nope/x.mkv'}
        calls = []
        fake = types.SimpleNamespace(target=lambda rel: swk.bazarr_target(rel, self.series, []),
                                     scan=lambda *t: calls.append(t))
        w.bazarr_once(fake)
        self.assertEqual(calls, [('series', 8)])
        self.assertEqual(w.bazarr_todo, set())

    def test_failed_rescan_is_tried_again(self):
        w = self.worker()
        w.bazarr_todo = {'tv/Chuck/Season 01/S01E01.mkv'}

        def down(*_):
            raise OSError('connection refused')
        w.bazarr_once(types.SimpleNamespace(target=lambda rel: ('series', 8), scan=down))
        self.assertEqual(w.bazarr_todo, {'tv/Chuck/Season 01/S01E01.mkv'})
