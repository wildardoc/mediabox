#!/usr/bin/env python3
"""
Drop media cache entries for deleted or renamed files.

Called by import.sh when Sonarr/Radarr delete or rename files (episode or
movie file deleted, series or movie removed, files renamed), so the
per-folder .mediabox_cache.json files don't keep entries for files that are
gone. Works on any path: a file (its folder is checked) or a folder (it and
its subfolders are checked). A folder that no longer exists took its cache
with it, so there is nothing to do. A folder left empty afterwards (no media
and no cache file) is removed too, and so are empty folders inside it.

Usage: cache_forget.py PATH [PATH...]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from media_database import MediaDatabase  # noqa: E402


def prune_empty(folder):
    """Remove folder and the folders inside it that are empty (bottom up)."""
    removed = 0
    for root, _dirs, _files in os.walk(folder, topdown=False):
        try:
            os.rmdir(root)          # only succeeds when empty
            removed += 1
        except OSError:
            pass
    return removed


def forget(db, path):
    """Return the number of cache entries removed for PATH."""
    path = path.rstrip('/') or '/'
    if os.path.isdir(path):
        n = db.cleanup_all_directories([path])['total_removed']
        prune_empty(path)
        return n
    folder = os.path.dirname(path)
    if os.path.isdir(folder):
        n = db.cleanup_missing_files(folder)
        prune_empty(folder)
        return n
    return 0


def main(paths):
    if not paths:
        print(__doc__.strip().splitlines()[-1])
        return 2
    db = MediaDatabase()
    for path in paths:
        print(f"{path}: {forget(db, path)} cache entries removed")
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
