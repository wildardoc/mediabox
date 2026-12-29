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
  library_scan.py --enqueue 20         keep up to 20 library jobs waiting
  library_scan.py --dirs /Storage/media/tv/Neagley --enqueue 8

Library jobs are queued with priority "low": the workers take them only when
no download is waiting, and pause for Plex viewers like any other job.
Files that are queued, running, failed, locked or changed in the last hour
are left alone. Files that can't be converted here (Dolby Vision profile 5,
no English audio) are queued too: the worker hands them to their *arr app,
which deletes the file, blocklists the release and searches again. Cron runs the --enqueue form every 10 minutes (mediabox.sh).
"""

import argparse
import collections
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import transcode_queue as tq  # noqa: E402
from ffmpeg_probe import unconvertible_reason  # noqa: E402
from media_database import MediaDatabase, VIDEO_EXTS  # noqa: E402

SOURCE = 'library-scan'
MIN_AGE = 3600          # leave files alone for an hour after they change
# Reasons that mean the cache must be refreshed, not that the file is wrong
STALE = {'no_fingerprint', 'no_cache', 'not_in_cache', 'cache_outdated'}
# Repair order (the user's priorities): files that won't play properly, then
# audio problems, then short picture glitches, then the rest
TIERS = [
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


def tier(reasons):
    """1-3 by TIERS, 4 for the rest."""
    for n, names in enumerate(TIERS, 1):
        for r in reasons:
            if r in names or (n == 1 and r.startswith('unconvertible') and 'English audio' not in r) \
                    or (n == 2 and r.startswith('unconvertible (no English audio')):
                return n
    return len(TIERS) + 1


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
            return None, f"probe failed: {str(e)[:120]}"
        needs, reasons = db.needs_conversion(fp)
    reasons = [r for r in reasons if r not in STALE]
    if not reasons:
        return [], None
    why_not = unconvertible_reason(db.get_cached_probe(fp))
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
    index = tq.QueueIndex(qdir)
    now = time.time()
    room = max(0, args.enqueue - library_jobs_waiting(qdir)) if args.enqueue else 0
    if args.enqueue and not room:
        print(f"{args.enqueue} library jobs already waiting; nothing to add")
        return 0

    counts = collections.Counter()
    reasons_seen = collections.Counter()
    skipped = collections.Counter()
    queued = []
    errors = []
    dirs = args.dirs or library_dirs()
    # Queuing: a round per tier (see TIERS); reporting: one pass
    rounds = list(range(1, len(TIERS) + 2)) if args.enqueue else [0]
    for this_tier in rounds:
        first_round = this_tier in (0, 1)
        for path in (p for d in dirs for p in media_files(d)):
            if len(queued) >= room > 0:
                break
            if first_round:
                counts['files'] += 1
            reasons, error = check(db, path)
            if error:
                if first_round:
                    errors.append((path, error))
                continue
            if not reasons:
                if first_round:
                    counts['ok'] += 1
                continue
            if args.enqueue and tier(reasons) != this_tier:
                continue
            counts['needs work'] += 1
            reasons_seen.update(reasons)
            if args.list:
                print(f"  {tq.to_rel(path) or path}: {', '.join(reasons)}")
            if not args.enqueue:
                continue
            why = leave_alone(path, qdir, index, now)
            if why:
                skipped[why] += 1
                continue
            status, _ = tq.enqueue(tq.to_rel(path), media_type='video', source=SOURCE,
                                   qdir=qdir, extra={'priority': 'low', 'scan_reasons': reasons})
            if status == 'queued':
                queued.append(path)
                print(f"queued {tq.to_rel(path)} ({', '.join(reasons)})")

    if args.enqueue:
        print(f"queued {len(queued)} file(s); checked {counts['files']}"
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
