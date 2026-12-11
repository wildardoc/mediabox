#!/usr/bin/env python3
"""
Reload a worker with new code, between jobs, when asked.

The transcode and subtitle workers run for days; new code only counts once
they restart, and restarting one mid-job throws its work away. So

    sudo systemctl reload mediabox-transcode-worker     (or mediabox-subtitle-worker)

sends the worker SIGHUP (the units' ExecReload): it finishes the job it's on,
then replaces itself with a fresh copy (os.execv: same PID, so systemd doesn't
notice). Nothing reloads on its own: code being built or tested on media isn't
picked up until someone asks.

On a host without the library (mercury, which runs from its own clone of the
repo; override with WORKER_AUTO_PULL=true/false) a reload first fast-forwards to what's been pushed to GitHub, so
deploying there is the same one command. Before reloading, every script is
compiled: code that doesn't compile is not loaded, and the worker carries on
with what it has.
"""

import glob
import logging
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def commit(repo=REPO):
    """The commit checked out in repo (read from .git, no git needed), or None."""
    git = os.path.join(repo, '.git')
    try:
        with open(os.path.join(git, 'HEAD')) as f:
            head = f.read().strip()
        if not head.startswith('ref:'):
            return head
        ref = head[4:].strip()
        path = os.path.join(git, ref)
        if os.path.exists(path):
            with open(path) as f:
                return f.read().strip()
        with open(os.path.join(git, 'packed-refs')) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except OSError:
        pass
    return None


def compile_error(folder=HERE):
    """The first script that doesn't compile, with the error, or None."""
    for path in sorted(glob.glob(os.path.join(folder, '*.py'))):
        try:
            with open(path, encoding='utf-8') as f:
                compile(f.read(), path, 'exec')
        except (SyntaxError, ValueError, OSError) as e:
            return f"{os.path.basename(path)}: {e}"
    return None


def wants_pull(value=''):
    """WORKER_AUTO_PULL: true/false, or unset: true on a host without the
    library (mercury runs its own clone; media is where the code is written)."""
    value = str(value or '').strip().lower()
    if value in ('1', 'true', 'yes', 'on'):
        return True
    if value in ('0', 'false', 'no', 'off'):
        return False
    return not os.path.isdir('/Storage/media')


def git(*args, timeout=120):
    return subprocess.run(['git', '-C', REPO, *args], capture_output=True, text=True, timeout=timeout)


class Reloader:
    def __init__(self, auto_pull=False):
        self.started = commit()
        self.requested = False
        self.auto_pull = auto_pull

    def request(self, *_):
        """Signal handler (SIGHUP): reload after the current job."""
        self.requested = True

    def due(self):
        """Why to reload now, or None. Call it only between jobs."""
        return 'reload requested' if self.requested else None

    def pull(self):
        """Fast-forward to origin's branch when it's ahead. Never merges, never
        touches local changes (a diverged tree is left alone)."""
        try:
            if git('fetch', '-q', 'origin').returncode:
                logging.warning("♻ Couldn't reach origin; reloading what's here")
                return
            behind = git('rev-list', '--count', 'HEAD..@{u}').stdout.strip()
            if behind and behind != '0':
                r = git('merge', '--ff-only', '-q', '@{u}')
                if r.returncode:
                    logging.warning(f"♻ Couldn't update from origin: {(r.stderr or r.stdout).strip()[:200]}")
                else:
                    logging.info(f"♻ Updated from origin ({behind} new commit{'s' if behind != '1' else ''})")
        except (OSError, subprocess.SubprocessError) as e:
            logging.warning(f"♻ Couldn't update from origin: {e}")

    def reload(self, why):
        """Replace this process with a fresh copy of itself, if the code compiles.
        Returns only when it doesn't."""
        self.requested = False
        if self.auto_pull:
            self.pull()
        error = compile_error()
        if error:
            logging.error(f"♻ Not reloading: {error}. Still running {(self.started or '?')[:7]}.")
            return
        now = commit()
        logging.info(f"♻ Reloading ({why}): {(self.started or '?')[:7]} -> {(now or '?')[:7]}")
        for h in logging.getLogger().handlers:
            try:
                h.flush()
            except Exception:  # noqa: BLE001
                pass
        os.execv(sys.executable, [sys.executable] + sys.argv)
