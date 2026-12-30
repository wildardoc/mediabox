#!/usr/bin/env python3
"""
Transcode worker for the shared queue (see TRANSCODE_QUEUE_PLAN.md).

Runs as a systemd service on media and on mercury. import.sh drops jobs into
<media root>/.transcode-queue/pending/; each worker claims one at a time
(atomic rename into running/), converts it with media_update.transcode_file(),
and keeps a heartbeat in the job file while it runs.

  - media (TRANSCODE_WORKER_PREFER=hdr): prefers HDR/4K jobs (16 threads suit
    software x264), never claims while busy_guard says viewers are busy, and
    pauses its running job during playback.
  - mercury (TRANSCODE_WORKER_PREFER=gpu, CONVERSION_BUSY_GUARD=false):
    prefers <=1080p SDR jobs and avoids 4K and HDR ones (its CPU decodes them
    slowly): it takes one only when it has nothing else to do and the job has
    waited TRANSCODE_AVOID_WAIT hours without media getting to it. When idle
    it asks media to hand over a job paused for TRANSCODE_TAKEOVER_AFTER
    minutes (an avoided one only after the same wait).

Unusable releases: when media_update rejects a source it can't convert
(Dolby Vision profile 5), or the same file is converted LOOP_LIMIT times in a
week (the *arr app keeps re-importing it), the worker files a request in
arr/. The worker on a host with the apps' config (media) then marks the grab
failed in Sonarr/Radarr/Lidarr, which blocklists the release and searches for
another (see arr_client.py). Unconvertible files are deleted through the app
first so the replacement isn't refused as "not an upgrade".

Crash recovery: on start a worker requeues its own leftover running jobs. A
job from another host is requeued only after this worker has itself watched
its heartbeat stay unchanged for TRANSCODE_STALE_AFTER seconds (never by
comparing timestamps with another machine's clock).

Commands:
  transcode_worker.py run                 the service loop (default)
  transcode_worker.py status              queue overview
  transcode_worker.py cancel <id>         stop a running job and drop it
  transcode_worker.py requeue <id>        stop a running job and put it back
  transcode_worker.py retry <id>          move a failed job back to pending
  transcode_worker.py reject <id>         blocklist the release behind a failed job
                                          (and delete the file) via its *arr app
  transcode_worker.py once                claim and run at most one job, then exit (testing)

Settings (.env or environment):
  TRANSCODE_WORKER_PREFER   hdr (media) | gpu (mercury)          default hdr
  TRANSCODE_WORKER_AVOID    jobs this machine shouldn't take while  default: 4k,hdr when
                            it has others: 4k, hdr (comma list)    PREFER=gpu, else none
  TRANSCODE_AVOID_WAIT      hours an avoided job waits before it    default 6
                            is taken anyway
  TRANSCODE_TAKEOVER        request takeovers of paused jobs      default: on when PREFER=gpu
  TRANSCODE_TAKEOVER_AFTER  minutes a job must sit paused first   default 15
  TRANSCODE_STALE_AFTER     seconds of unchanged heartbeat        default 600
  TRANSCODE_POLL            seconds between queue checks          default 45
  TRANSCODE_PLEX_MEDIA_ROOT media root as media sees it, for Plex default /Storage/media
  TRANSCODE_TEMP_DIR        encode to this local dir (mercury); a RAM disk (tmpfs) is
                            never used: /var/tmp/mediabox-transcode instead
  TRANSCODE_ARR_ACTIONS     act on arr/ requests here             default: on where the
                                                                  *arr config.xml files exist
  TRANSCODE_REJECT_DELETE   delete unconvertible files via the app default true
  TRANSCODE_MEDIA_ROOT / TRANSCODE_QUEUE_DIR   see transcode_queue.py
"""

import argparse
import json
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import env_config  # noqa: E402
import reload  # noqa: E402
env_config.load_env_file()

import transcode_queue as tq  # noqa: E402
import arr_client  # noqa: E402

HEARTBEAT = 30
PROBES_PER_PASS = 25
LOCK_RETRY_DELAY = 600   # a source someone else has locked: look again in 10 min
ARR_ORPHAN_AFTER = 600     # another host's *arr request still waiting after this: send it here
ARR_RETRY_DELAY = 1800   # an *arr request that failed (app down?): try again in 30 min
ARR_MAX_ATTEMPTS = 6
ARR_KEEP_DONE = 7 * 86400
HDR_TRANSFERS = ('smpte2084', 'arib-std-b67')
PREEMPT_CHECK = 60       # seconds between "is an import waiting?" checks during a repair
LOAD_SAMPLE = 5          # seconds of /proc/stat sampling before claiming a repair


def setting(key, default):
    return os.environ.get(key) or default


def truthy(value):
    return str(value).lower() in ('1', 'true', 'yes', 'on')


# ------------------------------------------------------------------ logging

def setup_logging(host):
    log_dir = setting('TRANSCODE_WORKER_LOG_DIR', os.path.join(HERE, 'logs'))
    os.makedirs(log_dir, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, f'transcode-worker-{host}.log'), maxBytes=10 * 1024 * 1024, backupCount=5)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter('%(levelname)s: %(message)s'))
    logging.basicConfig(level=logging.INFO, handlers=[handler, console], force=True)


def import_media_update():
    """media_update configures logging and signal handlers when imported;
    clean up its log file here (Worker.startup puts the signal handlers back)."""
    before = set(os.listdir('.'))
    import media_update
    for name in set(os.listdir('.')) - before:
        if name.startswith('media_update_') and name.endswith('.log'):
            try:
                if os.path.getsize(name) == 0:
                    os.remove(name)
            except OSError:
                pass
    if media_update.DATABASE_AVAILABLE and not hasattr(media_update.transcode_file, 'db'):
        try:
            media_update.transcode_file.db = media_update.MediaDatabase()
        except Exception as e:  # cache is an optimisation only
            logging.warning(f"Conversion cache unavailable: {e}")
    return media_update


# -------------------------------------------------------------------- probe

def probe_video(path):
    """{'height', 'width', 'hdr', 'codec', 'pix_fmt'} for the first video stream."""
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
           'stream=codec_name,pix_fmt,width,height,color_transfer,color_primaries', '-of', 'json', path]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip()[:300] or f"ffprobe exited {out.returncode}")
    streams = json.loads(out.stdout).get('streams') or [{}]
    s = streams[0]
    hdr = s.get('color_transfer') in HDR_TRANSFERS
    return {'height': int(s.get('height') or 0), 'width': int(s.get('width') or 0),
            'hdr': hdr, 'codec': s.get('codec_name'), 'pix_fmt': s.get('pix_fmt')}


def is_copy(probe):
    """The converter will copy this video as is (8-bit SDR H.264 at 1080p or
    less: media_update keeps it and only redoes audio, subtitles and the
    container), so the job is file moving and audio encoding, not a re-encode."""
    if not probe or probe.get('audio') or probe.get('error'):
        return False
    return (probe.get('codec') == 'h264' and probe.get('pix_fmt') == 'yuv420p'
            and not probe.get('hdr') and probe.get('height', 0) <= 1080 and probe.get('width', 0) <= 1920)


def probe_current(probe):
    """A probe from before pix_fmt was recorded can't tell copy from re-encode."""
    return bool(probe) and (probe.get('audio') or probe.get('error') or 'pix_fmt' in probe)


def is_low(job):
    """A library-scan repair (priority "low") rather than an import."""
    return (job or {}).get('priority') == 'low'


def job_tier(job):
    """Repair tier 1-4 (transcode_queue.REPAIR_TIERS); older jobs carry only their reasons."""
    return tq.job_tier(job or {})


def is_heavy(probe):
    """HDR or above 1080p: forced to software x264 (slow on mercury)."""
    if not probe or probe.get('audio') or probe.get('error'):
        return False
    return bool(probe.get('hdr')) or probe.get('height', 0) > 1080 or probe.get('width', 0) > 1920


def job_classes(probe):
    """What kind of work a job is, for TRANSCODE_WORKER_AVOID: '4k' (above
    1080p) and/or 'hdr'."""
    if not probe or probe.get('audio') or probe.get('error'):
        return set()
    out = set()
    if probe.get('height', 0) > 1080 or probe.get('width', 0) > 1920:
        out.add('4k')
    if probe.get('hdr'):
        out.add('hdr')
    return out


# ------------------------------------------------------------------- worker

class Worker:
    def __init__(self):
        self.host = tq.hostname()
        self.root = tq.media_root()
        self.qdir = tq.queue_dir(self.root)
        self.prefer = setting('TRANSCODE_WORKER_PREFER', 'hdr').lower()
        # "copy": a small helper box that only takes jobs whose video is copied
        # (no re-encode); it never asks for another host's job
        self.only = setting('TRANSCODE_WORKER_ONLY', '').strip().lower()
        self.takeover_enabled = truthy(setting('TRANSCODE_TAKEOVER', 'true' if self.prefer == 'gpu' else 'false'))
        self.takeover_after = float(setting('TRANSCODE_TAKEOVER_AFTER', '15')) * 60
        if self.only == 'copy':
            self.takeover_enabled = False
        avoid = setting('TRANSCODE_WORKER_AVOID', '4k,hdr' if self.prefer == 'gpu' else '')
        self.avoid = {a.strip().lower() for a in avoid.split(',') if a.strip()}
        self.avoid_wait = float(setting('TRANSCODE_AVOID_WAIT', '6')) * 3600
        self.stale_after = float(setting('TRANSCODE_STALE_AFTER', '600'))
        self.poll = float(setting('TRANSCODE_POLL', '45'))
        self.plex_root = os.path.normpath(setting('TRANSCODE_PLEX_MEDIA_ROOT', '/Storage/media'))
        self.stop = threading.Event()
        self.shutting_down = False
        self.seen_beats = {}    # running filename -> (heartbeat signature, first time I saw it)
        self.seen_paused = {}   # running filename -> (paused_since value, first time I saw it)
        self.was_busy = False
        self.mu = None
        self.arr_enabled = truthy(setting('TRANSCODE_ARR_ACTIONS', 'true')) and arr_client.can_act()
        self.arr_lock = threading.Lock()
        self.reject_delete = truthy(setting('TRANSCODE_REJECT_DELETE', 'true'))
        self.last_prune = 0
        self.preempt_after = float(setting('TRANSCODE_PREEMPT_AFTER', '120'))
        self.json_cache = {}    # path -> (mtime_ns, size, parsed): the queue holds ~1000 jobs
        self.was_loaded = False
        # New code is loaded between jobs when asked (systemctl reload; on
        # mercury it first pulls what's on GitHub). See reload.py.
        self.reloader = reload.Reloader(auto_pull=reload.wants_pull(setting('WORKER_AUTO_PULL', '')))

    # ---- lifecycle

    def install_signals(self):
        def handler(signum, frame):
            logging.info(f"Received signal {signum}: finishing up")
            self.shutting_down = True
            self.stop.set()
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGHUP, self.reloader.request)   # systemctl reload

    def startup(self):
        tq.ensure_dirs(self.qdir)
        tq.finish_staging_leftovers(self.qdir)
        self.mu = import_media_update()
        # Importing media_update installs its own SIGTERM/SIGINT handlers (delete
        # the temp file and exit), which would turn every service stop into a
        # killed job that counts as a failed attempt. Put the worker's back.
        self.install_signals()
        logging.info(f"Worker {self.host} starting: root={self.root} queue={self.qdir} prefer={self.prefer} "
                     f"takeover={'on' if self.takeover_enabled else 'off'} "
                     f"busy_guard={'on' if self.mu.busy_guard.enabled() else 'off'} "
                     f"arr_actions={'on' if self.arr_enabled else 'off'}")
        # Path 1: only this host could have claimed running/<host>__*, so its
        # leftovers are from a crash or reboot of this worker
        for name, path in tq.list_dir(self.qdir, 'running'):
            host, jid = tq.split_running_name(name)
            if host == self.host:
                result = tq.requeue(self.qdir, path, 'worker restarted', root=self.root, local_temp_ok=True)
                if result:
                    logging.info(f"Recovered {jid} from before restart -> {result[0]}")

    def arr_loop(self):
        """*arr requests on their own thread: a job paused for viewers can sit
        for hours, and Sonarr/Radarr should still hear about the other hosts'
        conversions (rescans) and rejections meanwhile."""
        while not self.stop.wait(max(self.poll, 5)):
            try:
                with self.arr_lock:
                    self.process_arr_requests()
            except Exception:
                logging.exception("*arr request error")

    def run_forever(self):
        self.install_signals()
        self.startup()
        if self.arr_enabled:
            threading.Thread(target=self.arr_loop, daemon=True, name='arr').start()
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:
                logging.exception("Worker loop error")
            # between jobs: the only safe moment to load new code
            for _ in range(int(max(self.poll, 1) // 5) or 1):
                why = None if self.stop.is_set() else self.reloader.due()
                if why:
                    self.reloader.reload(why)       # returns only if the new code doesn't compile
                if self.stop.wait(min(self.poll, 5)):
                    break
        logging.info("Worker stopped")

    def tick(self, once=False):
        """One pass. Returns True if a job ran."""
        if self.arr_enabled:
            with self.arr_lock:
                self.process_arr_requests()
        self.expand_dirs()
        self.probe_pending()
        handed = self.handed_over_job()
        if handed:
            self.run_job(*handed)
            return True
        candidate = self.pick()
        if candidate and self.may_claim(candidate):
            path = tq.claim(self.qdir, candidate['id'], self.host)
            if path:
                self.run_job(path, candidate)
                return True
        if not once:
            self.watch_others()
            if self.takeover_enabled and candidate is None:
                self.request_takeover()
        return False

    def may_claim(self, candidate=None):
        bg = self.mu.busy_guard
        if candidate and is_low(candidate) and bg.load_guard_enabled() and not self.machine_has_room():
            return False
        if not bg.enabled():
            return True
        reasons = bg.busy_reasons()
        # Throttled (cores left for a conversion) still counts as free to work
        busy = bool(reasons) and self.mu.busy_guard.cores_allowed(reasons) == 0
        if busy and not self.was_busy:
            logging.info(f"Not claiming new jobs while busy: {reasons[0]}")
        elif not busy and self.was_busy:
            logging.info("No longer busy: claiming jobs again")
        self.was_busy = busy
        return not busy

    def machine_has_room(self):
        """Background (repair) jobs start only when other programs leave enough
        CPUs free; imports don't ask. Measured over LOAD_SAMPLE seconds."""
        bg = self.mu.busy_guard
        meter = bg.CpuMeter()
        meter.others()
        time.sleep(LOAD_SAMPLE)
        others = meter.others()
        loaded = bg.spare_cores(others) == 0
        if loaded and not self.was_loaded:
            logging.info(f"Not starting repairs: other programs are using {others:.1f} of "
                         f"{os.cpu_count()} CPUs (imports still run)")
        elif not loaded and self.was_loaded:
            logging.info("Machine quiet again: starting repairs")
        self.was_loaded = loaded
        return not loaded

    # ---- queue housekeeping

    def cached_json(self, entry):
        """Parsed JSON of a DirEntry, re-read only when it changed (size/mtime)."""
        try:
            st = entry.stat()
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        hit = self.json_cache.get(entry.path)
        if hit and hit[0] == key:
            return dict(hit[1])
        data = tq.read_json(entry.path)
        if data is not None:
            self.json_cache[entry.path] = (key, data)
        return dict(data) if data is not None else None

    def scan_dir(self, state):
        """{filename: parsed job} for a queue dir, using the cache."""
        out = {}
        try:
            with os.scandir(os.path.join(self.qdir, state)) as it:
                for e in it:
                    if e.name.endswith('.json') and not e.name.startswith('.'):
                        data = self.cached_json(e)
                        if data is not None:
                            out[e.name] = data
        except FileNotFoundError:
            pass
        return out

    def pending_jobs(self):
        jobs = []
        seen = set()
        for name, job in self.scan_dir('pending').items():
            if job.get('id') and job.get('rel_path'):
                job['_path'] = os.path.join(self.qdir, 'pending', name)
                seen.add(job['_path'])
                jobs.append(job)
        self.probes = self.scan_dir('probe')
        seen.update(os.path.join(self.qdir, 'probe', n) for n in self.probes)
        # forget files that left the queue
        for path in [p for p in self.json_cache if p not in seen]:
            del self.json_cache[path]
        jobs.sort(key=lambda j: j.get('created_at', 0))
        return jobs

    def cached_probe(self, jid):
        probes = getattr(self, 'probes', None)
        if probes is None:
            return tq.read_json(self.probe_path(jid))
        return probes.get(f"{jid}.json")

    def expand_dirs(self):
        """Replace a directory job with one job per media file in it."""
        for job in self.pending_jobs():
            if job.get('kind') != 'dir':
                continue
            path = tq.claim(self.qdir, job['id'], self.host)
            if not path:
                continue
            directory = tq.to_abs(job['rel_path'], self.root)
            files = self.mu.get_media_files(directory, job.get('media_type', 'both')) if os.path.isdir(directory) else []
            added, ready = 0, []
            for f in files:
                if job.get('media_type') == 'audio' and f.lower().endswith('.mp3'):
                    ready.append(f)  # already the target format: only Plex needs to hear of it
                    continue
                rel = tq.to_rel(f, self.root)
                if rel:
                    status, _ = tq.enqueue(rel, kind='file', media_type=job.get('media_type', 'both'),
                                           force_stereo=job.get('force_stereo'),
                                           downgrade_resolution=job.get('downgrade_resolution'),
                                           source=job.get('source', 'dir'), qdir=self.qdir,
                                           extra={'from_dir': job['rel_path']})
                    added += status == 'queued'
            os.remove(path)
            logging.info(f"Expanded directory job {job['rel_path']} into {added} file job(s)"
                         + (f"; {len(ready)} already fine" if ready else ""))
            if ready:
                # Nothing to convert, so no conversion will tell Plex: do it here
                # (e.g. a Lidarr import of MP3s would otherwise wait for Plex's own scan)
                self.mu.processed_files.extend(ready)
                self.notify_plex()

    def probe_path(self, jid):
        return os.path.join(self.qdir, 'probe', f"{jid}.json")

    def probe_pending(self, imports_only=False):
        done = 0
        jobs = self.pending_jobs()
        # imports first, then repairs in the order they will be taken
        jobs.sort(key=lambda j: (is_low(j), job_tier(j) if is_low(j) else 0, j.get('created_at', 0)))
        for job in jobs:
            if job.get('kind', 'file') != 'file' or (imports_only and is_low(job)):
                continue
            if probe_current(self.cached_probe(job['id'])):
                continue
            if done >= PROBES_PER_PASS:
                break
            src = tq.to_abs(job['rel_path'], self.root)
            if job.get('media_type') == 'audio' or not src.lower().endswith(self.mu.VIDEO_EXTS):
                info = {'audio': True}
            else:
                try:
                    info = probe_video(src)
                except Exception as e:
                    info = {'error': str(e)[:300]}
            info.update(probed_by=self.host, probed_at=time.time())
            try:
                tq.write_json_atomic(self.probe_path(job['id']), info)
            except OSError:
                pass
            done += 1

    def pick(self, imports_only=False):
        """The pending job this worker should take next, or None.

        Imports (normal priority) always come first. Library-scan jobs (priority
        "low") follow, most urgent tier first (see library_scan.TIERS: won't play,
        audio, short glitches, the rest), oldest first within a tier. Within each,
        this host's preference picks light (gpu) or heavy (hdr) jobs first."""
        now = time.time()
        normal, low, avoided = [], [], []
        for job in self.pending_jobs():
            if job.get('kind', 'file') != 'file' or job.get('not_before', 0) > now:
                continue
            if imports_only and is_low(job):
                continue
            probe = self.cached_probe(job['id'])
            if probe is None:
                continue  # not probed yet: next pass
            if self.only == 'copy' and not (probe_current(probe) and is_copy(probe)):
                continue  # a re-encode (or not known yet): leave it to the big hosts
            job['_probe'] = probe
            if self.avoid & job_classes(probe):
                avoided.append(job)     # only when nothing else and it has waited long enough
                continue
            (low if is_low(job) else normal).append(job)

        def size_rank(job):
            heavy = is_heavy(job['_probe'])
            return int(heavy) if self.prefer == 'gpu' else int(not heavy)

        normal.sort(key=lambda j: (size_rank(j), float(j.get('created_at') or 0)))
        low.sort(key=lambda j: (job_tier(j), size_rank(j), float(j.get('created_at') or 0)))
        for group in (normal, low):
            if group:
                return group[0]
        # Nothing else to do: an avoided job nobody suited has taken for a long while
        waited = [j for j in avoided if now - float(j.get('created_at') or now) >= self.avoid_wait]
        waited.sort(key=lambda j: (is_low(j), job_tier(j) if is_low(j) else 0, float(j.get('created_at') or now)))
        if waited:
            j = waited[0]
            logging.info(f"Taking {j.get('rel_path')} ({'/'.join(sorted(job_classes(j['_probe'])))}, usually "
                         f"left to others): waited {(now - float(j['created_at'])) / 3600:.1f} h")
            return j
        return None

    def import_waiting(self):
        """An import this worker would take that has waited PREEMPT_AFTER seconds."""
        self.expand_dirs()
        self.probe_pending(imports_only=True)
        job = self.pick(imports_only=True)
        if job and time.time() - float(job.get('created_at') or time.time()) >= self.preempt_after:
            return job
        return None

    def avoids(self, jid):
        return bool(self.avoid & job_classes(tq.read_json(self.probe_path(jid))))

    def handed_over_job(self):
        """A job another worker handed to this host (running/<me>__<id>, state handed_over)."""
        for name, path in tq.list_dir(self.qdir, 'running'):
            host, jid = tq.split_running_name(name)
            if host != self.host:
                continue
            job = tq.read_json(path)
            if job and job.get('state') == 'handed_over':
                logging.info(f"Taking over {job.get('rel_path')} from {job.get('handed_from')}")
                return path, job
        return None

    # ---- watching other hosts

    def other_running(self):
        for name, path in tq.list_dir(self.qdir, 'running'):
            host, jid = tq.split_running_name(name)
            if host != self.host:
                job = tq.read_json(path)
                if job:
                    yield name, path, host, jid, job

    def watch_others(self):
        """Path 2: requeue another host's job only after watching its heartbeat
        stay unchanged for stale_after seconds (my own observation, my clock)."""
        now = time.time()
        present = set()
        for name, path, host, jid, job in self.other_running():
            present.add(name)
            sig = (job.get('beat'), job.get('updated_at'), job.get('state'))
            seen = self.seen_beats.get(name)
            if not seen or seen[0] != sig:
                self.seen_beats[name] = (sig, now)
            elif now - seen[1] >= self.stale_after:
                result = tq.requeue(self.qdir, path, f"heartbeat from {host} stopped", root=self.root)
                if result:
                    logging.warning(f"Requeued {job.get('rel_path')}: {host}'s heartbeat unchanged for "
                                    f"{(now - seen[1]) / 60:.0f} min -> {result[0]}")
                self.seen_beats.pop(name, None)
        for name in list(self.seen_beats):
            if name not in present:
                del self.seen_beats[name]

    def request_takeover(self):
        """Idle: ask for a job another host has had paused for takeover_after."""
        now = time.time()
        mine = {}
        for name, path in tq.list_dir(self.qdir, 'takeover'):
            req = tq.read_json(path) or {}
            if req.get('requester') == self.host:
                mine[name[:-5]] = path
        paused = {}
        for name, path, host, jid, job in self.other_running():
            if job.get('state') == 'paused':
                paused[jid] = (name, job)
                sig = job.get('paused_since')
                seen = self.seen_paused.get(name)
                if not seen or seen[0] != sig:
                    self.seen_paused[name] = (sig, now)
        # Withdraw requests for jobs that resumed, finished or moved
        for jid, path in mine.items():
            if jid not in paused:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
        if any(jid in paused for jid in mine):
            return  # one outstanding request at a time
        for jid, (name, job) in sorted(paused.items(), key=lambda kv: kv[1][1].get('paused_since') or 0):
            first_seen = self.seen_paused.get(name, (None, now))[1]
            wait = max(self.takeover_after, self.avoid_wait) if self.avoids(jid) else self.takeover_after
            if now - first_seen >= wait:
                req = {'action': 'handover', 'requester': self.host, 'requested_at': now, 'job': jid}
                tq.write_json_atomic(os.path.join(self.qdir, 'takeover', f"{jid}.json"), req)
                logging.info(f"Requested takeover of {job.get('rel_path')} (paused on {job.get('host')} "
                             f"for {(now - first_seen) / 60:.0f}+ min)")
                return
        for name in list(self.seen_paused):
            if name not in {n for n, _ in paused.values()}:
                del self.seen_paused[name]

    # ---- running a job

    def run_job(self, running_path, job):
        jid, rel = job['id'], job['rel_path']
        src = tq.to_abs(rel, self.root)
        if not os.path.exists(src):
            logging.warning(f"Dropping {rel}: source no longer exists")
            self._remove(running_path)
            self._remove(self.probe_path(jid))
            return
        lock = self.mu.FileLock(src, timeout=1800)
        if not lock.acquire(wait=False):
            info = lock.get_lock_info() or {}
            logging.info(f"{rel} is locked by {info.get('hostname', '?')}: trying again in "
                         f"{LOCK_RETRY_DELAY // 60} min")
            tq.requeue(self.qdir, running_path, 'source locked by another process', root=self.root,
                       count_attempt=False, cleanup=False, not_before=time.time() + LOCK_RETRY_DELAY)
            return

        state = {'state': 'running', 'paused_since': None, 'takeover': None}
        record = {k: v for k, v in job.items() if not k.startswith('_')}
        record.update(host=self.host, pid=os.getpid(), state='running', started_at=time.time(),
                      beat=0, updated_at=time.time())
        record.pop('handed_from', None)
        hb = Heartbeat(running_path, record, state)
        hb.write_now()
        hb.start()
        kind = 'heavy' if is_heavy(job.get('_probe')) else ('copy' if is_copy(job.get('_probe')) else 'light')
        logging.info(f"▶ {rel} ({kind}, attempt {int(job.get('attempts', 0)) + 1})")

        background = is_low(job)
        last_check = [time.time()]

        def on_poll(paused, paused_since):
            state['state'] = 'paused' if paused else 'running'
            state['paused_since'] = paused_since
            state['local_temp'] = self.mu.transcode_file.current_temp
            if self.shutting_down:
                state['takeover'] = {'action': 'requeue', 'requester': self.host, 'reason': 'worker stopped'}
                return 'abort'
            if background and time.time() - last_check[0] >= PREEMPT_CHECK:
                last_check[0] = time.time()
                try:
                    waiting = self.import_waiting()
                except Exception:
                    logging.exception("Checking for waiting imports failed")
                    waiting = None
                if waiting:
                    # Imports never wait behind a repair: put the repair back and take the import
                    state['takeover'] = {'action': 'requeue', 'requester': self.host,
                                         'reason': f"import waiting: {waiting.get('rel_path')}"}
                    return 'abort'
            req_path = os.path.join(self.qdir, 'takeover', f"{jid}.json")
            req = tq.read_json(req_path) if os.path.exists(req_path) else None
            if not req:
                return None
            if req.get('action', 'handover') == 'handover' and not paused:
                logging.info(f"Declining takeover of {rel}: it is running, not paused")
                self._remove(req_path)
                return None
            state['takeover'] = req
            return 'abort'

        status, error = 'failed', None
        self.mu.busy_guard.background_job = background
        try:
            status = self.mu.transcode_file(src, job.get('force_stereo', False),
                                            job.get('downgrade_resolution', False),
                                            file_lock=lock, on_poll=on_poll)
            error = self.mu.transcode_file.last_error
        except Exception as e:
            status, error = 'failed', f"{type(e).__name__}: {e}"
            logging.exception(f"Conversion of {rel} raised")
        finally:
            self.mu.busy_guard.background_job = False
            hb.stop()

        still = self.still_needs_work(src) if (status == 'skipped' and is_low(job)) else None
        if still:
            # The converter left a repair as is but the scan still flags it: park it
            # in failed/ (the scan leaves failed files alone) instead of looping nightly
            failed = dict(hb.record, state='failed', failed_at=time.time(), failed_on=self.host,
                          error=f"converter left it unchanged; the scan still finds: {', '.join(still)}")
            tq.write_json_atomic(running_path, failed)
            os.rename(running_path, os.path.join(self.qdir, 'failed', f"{jid}.json"))
            self._remove(self.probe_path(jid))
            lock.release()
            logging.warning(f"✘ {rel}: {failed['error']}")
        elif status in ('converted', 'skipped'):
            if status == 'skipped' and os.path.exists(src) and src not in self.mu.processed_files:
                # Already fine (e.g. an H.264/AAC import): media_update only queues
                # these for Plex inside a container, but the new file still needs a scan
                self.mu.processed_files.append(src)
            self.notify_plex()
            # Required order: delete the job file, then release the lock
            self._remove(running_path)
            self._remove(self.probe_path(jid))
            lock.release()
            logging.info(f"✔ {rel}: {status}")
            if status == 'converted':
                self.check_loop(job)
                if rel.lower().endswith(self.mu.VIDEO_EXTS):
                    # Sonarr/Radarr (and Bazarr, which follows them) still have
                    # the old file name until told (music: Lidarr copes alone)
                    tq.request_arr_rescan(self.qdir, job)
        elif status == 'rejected':
            reason = error or 'source rejected'
            failed = dict(hb.record, state='failed', error=f"rejected: {reason}", rejected=True,
                          failed_at=time.time(), failed_on=self.host)
            tq.write_json_atomic(running_path, failed)
            os.rename(running_path, os.path.join(self.qdir, 'failed', f"{jid}.json"))
            self._remove(self.probe_path(jid))
            lock.release()
            tq.request_arr(self.qdir, job, reason, 'unconvertible', delete=self.reject_delete)
            logging.warning(f"⊘ {rel}: rejected ({reason}); asked the *arr app for another release")
        elif status == 'aborted':
            self.finish_aborted(running_path, hb.record, state.get('takeover') or {}, lock)
        else:
            if status == 'locked':
                error = error or 'lock lost during conversion'
            failed = dict(hb.record, state='failed', error=error or status, failed_at=time.time(),
                          failed_on=self.host)
            tq.write_json_atomic(running_path, failed)
            os.rename(running_path, os.path.join(self.qdir, 'failed', f"{jid}.json"))
            self._remove(self.probe_path(jid))
            lock.release()
            logging.error(f"✘ {rel}: {error or status}")

    def still_needs_work(self, src):
        """The library scan's reasons for a file (empty when fine or unknown)."""
        try:
            import library_scan
            from media_database import MediaDatabase
            reasons, _ = library_scan.check(MediaDatabase(), src)
            return reasons or []
        except Exception:
            logging.exception(f"Re-checking {src} failed")
            return []

    def check_loop(self, job):
        if job.get('source') == 'library-scan':
            return      # the library scan queued it, not an app re-importing it
        try:
            count = tq.record_conversion(self.qdir, job['rel_path'])
        except OSError as e:
            logging.warning(f"Could not record conversion of {job['rel_path']}: {e}")
            return
        if count:
            reason = (f"converted {count} times in {tq.LOOP_WINDOW // 86400} days: "
                      f"the app keeps re-importing this release")
            tq.request_arr(self.qdir, job, reason, 'loop')
            logging.warning(f"↻ {job['rel_path']}: {reason}; asked the *arr app to blocklist it")

    # ---- *arr requests: each host sends its own (the apps' keys are readable
    # on every host, media's folder through the share); one left for
    # ARR_ORPHAN_AFTER (its host is down or can't read the keys) is sent by any

    def process_arr_requests(self):
        now = time.time()
        me = tq.hostname()
        for name, path in tq.list_dir(self.qdir, 'arr'):
            req = tq.read_json(path)
            if not req:
                continue
            if (req.get('requested_by') not in (None, me)
                    and now - req.get('requested_at', 0) < ARR_ORPHAN_AFTER):
                continue
            if req.get('done_at'):
                if now - req['done_at'] > ARR_KEEP_DONE:
                    self._remove(path)
                continue
            if req.get('not_before', 0) > now:
                continue
            rel = req['rel_path']
            try:
                if req.get('kind') == 'forget':
                    import cache_forget
                    from media_database import MediaDatabase
                    n = cache_forget.forget(MediaDatabase(), tq.to_abs(rel, root=self.root))
                    logging.info(f"🧹 {rel}: {n} cache entries removed")
                    self._remove(path)
                    continue
                if req.get('kind') == 'rescan':
                    result = arr_client.rescan(rel)
                    logging.info(f"🔄 {rel}: {result}")
                    self._remove(path)          # done: nothing to keep
                    continue
                result = arr_client.reject(rel, req.get('reason', ''), delete=req.get('delete', False),
                                           search=req.get('search', False), prefer=req.get('source'))
                req.update(done_at=now, result=result, ok=True)
                logging.info(f"⊘ {rel}: {result}")
                if req.get('kind') == 'unconvertible':
                    # Resolved: the app has the problem now, so it leaves the failed list
                    self._remove(os.path.join(self.qdir, 'failed', f"{req['id']}.json"))
            except Exception as e:  # ArrError, or anything unexpected from an app
                req['attempts'] = int(req.get('attempts', 0)) + 1
                req['last_error'] = str(e)[:300]
                if getattr(e, 'permanent', False) or req['attempts'] >= ARR_MAX_ATTEMPTS:
                    req.update(done_at=now, result=f"gave up: {e}", ok=False)
                    if req.get('kind') == 'unconvertible' and req.get('delete'):
                        # A rejected file goes even when the app can't take it
                        req['result'] = self._discard(rel, req, e)
                        req['ok'] = True
                    else:
                        logging.warning(f"⊘ {rel}: could not {'rescan' if req.get('kind') == 'rescan' else 'blocklist'} ({e}); needs a look")
                else:
                    req['not_before'] = now + ARR_RETRY_DELAY
                    logging.warning(f"⊘ {rel}: *arr request failed ({e}); retrying in "
                                    f"{ARR_RETRY_DELAY // 60} min")
            tq.write_json_atomic(path, req)
        if now - self.last_prune > 86400:
            self.last_prune = now
            tq.prune_history(self.qdir)

    def _discard(self, rel, req, err):
        """Delete a rejected file Sonarr/Radarr couldn't take (not theirs, or
        the request kept failing), with its cache entry, cache file and folder
        if left empty, then have Plex rescan."""
        import cache_forget
        from media_database import MediaDatabase
        path = tq.to_abs(rel, root=self.root)
        try:
            gone = cache_forget.discard(MediaDatabase(), path)
        except OSError as e:
            logging.warning(f"⊘ {rel}: could not delete ({e}); needs a look")
            return f"gave up: {err}; delete failed: {e}"
        self._remove(os.path.join(self.qdir, 'failed', f"{req['id']}.json"))
        try:
            import plex_notify
            plex_notify.notify_plex_library_update(path)
        except Exception as e:      # Plex finds it on its next scan anyway
            logging.info(f"Plex not told about {rel}: {e}")
        result = f"deleted ({len(gone)} file(s)); {err}"
        logging.info(f"🗑️ {rel}: {result} [{req.get('reason', '')}]")
        return result

    def finish_aborted(self, running_path, record, req, lock):
        jid, rel = record['id'], record['rel_path']
        action = req.get('action', 'requeue')
        req_path = os.path.join(self.qdir, 'takeover', f"{jid}.json")
        if action == 'handover' and req.get('requester') and req['requester'] != self.host:
            to = req['requester']
            handed = {k: v for k, v in record.items() if k not in ('pid', 'paused_since', 'local_temp')}
            handed.update(state='handed_over', handed_from=self.host, host=to, updated_at=time.time())
            handed.setdefault('history', []).append({'at': time.time(), 'host': self.host, 'event': f'handed to {to}'})
            tq.write_json_atomic(running_path, handed)
            os.rename(running_path, os.path.join(self.qdir, 'running', tq.running_name(to, jid)))
            lock.release()
            self._remove(req_path)
            logging.info(f"⇄ {rel}: handed over to {to}")
        elif action == 'cancel':
            self._remove(running_path)
            self._remove(self.probe_path(jid))
            lock.release()
            self._remove(req_path)
            logging.info(f"✖ {rel}: cancelled")
        else:
            tq.requeue(self.qdir, running_path, req.get('reason', 'requeued on request'), root=self.root,
                       local_temp_ok=True, count_attempt=False)
            lock.release()
            self._remove(req_path)
            logging.info(f"↺ {rel}: back in pending ({req.get('reason', 'requeued on request')})")

    def notify_plex(self):
        """media_update queued the finished file for Plex; Plex knows the media
        host's paths, so translate this host's root first."""
        files = self.mu.processed_files
        if self.root != self.plex_root:
            files[:] = [self.plex_root + f[len(self.root):] if f.startswith(self.root + os.sep) else f for f in files]
        if files:
            try:
                self.mu.batch_notify_plex()
            except Exception as e:
                logging.warning(f"Plex notification failed: {e}")
                files.clear()

    @staticmethod
    def _remove(path):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


class Heartbeat(threading.Thread):
    """Updates the running job file every HEARTBEAT seconds from its own thread,
    so an NFS write that freezes (hard mount, media rebooting) can't stall the
    conversion loop. stop() is called before the job file is moved; the lock
    keeps a write from recreating a file that was just renamed away."""

    def __init__(self, path, record, state):
        super().__init__(daemon=True)
        self.path, self.record, self.state = path, record, state
        self.mu = threading.Lock()
        self.done = threading.Event()

    def write_now(self):
        with self.mu:
            if self.done.is_set():
                return
            self.record.update(beat=int(self.record.get('beat', 0)) + 1, updated_at=time.time(),
                               state=self.state.get('state', 'running'),
                               paused_since=self.state.get('paused_since'))
            if self.state.get('local_temp'):
                self.record['local_temp'] = self.state['local_temp']
            if os.path.exists(self.path):
                try:
                    tq.write_json_atomic(self.path, self.record)
                except OSError as e:
                    logging.warning(f"Heartbeat write failed: {e}")

    def run(self):
        while not self.done.wait(HEARTBEAT):
            self.write_now()

    def stop(self):
        with self.mu:
            self.done.set()
        self.join(timeout=5)


# --------------------------------------------------------------------- CLI

def cmd_status(_args):
    qdir = tq.queue_dir()
    now = time.time()
    if not os.path.isdir(os.path.join(qdir, 'pending')):
        print(f"No queue at {qdir}. On a host where the media share is mounted elsewhere, set "
              f"TRANSCODE_MEDIA_ROOT in .env (mercury: TRANSCODE_MEDIA_ROOT=/FileServer/media).")
        return 1
    print(f"Queue: {qdir}")
    pend = [tq.read_json(p) or {} for _, p in tq.list_dir(qdir, 'pending')]
    print(f"\nPending: {len(pend)}")
    # the order the workers take them: imports, then repairs by tier
    order = lambda j: (is_low(j), job_tier(j) if is_low(j) else 0, j.get('created_at', 0))  # noqa: E731
    low = [j for j in pend if is_low(j)]
    if low:
        tiers = {}
        for j in low:
            tiers[job_tier(j)] = tiers.get(job_tier(j), 0) + 1
        names = {1: "won't play", 2: 'audio', 3: 'glitches', 4: 'other'}
        print(f"  imports {len(pend) - len(low)}; repairs by tier: "
              + ', '.join(f"{t} {names.get(t, '?')} {n}" for t, n in sorted(tiers.items())))
    for job in sorted(pend, key=order)[:25]:
        probe = tq.read_json(os.path.join(qdir, 'probe', f"{job.get('id')}.json")) or {}
        kind = 'dir' if job.get('kind') == 'dir' else ('heavy' if is_heavy(probe) else (
            '?' if not probe else ('copy' if is_copy(probe) else 'light')))
        wait = f", retry in {(job['not_before'] - now) / 60:.0f}m" if job.get('not_before', 0) > now else ''
        pri = f"t{job_tier(job)}" if is_low(job) else 'imp'
        print(f"  {job.get('id')}  {pri:3}  {kind:5}  {(now - job.get('created_at', now)) / 3600:5.1f}h  "
              f"try {int(job.get('attempts', 0)) + 1}{wait}  {job.get('rel_path')}")
    if len(pend) > 25:
        print(f"  ... and {len(pend) - 25} more")
    run = tq.list_dir(qdir, 'running')
    print(f"\nRunning: {len(run)}")
    for name, path in run:
        job = tq.read_json(path) or {}
        host, jid = tq.split_running_name(name)
        extra = ''
        if job.get('state') == 'paused' and job.get('paused_since'):
            extra = f" for {(now - job['paused_since']) / 60:.0f} min (that host's clock)"
        print(f"  {jid}  {host:8} {job.get('state', '?')}{extra}, beat {job.get('beat')}  {job.get('rel_path')}")
    for name, path in tq.list_dir(qdir, 'takeover'):
        req = tq.read_json(path) or {}
        print(f"  takeover request: {name[:-5]} {req.get('action')} by {req.get('requester')}")
    arr = [tq.read_json(p) or {} for _, p in tq.list_dir(qdir, 'arr')]
    rescans = [r for r in arr if r.get('kind') == 'rescan']
    arr = [r for r in arr if r.get('kind') != 'rescan']
    if rescans:
        print(f"\n*arr rescans after conversions: {len(rescans)} waiting"
              + (f" ({sum(1 for r in rescans if r.get('done_at'))} gave up)" if any(r.get('done_at') for r in rescans) else ''))
    if arr:
        waiting = [r for r in arr if not r.get('done_at')]
        print(f"\n*arr requests: {len(waiting)} waiting, {len(arr) - len(waiting)} done in the last week")
        for r in sorted(arr, key=lambda r: r.get('requested_at', 0))[-10:]:
            if r.get('done_at'):
                state = 'done' if r.get('ok') else 'GAVE UP'
                detail = r.get('result')
            else:
                state = f"waiting (try {int(r.get('attempts', 0)) + 1})"
                detail = r.get('last_error') or r.get('reason')
            print(f"  {r.get('id')}  {r.get('kind', '?'):13} {state}  {r.get('rel_path')}\n      {str(detail)[:200]}")
    failed = tq.list_dir(qdir, 'failed')
    print(f"\nFailed: {len(failed)}")
    for name, path in failed[-10:]:
        job = tq.read_json(path) or {}
        print(f"  {name[:-5]}  {job.get('rel_path')}\n      {str(job.get('error'))[:200]}")
    return 0


def _find_running(qdir, jid):
    for name, path in tq.list_dir(qdir, 'running'):
        if tq.split_running_name(name)[1] == jid:
            return path
    return None


def cmd_request(action):
    def run(args):
        qdir = tq.queue_dir()
        if not _find_running(qdir, args.id):
            if action == 'cancel' and os.path.exists(os.path.join(qdir, 'pending', f"{args.id}.json")):
                os.remove(os.path.join(qdir, 'pending', f"{args.id}.json"))
                print(f"Removed pending job {args.id}")
                return 0
            print(f"No running job {args.id}")
            return 1
        tq.write_json_atomic(os.path.join(qdir, 'takeover', f"{args.id}.json"),
                             {'action': action, 'requester': tq.hostname(), 'requested_at': time.time(),
                              'reason': f'{action} from command line'})
        print(f"Asked the worker to {action} {args.id}; it acts within one poll (~30 s)")
        return 0
    return run


def cmd_retry(args):
    qdir = tq.queue_dir()
    src = os.path.join(qdir, 'failed', f"{args.id}.json")
    job = tq.read_json(src)
    if not job:
        print(f"No failed job {args.id}")
        return 1
    for k in ('error', 'failed_at', 'failed_on', 'state', 'host', 'pid', 'beat', 'paused_since', 'local_temp',
              'rejected'):
        job.pop(k, None)
    job['attempts'] = 0
    tq.write_json_atomic(src, job)
    os.rename(src, os.path.join(qdir, 'pending', f"{args.id}.json"))
    print(f"Moved {args.id} back to pending")
    return 0


def cmd_reject(args):
    """Blocklist the release behind a failed job (e.g. one that failed before
    rejection existed). Queued for media's worker, which acts within a poll."""
    qdir = tq.queue_dir()
    job = tq.read_json(os.path.join(qdir, 'failed', f"{args.id}.json"))
    if not job:
        print(f"No failed job {args.id}")
        return 1
    reason = args.reason or f"rejected by hand ({str(job.get('error', ''))[:120]})"
    tq.request_arr(qdir, job, reason, 'unconvertible', delete=not args.keep_file)
    print(f"Asked for {job['rel_path']} to be blocklisted{'' if args.keep_file else ' and deleted'} "
          f"via its *arr app; media's worker acts within one poll")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    sub = parser.add_subparsers(dest='cmd')
    sub.add_parser('run')
    sub.add_parser('once')
    sub.add_parser('status')
    for name in ('cancel', 'requeue', 'retry'):
        p = sub.add_parser(name)
        p.add_argument('id')
    p = sub.add_parser('reject')
    p.add_argument('id')
    p.add_argument('--reason')
    p.add_argument('--keep-file', action='store_true', help="blocklist only; don't delete the file")
    args = parser.parse_args()
    cmd = args.cmd or 'run'
    if cmd == 'status':
        return cmd_status(args)
    if cmd in ('cancel', 'requeue'):
        return cmd_request(cmd)(args)
    if cmd == 'retry':
        return cmd_retry(args)
    if cmd == 'reject':
        return cmd_reject(args)
    worker = Worker()
    setup_logging(worker.host)
    if cmd == 'once':
        worker.install_signals()
        worker.startup()
        ran = worker.tick(once=True)
        logging.info("Ran one job" if ran else "No job to run")
        return 0
    worker.run_forever()
    return 0


if __name__ == '__main__':
    sys.exit(main())
