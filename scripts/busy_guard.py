#!/usr/bin/env python3
"""
Hold media conversions back while the server is busy serving viewers.

This server has no usable GPU, so a conversion competes with Plex and
Tunarr for CPU. run_guarded() runs the ffmpeg conversion and, every
POLL seconds, checks whether anyone is watching something that needs
transcoding. If so, the conversion is limited to the cores viewers don't
need (CPU affinity: CORES_PER_VIEWER logical CPUs are kept free for each
viewer, whole physical cores first), and frozen (SIGSTOP) only when fewer
than MIN_CORES would be left. It already runs at nice 19, so viewers win
any core they share. Tighter limits apply at once; looser ones (back to
all cores, or resuming) after QUIET seconds of calm. No work is lost.

"Busy" means any of:
  - a Plex video transcode on the main server (PLEX_URL)
  - a Plex video transcode on the antenna server (PLEX_ANTENNA_URL)
  - a Tunarr channel with a connected viewer (TUNARR_URL)
Direct play doesn't count (it uses almost no CPU). A service that can't
be reached counts as not busy, so an outage can't stall conversions.

Settings (.env): CONVERSION_BUSY_GUARD=false disables it;
CONVERSION_BUSY_MODE=pause freezes on any viewer (the old behaviour);
CONVERSION_CORES_PER_VIEWER (default 6), CONVERSION_MIN_CORES (default 4).

Background jobs (the library scan's repairs, priority "low") also give way
to everything else on the machine: each poll measures how many CPUs other
processes used (from /proc/stat, minus ffmpeg's own share) and lets the
repair have only what is left, less CONVERSION_SPARE_HEADROOM (default 2;
when others use no more than that, the machine counts as quiet: all CPUs).
With fewer than MIN_CORES left it is frozen until the machine calms down.
Imports and other normal jobs are never held back by load, only by viewers.
CONVERSION_LOAD_GUARD=false turns the load rule off.
"""

import json
import logging
import os
import signal
import subprocess
import tempfile
import time
import urllib.request

POLL = 30           # seconds between busy checks
QUIET = 120         # seconds of no activity before resuming
HTTP_TIMEOUT = 5

# Set by the transcode worker while it runs a library-scan (priority "low") job
background_job = False


def _get_json(url, token=None):
    headers = {'Accept': 'application/json'}
    if token:
        headers['X-Plex-Token'] = token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.load(resp)


def _plex_transcodes(base_url, token, label):
    """Names of sessions this Plex server is video-transcoding."""
    try:
        data = _get_json(f"{base_url.rstrip('/')}/status/sessions", token)
    except (OSError, ValueError) as e:
        logging.debug(f"Busy check: {label} unreachable ({e})")
        return []
    busy = []
    for m in data.get('MediaContainer', {}).get('Metadata', []):
        if m.get('TranscodeSession', {}).get('videoDecision') == 'transcode':
            title = m.get('grandparentTitle') or m.get('title', '?')
            busy.append(f"{label} transcoding {title} for {m.get('Player', {}).get('title', '?')}")
    return busy


def _tunarr_viewers(base_url):
    """Tunarr channels that currently have a connected viewer."""
    try:
        data = _get_json(f"{base_url.rstrip('/')}/api/sessions")
    except (OSError, ValueError) as e:
        logging.debug(f"Busy check: Tunarr unreachable ({e})")
        return []
    busy = []
    for channel_id, sessions in (data or {}).items():
        if any(s.get('numConnections', 0) > 0 for s in sessions or []):
            busy.append(f"Tunarr channel {channel_id[:8]} has a viewer")
    return busy


def busy_reasons():
    """Why the server is busy right now (empty list = not busy)."""
    ip = os.getenv('IP_ADDRESS', '127.0.0.1')
    token = os.getenv('PLEX_TOKEN', '')
    reasons = []
    reasons += _plex_transcodes(os.getenv('PLEX_URL', f'http://{ip}:32400'), token, 'Plex')
    antenna = os.getenv('PLEX_ANTENNA_URL') or f"http://{os.getenv('PLEX_ANTENNA_IP', ip)}:32400"
    reasons += _plex_transcodes(antenna, token, 'Plex antenna')
    reasons += _tunarr_viewers(os.getenv('TUNARR_URL', f'http://{ip}:8001'))
    return reasons


def cores_allowed(reasons, total=None):
    """Logical CPUs a conversion may use with these busy reasons: all of them
    when quiet, 0 (freeze) in pause mode or when too few would be left."""
    total = total or os.cpu_count() or 1
    if not reasons:
        return total
    if os.getenv('CONVERSION_BUSY_MODE', 'throttle').lower() == 'pause':
        return 0
    per = int(os.getenv('CONVERSION_CORES_PER_VIEWER', '6'))
    left = total - per * len(reasons)
    return left if left >= int(os.getenv('CONVERSION_MIN_CORES', '4')) else 0


def _cpu_ticks():
    """(busy, total) jiffies over all CPUs since boot."""
    with open('/proc/stat') as f:
        vals = [int(v) for v in f.readline().split()[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)     # idle + iowait
    total = sum(vals[:8])                                  # guest time is already in user
    return total - idle, total


def _proc_ticks(pid):
    """utime + stime jiffies of a process (all its threads), 0 if gone."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            fields = f.read().rsplit(')', 1)[1].split()
        return int(fields[11]) + int(fields[12])
    except (OSError, IndexError, ValueError):
        return 0


class CpuMeter:
    """CPUs' worth of work done by everything except `pid` between reads."""

    def __init__(self, pid=None):
        self.pid = pid
        self.last = None

    def others(self):
        """CPUs other processes used since the last call (None on the first)."""
        try:
            busy, total = _cpu_ticks()
        except (OSError, ValueError, IndexError):
            return None
        mine = _proc_ticks(self.pid) if self.pid else 0
        last, self.last = self.last, (busy, total, mine)
        if not last or total <= last[1]:
            return None
        ncpu = os.cpu_count() or 1
        used = (busy - last[0]) - max(0, mine - last[2])
        return max(0.0, used * ncpu / (total - last[1]))


def load_guard_enabled():
    return os.getenv('CONVERSION_LOAD_GUARD', 'true').lower() not in ('false', '0', 'no', 'off')


def spare_cores(others, total=None):
    """Logical CPUs a background job may use while other processes keep
    `others` CPUs busy: all of them when unknown, 0 (freeze) when too few."""
    total = total or os.cpu_count() or 1
    headroom = int(os.getenv('CONVERSION_SPARE_HEADROOM', '2'))
    if others is None or others <= headroom:
        return total            # a quiet machine: everything
    left = int(total - others + 0.5) - headroom
    left = min(total, left)
    return left if left >= int(os.getenv('CONVERSION_MIN_CORES', '4')) else 0


def cpu_order():
    """Logical CPUs, whole physical cores first, highest core first (viewers'
    processes tend to start on the low ones)."""
    cpus = sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else list(range(os.cpu_count() or 1))
    groups = {}
    for c in cpus:
        try:
            with open(f'/sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list') as f:
                key = f.read().strip()
        except OSError:
            key = str(c)
        groups.setdefault(key, []).append(c)
    ordered = sorted(groups.values(), key=lambda g: -min(g))
    return [c for g in ordered for c in sorted(g)]


def limit_cpus(pid, n):
    """Pin every thread of pid to n logical CPUs (None or all = no limit)."""
    order = cpu_order()
    chosen = set(order if not n or n >= len(order) else order[:n])
    try:
        tids = os.listdir(f'/proc/{pid}/task')
    except OSError:
        tids = [str(pid)]
    for tid in tids:
        try:
            os.sched_setaffinity(int(tid), chosen)
        except OSError:     # thread already gone
            pass


def enabled():
    return os.getenv('CONVERSION_BUSY_GUARD', 'true').lower() not in ('false', '0', 'no', 'off')


class Aborted(Exception):
    """The on_poll callback asked for the conversion to stop (e.g. a takeover)."""


def run_guarded(cmd, file_lock=None, check=busy_reasons, poll=POLL, quiet=QUIET, on_poll=None):
    """Run cmd like subprocess.run(..., stdout=PIPE, stderr=PIPE), pausing it while busy.

    Returns a subprocess.CompletedProcess with bytes stdout/stderr. Output goes
    to temp files rather than pipes so a paused ffmpeg can't block on a full pipe.

    on_poll(paused, paused_since) is called every poll (the transcode worker
    uses it for its heartbeat). If it returns "abort", ffmpeg is killed and
    Aborted is raised. With the guard disabled the loop still runs when on_poll
    is given; it just never pauses.
    """
    guard = enabled()
    load_rule = background_job and load_guard_enabled()
    if not guard:
        if on_poll is None and not load_rule:
            return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        check = lambda: []

    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=out, stderr=err)
        total = os.cpu_count() or 1
        meter = CpuMeter(proc.pid) if load_rule else None
        if meter:
            meter.others()          # baseline for the first poll
        cores = total               # what ffmpeg may use now; 0 = frozen
        paused_since = None
        calm_since = None           # since when a looser limit would do
        try:
            while proc.poll() is None:
                # Wait up to `poll` seconds, but notice promptly when ffmpeg exits
                deadline = time.time() + poll
                while time.time() < deadline and proc.poll() is None:
                    time.sleep(1)
                if proc.poll() is not None:
                    break
                if file_lock is not None:
                    file_lock.refresh()
                reasons = check()
                want = cores_allowed(reasons, total)
                if meter:
                    others = meter.others()
                    spare = spare_cores(others, total)
                    if spare < want:
                        want = spare
                        reasons = reasons + [f"other programs using {others:.1f} CPUs (background job)"]
                if want >= cores:
                    calm_since = None if want == cores else (calm_since or time.time())
                    if calm_since is None or time.time() - calm_since < quiet:
                        want = cores        # loosen only after a quiet spell
                if want != cores:
                    if want == 0:
                        proc.send_signal(signal.SIGSTOP)
                        paused_since = time.time()
                        logging.info(f"⏸️  Conversion paused: {'; '.join(reasons)}")
                        print(f"⏸️  Conversion paused: {reasons[0]}")
                    else:
                        limit_cpus(proc.pid, want)
                        if cores == 0:
                            proc.send_signal(signal.SIGCONT)
                            mins = (time.time() - paused_since) / 60
                            logging.info(f"▶️  Conversion resumed after {mins:.0f} min paused")
                            print(f"▶️  Conversion resumed after {mins:.0f} min paused")
                            paused_since = None
                        if want < total:
                            logging.info(f"🐢 Conversion limited to {want} of {total} CPUs: {'; '.join(reasons)}")
                        else:
                            logging.info("🐇 Conversion back on all CPUs")
                    cores, calm_since = want, None
                if on_poll is not None and on_poll(paused_since is not None, paused_since) == 'abort':
                    proc.kill()  # SIGKILL works on a stopped process
                    proc.wait()
                    logging.info("⏹️  Conversion stopped on request")
                    raise Aborted("conversion stopped on request")
        except BaseException:
            # Never leave a frozen ffmpeg behind
            if proc.poll() is None:
                proc.send_signal(signal.SIGCONT)
                proc.terminate()
            raise
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(cmd, proc.returncode, out.read(), err.read())


if __name__ == '__main__':
    # Quick manual check: python3 busy_guard.py
    import env_config
    env_config.load_env_file()
    logging.basicConfig(level=logging.DEBUG)
    r = busy_reasons()
    print("BUSY:\n  " + "\n  ".join(r) if r else "not busy")
