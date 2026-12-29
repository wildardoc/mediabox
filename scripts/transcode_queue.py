#!/usr/bin/env python3
"""
Shared transcode queue on the media share (see TRANSCODE_QUEUE_PLAN.md).

Layout under <media root>/.transcode-queue/:
  pending/<id>.json          waiting jobs
  running/<host>__<id>.json  claimed by <host> (claim = atomic rename)
  takeover/<id>.json         a request for the running worker to give the job up
  failed/<id>.json           jobs that errored (with the error)
  probe/<id>.json            cached resolution/HDR for a pending job
  arr/<id>.json              a request for media's worker to blocklist the
                             release behind a file in Sonarr/Radarr/Lidarr
  history/<id>.json          when each file was last converted (loop detection)

Paths inside jobs are relative to the media root (e.g. "tv/Show/x.mkv"), so
each host maps them to its own root (/Storage/media on media,
/FileServer/media on mercury).

Standard library only: import.sh runs the "enqueue" command inside the *arr
containers, which have python3 but not the host's venv.

Settings (environment or .env):
  TRANSCODE_MEDIA_ROOT   media root on this host (default: common parent of
                         TVDIR/MOVIEDIR/MUSICDIR, else /Storage/media)
  TRANSCODE_QUEUE_DIR    queue location (default: <media root>/.transcode-queue)

Command line (used by import.sh):
  transcode_queue.py enqueue --path /tv/Show/x.mkv --type video --force-stereo --source sonarr
"""

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import time
import uuid

STATES = ('pending', 'running', 'takeover', 'failed', 'probe', 'arr', 'history')
ACTIVE_STATES = ('pending', 'running', 'takeover')
MAX_ATTEMPTS = 3
LOOP_LIMIT = 3          # conversions of the same file ...
LOOP_WINDOW = 7 * 86400  # ... within this long = the *arr app keeps re-importing it
LOCK_SUFFIXES = ('.lock', '.mediabox.lock')
TEMP_EXTS = ('.mp4', '.mp3')


# ---------------------------------------------------------------- locations

def _env(key, default=None):
    value = os.environ.get(key)
    if value:
        return value
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env')
    try:
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line.startswith(f'{key}='):
                    value = line.split('=', 1)[1].strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                        return value[1:-1]
                    return re.split(r'\s+#', value, maxsplit=1)[0].strip()   # drop "  # comment"
    except OSError:
        pass
    return default


def media_root():
    root = _env('TRANSCODE_MEDIA_ROOT')
    if root:
        return os.path.normpath(root)
    libs = [_env(k) for k in ('TVDIR', 'MOVIEDIR', 'MUSICDIR')]
    libs = [p for p in libs if p]
    if len(libs) > 1:
        return os.path.normpath(os.path.commonpath(libs))
    return '/Storage/media'


def queue_dir(root=None):
    return os.path.normpath(_env('TRANSCODE_QUEUE_DIR') or os.path.join(root or media_root(), '.transcode-queue'))


def ensure_dirs(qdir):
    for state in STATES:
        os.makedirs(os.path.join(qdir, state), exist_ok=True)


def hostname():
    return socket.gethostname().split('.')[0]


# ------------------------------------------------------------------- paths

def to_rel(path, root=None):
    """Path relative to the media root, or None if it isn't under it."""
    root = root or media_root()
    try:
        rel = os.path.relpath(os.path.abspath(path), root)
    except ValueError:
        return None
    if rel == '.' or rel.startswith('..'):
        return None
    return rel.replace(os.sep, '/')


def to_abs(rel, root=None):
    return os.path.join(root or media_root(), *rel.split('/'))


def stem_key(rel):
    """Directory + stem, ignoring extension and a trailing ".tmp", so x.mkv,
    x.mp4 and x.tmp.mp4 all map to the same key."""
    head, name = os.path.split(rel)
    stem = os.path.splitext(name)[0]
    if stem.endswith('.tmp'):
        stem = stem[:-4]
    return f"{head}/{stem}" if head else stem


def job_id(rel):
    return hashlib.sha1(rel.encode('utf-8')).hexdigest()[:16]


# --------------------------------------------------------------------- I/O

def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json_atomic(path, data):
    """Write via a temp file in the same directory, then os.replace()."""
    directory, name = os.path.split(path)
    tmp = os.path.join(directory, f".{name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def list_dir(qdir, state):
    """[(filename, full path)] of job files in a state dir, skipping temp/hidden files."""
    d = os.path.join(qdir, state)
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return []
    return [(n, os.path.join(d, n)) for n in names if n.endswith('.json') and not n.startswith('.')]


def running_name(host, jid):
    return f"{host}__{jid}.json"


def split_running_name(name):
    """'media__abc.json' -> ('media', 'abc')"""
    base = name[:-5] if name.endswith('.json') else name
    host, _, jid = base.rpartition('__')
    return host, jid


# ----------------------------------------------------------------- enqueue

def find_job(qdir, jid):
    """(state, path) of an active job with this id, or (None, None)."""
    p = os.path.join(qdir, 'pending', f"{jid}.json")
    if os.path.exists(p):
        return 'pending', p
    for name, path in list_dir(qdir, 'running'):
        if split_running_name(name)[1] == jid:
            return 'running', path
    return None, None


def enqueue(rel, kind='file', media_type='both', force_stereo=False, downgrade_resolution=False,
            source='manual', qdir=None, extra=None):
    """Add a job. Returns (status, path): status is 'queued' or 'duplicate'."""
    qdir = qdir or queue_dir()
    ensure_dirs(qdir)
    jid = job_id(rel)
    state, path = find_job(qdir, jid)
    if state:
        return 'duplicate', path
    job = {
        'id': jid, 'rel_path': rel, 'kind': kind, 'media_type': media_type,
        'force_stereo': bool(force_stereo), 'downgrade_resolution': bool(downgrade_resolution),
        'source': source, 'created_at': time.time(), 'attempts': 0,
        'enqueued_by': hostname(),
    }
    if extra:
        job.update(extra)
    final = os.path.join(qdir, 'pending', f"{jid}.json")
    tmp = os.path.join(qdir, 'pending', f".{jid}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, 'w') as f:
        json.dump(job, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    try:
        # link() fails if the target exists, so a concurrent enqueue can't be clobbered
        os.link(tmp, final)
        status = 'queued'
    except FileExistsError:
        status = 'duplicate'
    finally:
        os.unlink(tmp)
    return status, final


# Library-scan repair order (the user's priorities, library_scan.py; the
# workers take low-priority jobs by this tier): files that won't play properly, then
# audio problems, then short picture glitches, then the rest
REPAIR_TIERS = [
    # 1. won't play properly
    {'not_h264_codec', 'not_mp4_container', 'not_aac_codec', 'audio_not_aac', 'hdr_needs_tonemapping'},
    # 2. audio: no English (the worker listens, then retags it or has the *arr
    #    app fetch another release), a wrong or missing language tag, no
    #    dialogue stereo, commentary
    {'no_english_audio', 'audio_not_english_tagged', 'missing_stereo_track', 'commentary_audio'},
    # 3. short glitches: 10-bit H.264 (High 10) is passed on by Tunarr as is,
    #    and TV decoders show grey blocks and odd colours for a few seconds
    {'10bit_needs_conversion'},
]


def repair_tier(reasons):
    """1-3 by REPAIR_TIERS, 4 for the rest."""
    for n, names in enumerate(REPAIR_TIERS, 1):
        for r in reasons:
            if r in names or (n == 1 and r.startswith('unconvertible') and 'English audio' not in r) \
                    or (n == 2 and r.startswith('unconvertible (no English audio')):
                return n
    return len(REPAIR_TIERS) + 1


def job_tier(job):
    """A low-priority job's repair tier: stored, else worked out from its scan reasons."""
    try:
        if job.get('tier'):
            return int(job['tier'])
    except (TypeError, ValueError):
        pass
    return repair_tier(job.get('scan_reasons') or [])


# ------------------------------------------------------------- claim/requeue

def claim(qdir, jid, host):
    """Atomically move pending/<id>.json to running/<host>__<id>.json.
    Returns the running path, or None if another worker got it first."""
    src = os.path.join(qdir, 'pending', f"{jid}.json")
    dst = os.path.join(qdir, 'running', running_name(host, jid))
    try:
        os.rename(src, dst)
        return dst
    except FileNotFoundError:
        # NFS can report ENOENT for a rename that succeeded on a retransmit
        return dst if os.path.exists(dst) else None


def lock_paths(abs_path):
    return [abs_path + s for s in LOCK_SUFFIXES]


def remove_lock_if_owned_by(abs_path, host):
    """Remove the source's lock file only if the lock names `host`."""
    removed = False
    for lp in lock_paths(abs_path):
        data = read_json(lp)
        if data and str(data.get('hostname', '')).split('.')[0] == host:
            try:
                os.remove(lp)
                removed = True
            except FileNotFoundError:
                pass
    return removed


def share_temp_paths(abs_path):
    """x.tmp.mp4 / x.tmp.mp3 next to the source (where media_update writes on local disk)."""
    base = os.path.splitext(abs_path)[0]
    return [f"{base}.tmp{ext}" for ext in TEMP_EXTS]


def requeue(qdir, running_path, reason, root=None, local_temp_ok=False, max_attempts=MAX_ATTEMPTS,
            count_attempt=True, cleanup=True, not_before=None):
    """Put a dead or interrupted running job back in pending/ (or failed/ after
    max_attempts). The first rename is the commit point: if two workers race,
    only one wins and the loser returns None.

    local_temp_ok: also delete the job's local temp file (only the host that ran
    it can see it, so only that host passes True).
    count_attempt: False for hand-backs that aren't the job's fault (stop, lock busy).
    cleanup: False leaves temp files and locks alone (e.g. the source is locked
    by another process whose temp file must survive).
    not_before: don't pick the job again before this time.
    """
    name = os.path.basename(running_path)
    host, jid = split_running_name(name)
    staging = os.path.join(qdir, 'pending', f".requeue-{uuid.uuid4().hex[:8]}-{jid}.json")
    try:
        os.rename(running_path, staging)
    except FileNotFoundError:
        return None
    job = read_json(staging) or {'id': jid}
    rel = job.get('rel_path')
    if cleanup and rel and job.get('kind', 'file') == 'file':
        abs_path = to_abs(rel, root)
        for tmp in share_temp_paths(abs_path):
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass
        if local_temp_ok and job.get('local_temp'):
            try:
                os.remove(job['local_temp'])
            except (FileNotFoundError, PermissionError):
                pass
        remove_lock_if_owned_by(abs_path, host)
    if count_attempt:
        job['attempts'] = int(job.get('attempts', 0)) + 1
    job.setdefault('history', []).append({'at': time.time(), 'host': host, 'event': 'requeued', 'reason': reason})
    for k in ('host', 'pid', 'state', 'paused_since', 'beat', 'local_temp', 'started_at', 'handed_to',
              'handed_from', 'updated_at', 'not_before'):
        job.pop(k, None)
    if not_before:
        job['not_before'] = not_before
    target_state = 'failed' if job['attempts'] >= max_attempts else 'pending'
    if target_state == 'failed':
        job['error'] = f"gave up after {job['attempts']} attempts (last: {reason})"
    write_json_atomic(staging, job)
    final = os.path.join(qdir, target_state, f"{jid}.json")
    os.rename(staging, final)
    return target_state, final


def finish_staging_leftovers(qdir, older_than=600):
    """Complete requeues interrupted between their two renames."""
    d = os.path.join(qdir, 'pending')
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return
    for n in names:
        if n.startswith('.requeue-') and n.endswith('.json'):
            p = os.path.join(d, n)
            try:
                if time.time() - os.path.getmtime(p) > older_than:
                    jid = n[:-5].split('-', 2)[2]
                    os.rename(p, os.path.join(d, f"{jid}.json"))
            except (OSError, IndexError):
                pass


# ------------------------------------------------- *arr requests and loops

def request_arr(qdir, job, reason, kind, delete=False, search=False):
    """Ask the worker on a host with the *arr apps (media) to blocklist the
    release that imported this job's file. kind: 'unconvertible' or 'loop'."""
    ensure_dirs(qdir)
    req = {'id': job['id'], 'rel_path': job['rel_path'], 'source': job.get('source'), 'kind': kind,
           'reason': reason, 'delete': bool(delete), 'search': bool(search),
           'requested_by': hostname(), 'requested_at': time.time(), 'attempts': 0}
    path = os.path.join(qdir, 'arr', f"{job['id']}.json")
    write_json_atomic(path, req)
    return path


def request_arr_rescan(qdir, job):
    """Ask media's worker to have the *arr app rescan the folder of a file the
    converter just replaced (see arr_client.rescan)."""
    ensure_dirs(qdir)
    req = {'id': job['id'], 'rel_path': job['rel_path'], 'kind': 'rescan',
           'requested_by': hostname(), 'requested_at': time.time(), 'attempts': 0}
    path = os.path.join(qdir, 'arr', f"{job['id']}.rescan.json")
    write_json_atomic(path, req)
    return path


def request_forget(qdir, rel):
    """Ask a worker to drop the media cache for a path deleted outside
    Sonarr/Radarr (Cleanup deleting through Plex), and remove the folder if
    that leaves it empty. rel: relative to the media root (file or folder)."""
    ensure_dirs(qdir)
    jid = job_id(rel)
    req = {'id': jid, 'rel_path': rel, 'kind': 'forget',
           'requested_by': hostname(), 'requested_at': time.time(), 'attempts': 0}
    path = os.path.join(qdir, 'arr', f"{jid}.forget.json")
    write_json_atomic(path, req)
    return path


def record_conversion(qdir, rel, now=None, limit=LOOP_LIMIT, window=LOOP_WINDOW):
    """Note that `rel` was just converted. Returns the number of conversions in
    the window when that reaches `limit` (and starts counting again), else 0.

    Converting the same path again means its source came back after we deleted
    it: an *arr app is re-importing it (e.g. Lidarr matching a release to the
    wrong album and grabbing it again from RSS every few minutes)."""
    now = now or time.time()
    path = os.path.join(qdir, 'history', f"{job_id(rel)}.json")
    data = read_json(path) or {}
    times = [t for t in data.get('converted', []) if now - t < window] + [now]
    hit = len(times) if len(times) >= limit else 0
    data.update(rel_path=rel, converted=[] if hit else times, last=now)
    if hit:
        data['loops_flagged'] = int(data.get('loops_flagged', 0)) + 1
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_json_atomic(path, data)
    return hit


def prune_history(qdir, window=LOOP_WINDOW, now=None):
    """Drop history files not touched within the window."""
    now = now or time.time()
    for name, path in list_dir(qdir, 'history'):
        data = read_json(path) or {}
        if now - float(data.get('last', 0)) > window:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


# ---------------------------------------------------------------- is_busy

class QueueIndex:
    """Snapshot of the active jobs, for checking many paths at once."""

    def __init__(self, qdir=None):
        qdir = qdir or queue_dir()
        self.stems = set()
        self.dirs = []
        for state in ACTIVE_STATES:
            for name, path in list_dir(qdir, state):
                job = read_json(path)
                if not job or not job.get('rel_path'):
                    continue
                if job.get('kind') == 'dir':
                    self.dirs.append(job['rel_path'].rstrip('/') + '/')
                else:
                    self.stems.add(stem_key(job['rel_path']))

    def has(self, rel):
        if stem_key(rel) in self.stems:
            return True
        return any(rel.startswith(d) for d in self.dirs)


def has_lock(path):
    """True if a lock exists for this file or any same-stem sibling
    (x.mkv.lock protects x.mp4 and x.tmp.mp4 too)."""
    directory, name = os.path.split(os.path.abspath(path))
    stem = os.path.splitext(name)[0]
    if stem.endswith('.tmp'):
        stem = stem[:-4]
    try:
        names = os.listdir(directory)
    except OSError:
        return False
    return any(n.startswith(stem + '.') and n.endswith(LOCK_SUFFIXES) for n in names)


def is_busy(path, index=None, root=None):
    """True if the file (or the other half of its source/mp4 pair) is locked or
    in the queue. Cleanup scripts must leave such files alone."""
    if has_lock(path):
        return True
    rel = to_rel(path, root)
    if rel is None:
        return False
    try:
        index = index or QueueIndex()
    except OSError:
        return True  # can't read the queue: be safe
    return index.has(rel)


# ---------------------------------------------------------------------- CLI

def _cli_enqueue(args):
    path = args.path.rstrip('/') if len(args.path) > 1 else args.path
    if args.container_root is not None:
        # Inside an *arr container: /tv/Show/x.mkv -> tv/Show/x.mkv
        rel = os.path.relpath(path, args.container_root or '/').replace(os.sep, '/')
        local_path = path
    else:
        rel = to_rel(path)
        local_path = path
    if not rel or rel.startswith('..'):
        print(f"ERROR: {path} is not under the media root", file=sys.stderr)
        return 2
    if not os.path.exists(local_path):
        print(f"ERROR: {local_path} does not exist", file=sys.stderr)
        return 2
    kind = 'dir' if os.path.isdir(local_path) else 'file'
    status, job_path = enqueue(rel, kind=kind, media_type=args.type, force_stereo=args.force_stereo,
                               downgrade_resolution=args.downgrade_resolution, source=args.source,
                               qdir=args.queue)
    print(f"{status}: {rel} -> {job_path}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Shared transcode queue")
    sub = parser.add_subparsers(dest='cmd', required=True)
    e = sub.add_parser('enqueue', help='Add a file or directory to the queue')
    e.add_argument('--path', required=True)
    e.add_argument('--type', choices=['video', 'audio', 'both'], default='both')
    e.add_argument('--force-stereo', action='store_true')
    e.add_argument('--downgrade-resolution', action='store_true')
    e.add_argument('--source', default='manual')
    e.add_argument('--queue', help='Queue directory (default: TRANSCODE_QUEUE_DIR or <media root>/.transcode-queue)')
    e.add_argument('--container-root', nargs='?', const='/', default=None,
                   help="Treat --path as a container path relative to this root (e.g. /tv/x.mkv -> tv/x.mkv)")
    b = sub.add_parser('busy', help='Is this file locked or queued? (exit 0 = busy)')
    b.add_argument('path')
    args = parser.parse_args()
    if args.cmd == 'enqueue':
        return _cli_enqueue(args)
    if args.cmd == 'busy':
        busy = is_busy(args.path)
        print('busy' if busy else 'free')
        return 0 if busy else 1
    return 2


if __name__ == '__main__':
    sys.exit(main())
