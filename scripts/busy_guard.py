#!/usr/bin/env python3
"""
Pause media conversions while the server is busy serving viewers.

This server has no usable GPU, so a conversion competes with Plex and
Tunarr for CPU. run_guarded() runs the ffmpeg conversion and, every
POLL seconds, checks whether anyone is watching something that needs
transcoding; if so it freezes ffmpeg (SIGSTOP), and resumes it (SIGCONT)
once things have been quiet for QUIET seconds. No work is lost.

"Busy" means any of:
  - a Plex video transcode on the main server (PLEX_URL)
  - a Plex video transcode on the antenna server (PLEX_ANTENNA_URL)
  - a Tunarr channel with a connected viewer (TUNARR_URL)
Direct play doesn't count (it uses almost no CPU). A service that can't
be reached counts as not busy, so an outage can't stall conversions.

Settings (.env): CONVERSION_BUSY_GUARD=false disables it.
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
    reasons += _plex_transcodes(os.getenv('PLEX_ANTENNA_URL', f'http://{ip}:32402'), token, 'Plex antenna')
    reasons += _tunarr_viewers(os.getenv('TUNARR_URL', f'http://{ip}:8001'))
    return reasons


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
    if not guard:
        if on_poll is None:
            return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        check = lambda: []

    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=out, stderr=err)
        paused_since = None
        quiet_since = None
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
                if reasons and paused_since is None:
                    proc.send_signal(signal.SIGSTOP)
                    paused_since = time.time()
                    logging.info(f"⏸️  Conversion paused: {'; '.join(reasons)}")
                    print(f"⏸️  Conversion paused: {reasons[0]}")
                elif paused_since is not None:
                    if reasons:
                        quiet_since = None
                    elif quiet_since is None:
                        quiet_since = time.time()
                    elif time.time() - quiet_since >= quiet:
                        proc.send_signal(signal.SIGCONT)
                        mins = (time.time() - paused_since) / 60
                        logging.info(f"▶️  Conversion resumed after {mins:.0f} min paused")
                        print(f"▶️  Conversion resumed after {mins:.0f} min paused")
                        paused_since = quiet_since = None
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
