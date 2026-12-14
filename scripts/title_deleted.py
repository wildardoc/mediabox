#!/usr/bin/env python3
"""
Tell Plex Channel Creator that Sonarr deleted a series or Radarr a movie, so
the title's Cleanup rule and Seasons settings go too (see
kometa-labels/deleted.py). Called by import.sh on SeriesDelete/MovieDelete
with Sonarr's/Radarr's own environment variables; best effort: a failure is
reported but doesn't fail the event.

Settings (.env): IP_ADDRESS, PLEX_CHANNEL_CREATOR_URL (default
http://IP_ADDRESS:8383).
"""
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from env_config import get_env_value  # noqa: E402


def env(*names):
    for n in names:
        for v in (os.environ.get(n), os.environ.get(n.lower())):
            if v:
                return v
    return None


def payload():
    if env('Sonarr_EventType') == 'SeriesDelete':
        return {'app': 'sonarr', 'tvdb': env('Sonarr_Series_TvdbId'), 'imdb': env('Sonarr_Series_ImdbId'),
                'title': env('Sonarr_Series_Title'), 'year': env('Sonarr_Series_Year'),
                'deleted_files': (env('Sonarr_Series_DeletedFiles') or 'True').lower() == 'true'}
    if env('Radarr_EventType') == 'MovieDelete':
        return {'app': 'radarr', 'tmdb': env('Radarr_Movie_TmdbId'), 'imdb': env('Radarr_Movie_ImdbId'),
                'title': env('Radarr_Movie_Title'), 'year': env('Radarr_Movie_Year'),
                'deleted_files': (env('Radarr_Movie_DeletedFiles') or 'True').lower() == 'true'}
    return None


def main():
    body = payload()
    if not body:
        print('not a series/movie delete event')
        return 0
    base = get_env_value('PLEX_CHANNEL_CREATOR_URL', '') or \
        f"http://{get_env_value('IP_ADDRESS', '127.0.0.1')}:8383"
    req = urllib.request.Request(base.rstrip('/') + '/api/deleted', data=json.dumps(body).encode(),
                                 method='POST', headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            print(f"{body['title']}: {r.read().decode()[:200]}")
    except OSError as e:
        print(f"{body['title']}: couldn't tell Plex Channel Creator ({e})")
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
