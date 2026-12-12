#!/usr/bin/env python3
"""
Subtitle worker: makes Whisper subtitles (subtitle_whisper.py) for library
files, from a shared queue in <media root>/.subtitle-queue, worked by media
(CPU) and mercury (NVIDIA GPU) like the transcode queue.

  subtitle_worker.py run                 work the queue (the systemd service)
  subtitle_worker.py scan [--enqueue N]  report files to check, or queue up to N
  subtitle_worker.py status              what's queued, running, failed
  subtitle_worker.py file <path>         do one file now, in the foreground

Which files: every movie and episode not yet checked (or changed since), plus
files whose full subtitle was left to Bazarr and that are now older than
SUBTITLE_FULL_AFTER_DAYS. Newest files first, so a new download gets its
forced subtitles within the hour. Results are kept per folder in
.mediabox_subs.json, so a file is checked once.

Busy check (SUBTITLE_BUSY_GUARD, default on for CPU, off for GPU): like the
converter, it waits while Plex or Tunarr has viewers, and also while this
host's converter is running a job, pausing between pieces of work.

Slow network link: a host that sees the library over NFS/SMB (mercury) does
not read whole videos for their audio. A host with the library on local disk
(media) extracts each queued file's English audio track ahead of time into
.subtitle-queue/audio/<job id>.ogg (Opus, ~15 MB/hour; reading a file
locally is cheap on CPU but not on the disks, so it waits while Plex or Tunarr
has viewers) and the network
host takes those jobs first. Otherwise it reads the video itself (mercury is on
1 Gb/s now). SUBTITLE_WAIT_FOR_PREP=true makes it take only jobs whose audio
is ready, as long as a local host has prepared some in the last PREP_STALE
seconds (for a slow link).

Bazarr: after writing a subtitle the worker asks Bazarr to rescan that show
or movie from disk (one call per show, in the background), so it stops
looking for what Whisper made and can't replace it with a download before
its daily scan. Bazarr's key comes from bazarr/config/config.yaml, which
mercury sees at /FileServer/docker/mediabox.

Settings (environment or .env):
  SUBTITLE_DEVICE           cuda | cpu (default: cuda if an NVIDIA GPU works)
  SUBTITLE_THREADS          CPU threads (default 8)
  SUBTITLE_TRANSLATE_MODEL  default small on cuda, medium on cpu
  SUBTITLE_TRANSCRIBE_MODEL default small
  SUBTITLE_FULL_AFTER_DAYS  default 7
  SUBTITLE_BUSY_GUARD       true/false
  SUBTITLE_REMOTE_LIBRARY   true/false (default: whether the media folder is a network mount)
  BAZARR_URL                default http://media.lan:6767
  BAZARR_API_KEY            default: read from bazarr/config/config.yaml
  MEDIABOX_CONFIG_DIR       where the apps' config folders are (default: this checkout,
                            else /FileServer/docker/mediabox)
"""

import argparse
import json
import logging
import logging.handlers
import os
import re
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import env_config  # noqa: E402
import reload  # noqa: E402
env_config.load_env_file()
import transcode_queue as tq  # noqa: E402
import subtitle_whisper as sw  # noqa: E402

VIDEO_EXTS = ('.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.ts', '.m2ts', '.m4v', '.webm')
MARKER = '.mediabox_subs.json'
VERSION = 1
POLL = 30
STALE_AFTER = 1800         # a running job whose heartbeat stopped this long ago is requeued
MIN_AGE = 3600             # leave files alone for an hour after they change
PREP_AHEAD = 4             # audio files a local host keeps ready for the network host
PREP_STALE = 900           # no audio prepared for this long: the network host reads videos itself
NETWORK_FS = ('nfs', 'nfs4', 'cifs', 'smb3', 'smbfs', 'fuse.sshfs', '9p')


def setting(key, default):
    return os.environ.get(key) or env_config.get_env_value(key) or default


def subq():
    return os.path.join(tq.media_root(), '.subtitle-queue')


def full_after_days():
    return float(setting('SUBTITLE_FULL_AFTER_DAYS', '7'))


def truthy(v):
    return str(v).lower() in ('1', 'true', 'yes', 'on')


def is_network_path(path):
    """Whether path is on a network filesystem (longest matching mount)."""
    try:
        os.stat(path)                  # wakes an automount
        best, fstype = '', ''
        with open('/proc/mounts') as f:
            for line in f:
                parts = line.split()
                mnt = parts[1].replace('\\040', ' ')
                if (path == mnt or path.startswith(mnt.rstrip('/') + '/')) and len(mnt) >= len(best):
                    best, fstype = mnt, parts[2]
        return fstype in NETWORK_FS
    except OSError:
        return False


# ------------------------------------------------------------ Bazarr

MEDIABOX_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def bazarr_key():
    key = setting('BAZARR_API_KEY', '')
    if key:
        return key
    for d in (setting('MEDIABOX_CONFIG_DIR', ''), MEDIABOX_DIR, '/FileServer/docker/mediabox'):
        try:
            with open(os.path.join(d, 'bazarr', 'config', 'config.yaml')) as f:
                text = f.read()
        except OSError:
            continue
        m = re.search(r"^auth:\n(?:[ \t]+.*\n)*?[ \t]+apikey:[ \t]*['\"]?([0-9a-fA-F]+)", text, re.M)
        if m:
            return m.group(1)
    return ''


def bazarr_target(rel, series, movies):
    """('series', sonarrSeriesId) or ('movie', radarrId) for a library path like
    'tv/Show/Season 01/x.mkv', from Bazarr's /api/series and /api/movies lists."""
    path = '/' + rel
    for s in series:
        root = (s.get('path') or '').rstrip('/')
        if root and path.startswith(root + '/'):
            return 'series', s['sonarrSeriesId']
    folder = os.path.dirname(path)
    for m in movies:
        if m.get('path') and os.path.dirname(m['path']) == folder:
            return 'movie', m['radarrId']
    return None


class Bazarr:
    def __init__(self, key, url=None):
        self.key = key
        self.url = (url or setting('BAZARR_URL', 'http://media.lan:6767')).rstrip('/')
        self.lists = None
        self.lists_at = 0

    def call(self, method, path, data=None, timeout=60):
        import urllib.parse
        import urllib.request
        body = urllib.parse.urlencode(data).encode() if data else None
        req = urllib.request.Request(self.url + path, data=body, method=method,
                                     headers={'X-API-KEY': self.key})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def target(self, rel):
        if self.lists is None or time.time() - self.lists_at > 3600:
            self.lists = (self.call('GET', '/api/series?start=0&length=-1')['data'],
                          self.call('GET', '/api/movies?start=0&length=-1')['data'])
            self.lists_at = time.time()
        return bazarr_target(rel, *self.lists)

    def scan(self, kind, ident):
        if kind == 'series':
            self.call('PATCH', '/api/series', {'seriesid': ident, 'action': 'scan-disk'}, timeout=900)
        else:
            self.call('PATCH', '/api/movies', {'radarrid': ident, 'action': 'scan-disk'}, timeout=900)


# ------------------------------------------------------------ marker files

def load_marker(folder):
    try:
        with open(os.path.join(folder, MARKER)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_result(video, result):
    folder, name = os.path.split(video)
    data = load_marker(folder)
    st = os.stat(video)
    data[name] = dict(result, size=st.st_size, mtime=st.st_mtime, at=time.time(),
                      host=tq.hostname(), version=VERSION)
    tq.write_json_atomic(os.path.join(folder, MARKER), data)


def needs_check(video, marker, now):
    """Why this file should be (re)checked, or None."""
    entry = marker.get(os.path.basename(video))
    try:
        st = os.stat(video)
    except OSError:
        return None
    if now - st.st_mtime < MIN_AGE:
        return None
    if not entry or entry.get('size') != st.st_size or abs(entry.get('mtime', 0) - st.st_mtime) > 1:
        return 'new'
    if entry.get('full') == 'waiting' and (now - st.st_mtime) / 86400 >= full_after_days():
        return 'full due'
    return None


# ------------------------------------------------------------ scan

def library_files():
    root = tq.media_root()
    for key, sub in (('MOVIEDIR', 'movies'), ('TVDIR', 'tv')):
        d = tq._env(key) or os.path.join(root, sub)
        for dirpath, dirnames, filenames in os.walk(d):
            dirnames[:] = [x for x in dirnames if not x.startswith('.')]
            marker = None
            for n in filenames:
                low = n.lower()
                if n.startswith('.') or not low.endswith(VIDEO_EXTS) or '.tmp.' in low:
                    continue
                if marker is None:
                    marker = load_marker(dirpath)
                yield os.path.join(dirpath, n), marker


def cmd_scan(args):
    qdir = subq()
    tq.ensure_dirs(qdir)
    now = time.time()
    todo = []
    for path, marker in library_files():
        why = needs_check(path, marker, now)
        if why:
            todo.append((os.path.getmtime(path), path, why))
    todo.sort(reverse=True)                       # newest first
    if not args.enqueue:
        print(f"{len(todo)} file(s) to check "
              f"({sum(1 for t in todo if t[2] == 'new')} new, {sum(1 for t in todo if t[2] != 'new')} full due)")
        for _, p, why in todo[:20]:
            print(f"  {tq.to_rel(p)} ({why})")
        return 0
    # Retranslations wait for a medium-model host (media, which pauses while it
    # converts): they don't use up the room for new files, or they'd crowd out
    # the network host's work
    waiting = sum(1 for st in ('pending', 'running') for _, p in tq.list_dir(qdir, st)
                  if (tq.read_json(p) or {}).get('task') != 'retranslate')
    room = max(0, args.enqueue - waiting)
    failed = {n[:-5] for n, _ in tq.list_dir(qdir, 'failed')}
    converting = tq.QueueIndex()      # files waiting for conversion get their turn after it
    added = 0
    for _, path, why in todo:
        if added >= room:
            break
        rel = tq.to_rel(path)
        if not rel or tq.job_id(rel) in failed or tq.is_busy(path, index=converting):
            continue
        status, _ = tq.enqueue(rel, kind='subs', media_type='subs', source='subtitle-scan', qdir=qdir,
                               extra={'why': why})
        if status == 'queued':
            added += 1
            print(f"queued {rel} ({why})")
    print(f"queued {added}; {len(todo)} file(s) still to check")
    return 0


def cmd_status(args):
    qdir = subq()
    for state in ('running', 'pending', 'failed'):
        items = tq.list_dir(qdir, state)
        print(f"{state}: {len(items)}")
        for name, path in items[:15]:
            job = tq.read_json(path) or {}
            extra = job.get('error', '') if state == 'failed' else job.get('host', '')
            print(f"  {job.get('rel_path')} {extra}")
    return 0


# ------------------------------------------------------------ worker

class Worker:
    def __init__(self):
        self.host = tq.hostname()
        self.qdir = subq()
        tq.ensure_dirs(self.qdir)
        device = setting('SUBTITLE_DEVICE', '') or self.detect_device()
        self.models = sw.Models(device=device, threads=int(setting('SUBTITLE_THREADS', '8')),
                                translate=setting('SUBTITLE_TRANSLATE_MODEL', None),
                                transcribe=setting('SUBTITLE_TRANSCRIBE_MODEL', None))
        guard = setting('SUBTITLE_BUSY_GUARD', 'true' if device == 'cpu' else 'false').lower()
        self.guard = truthy(guard)
        remote = setting('SUBTITLE_REMOTE_LIBRARY', '')
        self.remote = truthy(remote) if remote else is_network_path(tq.media_root())
        self.adir = os.path.join(self.qdir, 'audio')
        os.makedirs(self.adir, exist_ok=True)
        self.stop = False
        # New code is loaded between jobs when asked (systemctl reload). See reload.py.
        self.wait_for_prep = truthy(setting('SUBTITLE_WAIT_FOR_PREP', 'false'))
        self.reloader = reload.Reloader(auto_pull=reload.wants_pull(setting('WORKER_AUTO_PULL', '')))
        self.threads = []
        self.current = None
        key = bazarr_key()
        self.bazarr = Bazarr(key) if key else None
        self.bazarr_todo = set()
        self.bazarr_lock = threading.Lock()
        logging.info(f"Subtitle worker {self.host}: device={device} models={self.models.names} "
                     f"busy_guard={self.guard} library={'network' if self.remote else 'local'} queue={self.qdir}")

    @staticmethod
    def detect_device():
        try:
            import ctranslate2
            return 'cuda' if ctranslate2.get_cuda_device_count() > 0 else 'cpu'
        except Exception:  # noqa: BLE001
            return 'cpu'

    # ---- busy check (media)
    def busy_reasons(self):
        if not self.guard:
            return []
        reasons = []
        try:
            import busy_guard
            reasons += busy_guard.busy_reasons()
        except Exception as e:  # noqa: BLE001 - can't tell: assume busy
            reasons.append(f"busy check failed: {e}")
        tqdir = tq.queue_dir()
        if any(tq.split_running_name(n)[0] == self.host for n, _ in tq.list_dir(tqdir, 'running')):
            reasons.append('a conversion is running here')
        return reasons

    def wait_if_busy(self):
        if self.stop:
            raise KeyboardInterrupt
        reasons = self.busy_reasons()
        if not reasons:
            return
        logging.info(f"⏸️  Paused: {', '.join(reasons)}")
        started = time.time()
        while reasons and not self.stop:
            self.beat(state='paused')
            time.sleep(POLL)
            reasons = self.busy_reasons()
        if self.stop:
            raise KeyboardInterrupt
        logging.info(f"▶️  Resumed after {(time.time() - started) / 60:.0f} min")

    # ---- queue
    def beat(self, state='running'):
        if self.current:
            job = tq.read_json(self.current) or {}
            job.update(beat=time.time(), state=state, host=self.host)
            try:
                tq.write_json_atomic(self.current, job)
            except OSError:
                pass

    def requeue_mine(self):
        for name, path in tq.list_dir(self.qdir, 'running'):
            if tq.split_running_name(name)[0] == self.host:
                tq.requeue(self.qdir, path, 'worker restarted', count_attempt=False)
                logging.info(f"Requeued my leftover {name}")

    def requeue_stale(self):
        now = time.time()
        for name, path in tq.list_dir(self.qdir, 'running'):
            job = tq.read_json(path) or {}
            if tq.split_running_name(name)[0] != self.host and now - job.get('beat', now) > STALE_AFTER:
                tq.requeue(self.qdir, path, f"no heartbeat from {job.get('host')}")
                logging.warning(f"Requeued stale job {job.get('rel_path')} from {job.get('host')}")

    # ---- audio prepared on a local host for the network host
    def audio_file(self, jid):
        return os.path.join(self.adir, f"{jid}.ogg")

    def no_audio_mark(self, jid):
        return os.path.join(self.adir, f"{jid}.none")

    def audio_ready(self, jid):
        return os.path.exists(self.audio_file(jid)) or os.path.exists(self.no_audio_mark(jid))

    def prep_alive(self):
        """Whether a local host has been preparing audio lately."""
        now = time.time()
        for n in os.listdir(self.adir):
            if n.startswith('.prep-'):
                try:
                    if now - os.path.getmtime(os.path.join(self.adir, n)) < PREP_STALE:
                        return True
                except OSError:
                    pass
        return False

    def drop_audio(self, jid):
        for p in (self.audio_file(jid), self.no_audio_mark(jid)):
            try:
                os.remove(p)
            except OSError:
                pass

    def pending(self):
        jobs = [j for _, p in tq.list_dir(self.qdir, 'pending') if (j := tq.read_json(p)) and j.get('id')]
        jobs.sort(key=lambda j: (j.get('task') != 'retranslate', j.get('created_at', 0)))
        return jobs

    def prep_once(self):
        with open(os.path.join(self.adir, f".prep-{self.host}"), 'w') as f:
            f.write(str(time.time()))
        pending = [j for j in self.pending() if j.get('task') != 'retranslate']
        live = {j['id'] for j in pending}
        live |= {tq.split_running_name(n)[1] for n, _ in tq.list_dir(self.qdir, 'running')}
        for n in os.listdir(self.adir):
            p = os.path.join(self.adir, n)
            if not n.startswith('.') and n.split('.', 1)[0] not in live:
                try:
                    if time.time() - os.path.getmtime(p) > 600:
                        os.remove(p)
                except OSError:
                    pass
        ready = 0
        for job in pending:
            if self.stop or ready >= PREP_AHEAD:
                return
            jid = job['id']
            if os.path.exists(self.audio_file(jid)):
                ready += 1
                continue
            if os.path.exists(self.no_audio_mark(jid)):
                continue
            video = tq.to_abs(job['rel_path'])
            if not os.path.exists(video):
                continue
            t0 = time.time()
            try:
                if sw.needs_audio(video, full_after_days()):
                    sw.prepare_audio(video, self.audio_file(jid))
                    ready += 1
                    logging.info(f"🎧 audio ready for {job['rel_path']} "
                                 f"({os.path.getsize(self.audio_file(jid)) / 1e6:.0f} MB, {time.time() - t0:.0f}s)")
                    continue
            except Exception as e:  # noqa: BLE001 - the worker will hit (and report) it itself
                if self.stop:
                    return                      # cut off by a restart: try again next time
                logging.warning(f"Audio prep failed for {job['rel_path']}: {e}")
            open(self.no_audio_mark(jid), 'w').close()

    def viewers(self):
        """Plex/Tunarr viewers (audio prep reads whole files: it waits for them
        too, even though it doesn't wait for this host's conversions)."""
        try:
            import busy_guard
            return busy_guard.busy_reasons()
        except Exception as e:  # noqa: BLE001 - can't tell: assume busy
            return [f"busy check failed: {e}"]

    def prep_loop(self):
        while not self.stop:
            try:
                if self.viewers():
                    # keep the heartbeat so the network host waits rather than
                    # reading whole videos itself
                    with open(os.path.join(self.adir, f".prep-{self.host}"), 'w') as f:
                        f.write(str(time.time()))
                else:
                    self.prep_once()
            except Exception:  # noqa: BLE001
                logging.exception("Audio prep")
            time.sleep(POLL)

    def next_job(self):
        jobs = []
        wait_for_audio = self.remote and self.wait_for_prep and self.prep_alive()
        for job in self.pending():
            if job.get('not_before', 0) <= time.time():
                if job.get('task') == 'retranslate' and not self.good_translator():
                    continue
                if wait_for_audio and job.get('task') != 'retranslate' and not self.audio_ready(job['id']):
                    continue
                jobs.append(job)
        if self.remote:
            # prepared audio first: it saves reading the video over the network
            jobs.sort(key=lambda j: not self.audio_ready(j['id']))
        for job in jobs:
            running = tq.claim(self.qdir, job['id'], self.host)
            if running:
                return running, job
        return None, None

    def finish(self, running, job, error=None):
        jid = job['id']
        self.drop_audio(jid)
        if error:
            job.update(state='failed', error=error[:300], failed_at=time.time(), host=self.host)
            tq.write_json_atomic(running, job)
            os.rename(running, os.path.join(self.qdir, 'failed', f"{jid}.json"))
        else:
            os.remove(running)

    def good_translator(self):
        return self.models.names['translate'] in sw.GOOD_TRANSLATORS

    def do_retranslate(self, video, job):
        logging.info(f"🗨️  {job['rel_path']}: better translation of {len(job['foreign'])} foreign stretch(es)")
        n = sw.retranslate(video, self.models, job['foreign'], wait_if_busy=self.wait_if_busy, log=logging.info)
        folder, name = os.path.split(video)
        data = load_marker(folder)
        if name in data:
            data[name].update(forced=f"made: {n} lines", forced_model=self.models.names['translate'])
            tq.write_json_atomic(os.path.join(folder, MARKER), data)
        self.notify(video)

    def notify(self, video):
        rel = tq.to_rel(video)
        if rel:
            with self.bazarr_lock:
                self.bazarr_todo.add(rel)
        try:
            import plex_notify
            # "/tv/Show/..." maps to Plex's /data/tv/... on both hosts
            # (mercury's /FileServer/media path means nothing to Plex)
            rel = tq.to_rel(video)
            plex_notify.notify_plex_library_update('/' + rel if rel else video)
        except Exception as e:  # noqa: BLE001
            logging.warning(f"Plex notify failed: {e}")

    def do_file(self, video, jid=None):
        logging.info(f"🗨️  {tq.to_rel(video) or video}")
        audio = self.audio_file(jid) if jid else None
        result = sw.process(video, self.models, full_after_days=full_after_days(),
                            wait_if_busy=self.wait_if_busy, log=logging.info,
                            audio_file=audio if audio and os.path.exists(audio) else None)
        foreign = result.pop('foreign', None)
        save_result(video, result)
        if foreign and not self.good_translator():
            # This host's translation model is the small one (mercury's 4 GB
            # card); a host with medium redoes just these stretches
            rel = tq.to_rel(video)
            jid_rel = rel + '#translate'
            tq.enqueue(jid_rel, kind='subs', media_type='subs', source='retranslate', qdir=self.qdir,
                       extra={'task': 'retranslate', 'video': rel, 'foreign': foreign})
            logging.info(f"  queued a better translation ({len(foreign)} stretches) for a medium-model host")
        if any(str(result.get(k, '')).startswith('made') for k in ('forced', 'full')) \
                or result.get('fixed_mislabeled'):
            self.notify(video)
        return result

    def bazarr_once(self, bazarr):
        """Ask Bazarr to rescan what this worker wrote subtitles for (one call
        per show). Rescans that fail (Bazarr down) are tried again next round."""
        with self.bazarr_lock:
            rels, self.bazarr_todo = self.bazarr_todo, set()
        todo = {}
        for rel in sorted(rels):
            try:
                todo.setdefault(bazarr.target(rel), []).append(rel)
            except Exception as e:  # noqa: BLE001 - Bazarr down: try again later
                logging.warning(f"Bazarr not reachable: {e}")
                with self.bazarr_lock:
                    self.bazarr_todo |= rels
                return
        for t, items in todo.items():
            if not t:
                logging.info(f"Bazarr doesn't know {items[0]}; skipped")
                continue
            try:
                bazarr.scan(*t)
                logging.info(f"🔎 Bazarr rescanned {items[0].split('/')[1]} ({t[0]} {t[1]})")
            except Exception as e:  # noqa: BLE001
                logging.warning(f"Bazarr rescan of {items[0].split('/')[1]} failed: {e}")
                with self.bazarr_lock:
                    self.bazarr_todo |= set(items)

    def bazarr_loop(self):
        if not self.bazarr:
            logging.info("No Bazarr API key found: Bazarr will find new subtitles in its daily scan")
            return
        while not self.stop:
            try:
                self.bazarr_once(self.bazarr)
            except Exception:  # noqa: BLE001
                logging.exception("Bazarr rescans")
            time.sleep(30)

    def heartbeat_loop(self):
        while not self.stop:
            self.beat(state='running')
            time.sleep(60)

    def start_threads(self):
        self.threads = [threading.Thread(target=self.heartbeat_loop, daemon=True)]
        if not self.remote:
            self.threads.append(threading.Thread(target=self.prep_loop, daemon=True))
        self.threads.append(threading.Thread(target=self.bazarr_loop, daemon=True))
        for t in self.threads:
            t.start()

    def reload_now(self, why):
        """Between jobs: let audio prep finish the file it's on, send Bazarr
        what's waiting, then load the new code (returns only if it doesn't compile)."""
        logging.info(f"♻ {why}: finishing audio prep and Bazarr notices first")
        self.stop = True
        for t in self.threads:
            t.join(timeout=900)
        if self.bazarr:
            try:
                self.bazarr_once(self.bazarr)
            except Exception:  # noqa: BLE001
                logging.exception("Bazarr rescans before reload")
        self.reloader.reload(why)
        self.stop = False                     # didn't compile: carry on as before
        self.start_threads()

    def run(self):
        self.requeue_mine()
        self.start_threads()
        last_stale = 0
        while not self.stop:
            why = self.reloader.due()
            if why:
                self.reload_now(why)
                continue
            if time.time() - last_stale > 300:
                self.requeue_stale()
                last_stale = time.time()
            if self.busy_reasons():
                time.sleep(POLL)
                continue
            running, job = self.next_job()
            if not running:
                time.sleep(POLL)
                continue
            self.current = running
            video = tq.to_abs(job.get('video') or job['rel_path'])
            try:
                if not os.path.exists(video):
                    self.finish(running, job)          # gone (converted, renamed): nothing to do
                elif job.get('task') == 'retranslate':
                    self.do_retranslate(video, job)
                    self.finish(running, job)
                else:
                    self.do_file(video, job['id'])
                    self.finish(running, job)
            except KeyboardInterrupt:
                tq.requeue(self.qdir, running, 'worker stopped', count_attempt=False)
                logging.info("Stopped; job handed back")
            except Exception as e:  # noqa: BLE001
                if self.stop:
                    # systemd stops our ffmpeg along with us: not the file's fault
                    tq.requeue(self.qdir, running, 'worker stopped', count_attempt=False)
                    logging.info("Stopped; job handed back")
                    continue
                logging.exception(f"✘ {job['rel_path']}")
                job['attempts'] = int(job.get('attempts', 0)) + 1
                if job['attempts'] >= 2:
                    self.finish(running, job, error=str(e))
                else:
                    tq.write_json_atomic(running, job)
                    tq.requeue(self.qdir, running, str(e)[:200], count_attempt=False,
                               not_before=time.time() + 3600)
            finally:
                self.current = None


def setup_logging():
    logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
    os.makedirs(logdir, exist_ok=True)
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    fh = logging.handlers.RotatingFileHandler(os.path.join(logdir, f"subtitle-worker-{tq.hostname()}.log"),
                                              maxBytes=10 * 1024 * 1024, backupCount=5)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers = [fh, sh]


def main():
    ap = argparse.ArgumentParser(description='Whisper subtitle worker')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('run')
    s = sub.add_parser('scan')
    s.add_argument('--enqueue', type=int, default=0)
    sub.add_parser('status')
    f = sub.add_parser('file')
    f.add_argument('path')
    args = ap.parse_args()
    if args.cmd == 'scan':
        return cmd_scan(args)
    if args.cmd == 'status':
        return cmd_status(args)
    setup_logging()
    w = Worker()

    def stop(*_):
        w.stop = True
        if w.current is None and args.cmd == 'run':
            raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, w.reloader.request)   # systemctl reload: after the current job
    if args.cmd == 'file':
        print(json.dumps(w.do_file(os.path.abspath(args.path)), indent=1))
        if w.bazarr:
            w.bazarr_once(w.bazarr)
        return 0
    w.run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
