#!/usr/bin/env python3
import sys
import os
import re
import json

from env_config import get_env_value
import transcode_queue

def validate_config(config):
    """Validate mediabox configuration structure"""
    required_keys = ['venv_path', 'download_dirs', 'library_dirs']
    
    for key in required_keys:
        if key not in config:
            raise ValueError(f"Missing required config key: {key}")
    
    # Validate venv_path exists
    if not os.path.exists(config['venv_path']):
        raise ValueError(f"Virtual environment path does not exist: {config['venv_path']}")
    
    # Validate download_dirs structure
    if not isinstance(config['download_dirs'], list):
        raise ValueError("'download_dirs' must be a list")
    
    for path in config['download_dirs']:
        if not os.path.exists(path):
            print(f"Warning: Download directory does not exist: {path}")
    
    # Validate library_dirs structure
    if not isinstance(config['library_dirs'], dict):
        raise ValueError("'library_dirs' must be a dictionary")
    
    required_library_keys = ['tv', 'movies', 'music']
    for lib_key in required_library_keys:
        if lib_key not in config['library_dirs']:
            print(f"Warning: Missing library directory key: {lib_key}")
        else:
            lib_path = config['library_dirs'][lib_key]
            if not os.path.exists(lib_path):
                print(f"Warning: Library directory does not exist: {lib_path}")
    
    return config

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "mediabox_config.json")
try:
    with open(CONFIG_PATH, "r") as f:
        config = json.load(f)
    config = validate_config(config)
except FileNotFoundError:
    raise FileNotFoundError(f"Configuration file not found: {CONFIG_PATH}")
except json.JSONDecodeError as e:
    raise ValueError(f"Invalid JSON in configuration file: {e}")
except Exception as e:
    raise ValueError(f"Configuration validation failed: {e}")

venv_path = config["venv_path"]
DOWNLOAD_DIRS = config["download_dirs"]
LIBRARY_DIRS = config["library_dirs"]
TV_LIBRARY_DIR = LIBRARY_DIRS["tv"]
MOVIE_LIBRARY_DIR = LIBRARY_DIRS["movies"]
MUSIC_LIBRARY_DIR = LIBRARY_DIRS["music"]

site_packages = os.path.join(
    venv_path, "lib", f"python{sys.version_info.major}.{sys.version_info.minor}", "site-packages"
)
if site_packages not in sys.path:
    sys.path.insert(0, site_packages)

os.environ["VIRTUAL_ENV"] = venv_path
os.environ["PATH"] = os.path.join(venv_path, "bin") + os.pathsep + os.environ.get("PATH", "")

# Sonarr protection: query Sonarr manual-import and skip those paths when deleting downloads.
# This maps container paths (e.g. /data/completed) to host download path (DLDIR).
SONARR_PROTECTED_HOST_PATHS = set()

def _load_dldir_from_env(env_file_path):
    return get_env_value('DLDIR', None, env_file=env_file_path)


def _build_sonarr_protected_paths():
    # Attempt to read Sonarr API key from host-mounted sonarr config (./sonarr/config.xml)
    try:
        script_dir = os.path.dirname(__file__)
        # env file from config or fallback
        env_file = config.get('env_file') if isinstance(config, dict) and config.get('env_file') else os.path.join(script_dir, '..', '.env')
        host_dldir = _load_dldir_from_env(env_file) or (DOWNLOAD_DIRS[0] if DOWNLOAD_DIRS else None)
        if not host_dldir:
            return set()

        sonarr_config_path = os.path.join(os.path.dirname(__file__), '..', 'sonarr', 'config.xml')
        sonarr_config_path = os.path.normpath(sonarr_config_path)
        if not os.path.exists(sonarr_config_path):
            return set()

        import xml.etree.ElementTree as ET, urllib.request, urllib.error, json as _json
        tree = ET.parse(sonarr_config_path)
        root = tree.getroot()
        apikey_elem = root.find('ApiKey')
        if apikey_elem is None or not apikey_elem.text:
            return set()
        api_key = apikey_elem.text.strip()

        protected = set()
        # Query common Sonarr download folders exposed to container
        for folder in ('/data/completed', '/data/incomplete'):
            try:
                url = f'http://127.0.0.1:8989/api/v3/manualimport?folder={urllib.request.quote(folder)}'
                req = urllib.request.Request(url, headers={"X-Api-Key": api_key})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    raw = resp.read()
                    items = _json.loads(raw.decode('utf-8') or '[]')
                    for it in items:
                        p = it.get('path') or it.get('relativePath') or ''
                        if p.startswith('/data') and host_dldir:
                            host_p = os.path.normpath(p.replace('/data', host_dldir, 1))
                            protected.add(host_p)
            except Exception:
                # don't fail hard if Sonarr isn't reachable
                continue
        return protected
    except Exception:
        return set()

# Populate protected set once at script start
try:
    SONARR_PROTECTED_HOST_PATHS = _build_sonarr_protected_paths()
except Exception:
    SONARR_PROTECTED_HOST_PATHS = set()


def is_protected_by_sonarr(path):
    try:
        norm = os.path.normpath(path)
        if norm in SONARR_PROTECTED_HOST_PATHS:
            return True
        for p in SONARR_PROTECTED_HOST_PATHS:
            if norm.startswith(p + os.sep):
                return True
    except Exception:
        pass
    return False


import time
import ffmpeg
import logging
import argparse
from datetime import datetime

MEDIA_EXTS = ('.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.m2ts',
              '.mp3', '.flac', '.aac', '.ogg', '.wav', '.m4a', '.alac', '.opus')
DAYS_OLD = 30
BITRATE_TOLERANCE = 1000000

def setup_logging(logfile):
    logging.basicConfig(filename=logfile, level=logging.INFO, format='%(asctime)s %(levelname)s:%(message)s')

# Deluge integration: deleting a file straight off disk while Deluge still
# tracks it as part of a torrent corrupts Deluge's fastresume data - the
# torrent errors out ("mismatching file size") and can end up stuck/paused on
# the next daemon restart. Instead, when a candidate file belongs to a torrent
# Deluge still knows about, remove the torrent (with its data) through Deluge's
# own RPC so its state stays consistent. Falls back to a direct delete for
# files Deluge isn't tracking (e.g. NZBGet downloads, or torrents already
# removed by the user).
#
# Removing a torrent deletes *all* of its files, so for multi-file torrents
# (season packs) a removal is only queued per file during the scan, and the
# torrent is removed at the end only once every media file in it qualified.
_DELUGE_FILE_MAP = {}
_DELUGE_TORRENT_MEDIA = {}   # torrent_id -> set of host paths of its media files
_DELUGE_APPROVED = {}        # torrent_id -> set of host paths approved for deletion
_DELUGE_CLIENT = None

def _load_deluge_auth():
    auth_path = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'delugevpn', 'config', 'auth'))
    try:
        with open(auth_path) as f:
            line = f.readline().strip()
        parts = line.split(':')
        if len(parts) >= 2:
            return parts[0], parts[1]
    except Exception as e:
        logging.warning(f"Could not read Deluge auth file {auth_path}: {e}")
    return None, None

def _load_env_value(key, default=None):
    env_file = config.get('env_file') if isinstance(config, dict) and config.get('env_file') else None
    return get_env_value(key, default, env_file=env_file)

def _init_deluge():
    global _DELUGE_FILE_MAP, _DELUGE_CLIENT
    username, password = _load_deluge_auth()
    if not username:
        logging.warning("Deluge auth not available; cleanup will delete files directly without notifying Deluge")
        return
    host = _load_env_value('IP_ADDRESS', '127.0.0.1')
    try:
        from deluge_client import DelugeRPCClient
        client = DelugeRPCClient(host, 58846, username, password, decode_utf8=True)
        client.connect()
        statuses = client.call('core.get_torrents_status', {}, ['save_path', 'files'])
        dldir = _load_env_value('DLDIR') or (DOWNLOAD_DIRS[0] if DOWNLOAD_DIRS else None)
        for torrent_id, info in statuses.items():
            save_path = info.get('save_path', '')
            for f in info.get('files', []):
                container_path = os.path.normpath(os.path.join(save_path, f['path']))
                if dldir and container_path.startswith('/data'):
                    host_path = os.path.normpath(container_path.replace('/data', dldir, 1))
                else:
                    host_path = container_path
                _DELUGE_FILE_MAP[host_path] = torrent_id
                if host_path.lower().endswith(MEDIA_EXTS):
                    _DELUGE_TORRENT_MEDIA.setdefault(torrent_id, set()).add(host_path)
        _DELUGE_CLIENT = client
        logging.info(f"Connected to Deluge: tracking {len(statuses)} torrents ({len(_DELUGE_FILE_MAP)} files)")
    except Exception as e:
        logging.warning(f"Could not connect to Deluge at {host}:58846 - {e}")
        _DELUGE_CLIENT = None

def delete_download_file(file_path, dry_run=False):
    file_path = os.path.normpath(file_path)
    # Never delete something a conversion has locked or queued (e.g. an import
    # that pointed at the download)
    if transcode_queue.is_busy(file_path):
        logging.info(f"Skipping {file_path}: in use by a conversion")
        return
    torrent_id = _DELUGE_FILE_MAP.get(file_path)
    if torrent_id and _DELUGE_CLIENT:
        # Decided in remove_approved_torrents() once the whole scan is done
        _DELUGE_APPROVED.setdefault(torrent_id, set()).add(file_path)
        return
    if not dry_run and os.path.exists(file_path):
        os.remove(file_path)

def remove_approved_torrents(dry_run=False):
    """Remove each torrent whose media files were all approved for deletion.

    Files that no longer exist count as approved. Torrents with files still
    waiting to be imported are left alone and re-checked on the next run.
    """
    for torrent_id, approved in _DELUGE_APPROVED.items():
        media = _DELUGE_TORRENT_MEDIA.get(torrent_id, set())
        pending = sorted(f for f in media - approved if os.path.exists(f))
        if pending:
            print(f"Keeping torrent {torrent_id}: {len(approved)} file(s) ready to delete, "
                  f"waiting on {len(pending)} other file(s) in the same torrent, e.g. {pending[0]}")
            logging.info(f"Kept torrent {torrent_id}; {len(pending)} media file(s) not yet eligible")
            continue
        if dry_run:
            print(f"[DRY RUN] Would remove torrent {torrent_id} with {len(approved)} file(s) via Deluge")
            continue
        try:
            _DELUGE_CLIENT.call('core.remove_torrent', torrent_id, True)
            logging.info(f"Removed torrent {torrent_id} via Deluge ({len(approved)} file(s), e.g. {sorted(approved)[0]})")
        except Exception as e:
            logging.warning(f"Failed to remove torrent {torrent_id} via Deluge ({e}); deleting its approved files directly instead")
            for f in approved:
                if os.path.exists(f):
                    os.remove(f)

def get_media_info(filepath):
    try:
        probe = ffmpeg.probe(filepath)
        for stream in probe['streams']:
            if stream['codec_type'] == 'video':
                width = stream.get('width')
                height = stream.get('height')
                bit_rate_value = stream.get('bit_rate', 0)
                try:
                    bitrate = int(bit_rate_value)
                except (ValueError, TypeError):
                    bitrate = 0
                return width, height, bitrate
            elif stream['codec_type'] == 'audio':
                channels = stream.get('channels')
                bit_rate_value = stream.get('bit_rate', 0)
                try:
                    bitrate = int(bit_rate_value)
                except (ValueError, TypeError):
                    bitrate = 0
                return channels, None, bitrate
    except Exception as e:
        logging.warning(f"Could not probe {filepath}: {e}")
    return None, None, None

def is_media_match(lib_info, info_tuple):
    width_or_channels_match = lib_info[0] == info_tuple[0]
    height_match = (lib_info[1] == info_tuple[1] or lib_info[1] is None or info_tuple[1] is None)
    if lib_info[2] is not None and info_tuple[2] is not None:
        try:
            bitrate_match = abs(lib_info[2] - info_tuple[2]) < BITRATE_TOLERANCE
        except TypeError:
            bitrate_match = False
    else:
        bitrate_match = False
    return width_or_channels_match and height_match and bitrate_match

def parse_tv_filename(filename):
    # Example: Show.Name.S01E02.Title.mkv -> extract without extension
    # Remove extension first
    base_name = os.path.splitext(filename)[0]
    match = re.search(r'(?P<series>.+?)\.S(?P<season>\d{2})E(?P<episode>\d{2})', base_name, re.IGNORECASE)
    if match:
        return match.group('series').replace('.', ' ').strip(), int(match.group('season')), int(match.group('episode'))
    return None, None, None

def find_library_tv_file(series, season, episode, library_tv_dir):
    # Enhanced partial matching - traverse: /tv/Series Name/Season XX/
    for series_dir in os.listdir(library_tv_dir):
        # Partial series name matching (handles variations like "The Show" vs "Show")
        series_clean = series.lower().replace(' ', '').replace('the', '')
        dir_clean = series_dir.lower().replace(' ', '').replace('the', '')
        
        if series_clean in dir_clean or dir_clean in series_clean:
            season_path = os.path.join(library_tv_dir, series_dir, f"Season {season:02d}")
            if os.path.isdir(season_path):
                for fname in os.listdir(season_path):
                    # Parse filename without extension for matching
                    s, se, ep = parse_tv_filename(fname)
                    if s and se == season and ep == episode:
                        return os.path.join(season_path, fname)
    return None

def get_resolution(filepath):
    try:
        probe = ffmpeg.probe(filepath)
        for stream in probe['streams']:
            if stream['codec_type'] == 'video':
                return int(stream.get('width', 0)), int(stream.get('height', 0))
    except Exception:
        pass
    return 0, 0

def should_delete_tv(file_path, library_tv_dir, dry_run=False):
    filename = os.path.basename(file_path)
    series, season, episode = parse_tv_filename(filename)
    if not series:
        # Not a TV episode, fallback to age check
        # Use ctime (change time) instead of mtime because downloaders like NZBget
        # preserve the original file's modification time from metadata
        ctime = os.path.getctime(file_path)
        age_days = (time.time() - ctime) / (24 * 3600)
        if age_days > DAYS_OLD:
            print(f"{file_path} is old and not matched. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        return False

    lib_file = find_library_tv_file(series, season, episode, library_tv_dir)
    if lib_file:
        dl_w, dl_h = get_resolution(file_path)
        lib_w, lib_h = get_resolution(lib_file)
        if (dl_w, dl_h) <= (lib_w, lib_h):
            print(f"{file_path} is lower/equal resolution than library copy. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        else:
            print(f"{file_path} is higher resolution than library copy. Manual intervention needed.")
            return False
    else:
        # No match in library, fallback to age check
        # Use ctime (change time) instead of mtime because downloaders like NZBget
        # preserve the original file's modification time from metadata
        ctime = os.path.getctime(file_path)
        age_days = (time.time() - ctime) / (24 * 3600)
        if age_days > DAYS_OLD:
            print(f"{file_path} is old and not matched. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        return False

def parse_movie_filename(filename):
    # Example: Movie.Name.2022.1080p.mkv -> extract without extension
    base_name = os.path.splitext(filename)[0]
    match = re.match(r'(?P<title>.+?)(?:\.\d{4})?\.', base_name)
    if match:
        return match.group('title').replace('.', ' ').strip()
    # Fallback: just use base name with dots replaced
    return base_name.replace('.', ' ').strip()

def find_library_movie_file(movie_title, library_movie_dir):
    # Enhanced partial matching for movies
    for movie_dir in os.listdir(library_movie_dir):
        # Partial movie title matching (handles variations)
        title_clean = movie_title.lower().replace(' ', '').replace('the', '')
        dir_clean = movie_dir.lower().replace(' ', '').replace('the', '')
        
        if title_clean in dir_clean or dir_clean in title_clean:
            movie_path = os.path.join(library_movie_dir, movie_dir)
            if os.path.isdir(movie_path):
                # Find the main movie file (skip extras, subtitles, etc.)
                for fname in os.listdir(movie_path):
                    if fname.lower().endswith(MEDIA_EXTS) and not any(x in fname.lower() for x in ['trailer', 'extra', 'bonus', 'behind']):
                        return os.path.join(movie_path, fname)
    return None

def parse_music_filename(filename):
    # Example: Artist-Album-Track.mp3 or Artist - Album - Track.mp3
    # Remove extension first
    base_name = os.path.splitext(filename)[0]
    match = re.match(r'(?P<artist>.+?)[-_ ]+(?P<album>.+?)[-_ ]+(?P<track>.+?)$', base_name)
    if match:
        return match.group('artist').strip(), match.group('album').strip(), match.group('track').strip()
    return None, None, None

def find_library_music_file(artist, album, track, library_music_dir):
    # Enhanced partial matching for music
    for artist_dir in os.listdir(library_music_dir):
        # Partial artist name matching
        artist_clean = artist.lower().replace(' ', '').replace('the', '')
        dir_clean = artist_dir.lower().replace(' ', '').replace('the', '')
        
        if artist_clean in dir_clean or dir_clean in artist_clean:
            # Look for album directory (partial matching)
            artist_path = os.path.join(library_music_dir, artist_dir)
            if os.path.isdir(artist_path):
                for album_dir in os.listdir(artist_path):
                    album_clean = album.lower().replace(' ', '')
                    album_dir_clean = album_dir.lower().replace(' ', '')
                    
                    if album_clean in album_dir_clean or album_dir_clean in album_clean:
                        album_path = os.path.join(artist_path, album_dir)
                        if os.path.isdir(album_path):
                            # Find track file (partial matching)
                            track_clean = track.lower().replace(' ', '')
                            for fname in os.listdir(album_path):
                                if fname.lower().endswith(('.mp3', '.flac', '.aac', '.ogg', '.wav', '.m4a', '.alac', '.opus')):
                                    fname_clean = os.path.splitext(fname)[0].lower().replace(' ', '')
                                    if track_clean in fname_clean:
                                        return os.path.join(album_path, fname)
    return None

def should_delete_movie(file_path, library_movie_dir, dry_run=False):
    filename = os.path.basename(file_path)
    movie_title = parse_movie_filename(filename)
    if not movie_title:
        # Not a movie, fallback to age check
        # Use ctime (change time) instead of mtime because downloaders like NZBget
        # preserve the original file's modification time from metadata
        ctime = os.path.getctime(file_path)
        age_days = (time.time() - ctime) / (24 * 3600)
        if age_days > DAYS_OLD:
            print(f"{file_path} is old and not matched. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        return False

    lib_file = find_library_movie_file(movie_title, library_movie_dir)
    if lib_file:
        dl_w, dl_h = get_resolution(file_path)
        lib_w, lib_h = get_resolution(lib_file)
        if (dl_w, dl_h) <= (lib_w, lib_h):
            print(f"{file_path} is lower/equal resolution than library copy. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        else:
            print(f"{file_path} is higher resolution than library copy. Manual intervention needed.")
            return False
    else:
        # Use ctime (change time) instead of mtime because downloaders like NZBget
        # preserve the original file's modification time from metadata
        ctime = os.path.getctime(file_path)
        age_days = (time.time() - ctime) / (24 * 3600)
        if age_days > DAYS_OLD:
            print(f"{file_path} is old and not matched. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        return False

def should_delete_music(file_path, library_music_dir, dry_run=False):
    filename = os.path.basename(file_path)
    artist, album, track = parse_music_filename(filename)
    if not artist:
        # Not a music file, fallback to age check
        # Use ctime (change time) instead of mtime because downloaders like NZBget
        # preserve the original file's modification time from metadata
        ctime = os.path.getctime(file_path)
        age_days = (time.time() - ctime) / (24 * 3600)
        if age_days > DAYS_OLD:
            print(f"{file_path} is old and not matched. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        return False

    lib_file = find_library_music_file(artist, album, track, library_music_dir)
    if lib_file:
        dl_info = get_media_info(file_path)
        lib_info = get_media_info(lib_file)
        if dl_info[2] is not None and lib_info[2] is not None:
            if dl_info[2] <= lib_info[2]:  # Compare bitrate
                print(f"{file_path} is lower/equal bitrate than library copy. {'[DRY RUN]' if dry_run else 'Deleting.'}")
                delete_download_file(file_path, dry_run=dry_run)
                return True
            else:
                print(f"{file_path} is higher bitrate than library copy. Manual intervention needed.")
                return False
        else:
            # If bitrate info is missing, fallback to age-based deletion
            # Use ctime (change time) instead of mtime because downloaders like NZBget
            # preserve the original file's modification time from metadata
            ctime = os.path.getctime(file_path)
            age_days = (time.time() - ctime) / (24 * 3600)
            if age_days > DAYS_OLD:
                print(f"{file_path} is old and not matched (bitrate unknown). {'[DRY RUN]' if dry_run else 'Deleting.'}")
                delete_download_file(file_path, dry_run=dry_run)
                return True
            return False
    else:
        # No match in library, fallback to age check
        # Use ctime (change time) instead of mtime because downloaders like NZBget
        # preserve the original file's modification time from metadata
        ctime = os.path.getctime(file_path)
        age_days = (time.time() - ctime) / (24 * 3600)
        if age_days > DAYS_OLD:
            print(f"{file_path} is old and not matched. {'[DRY RUN]' if dry_run else 'Deleting.'}")
            delete_download_file(file_path, dry_run=dry_run)
            return True
        return False

def main():
    parser = argparse.ArgumentParser(description="Remove old or duplicate media files safely.")
    parser.add_argument('--dry-run', action='store_true', help="Simulate deletions without removing files.")
    parser.add_argument('--log-file', default=f"cleanup_downloads_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log", help="Path to the log file.")
    args = parser.parse_args()
    setup_logging(args.log_file)
    _init_deluge()

    tv_library_dir = TV_LIBRARY_DIR
    movie_library_dir = MOVIE_LIBRARY_DIR
    music_library_dir = MUSIC_LIBRARY_DIR

    for download_dir in DOWNLOAD_DIRS:
        for dirpath, _, filenames in os.walk(download_dir):
            for filename in filenames:
                if filename.lower().endswith(MEDIA_EXTS):
                    file_path = os.path.join(dirpath, filename)
                    if not os.path.exists(file_path):
                        # Removed since the directory listing (e.g. by a downloader)
                        continue
                    # Try TV, Movie, Music matching in order
                    if should_delete_tv(file_path, tv_library_dir, dry_run=args.dry_run):
                        continue
                    if should_delete_movie(file_path, movie_library_dir, dry_run=args.dry_run):
                        continue
                    if should_delete_music(file_path, music_library_dir, dry_run=args.dry_run):
                        continue
                    # If not matched, fallback to age-based deletion
                    # Use ctime (change time) instead of mtime because downloaders like NZBget
                    # preserve the original file's modification time from metadata
                    ctime = os.path.getctime(file_path)
                    age_days = (time.time() - ctime) / (24 * 3600)
                    if age_days > DAYS_OLD:
                        print(f"{file_path} is old and not matched. {'[DRY RUN]' if args.dry_run else 'Deleting.'}")
                        delete_download_file(file_path, dry_run=args.dry_run)

    remove_approved_torrents(dry_run=args.dry_run)

if __name__ == "__main__":
    main()
