#!/usr/bin/env python3
"""Tests for the shared transcode queue and worker.

Run with the scripts venv (the end-to-end test imports media_update):
    scripts/.venv/bin/python -m unittest discover -s scripts/tests -v

Everything happens in a throwaway media root; Plex is pointed at a dead
address so nothing is notified.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

# Throwaway roots must be set before the modules read their settings
TEST_BASE = os.environ.get('TRANSCODE_TEST_BASE', '/Storage/media/misc')
if not os.path.isdir(TEST_BASE):
    TEST_BASE = tempfile.gettempdir()

import transcode_queue as tq  # noqa: E402


def make_root():
    root = tempfile.mkdtemp(prefix='.tq-test-', dir=TEST_BASE)
    os.environ['TRANSCODE_MEDIA_ROOT'] = root
    os.environ['TRANSCODE_QUEUE_DIR'] = os.path.join(root, '.transcode-queue')
    tq.ensure_dirs(os.environ['TRANSCODE_QUEUE_DIR'])
    return root, os.environ['TRANSCODE_QUEUE_DIR']


def touch(path, content=b'x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(content)
    return path


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.root, self.qdir = make_root()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_enqueue_and_duplicate(self):
        s1, p1 = tq.enqueue('tv/Show/a.mkv', media_type='video', qdir=self.qdir)
        s2, _ = tq.enqueue('tv/Show/a.mkv', media_type='video', qdir=self.qdir)
        self.assertEqual((s1, s2), ('queued', 'duplicate'))
        job = tq.read_json(p1)
        self.assertEqual(job['rel_path'], 'tv/Show/a.mkv')
        self.assertEqual(os.listdir(os.path.join(self.qdir, 'pending')), [os.path.basename(p1)])
        # Still a duplicate while running
        tq.claim(self.qdir, job['id'], 'media')
        self.assertEqual(tq.enqueue('tv/Show/a.mkv', qdir=self.qdir)[0], 'duplicate')

    def test_claim_race_has_one_winner(self):
        _, p = tq.enqueue('tv/Show/b.mkv', qdir=self.qdir)
        jid = tq.read_json(p)['id']
        results = []
        barrier = threading.Barrier(8)

        def go(host):
            barrier.wait()
            results.append(tq.claim(self.qdir, jid, host))
        threads = [threading.Thread(target=go, args=(f"h{i}",)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(1 for r in results if r), 1)
        self.assertEqual(len(os.listdir(os.path.join(self.qdir, 'running'))), 1)

    def test_requeue_cleans_up_and_counts(self):
        src = touch(os.path.join(self.root, 'tv/Show/c.mkv'))
        tmp = touch(os.path.join(self.root, 'tv/Show/c.tmp.mp4'))
        lock = touch(src + '.lock', json.dumps({'hostname': 'media', 'timestamp': 0, 'file': src}).encode())
        _, p = tq.enqueue('tv/Show/c.mkv', qdir=self.qdir)
        run = tq.claim(self.qdir, tq.read_json(p)['id'], 'media')
        state, final = tq.requeue(self.qdir, run, 'test', root=self.root)
        self.assertEqual(state, 'pending')
        self.assertEqual(tq.read_json(final)['attempts'], 1)
        self.assertFalse(os.path.exists(tmp))
        self.assertFalse(os.path.exists(lock))
        # A second requeue of the same (now moved) file loses the race cleanly
        self.assertIsNone(tq.requeue(self.qdir, run, 'test', root=self.root))

    def test_requeue_keeps_other_hosts_lock(self):
        src = touch(os.path.join(self.root, 'tv/Show/d.mkv'))
        lock = touch(src + '.lock', json.dumps({'hostname': 'mercury', 'timestamp': 0, 'file': src}).encode())
        _, p = tq.enqueue('tv/Show/d.mkv', qdir=self.qdir)
        run = tq.claim(self.qdir, tq.read_json(p)['id'], 'media')
        tq.requeue(self.qdir, run, 'test', root=self.root)
        self.assertTrue(os.path.exists(lock))

    def test_requeue_without_cleanup_keeps_temp_and_attempts(self):
        touch(os.path.join(self.root, 'tv/Show/e.mkv'))
        tmp = touch(os.path.join(self.root, 'tv/Show/e.tmp.mp4'))
        _, p = tq.enqueue('tv/Show/e.mkv', qdir=self.qdir)
        run = tq.claim(self.qdir, tq.read_json(p)['id'], 'media')
        _, final = tq.requeue(self.qdir, run, 'locked', root=self.root, count_attempt=False,
                              cleanup=False, not_before=time.time() + 60)
        self.assertTrue(os.path.exists(tmp))
        job = tq.read_json(final)
        self.assertEqual(job['attempts'], 0)
        self.assertGreater(job['not_before'], time.time())

    def test_gives_up_after_three_attempts(self):
        _, p = tq.enqueue('tv/Show/f.mkv', qdir=self.qdir)
        jid = tq.read_json(p)['id']
        for expected in ('pending', 'pending', 'failed'):
            run = tq.claim(self.qdir, jid, 'media')
            state, _ = tq.requeue(self.qdir, run, 'crash', root=self.root)
            self.assertEqual(state, expected)
        self.assertIn('gave up', tq.read_json(os.path.join(self.qdir, 'failed', f"{jid}.json"))['error'])

    def test_staging_leftover_is_finished(self):
        jid = 'abc123'
        leftover = os.path.join(self.qdir, 'pending', f".requeue-1234abcd-{jid}.json")
        touch(leftover, b'{"id": "abc123", "rel_path": "tv/x.mkv"}')
        os.utime(leftover, (time.time() - 3600, time.time() - 3600))
        tq.finish_staging_leftovers(self.qdir)
        self.assertTrue(os.path.exists(os.path.join(self.qdir, 'pending', f"{jid}.json")))

    def test_is_busy(self):
        mkv = touch(os.path.join(self.root, 'tv/Show/S01/g.mkv'))
        mp4 = os.path.join(self.root, 'tv/Show/S01/g.mp4')
        tmp = os.path.join(self.root, 'tv/Show/S01/g.tmp.mp4')
        other = touch(os.path.join(self.root, 'tv/Show/S01/h.mkv'))
        self.assertFalse(tq.is_busy(mkv))
        tq.enqueue('tv/Show/S01/g.mkv', qdir=self.qdir)
        for p in (mkv, mp4, tmp):
            self.assertTrue(tq.is_busy(p), p)
        self.assertFalse(tq.is_busy(other))
        # A lock on the source protects the mp4 and the temp file
        touch(other + '.lock')
        self.assertTrue(tq.is_busy(os.path.join(self.root, 'tv/Show/S01/h.mp4')))
        # A pending directory job protects everything under it
        tq.enqueue('music/Artist', kind='dir', qdir=self.qdir)
        self.assertTrue(tq.is_busy(os.path.join(self.root, 'music/Artist/Album/t.flac')))
        self.assertFalse(tq.is_busy(os.path.join(self.root, 'music/Artist2/t.flac')))

    def test_cli_enqueue_from_container_path(self):
        touch(os.path.join(self.root, 'tv/Show/i.mkv'))
        out = subprocess.run([sys.executable, os.path.join(SCRIPTS, 'transcode_queue.py'), 'enqueue',
                              '--path', os.path.join(self.root, 'tv/Show/i.mkv'), '--type', 'video',
                              '--force-stereo', '--source', 'sonarr'],
                             capture_output=True, text=True, env=os.environ)
        self.assertEqual(out.returncode, 0, out.stderr)
        jobs = [tq.read_json(p) for _, p in tq.list_dir(self.qdir, 'pending')]
        self.assertEqual(jobs[0]['rel_path'], 'tv/Show/i.mkv')
        self.assertTrue(jobs[0]['force_stereo'])
        self.assertEqual(jobs[0]['source'], 'sonarr')


class FakeGuard:
    def __init__(self, busy=False):
        self.busy = busy

    def enabled(self):
        return True

    def busy_reasons(self):
        return ['test busy'] * (self.busy if isinstance(self.busy, int) and self.busy > 1 else bool(self.busy))

    def cores_allowed(self, reasons, total=16):
        import busy_guard
        return busy_guard.cores_allowed(reasons, total)

    # load rule for background jobs: off unless a test sets `others`
    others = None

    def load_guard_enabled(self):
        return self.others is not None

    def spare_cores(self, others, total=16):
        import busy_guard
        return busy_guard.spare_cores(others, total)

    def CpuMeter(self):
        guard = self

        class Meter:
            def others(self):
                return guard.others
        return Meter()


class WorkerDecisionTests(unittest.TestCase):
    def setUp(self):
        self.root, self.qdir = make_root()
        import transcode_worker
        self.tw = transcode_worker

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def worker(self, host, prefer, only=''):
        os.environ['TRANSCODE_WORKER_PREFER'] = prefer
        os.environ['TRANSCODE_WORKER_ONLY'] = only
        w = self.tw.Worker()
        w.host = host
        w.mu = type('MU', (), {'busy_guard': FakeGuard(), 'VIDEO_EXTS': ('.mkv', '.mp4')})()
        return w

    def add(self, rel, probe, age, low=False, **extra):
        if low:
            extra['priority'] = 'low'
        _, p = tq.enqueue(rel, qdir=self.qdir, extra=extra or None)
        job = tq.read_json(p)
        job['created_at'] = time.time() - age
        tq.write_json_atomic(p, job)
        tq.write_json_atomic(os.path.join(self.qdir, 'probe', f"{job['id']}.json"), probe)
        return job['id']

    def test_preferences(self):
        light_old = self.add('tv/a.mkv', {'height': 1080, 'hdr': False}, 300)
        self.add('tv/b.mkv', {'height': 720, 'hdr': False}, 100)
        hdr_new = self.add('movies/c.mkv', {'height': 2160, 'hdr': True}, 50)
        self.assertEqual(self.worker('mercury', 'gpu').pick()['id'], light_old)
        self.assertEqual(self.worker('media', 'hdr').pick()['id'], hdr_new)

    def test_copy_only_worker(self):
        h264 = {'height': 1080, 'width': 1920, 'hdr': False, 'codec': 'h264', 'pix_fmt': 'yuv420p'}
        self.add('tv/old-probe.mkv', {'height': 1080, 'hdr': False, 'codec': 'h264'}, 900)  # no pix_fmt yet
        self.add('tv/10bit.mkv', dict(h264, pix_fmt='yuv420p10le'), 800)
        self.add('tv/hevc.mkv', dict(h264, codec='hevc'), 700)
        self.add('movies/uhd.mkv', dict(h264, height=2160, width=3840), 600)
        copy_low = self.add('tv/copy-low.mkv', h264, 500, low=True)
        copy = self.add('tv/copy.mkv', h264, 100)
        helper = self.worker('dnd', 'hdr', only='copy')
        self.assertFalse(helper.takeover_enabled)
        self.assertEqual(helper.pick()['id'], copy)
        os.remove(os.path.join(self.qdir, 'pending', f"{copy}.json"))
        self.assertEqual(helper.pick()['id'], copy_low)
        os.remove(os.path.join(self.qdir, 'pending', f"{copy_low}.json"))
        self.assertIsNone(helper.pick())
        # the big hosts still take everything
        self.assertIsNotNone(self.worker('mercury', 'gpu').pick())

    def test_old_probes_are_redone(self):
        self.assertFalse(self.tw.probe_current({'height': 1080, 'hdr': False, 'codec': 'h264'}))
        self.assertTrue(self.tw.probe_current({'height': 1080, 'codec': 'h264', 'pix_fmt': None}))
        self.assertTrue(self.tw.probe_current({'audio': True}))
        self.assertTrue(self.tw.probe_current({'error': 'x'}))

    def test_library_scan_jobs_wait_for_downloads(self):
        self.add('movies/old.mkv', {'height': 2160, 'hdr': True}, 900, low=True)
        old_light = self.add('tv/old.mkv', {'height': 1080, 'hdr': False}, 900, low=True)
        new = self.add('tv/new.mkv', {'height': 1080, 'hdr': False}, 10)
        self.assertEqual(self.worker('media', 'hdr').pick()['id'], new)
        self.assertEqual(self.worker('mercury', 'gpu').pick()['id'], new)
        os.remove(os.path.join(self.qdir, 'pending', f"{new}.json"))
        self.assertEqual(self.worker('mercury', 'gpu').pick()['id'], old_light)

    def test_gpu_worker_leaves_4k_and_hdr_to_media(self):
        uhd = self.add('movies/c.mkv', {'height': 2160, 'hdr': False}, 50)
        self.add('movies/h.mkv', {'height': 1080, 'hdr': True}, 50)
        merc = self.worker('mercury', 'gpu')
        self.assertIsNone(merc.pick())                                  # media will get to them
        low = self.add('tv/low.mkv', {'height': 1080, 'hdr': False}, 10, low=True)
        self.assertEqual(merc.pick()['id'], low)                        # any other work comes first
        self.assertEqual(self.worker('media', 'hdr').pick()['id'], uhd)

    def test_gpu_worker_takes_a_4k_job_that_waited_too_long(self):
        self.add('movies/new.mkv', {'height': 2160, 'hdr': False}, 3600)
        old = self.add('movies/old.mkv', {'height': 2160, 'hdr': False}, 7 * 3600, low=True)
        merc = self.worker('mercury', 'gpu')
        self.assertEqual(merc.pick()['id'], old)
        light = self.add('tv/light.mkv', {'height': 720, 'hdr': False}, 10, low=True)
        self.assertEqual(merc.pick()['id'], light)                      # still: anything else first
        os.environ['TRANSCODE_WORKER_AVOID'] = ''
        try:
            self.assertEqual(self.worker('mercury', 'gpu').pick()['id'], light)
            os.remove(os.path.join(self.qdir, 'pending', f"{light}.json"))
            self.assertIsNotNone(self.worker('mercury', 'gpu').pick())  # avoid list off: takes 4K
        finally:
            os.environ.pop('TRANSCODE_WORKER_AVOID', None)

    def test_unprobed_and_delayed_jobs_wait(self):
        tq.enqueue('tv/unprobed.mkv', qdir=self.qdir)
        jid = self.add('tv/later.mkv', {'height': 720}, 10)
        p = os.path.join(self.qdir, 'pending', f"{jid}.json")
        job = tq.read_json(p)
        job['not_before'] = time.time() + 600
        tq.write_json_atomic(p, job)
        self.assertIsNone(self.worker('media', 'hdr').pick())

    def test_repairs_go_by_tier_after_imports(self):
        sd = {'height': 1080, 'hdr': False}
        glitch = self.add('tv/10bit.mkv', sd, 900, low=True, tier=3)
        audio = self.add('tv/por.mkv', sd, 100, low=True,          # older job: tier from its reasons
                         scan_reasons=['unconvertible (no English audio (only: por))'])
        broken = self.add('tv/hevc.mkv', sd, 10, low=True, tier=1)
        rest = self.add('tv/subs.mkv', sd, 5000, low=True, scan_reasons=['non_english_subtitles'])
        imp = self.add('tv/new.mkv', sd, 1)
        for host, prefer in (('media', 'hdr'), ('mercury', 'gpu')):
            w = self.worker(host, prefer)
            order = []
            while (job := w.pick()):
                order.append(job['id'])
                os.remove(job['_path'])
            self.assertEqual(order, [imp, broken, audio, glitch, rest])
            for rel, age, kw in (('tv/10bit.mkv', 900, {'tier': 3}), ('tv/hevc.mkv', 10, {'tier': 1}),
                                 ('tv/subs.mkv', 5000, {'scan_reasons': ['non_english_subtitles']}),
                                 ('tv/por.mkv', 100, {'scan_reasons': ['unconvertible (no English audio (only: por))']})):
                self.add(rel, sd, age, low=True, **kw)
            self.add('tv/new.mkv', sd, 1)

    def test_waiting_import_bumps_a_repair(self):
        w = self.worker('media', 'hdr')
        w.probe_pending = lambda imports_only=False: None
        self.assertIsNone(w.import_waiting())
        self.add('tv/fresh.mkv', {'height': 1080, 'hdr': False}, 10)
        self.assertIsNone(w.import_waiting())                 # other workers get a chance first
        old = self.add('tv/waited.mkv', {'height': 1080, 'hdr': False}, 300)
        self.assertEqual(w.import_waiting()['id'], old)
        # repairs never bump repairs
        w2 = self.worker('dnd', 'hdr', only='copy')
        w2.probe_pending = lambda imports_only=False: None
        self.assertIsNone(w2.import_waiting())               # not a job a copy-only host takes

    def test_busy_machine_starts_no_repairs(self):
        self.tw.LOAD_SAMPLE = 0
        w = self.worker('media', 'hdr')
        w.mu.busy_guard.others = 13.0                         # 16 - 13 - 2 headroom < 4
        low = {'priority': 'low'}
        self.assertFalse(w.may_claim(low))
        self.assertTrue(w.may_claim({}))                      # imports don't wait for load
        w.mu.busy_guard.others = 3.0
        self.assertTrue(w.may_claim(low))

    def test_busy_media_does_not_claim(self):
        w = self.worker('media', 'hdr')
        w.mu.busy_guard.busy = 3            # too many viewers: nothing left over
        self.assertFalse(w.may_claim())

    def test_one_viewer_leaves_room_to_claim(self):
        os.environ.pop('CONVERSION_BUSY_MODE', None)
        w = self.worker('media', 'hdr')
        w.mu.busy_guard.busy = True         # one viewer: a throttled job can still run
        self.assertTrue(w.may_claim())

    def test_stale_heartbeat_requires_own_observation(self):
        jid = self.add('tv/s.mkv', {'height': 720}, 10)
        run = tq.claim(self.qdir, jid, 'mercury')
        job = tq.read_json(run)
        job.update(beat=5, updated_at=time.time() - 99999, state='running')  # ancient timestamp
        tq.write_json_atomic(run, job)
        w = self.worker('media', 'hdr')
        w.stale_after = 600
        w.watch_others()  # first sighting: starts the clock, even though updated_at is old
        self.assertTrue(os.path.exists(run))
        w.seen_beats[os.path.basename(run)] = (w.seen_beats[os.path.basename(run)][0], time.time() - 601)
        w.watch_others()
        self.assertFalse(os.path.exists(run))
        self.assertTrue(os.path.exists(os.path.join(self.qdir, 'pending', f"{jid}.json")))

    def test_changing_heartbeat_is_not_stale(self):
        jid = self.add('tv/t.mkv', {'height': 720}, 10)
        run = tq.claim(self.qdir, jid, 'mercury')
        w = self.worker('media', 'hdr')
        w.stale_after = 0
        for beat in range(3):
            job = tq.read_json(run)
            job.update(beat=beat, state='running')
            tq.write_json_atomic(run, job)
            w.watch_others()
            self.assertTrue(os.path.exists(run))

    def test_takeover_request_after_paused_long_enough(self):
        jid = self.add('tv/p.mkv', {'height': 720}, 10)
        run = tq.claim(self.qdir, jid, 'media')
        job = tq.read_json(run)
        job.update(state='paused', paused_since=123.0, beat=1)
        tq.write_json_atomic(run, job)
        w = self.worker('mercury', 'gpu')
        w.takeover_after = 900
        w.request_takeover()
        req = os.path.join(self.qdir, 'takeover', f"{jid}.json")
        self.assertFalse(os.path.exists(req))  # just started watching
        name = os.path.basename(run)
        w.seen_paused[name] = (123.0, time.time() - 901)
        w.request_takeover()
        self.assertEqual(tq.read_json(req)['requester'], 'mercury')
        # Withdrawn once the job resumes
        job.update(state='running', paused_since=None)
        tq.write_json_atomic(run, job)
        w.request_takeover()
        self.assertFalse(os.path.exists(req))


DV5_PROBE = {'streams': [{'codec_type': 'video', 'pix_fmt': 'yuv420p10le', 'side_data_list': [
    {'side_data_type': 'DOVI configuration record', 'dv_profile': 5, 'dv_bl_signal_compatibility_id': 0}]}]}


class RejectionTests(unittest.TestCase):
    """Unconvertible sources and import loops end up as *arr requests."""

    def setUp(self):
        self.root, self.qdir = make_root()
        import transcode_worker
        import arr_client
        self.tw, self.arr = transcode_worker, arr_client

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_dolby_vision_profile_5_is_unconvertible(self):
        from ffmpeg_probe import unconvertible_reason
        self.assertIn('profile 5', unconvertible_reason(DV5_PROBE))
        p8 = json.loads(json.dumps(DV5_PROBE))
        p8['streams'][0]['color_transfer'] = 'smpte2084'
        p8['streams'][0]['side_data_list'][0].update(dv_profile=8, dv_bl_signal_compatibility_id=1)
        self.assertIsNone(unconvertible_reason(p8))
        self.assertIsNone(unconvertible_reason({'streams': [{'codec_type': 'video', 'pix_fmt': 'yuv420p'}]}))
        # a video file whose release has only an audio track (Wild Kratts S03E12)
        audio_only = {'streams': [{'codec_type': 'audio', 'codec_name': 'eac3', 'tags': {'language': 'eng'}}]}
        self.assertIn('no video track', unconvertible_reason(audio_only, video_file=True))
        self.assertIsNone(unconvertible_reason(audio_only))  # music files keep working
        silent = {'streams': [{'codec_type': 'video', 'codec_name': 'h264', 'pix_fmt': 'yuv420p'}]}
        self.assertEqual(unconvertible_reason(silent, video_file=True), 'no audio track')
        from ffmpeg_probe import broken_file_reason
        self.assertIn('moov atom', broken_file_reason(b'[mov,mp4 @ 0x1] moov atom not found\nx.mp4: Invalid data found when processing input'))
        self.assertIn('MKV', broken_file_reason('EBML header parsing failed'))
        # disk/network trouble is not the file's fault
        self.assertIsNone(broken_file_reason('x.mkv: Input/output error\nInvalid data found when processing input'))
        self.assertIsNone(broken_file_reason('No space left on device'))
        self.assertIsNone(broken_file_reason(None))

    def test_loop_detection(self):
        rel, t = 'music/A/B/01 - x.flac', 1000.0
        self.assertEqual(tq.record_conversion(self.qdir, rel, now=t), 0)
        self.assertEqual(tq.record_conversion(self.qdir, rel, now=t + 60), 0)
        self.assertEqual(tq.record_conversion(self.qdir, rel, now=t + 120), 3)
        self.assertEqual(tq.record_conversion(self.qdir, rel, now=t + 180), 0)  # counting starts again
        # Old conversions fall out of the window
        other = 'tv/S/x.mkv'
        tq.record_conversion(self.qdir, other, now=t)
        tq.record_conversion(self.qdir, other, now=t + 1)
        self.assertEqual(tq.record_conversion(self.qdir, other, now=t + tq.LOOP_WINDOW + 10), 0)

    def fake_mu(self, status, error=None):
        class Lock:
            def __init__(self, *a, **k): pass
            def acquire(self, wait=False): return True
            def release(self): pass

        def transcode_file(*a, **k):
            transcode_file.last_error = error
            return status
        transcode_file.current_temp = None
        return type('MU', (), {'busy_guard': FakeGuard(), 'VIDEO_EXTS': ('.mkv',), 'FileLock': Lock,
                               'transcode_file': staticmethod(transcode_file), 'processed_files': [],
                               'batch_notify_plex': staticmethod(lambda: None)})()

    def worker(self, mu):
        w = self.tw.Worker()
        w.host, w.mu, w.reject_delete = 'media-test', mu, True
        return w

    def run_one(self, rel, mu, source='sonarr'):
        touch(os.path.join(self.root, rel))
        _, p = tq.enqueue(rel, source=source, qdir=self.qdir)
        job = tq.read_json(p)
        run = tq.claim(self.qdir, job['id'], 'media-test')
        self.worker(mu).run_job(run, job)
        return job['id']

    def test_music_folder_of_mp3s_still_tells_plex(self):
        """A Lidarr import that needs no conversion is announced to Plex right away."""
        for n in ('01 - a.mp3', '02 - b.mp3', '03 - c.flac'):
            touch(os.path.join(self.root, 'music', 'Artist', 'Album', n))
        tq.enqueue('music/Artist', kind='dir', media_type='audio', source='lidarr', qdir=self.qdir)
        told = []
        mu = self.fake_mu('converted')
        mu.get_media_files = lambda d, t: sorted(os.path.join(dp, f) for dp, _, fs in os.walk(d) for f in fs)
        mu.batch_notify_plex = lambda: told.extend(mu.processed_files)
        self.worker(mu).expand_dirs()
        self.assertEqual(sorted(os.path.basename(f) for f in told), ['01 - a.mp3', '02 - b.mp3'])
        self.assertEqual([tq.read_json(p)['rel_path'] for _, p in tq.list_dir(self.qdir, 'pending')],
                         ['music/Artist/Album/03 - c.flac'])

    def test_skipped_repair_the_scan_still_flags_is_parked(self):
        """A repair the converter leaves as is would be queued again every night."""
        for still, parked in ((['no_english_audio'], True), ([], False)):
            rel = f"tv/S/e{int(parked)}.mkv"
            touch(os.path.join(self.root, rel))
            _, p = tq.enqueue(rel, source='library-scan', qdir=self.qdir, extra={'priority': 'low'})
            job = tq.read_json(p)
            run = tq.claim(self.qdir, job['id'], 'media-test')
            w = self.worker(self.fake_mu('skipped'))
            w.still_needs_work = lambda src, r=still: r
            w.notify_plex = lambda: None
            w.run_job(run, job)
            failed = os.path.join(self.qdir, 'failed', f"{job['id']}.json")
            self.assertEqual(os.path.exists(failed), parked)
            self.assertFalse(os.path.exists(run))
            if parked:
                self.assertIn('no_english_audio', tq.read_json(failed)['error'])

    def test_rejected_job_files_an_arr_request(self):
        jid = self.run_one('tv/NCIS/S24/e06.mkv', self.fake_mu('rejected', 'Dolby Vision profile 5 ...'))
        failed = tq.read_json(os.path.join(self.qdir, 'failed', f"{jid}.json"))
        self.assertTrue(failed['rejected'])
        req = tq.read_json(os.path.join(self.qdir, 'arr', f"{jid}.json"))
        self.assertEqual((req['kind'], req['delete'], req['source']), ('unconvertible', True, 'sonarr'))

    def test_rejected_file_the_app_cannot_take_is_deleted_anyway(self):
        """Not in Sonarr/Radarr (or asking keeps failing): the file, its
        sidecars, leftover artwork, cache and empty folder all go."""
        rel = 'movies/Stray (1999)/Stray (1999) Bluray-720p.mkv'
        folder = os.path.join(self.root, 'movies', 'Stray (1999)')
        for n in ('Stray (1999) Bluray-720p.nfo', 'poster.jpg'):
            touch(os.path.join(folder, n))
        keep = os.path.join(self.root, 'movies', 'Other (2000)', 'Other (2000).mp4')
        touch(keep)
        jid = self.run_one(rel, self.fake_mu('rejected', 'no English audio (only: pol)'), source='radarr')
        saved = self.arr.reject

        def reject(*a, **k):
            raise self.arr.ArrError('no movie in radarr contains /movies/Stray', permanent=True)
        self.arr.reject = reject
        os.environ.pop('PLEX_TOKEN', None)
        try:
            self.worker(self.fake_mu('converted')).process_arr_requests()
        finally:
            self.arr.reject = saved
        self.assertFalse(os.path.exists(folder))
        self.assertTrue(os.path.exists(keep))
        self.assertFalse(os.path.exists(os.path.join(self.qdir, 'failed', f"{jid}.json")))
        req = tq.read_json(os.path.join(self.qdir, 'arr', f"{jid}.json"))
        self.assertTrue(req['ok'])
        self.assertIn('deleted', req['result'])

    def test_third_conversion_of_same_file_files_a_loop_request(self):
        rel = 'music/T/rep/07 - day.flac'
        for _ in range(2):
            jid = self.run_one(rel, self.fake_mu('converted'), source='lidarr')
            self.assertEqual(tq.list_dir(self.qdir, 'arr'), [])
        self.run_one(rel, self.fake_mu('converted'), source='lidarr')
        req = tq.read_json(os.path.join(self.qdir, 'arr', f"{jid}.json"))
        self.assertEqual((req['kind'], req['delete']), ('loop', False))

    def test_processing_arr_requests(self):
        ok = tq.request_arr(self.qdir, {'id': 'aaaa', 'rel_path': 'tv/a.mkv'}, 'r', 'unconvertible', delete=True)
        touch(os.path.join(self.qdir, 'failed', 'aaaa.json'), b'{}')
        perm = tq.request_arr(self.qdir, {'id': 'bbbb', 'rel_path': 'tv/b.mkv'}, 'r', 'loop')
        temp = tq.request_arr(self.qdir, {'id': 'cccc', 'rel_path': 'tv/c.mkv'}, 'r', 'loop')
        calls = []

        def fake_reject(rel, reason, delete=False, search=False, prefer=None):
            calls.append((rel, delete))
            if rel == 'tv/b.mkv':
                raise self.arr.ArrError('no grab found', permanent=True)
            if rel == 'tv/c.mkv':
                raise self.arr.ArrError('connection refused')
            return 'sonarr: blocklisted'
        saved = self.arr.reject
        self.arr.reject = fake_reject
        try:
            w = self.worker(self.fake_mu('converted'))
            w.process_arr_requests()
            w.process_arr_requests()  # nothing is due again yet
        finally:
            self.arr.reject = saved
        self.assertEqual(sorted(calls), [('tv/a.mkv', True), ('tv/b.mkv', False), ('tv/c.mkv', False)])
        self.assertTrue(tq.read_json(ok)['ok'])
        self.assertFalse(os.path.exists(os.path.join(self.qdir, 'failed', 'aaaa.json')))
        self.assertFalse(tq.read_json(perm)['ok'])
        self.assertGreater(tq.read_json(temp)['not_before'], time.time())

    def test_each_host_sends_its_own_requests(self):
        mine = tq.request_arr_rescan(self.qdir, {'id': 'e1', 'rel_path': 'tv/a.mkv'})
        theirs = tq.request_arr_rescan(self.qdir, {'id': 'e2', 'rel_path': 'tv/b.mkv'})
        stale = tq.request_arr_rescan(self.qdir, {'id': 'e3', 'rel_path': 'tv/c.mkv'})
        for path, host, age in ((theirs, 'pluto', 60), (stale, 'pluto', 3600)):
            req = tq.read_json(path)
            req.update(requested_by=host, requested_at=time.time() - age)
            tq.write_json_atomic(path, req)
        calls = []
        saved = self.arr.rescan
        self.arr.rescan = lambda rel: calls.append(rel) or 'ok'
        try:
            self.worker(self.fake_mu('converted')).process_arr_requests()
        finally:
            self.arr.rescan = saved
        self.assertEqual(sorted(calls), ['tv/a.mkv', 'tv/c.mkv'])   # pluto's fresh one is left to pluto
        self.assertTrue(os.path.exists(theirs))

    def test_conversion_asks_the_app_to_rescan(self):
        req = tq.request_arr_rescan(self.qdir, {'id': 'dddd', 'rel_path': 'tv/Show/Season 01/x.mkv'})
        loop = tq.request_arr(self.qdir, {'id': 'dddd', 'rel_path': 'tv/Show/Season 01/x.mkv'}, 'r', 'loop')
        self.assertNotEqual(req, loop)              # both can be waiting for the same job
        calls = []
        saved = self.arr.rescan, self.arr.reject
        self.arr.rescan = lambda rel: calls.append(rel) or 'sonarr RescanSeries Show'
        self.arr.reject = lambda *a, **k: 'sonarr: blocklisted'
        try:
            self.worker(self.fake_mu('converted')).process_arr_requests()
        finally:
            self.arr.rescan, self.arr.reject = saved
        self.assertEqual(calls, ['tv/Show/Season 01/x.mkv'])
        self.assertFalse(os.path.exists(req))       # done rescans aren't kept
        self.assertTrue(tq.read_json(loop)['ok'])

    def test_arr_reject_follows_import_to_grab(self):
        """Delete happens before the grab is marked failed; without a grab only a delete is done."""
        calls = []
        hist = [
            {'id': 9, 'eventType': 'grabbed', 'downloadId': 'D1', 'sourceTitle': 'Bad.DV.Release', 'date': '2'},
            {'id': 10, 'eventType': 'downloadFolderImported', 'downloadId': 'D1', 'date': '3',
             'data': {'importedPath': '/tv/Show/S01/e1.mkv'}},
            {'id': 5, 'eventType': 'downloadFolderImported', 'downloadId': 'D0', 'date': '1',
             'data': {'importedPath': '/tv/Show/S01/e2.mkv'}},
        ]

        class FakeArr:
            app, parent, parent_param, files, import_event = 'sonarr', 'series', 'seriesId', 'episodefile', \
                'downloadFolderImported'

            def owns(self, p):
                return p.startswith('/tv/')

            def call(self, method, path, body=None, **q):
                calls.append((method, path))
                return {'series': [{'id': 1, 'path': '/tv/Show', 'title': 'Show'}],
                        'episodefile': [{'id': 77, 'path': '/tv/Show/S01/e1.mkv'},
                                        {'id': 78, 'path': '/tv/Show/S01/e2.mkv'}],
                        'history/series': list(hist),
                        'episode': [{'id': 500, 'episodeFileId': 77}],
                        'config/downloadclient': {'autoRedownloadFailed': True}}.get(path)
        saved = self.arr.app_for
        self.arr.app_for = lambda p, prefer=None: FakeArr()
        try:
            msg = self.arr.reject('tv/Show/S01/e1.mkv', 'test', delete=True)
            self.assertIn('Bad.DV.Release', msg)
            writes = [c for c in calls if c[0] != 'GET']
            # deleted, blocklisted, kept monitored ("unmonitor deleted") and searched
            self.assertEqual(writes, [('DELETE', 'episodefile/77'), ('POST', 'history/failed/9'),
                                      ('PUT', 'episode/monitor'), ('POST', 'command')])
            calls.clear()
            with self.assertRaises(self.arr.ArrError) as cm:
                self.arr.reject('tv/Show/S01/e2.mkv', 'test')  # import has no grab, and no delete asked
            self.assertTrue(cm.exception.permanent)
            self.assertEqual([c for c in calls if c[0] != 'GET'], [])
        finally:
            self.arr.app_for = saved


@unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
class EndToEndTests(unittest.TestCase):
    """Real conversions through media_update, with busy_guard polling every 2 s."""

    @classmethod
    def setUpClass(cls):
        os.environ['PLEX_URL'] = 'http://127.0.0.1:9'          # nothing gets notified
        os.environ['PLEX_ANTENNA_URL'] = 'http://127.0.0.1:9'
        os.environ['TUNARR_URL'] = 'http://127.0.0.1:9'
        os.environ['CONVERSION_BUSY_GUARD'] = 'true'
        os.environ['CONVERSION_BUSY_MODE'] = 'pause'     # these tests pause on any viewer
        os.environ['FFMPEG_THREADS'] = '2'
        import transcode_worker
        cls.tw = transcode_worker
        transcode_worker.HEARTBEAT = 1
        cls.mu = transcode_worker.import_media_update()
        bg = cls.mu.busy_guard
        cls.saved_defaults = bg.run_guarded.__defaults__
        # check=thread-dependent busy, poll=2s, quiet=2s
        bg.run_guarded.__defaults__ = (None, cls.fake_busy, 2, 2, None)

    @classmethod
    def tearDownClass(cls):
        cls.mu.busy_guard.run_guarded.__defaults__ = cls.saved_defaults
        os.environ.pop('CONVERSION_BUSY_MODE', None)

    busy_threads = set()

    @classmethod
    def fake_busy(cls):
        return ['test viewer'] if threading.current_thread().name in cls.busy_threads else []

    def setUp(self):
        self.root, self.qdir = make_root()
        self.src = os.path.join(self.root, 'tv/Test Show/Season 01/Test Show - S01E01.mkv')
        os.makedirs(os.path.dirname(self.src))
        # 40 s of 720p video with 5.1 audio, so a stereo track gets built
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=30:duration=40',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=40',
                        '-filter_complex', '[1:a]pan=5.1|c0=c0|c1=c0|c2=c0|c3=c0|c4=c0|c5=c0[a]',
                        '-map', '0:v', '-map', '[a]', '-c:v', 'mpeg4', '-q:v', '5', '-c:a', 'ac3',
                        '-metadata:s:a:0', 'language=eng', self.src], check=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def worker(self, host, prefer):
        os.environ['TRANSCODE_WORKER_PREFER'] = prefer
        w = self.tw.Worker()
        w.host = host
        w.mu = self.mu
        w.poll = 1
        return w

    def test_convert_one_job(self):
        tq.enqueue('tv/Test Show/Season 01/Test Show - S01E01.mkv', media_type='video', force_stereo=True,
                   qdir=self.qdir)
        w = self.worker('media-test', 'hdr')
        w.probe_pending()
        self.assertTrue(w.tick(once=True))
        mp4 = self.src[:-4] + '.mp4'
        self.assertTrue(os.path.exists(mp4))
        self.assertFalse(os.path.exists(self.src))
        for state in ('pending', 'running', 'failed', 'probe'):
            self.assertEqual(tq.list_dir(self.qdir, state), [], state)
        self.assertFalse(os.path.exists(self.src + '.lock'))
        rescans = [tq.read_json(p) for _, p in tq.list_dir(self.qdir, 'arr')]
        self.assertEqual([(r['kind'], r['rel_path']) for r in rescans],
                         [('rescan', 'tv/Test Show/Season 01/Test Show - S01E01.mkv')])

    def test_convert_via_local_temp_dir(self):
        """Mercury's path: encode into a local temp dir on another filesystem,
        then copy onto the share (the old EXDEV failure)."""
        local = tempfile.mkdtemp(prefix='tq-local-')
        if os.stat(local).st_dev == os.stat(self.root).st_dev:
            self.skipTest('temp dir is on the same filesystem as the test media root')
        os.environ['TRANSCODE_TEMP_DIR'] = local
        try:
            tq.enqueue('tv/Test Show/Season 01/Test Show - S01E01.mkv', media_type='video', qdir=self.qdir)
            w = self.worker('merc-test', 'gpu')
            w.probe_pending()
            self.assertTrue(w.tick(once=True))
            self.assertTrue(os.path.exists(self.src[:-4] + '.mp4'))
            self.assertFalse(os.path.exists(self.src[:-4] + '.tmp.mp4'))
            self.assertEqual(os.listdir(local), [])
            self.assertEqual(tq.list_dir(self.qdir, 'failed'), [])
        finally:
            del os.environ['TRANSCODE_TEMP_DIR']
            shutil.rmtree(local, ignore_errors=True)

    def test_temp_dir_too_small_falls_back_to_var_tmp(self):
        import media_update
        from unittest import mock
        small = types_ns(f_bavail=1, f_frsize=4096)
        roomy = types_ns(f_bavail=10 ** 9, f_frsize=4096)
        with mock.patch('os.makedirs'), mock.patch.object(media_update, 'on_ram_disk', return_value=False), \
             mock.patch('os.statvfs', side_effect=lambda d: small if d == '/tmp/x' else roomy):
            self.assertEqual(media_update.roomy_temp_dir('/tmp/x', self.src), '/var/tmp/mediabox-transcode')
        with mock.patch('os.makedirs'), mock.patch.object(media_update, 'on_ram_disk', return_value=False), \
             mock.patch('os.statvfs', return_value=roomy):
            self.assertEqual(media_update.roomy_temp_dir('/tmp/x', self.src), '/tmp/x')
        # a RAM disk is never used, however roomy (dnd's Minecraft went to swap)
        with mock.patch('os.makedirs'), mock.patch.object(media_update, 'on_ram_disk', return_value=True), \
             mock.patch('os.statvfs', return_value=roomy):
            self.assertEqual(media_update.roomy_temp_dir('/tmp/x', self.src), '/var/tmp/mediabox-transcode')

    def test_ram_disk_detection(self):
        import media_update
        self.assertTrue(media_update.on_ram_disk('/dev/shm/x'))
        self.assertFalse(media_update.on_ram_disk('/var/tmp/x'))

    def test_takeover_of_paused_job(self):
        rel = 'tv/Test Show/Season 01/Test Show - S01E01.mkv'
        tq.enqueue(rel, media_type='video', force_stereo=True, qdir=self.qdir)
        media = self.worker('media-test', 'hdr')
        merc = self.worker('merc-test', 'gpu')
        merc.takeover_enabled = True
        merc.takeover_after = 0
        merc.mu = self.mu
        media.probe_pending()
        self.busy_threads.add('media')
        result = {}
        t = threading.Thread(target=lambda: result.setdefault('ran', media.tick(once=True)), name='media')
        t.start()
        # Wait for media's job to show as paused
        jid = tq.job_id(rel)
        run = os.path.join(self.qdir, 'running', tq.running_name('media-test', jid))
        deadline = time.time() + 60
        while time.time() < deadline:
            job = tq.read_json(run) or {}
            if job.get('state') == 'paused':
                break
            time.sleep(0.5)
        self.assertEqual(job.get('state'), 'paused', 'media never paused')
        merc.request_takeover()  # first sighting
        merc.request_takeover()  # takeover_after=0: request now
        self.assertTrue(os.path.exists(os.path.join(self.qdir, 'takeover', f"{jid}.json")))
        t.join(timeout=60)
        self.assertFalse(t.is_alive())
        handed = os.path.join(self.qdir, 'running', tq.running_name('merc-test', jid))
        self.assertEqual((tq.read_json(handed) or {}).get('state'), 'handed_over')
        self.assertFalse(os.path.exists(self.src + '.lock'), 'media must release the lock')
        self.assertFalse(os.path.exists(self.src[:-4] + '.tmp.mp4'), 'partial output must be gone')
        # Mercury runs it to completion
        self.busy_threads.discard('media')
        self.assertTrue(merc.tick(once=True))
        self.assertTrue(os.path.exists(self.src[:-4] + '.mp4'))
        self.assertEqual(tq.list_dir(self.qdir, 'running'), [])
        self.assertEqual(tq.list_dir(self.qdir, 'takeover'), [])


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


if __name__ == '__main__':
    unittest.main()

