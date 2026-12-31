#!/usr/bin/env python3
"""
Library scan: find files in the library that break the house rules and,
on request, feed them to the transcode queue a few at a time.

The rules are the converter's own (media_database.needs_conversion): MP4,
H.264 8-bit SDR, AAC with the English 7.1/5.1/stereo tracks, English
subtitles only. Each file's probe is cached in its folder's
.mediabox_cache.json; files whose cache entry is missing or out of date are
probed again (ffprobe reads only the headers, so this is quick).

Usage:
  library_scan.py                      report what would be queued, and why
  library_scan.py --enqueue 5000       queue every file that needs work (up to 5000 waiting)
  library_scan.py --dirs /Storage/media/tv/Neagley --enqueue 8

Library jobs are queued with priority "low" and a repair tier (see
transcode_queue.REPAIR_TIERS): the workers take imports first, then repairs by
tier. A repair runs only on CPUs other programs leave free, pauses for Plex
viewers like any other job, and steps aside (back to waiting) when an import
has waited two minutes. Waiting jobs whose file is gone or already fine are
dropped on each run.
Files that are queued, running, failed, locked or changed in the last hour
are left alone. Files that can't be converted here (Dolby Vision profile 5,
no English audio) are queued too: the worker hands them to their *arr app,
which deletes the file, blocklists the release and searches again. Cron runs
`--enqueue 5000` nightly at 04:17 (mediabox.sh).
"""

import argparse
import collections
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import transcode_queue as tq  # noqa: E402
from ffmpeg_probe import broken_file_reason, unconvertible_reason  # noqa: E402
from media_database import MediaDatabase, VIDEO_EXTS  # noqa: E402

SOURCE = 'library-scan'
MIN_AGE = 3600          # leave files alone for an hour after they change
# Reasons that mean the cache must be refreshed, not that the file is wrong
STALE = {'no_fingerprint', 'no_cache', 'not_in_cache', 'cache_outdated'}
# Repair order: see transcode_queue.REPAIR_TIERS (the workers sort by it)
TIERS = tq.REPAIR_TIERS
tier = tq.repair_tier
MAX_WAITING = 5000      # sanity cap on library jobs in the queue


def library_dirs():
    """Movies first, then TV (the order files are queued in)."""
    root = tq.media_root()
    out = []
    for key, sub in (('MOVIEDIR', 'movies'), ('TVDIR', 'tv')):
        d = tq._env(key) or os.path.join(root, sub)
        if os.path.isdir(d):
            out.append(d)
    return out


def media_files(directory):
    for dirpath, dirnames, filenames in os.walk(directory):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        for name in sorted(filenames):
            low = name.lower()
            if name.startswith('.') or not low.endswith(VIDEO_EXTS):
                continue
            if '.tmp.' in low or low.endswith('.part'):
                continue
            yield os.path.join(dirpath, name)


def probe(path):
    import ffmpeg  # ffmpeg-python, as build_media_database uses
    return ffmpeg.probe(path)


def check(db, path):
    """(reasons, error) for one file; reasons is empty when it complies."""
    fp = db.get_file_fingerprint(path)
    if not fp:
        return None, 'cannot read file'
    needs, reasons = db.needs_conversion(fp)
    if needs and STALE.intersection(reasons):
        try:
            db.store_probe(fp, probe(path))
        except Exception as e:  # noqa: BLE001 - ffmpeg.Error and friends
            broken = broken_file_reason(getattr(e, 'stderr', None))
            if broken:
                return [f"unconvertible ({broken})"], None
            return None, f"probe failed: {str(e)[:120]}"
        needs, reasons = db.needs_conversion(fp)
    reasons = [r for r in reasons if r not in STALE]
    why_not = unconvertible_reason(db.get_cached_probe(fp), video_file=True)
    if not reasons and not why_not:
        return [], None
    if why_not:
        # Queued anyway: the worker rejects it and the *arr app deletes it,
        # blocklists the release and searches again (a file with no grab in the
        # app's history, e.g. a disc rip, is left alone)
        reasons = [f"unconvertible ({why_not})"]
    return reasons, None


def library_jobs_waiting(qdir):
    n = 0
    for state in ('pending', 'running'):
        for _, path in tq.list_dir(qdir, state):
            job = tq.read_json(path)
            if job and job.get('source') == SOURCE:
                n += 1
    return n


def prune(db, qdir):
    """Drop waiting library jobs whose file is gone or already fine (replaced
    by a new release, or fixed another way). Claimed first, so a worker can't
    be starting it at the same moment."""
    dropped = 0
    for name, path in tq.list_dir(qdir, 'pending'):
        job = tq.read_json(path)
        if not job or job.get('source') != SOURCE or job.get('kind', 'file') != 'file':
            continue
        src = tq.to_abs(job['rel_path'])
        if os.path.exists(src):
            reasons, error = check(db, src)
            if error or reasons:
                continue
        claimed = tq.claim(qdir, job['id'], SOURCE)
        if not claimed:
            continue
        for p in (claimed, os.path.join(qdir, 'probe', f"{job['id']}.json")):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
        dropped += 1
        print(f"dropped {job['rel_path']}: {'gone' if not os.path.exists(src) else 'already fine'}")
    return dropped


def leave_alone(path, qdir, index, now):
    rel = tq.to_rel(path)
    if rel is None:
        return 'outside the media root'
    if tq.is_busy(path, index=index):
        return 'queued or locked'
    if os.path.exists(os.path.join(qdir, 'failed', f"{tq.job_id(rel)}.json")):
        return 'failed before'
    try:
        if now - os.path.getmtime(path) < MIN_AGE:
            return 'changed in the last hour'
    except OSError:
        return 'gone'
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--dirs', nargs='+', help='folders to scan (default: movies, then tv)')
    ap.add_argument('--enqueue', type=int, metavar='N', default=0,
                    help='queue files until N library jobs are waiting (default: report only)')
    ap.add_argument('--list', action='store_true', help='print every file that needs work')
    args = ap.parse_args()

    qdir = tq.queue_dir()
    tq.ensure_dirs(qdir)
    db = MediaDatabase()
    now = time.time()
    pruned = prune(db, qdir) if args.enqueue else 0
    index = tq.QueueIndex(qdir)
    room = max(0, min(args.enqueue, MAX_WAITING) - library_jobs_waiting(qdir)) if args.enqueue else 0
    if args.enqueue and not room:
        print(f"{args.enqueue} library jobs already waiting; nothing to add")
        return 0

    counts = collections.Counter()
    reasons_seen = collections.Counter()
    skipped = collections.Counter()
    queued = []
    errors = []
    todo = []           # (tier, n, path, reasons)
    dirs = args.dirs or library_dirs()
    for path in (p for d in dirs for p in media_files(d)):
        counts['files'] += 1
        reasons, error = check(db, path)
        if error:
            errors.append((path, error))
            continue
        if not reasons:
            counts['ok'] += 1
            continue
        counts['needs work'] += 1
        reasons_seen.update(reasons)
        if args.list:
            print(f"  {tq.to_rel(path) or path}: {', '.join(reasons)}")
        if args.enqueue:
            todo.append((tier(reasons), len(todo), path, reasons))
    # Queue everything at once, most urgent first (the workers sort by tier
    # too; the order only matters when the cap is reached)
    for t, _, path, reasons in sorted(todo):
        if len(queued) >= room:
            break
        why = leave_alone(path, qdir, index, now)
        if why:
            skipped[why] += 1
            continue
        status, _ = tq.enqueue(tq.to_rel(path), media_type='video', source=SOURCE, qdir=qdir,
                               extra={'priority': 'low', 'tier': t, 'scan_reasons': reasons})
        if status == 'queued':
            queued.append(path)
            print(f"queued {tq.to_rel(path)} (tier {t}: {', '.join(reasons)})")

    if args.enqueue:
        print(f"queued {len(queued)} file(s); checked {counts['files']}; {counts['needs work']} need work"
              + (f"; dropped {pruned} waiting job(s) no longer needed" if pruned else '')
              + (f"; left alone: {dict(skipped)}" if skipped else ''))
    else:
        print(f"{counts['files']} files: {counts['ok']} fine, {counts['needs work']} need work, "
              f"{len(errors)} can't be checked or converted")
        for r, n in reasons_seen.most_common():
            print(f"  {n:6}  {r}")
    for path, error in errors[:20]:
        print(f"  ! {tq.to_rel(path) or path}: {error}")
    if len(errors) > 20:
        print(f"  ! ... and {len(errors) - 20} more")
    return 0


if __name__ == '__main__':
    sys.exit(main())
