#!/usr/bin/env python3
"""
Mediabox Media Update Script
============================

Intelligent media conversion system for automated processing of video, audio, and subtitle files.
Designed for integration with Plex Media Server via Sonarr/Radarr/Lidarr webhook automation.

FEATURES:
---------
• Video Processing: H.264/H.265 conversion with subtitle preservation
• Audio Processing: Multi-format to MP3 320kbps conversion (FLAC, WAV, AIFF, etc.)
• Subtitle Handling: PGS subtitle extraction to .sup files
• Metadata Preservation: Maintains audio metadata during conversion
• Batch Processing: Directory and single-file processing modes
• Logging: Comprehensive progress and error logging with rotation

WEBHOOK INTEGRATION:
-------------------
This script is automatically called by import.sh when *arr applications detect new downloads.
For manual webhook setup in *arr applications:

SONARR WEBHOOK SETUP:
1. Settings → Connect → Add → Custom Script
2. Name: "Mediabox Processing"
3. Path: /scripts/import.sh
4. Triggers: ☑ On Import, ☑ On Upgrade  
5. Arguments: (leave blank - uses environment variables)
6. Test the connection - should show "Test event completed successfully"

RADARR WEBHOOK SETUP:
1. Settings → Connect → Add → Custom Script  
2. Name: "Mediabox Processing"
3. Path: /scripts/import.sh
4. Triggers: ☑ On Import, ☑ On Upgrade
5. Arguments: (leave blank - uses environment variables)
6. Test the connection - should show "Test event completed successfully"

LIDARR WEBHOOK SETUP:
1. Settings → Connect → Add → Custom Script
2. Name: "Mediabox Processing" 
3. Path: /scripts/import.sh
4. Triggers: ☑ On Import, ☑ On Upgrade
5. Arguments: (leave blank - uses environment variables)
6. Test the connection - should show "Test event completed successfully"

PROCESSING TYPES:
----------------
• TV Shows (via Sonarr): --type video (preserves subtitles, optimized for TV)
• Movies (via Radarr): --type both (comprehensive audio/video processing)
• Music (via Lidarr): --type audio (high-quality audio conversion)

MANUAL USAGE:
------------
# Process entire directory
python3 media_update.py --dir "/path/to/media" --type both

# Process single file
python3 media_update.py --file "/path/to/file.mkv" --type video

# Downgrade 4K videos to 1080p with automatic filename updating
python3 media_update.py --file "/path/to/Movie.4K.mkv" --downgrade-resolution

# Audio-only conversion
python3 media_update.py --dir "/music/folder" --type audio

# Force enhanced stereo creation (boosted dialogue)
python3 media_update.py --file "/path/to/movie.mkv" --force-stereo

# Downgrade 4K/higher resolution to 1080p maximum
python3 media_update.py --file "/path/to/4k-movie.mkv" --downgrade-resolution

# Combine options
python3 media_update.py --dir "/path/to/media" --force-stereo --downgrade-resolution

SUPPORTED FORMATS:
-----------------
Video Input: MKV, AVI, MOV, WMV, FLV, M4V, 3GP, WEBM
Audio Input: FLAC, WAV, AIFF, APE, WV, M4A, OGG, OPUS, WMA
Output: MP4 (video), MP3 320kbps (audio), SUP (subtitles)

ADVANCED PLEXAPI CONFIGURATION:
------------------------------
Optional .env settings for enhanced Plex integration:
• PLEX_SMART_SCANNING=true/false - Targeted directory scanning (default: true)
• PLEX_VALIDATE_MEDIA=true/false - Verify successful processing (default: true)
• PLEX_DUPLICATE_DETECTION=true/false - Skip already-processed files (default: true)  
• PLEX_DETAILED_LOGGING=true/false - Enhanced logging with analytics (default: true)
• PLEX_FORCE_THOROUGH_REFRESH=true/false - Force thorough metadata refresh for multi-audio files (default: true)

REQUIREMENTS:
------------
• Python 3.6+ with ffmpeg-python, future packages
• FFmpeg binary with codec support
• PlexAPI 4.15.8+ for advanced Plex integration
• Sufficient disk space for temporary files during processing
"""

import sys
import os
import errno
import atexit
import signal
import json
import requests
import time
import platform
import shutil
import tempfile
from pathlib import Path

import env_config
import busy_guard
import transcode_queue
from ffmpeg_probe import (detect_hdr_video, build_hdr_tonemap_filter, detect_hardware_acceleration, is_network_drive,
                          vaapi_device, unconvertible_reason, broken_file_reason,
                          select_audio_source, track_rule_issues, _language,
                          streams_to_hear, apply_heard)
import detect_language  # noqa: E402
from plex_notify import processed_files, batch_notify_plex

# Import media database for caching
try:
    from media_database import MediaDatabase, VIDEO_EXTS, is_hdr_probe
    DATABASE_AVAILABLE = True
except ImportError:
    DATABASE_AVAILABLE = False
    VIDEO_EXTS = ('.mkv', '.mp4', '.avi', '.mov', '.wmv', '.flv', '.ts', '.m2ts', '.m4v', '.webm')
    is_hdr_probe = None
    print("Warning: media_database not available. Caching disabled.")

# Import file locking for distributed processing
try:
    from file_lock import FileLock
    FILELOCK_AVAILABLE = True
except ImportError:
    FILELOCK_AVAILABLE = False
    print("Warning: file_lock not available. Distributed processing may have conflicts.")

# Load environment variables from .env file at script startup
env_config.load_env_file()

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "mediabox_config.json")
config = env_config.load_config(CONFIG_PATH)

venv_path = config["venv_path"]
DOWNLOAD_DIRS = config["download_dirs"]
LIBRARY_DIRS = config["library_dirs"]
# Create list of all library directories for compatibility
MEDIA_LIBRARY_DIRS = list(LIBRARY_DIRS.values())

site_packages = os.path.join(
    venv_path, "lib", f"python{sys.version_info.major}.{sys.version_info.minor}", "site-packages"
)
if site_packages not in sys.path:
    sys.path.insert(0, site_packages)

os.environ["VIRTUAL_ENV"] = venv_path
os.environ["PATH"] = os.path.join(venv_path, "bin") + os.pathsep + os.environ.get("PATH", "")

import ffmpeg
import logging
from datetime import datetime
import subprocess
import argparse
import urllib.request
import urllib.parse
import time

# Setup logging
now = datetime.now()
dt_string = now.strftime("%Y%m%d%H%M%S")
logfilename = f"media_update_{dt_string}.log"
logging.basicConfig(filename=logfilename, filemode='w', format='%(asctime)s %(levelname)s: %(message)s', level=logging.INFO)

# Global variable to track the output file
unfinished_output_file = None

def cleanup_unfinished_file():
    if unfinished_output_file and os.path.exists(unfinished_output_file):
        try:
            os.remove(unfinished_output_file)
            print(f"Removed unfinished file: {unfinished_output_file}")
        except Exception as e:
            print(f"Could not remove unfinished file: {unfinished_output_file}: {e}")

# Register cleanup for normal exit and signals
atexit.register(cleanup_unfinished_file)
for sig in (signal.SIGINT, signal.SIGTERM):
    signal.signal(sig, lambda signum, frame: (cleanup_unfinished_file(), exit(1)))

# VIDEO_EXTS imported from media_database (single source of truth)
AUDIO_EXTS = ('.flac', '.wav', '.aiff', '.ape', '.wv', '.m4a', '.ogg', '.opus', '.wma')

# AAC Quality Settings
AAC_QUALITY_VBR = '2'  # Variable bitrate quality (1=highest, 5=lowest)
AAC_BITRATE_CBR = '192k'  # Stereo/mono tracks kept from the source (constant bitrate)
# Surround tracks: the bitrate covers the whole track, so it scales with the
# channels (~64 kb/s per full channel; 192k across 5.1 smeared effects and music)
AAC_BITRATE_51 = '384k'
AAC_BITRATE_71 = '512k'


def aac_bitrate(channels):
    """AAC bitrate for an output track with this many channels."""
    channels = int(channels or 0)
    if channels >= 8:
        return AAC_BITRATE_71
    if channels >= 6:
        return AAC_BITRATE_51
    return AAC_BITRATE_CBR

# Encoder threads (FFMPEG_THREADS in .env or the worker unit; 0 = all cores).
# On media busy_guard limits a running conversion to the cores viewers don't
# need, so it can use them all when nobody is watching.
FFMPEG_THREADS = os.getenv('FFMPEG_THREADS', '0')

# Audio Filter Settings (included in track names for version tracking)
CENTER_BOOST = '0.5'  # Center channel boost level
FRONT_MIX = '0.35'    # Front channel mix level  
SURROUND_MIX = '0.25' # Surround channel mix level
COMPRESSOR_RATIO = '6'      # Dynamic range compression ratio
COMPRESSOR_THRESHOLD = '0.1' # Compression threshold
COMPRESSOR_ATTACK = '20'     # Attack time
COMPRESSOR_RELEASE = '250'   # Release time

# Track Title Templates with Filter Settings
ENHANCED_STEREO_TITLE = f'English Stereo (C{CENTER_BOOST}-R{COMPRESSOR_RATIO}-AAC-VBR{AAC_QUALITY_VBR})'
FORCE_STEREO_TITLE = f'English Stereo (Dialogue-C{CENTER_BOOST}-R{COMPRESSOR_RATIO}-AAC-VBR{AAC_QUALITY_VBR})'
STANDARD_STEREO_TITLE = f'English Stereo (AAC-CBR{AAC_BITRATE_CBR})'

# Resolution indicators that should be replaced in filenames
RESOLUTION_PATTERNS = [
    # 4K/UHD patterns
    (r'\b(4K|UHD|2160p?)\b', '1080p'),
    # 1440p patterns  
    (r'\b1440p?\b', '1080p'),
    # Other high resolution patterns
    (r'\b(1800p?|1620p?|1200p?)\b', '1080p'),
    # Handle cases where resolution might be at end before file extension
    (r'\.(4K|UHD|2160p?)\.(mkv|mp4|avi)', r'.1080p.\2'),
]

# Subtitle and supporting file extensions
SUPPORTING_FILE_EXTENSIONS = ['.srt', '.vtt', '.ass', '.ssa', '.sub', '.idx', '.sup', '.txt', '.nfo']

def get_video_files(root_dir):
    files = []
    for dirpath, _, filenames in os.walk(root_dir):
        for filename in filenames:
            # Skip temporary files from previous runs
            if filename.endswith(('.tmp.mp4', '.tmp.mkv', '.tmp.avi', '.tmp.mov')):
                continue
            if filename.lower().endswith(VIDEO_EXTS):
                files.append(os.path.join(dirpath, filename))
    return files

def get_audio_files(root_dir):
    """
    Recursively find audio files in the given directory, excluding already converted MP3 files.

    Parameters:
        root_dir (str): The root directory to search for audio files.

    Returns:
        list: List of paths to audio files (excluding .mp3 files).

    Supported audio formats:
        .flac, .wav, .aiff, .ape, .wv, .m4a, .ogg, .opus, .wma
    """
    files = []
    for dirpath, _, filenames in os.walk(root_dir):
        for filename in filenames:
            # Skip temporary files from previous runs
            if filename.endswith(('.tmp.mp3', '.tmp.m4a', '.tmp.flac')):
                continue
            if filename.lower().endswith(AUDIO_EXTS):
                # Skip already converted MP3 files
                if not filename.lower().endswith('.mp3'):
                    files.append(os.path.join(dirpath, filename))
    return files

def get_media_files(root_dir, media_type):
    if media_type == 'video':
        return get_video_files(root_dir)
    elif media_type == 'audio':
        return get_audio_files(root_dir)
    else:  # both
        return get_video_files(root_dir) + get_audio_files(root_dir)

def update_filename_resolution(filepath, target_resolution='1080p'):
    """
    Update filename to reflect new resolution, replacing high-resolution indicators.
    
    Args:
        filepath (str): Original file path
        target_resolution (str): Target resolution (default: '1080p')
    
    Returns:
        str: Updated file path with resolution indicator replaced
    """
    import re
    
    # Get directory, filename, and extension
    directory = os.path.dirname(filepath)
    filename = os.path.basename(filepath)
    name, ext = os.path.splitext(filename)
    
    # Apply resolution patterns
    updated_name = name
    for pattern, replacement in RESOLUTION_PATTERNS:
        # Use target_resolution instead of hardcoded replacement if pattern expects it
        if replacement == '1080p':
            replacement = target_resolution
        updated_name = re.sub(pattern, replacement, updated_name, flags=re.IGNORECASE)
    
    # If no pattern matched but we're downgrading, add resolution indicator
    if updated_name == name:  # No changes made
        # Check if we need to add resolution indicator
        # Add it before any quality indicators like WEBDL, BluRay, etc.
        quality_patterns = r'(\b(?:WEBDL|WEB-DL|BluRay|BDRip|DVDRip|HDRip)\b)'
        match = re.search(quality_patterns, updated_name, re.IGNORECASE)
        if match:
            # Insert before quality indicator
            updated_name = updated_name[:match.start()] + target_resolution + ' ' + updated_name[match.start():]
        else:
            # Just append to the end
            updated_name = updated_name + ' ' + target_resolution
    
    # Reconstruct the full path
    new_filename = updated_name + ext
    new_filepath = os.path.join(directory, new_filename)
    
    logging.info(f"Resolution filename update: {filename} -> {new_filename}")
    return new_filepath

def on_ram_disk(path):
    """True when path is on a tmpfs/ramfs mount (longest matching mount point)."""
    try:
        path = os.path.realpath(path)
        best, fstype = '', ''
        with open('/proc/mounts') as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mnt = parts[1].replace('\\040', ' ')
                if (path == mnt or path.startswith(mnt.rstrip('/') + '/')) and len(mnt) > len(best):
                    best, fstype = mnt, parts[2]
        return fstype in ('tmpfs', 'ramfs')
    except OSError:
        return False


def roomy_temp_dir(preferred, input_file):
    """TRANSCODE_TEMP_DIR, or /var/tmp when that is a RAM disk or too small
    for this file. On dnd and pluto /tmp is a 3.6 GB RAM disk: a big temp
    file there pushed dnd's Minecraft server into swap (2026-12-29)."""
    if preferred and on_ram_disk(preferred):
        logging.info(f"{preferred} is a RAM disk: using /var/tmp/mediabox-transcode")
        preferred = '/var/tmp/mediabox-transcode'
    try:
        # the output can outgrow the source (added 5.1/stereo tracks): NCIS S08E13,
        # 3.0 GB, ran a 3.6 GB /tmp out of room at 1.1x
        need = os.path.getsize(input_file) * 1.5 + (512 << 20)
    except OSError:
        need = 0
    for d in (preferred, '/var/tmp/mediabox-transcode'):
        try:
            os.makedirs(d, exist_ok=True)
            st = os.statvfs(d)
            if st.f_bavail * st.f_frsize >= need:
                if d != preferred:
                    logging.info(f"{preferred} is too small for this file: using {d}")
                return d
        except OSError:
            continue
    os.makedirs(preferred, exist_ok=True)
    return preferred


def audio_language_args(probe):
    """ffmpeg -metadata arguments setting each audio track's language to the
    one in the probe (after apply_heard has filled in what was heard)."""
    args, n = [], 0
    for st in probe.get('streams', []):
        if st.get('codec_type') != 'audio':
            continue
        lang = (st.get('tags') or {}).get('language')
        if lang:
            args += [f'-metadata:s:a:{n}', f'language={lang}']
        n += 1
    return args


def write_audio_languages(path, probe):
    """Rewrite an MP4 with its audio tracks' language tags set from the probe:
    a stream copy into "<stem>.tmp.mp4" beside it, then moved over it."""
    stem, ext = os.path.splitext(path)
    tmp = f"{stem}.tmp{ext}"
    cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', path,
           '-map', '0', '-map', '-0:d?', '-c', 'copy', '-map_metadata', '0', '-movflags', '+faststart',
           *audio_language_args(probe), tmp]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=1800)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def move_into_place(src, dst):
    """Move a finished temp file to its final name without a partial dst ever existing.

    Same filesystem: os.replace() (atomic, overwrites dst).
    Different filesystem (EXDEV, e.g. local /tmp -> NFS share on a remote worker):
    copy to "<dst stem>.tmp<ext>" beside dst, then os.replace() it into place,
    so cleanup scripts never see a half-copied x.mp4 next to its source.
    Returns True if a cross-filesystem copy was needed.
    """
    try:
        os.replace(src, dst)
        return False
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    stem, ext = os.path.splitext(dst)
    staging = f"{stem}.tmp{ext}"
    try:
        shutil.copy2(src, staging)
        os.replace(staging, dst)
    except BaseException:
        try:
            os.remove(staging)
        except OSError:
            pass
        raise
    os.remove(src)
    return True

def find_and_rename_supporting_files(original_path, new_path):
    """
    Find supporting files (subtitles, etc.) and rename them to match the new video filename.
    
    Args:
        original_path (str): Original video file path
        new_path (str): New video file path
    
    Returns:
        list: List of (old_path, new_path) tuples for renamed files
    """
    renamed_files = []
    
    if not os.path.exists(original_path):
        return renamed_files
    
    # Get base names without extensions
    original_dir = os.path.dirname(original_path)
    original_base = os.path.splitext(os.path.basename(original_path))[0]
    new_base = os.path.splitext(os.path.basename(new_path))[0]
    
    # Only proceed if the base names are actually different
    if original_base == new_base:
        return renamed_files
    
    # Look for supporting files in the same directory
    try:
        for filename in os.listdir(original_dir):
            # Check if this file starts with the original base name
            if filename.startswith(original_base):
                file_path = os.path.join(original_dir, filename)
                
                # Skip the original video file itself
                if file_path == original_path:
                    continue
                
                # Check if it's a supporting file type
                _, ext = os.path.splitext(filename)
                if ext.lower() in SUPPORTING_FILE_EXTENSIONS:
                    # Create new filename
                    suffix = filename[len(original_base):]  # Get everything after the base name
                    new_filename = new_base + suffix
                    new_file_path = os.path.join(original_dir, new_filename)
                    
                    # Rename the file
                    try:
                        os.rename(file_path, new_file_path)
                        renamed_files.append((file_path, new_file_path))
                        logging.info(f"Renamed supporting file: {filename} -> {new_filename}")
                    except OSError as e:
                        logging.warning(f"Could not rename supporting file {file_path}: {e}")
    
    except OSError as e:
        logging.warning(f"Could not list directory {original_dir} for supporting files: {e}")
    
    return renamed_files

def extract_pgs_subtitles(input_file, probe):
    """
    Extract PGS subtitles as separate .sup files.

    Parameters:
        input_file (str): Path to the input video file.
        probe (dict): ffmpeg.probe result containing stream information.

    Returns:
        list: List of paths to extracted .sup subtitle files.

    Note:
        PGS (Presentation Graphic Stream) subtitles are bitmap-based subtitles commonly found in Blu-ray media.
        This function extracts each PGS subtitle stream from the input file and saves it as a separate .sup file.
    """
    extracted_files = []
    
    for stream in probe['streams']:
        if stream['codec_type'] == 'subtitle' and stream.get('codec_name', '').lower() == 'hdmv_pgs_subtitle':
            idx = stream['index']
            lang = stream.get('tags', {}).get('language', 'unknown')
            disposition = stream.get('disposition', {})

            # Same rule as the text subtitles: English, or unlabeled forced tracks only
            unlabeled = lang.lower() in ('unknown', 'und', '')
            if not (_language(stream) == 'eng' or (unlabeled and disposition.get('forced', 0) == 1)):
                logging.info(f"Not extracting PGS subtitle stream {idx} ({lang}): not English")
                continue

            # Create descriptive filename
            base_name = os.path.splitext(input_file)[0]
            if disposition.get('forced', 0) == 1:
                suffix = f".forced.{lang}.sup" if lang != 'unknown' else ".forced.sup"
            else:
                suffix = f".{lang}.sup" if lang != 'unknown' else f".pgs_{idx}.sup"
            
            sup_filename = base_name + suffix
            
            try:
                extract_cmd = [
                    'ffmpeg', '-i', input_file, 
                    '-map', f'0:{idx}', 
                    '-c:s', 'copy', 
                    sup_filename, '-y'
                ]
                logging.info(f"Extracting PGS subtitle stream {idx} ({lang}) to: {sup_filename}")
                result = subprocess.run(extract_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                
                if result.returncode == 0:
                    extracted_files.append(sup_filename)
                    logging.info(f"Successfully extracted PGS subtitle to: {sup_filename}")
                    print(f"Extracted PGS subtitle: {os.path.basename(sup_filename)}")
                else:
                    logging.warning(f"Failed to extract PGS subtitle stream {idx}: {result.stderr}")
            except Exception as e:
                logging.warning(f"Error extracting PGS subtitle stream {idx}: {e}")
    
    return extracted_files

def five_one_pan(channels, layout):
    """pan channel mix that folds a 7.1 or 6.1 source down to 5.1
    (FL FR FC LFE BL BR), or None when the source needs no 5.1 or its
    layout isn't one we can map safely.

    7.1 (FL FR FC LFE BL BR SL SR): BL = BL + 0.7*SL, BR = BR + 0.7*SR.
    6.1 (FL FR FC LFE BC SL SR): BL = SL + 0.7*BC, BR = SR + 0.7*BC.
    6.1(back) (FL FR FC LFE BL BR BC): BL = BL + 0.7*BC, BR = BR + 0.7*BC.
    """
    front = 'c0=c0|c1=c1|c2=c2|c3=c3'
    if channels == 8:
        return f'{front}|c4=c4+0.7*c6|c5=c5+0.7*c7'
    if channels == 7 and layout == '6.1':
        return f'{front}|c4=c5+0.7*c4|c5=c6+0.7*c4'
    if channels == 7 and layout == '6.1(back)':
        return f'{front}|c4=c4+0.7*c6|c5=c5+0.7*c6'
    return None

def build_ffmpeg_command(input_file, probe=None, force_stereo=False, downgrade_resolution=False):
    """
    Build ffmpeg command-line arguments for transcoding the input file.
    Uses GPU acceleration when available, falls back to software encoding.
    Args:
        input_file (str): Path to the input media file.
        probe (dict, optional): ffmpeg.probe result. If None, probe will be called.
        force_stereo (bool): Force creation of enhanced stereo track even if stereo already exists.
        downgrade_resolution (bool): Downgrade video resolution to 1080p maximum if source is higher.
    Returns:
        list: A list of ffmpeg command-line arguments (excluding 'ffmpeg' and '-i' input).
    """
    if probe is None:
        try:
            probe = ffmpeg.probe(input_file)
        except ffmpeg.Error as e:
            print("ffprobe error:", e.stderr.decode())
            logging.error(f"ffprobe error for {input_file}: {e.stderr.decode()}")
            raise

    surround_idx = None
    kept_subs = []  # input stream indexes, in source order

    # Build audio stream index mapping (absolute index -> audio-relative index)
    audio_stream_map = {}
    audio_counter = 0
    for stream in probe['streams']:
        if stream['codec_type'] == 'audio':
            audio_stream_map[stream['index']] = audio_counter
            audio_counter += 1

    # Find surround sound audio streams and subtitle streams
    for stream in probe['streams']:
        if stream['codec_type'] == 'subtitle':
            idx = stream['index']
            lang = stream.get('tags', {}).get('language', '').lower()
            codec = stream.get('codec_name', '').lower()
            # Only include text-based subtitles for MP4
            # Only subtitles tagged English are kept
            if codec in ('subrip', 'srt', 'ass', 'ssa', 'mov_text'):
                if _language(stream) == 'eng':
                    kept_subs.append(idx)
            elif codec == 'hdmv_pgs_subtitle':
                logging.warning(f"Skipping PGS subtitle stream {idx} for MP4 output: will extract separately.")

    # One source track feeds every audio track in the output (7.1, 5.1 and
    # the dialogue stereo, as the source allows); all other audio is dropped.
    # The rules for picking it are in ffmpeg_probe.select_audio_source().
    audio_source = select_audio_source(probe)
    if audio_source is None:
        logging.warning("No English or unlabeled audio stream found")
    elif int(audio_source.get('channels', 0)) >= 6:
        surround_idx = audio_source['index']
        logging.info(f"Selected audio source stream {surround_idx}: "
                     f"{audio_source.get('channels')}ch {audio_source.get('codec_name')} "
                     f"({audio_source.get('tags', {}).get('language') or 'unlabeled, will tag as English'})")

    # Audio mapping
    audio_maps = []
    audio_labels = []
    filter_complex = []
    
    # Check if we should process surround audio and create additional tracks
    should_create_stereo = False
    should_create_51_from_71 = False  # 5.1 built from a 7.1 or 6.1 source
    fold_to_51 = None                 # its pan channel mix
    surround_has_processable_layout = False
    surround_channels = 0
    
    if surround_idx is not None:
        # Analyze the surround stream to determine what additional tracks to create
        for stream in probe['streams']:
            if stream['index'] == surround_idx and stream['codec_type'] == 'audio':
                channel_layout = stream.get('channel_layout', 'unknown')
                channels = int(stream.get('channels', 0))
                surround_channels = channels
                
                if channel_layout != 'unknown':
                    surround_has_processable_layout = True
                    
                    # 7.1 or 6.1 source: build the 5.1 from it
                    fold_to_51 = five_one_pan(channels, channel_layout)
                    if fold_to_51:
                        should_create_51_from_71 = True
                        logging.info(f"Will create 5.1 from {channels}-channel ({channel_layout}) surround stream {surround_idx}")

                    should_create_stereo = True
                    logging.info(f"Will create enhanced stereo from surround stream {surround_idx}")

                elif (channel_layout == 'unknown' or channel_layout == '' or 'channel_layout' not in stream) and channels == 6:
                    # 6-channel unknown or missing layout can be fixed with channelmap filter
                    surround_has_processable_layout = True
                    should_create_stereo = True
                    logging.info(f"Will create enhanced stereo from 6-channel unknown layout (fixable with channelmap) stream {surround_idx}")
                elif channel_layout == 'unknown' and channels == 8:
                    # 8-channel unknown layout - could be 7.1, but we can't process unknown layouts safely
                    surround_has_processable_layout = True
                    logging.info(f"8-channel unknown layout detected - will preserve but cannot create additional tracks")
                else:
                    logging.info(f"Skipping additional track creation from surround stream {surround_idx} - unknown channel layout")
                break
    
    if surround_idx is not None:
        # Determine language tagging: English for both tagged and untagged streams
        surround_lang = 'eng'  # Always tag as English since we only accept English/unlabeled
        
        for stream in probe['streams']:
            if stream['index'] == surround_idx and stream['codec_type'] == 'audio':
                original_lang = stream.get('tags', {}).get('language', '').lower()
                if original_lang == 'eng':
                    logging.info(f"Surround stream {surround_idx} already tagged as English")
                elif not original_lang or original_lang == 'und':
                    logging.info(f"Surround stream {surround_idx} has no language tag - tagging as English")
                else:
                    # This shouldn't happen due to our selection logic above, but just in case
                    logging.warning(f"Surround stream {surround_idx} has language '{original_lang}' - forcing to English")
                break
        
        # Always map surround channel - apply channelmap fix for 6-channel unknown layouts
        # Check if this surround stream needs channelmap filter
        # IMPORTANT: Many 6-channel files have MISSING channel_layout field (not "unknown", just absent)
        # FFmpeg can auto-detect these as 5.1, but pan filter needs explicit layout definition
        needs_channelmap_fix = False
        for stream in probe['streams']:
            if stream['index'] == surround_idx and stream['codec_type'] == 'audio':
                # Don't use default 'unknown' - check if key exists
                has_layout = 'channel_layout' in stream
                channel_layout = stream.get('channel_layout', '') if has_layout else None
                channels = int(stream.get('channels', 0))
                # Apply channelmap for: missing layout, unknown layout, or empty layout
                # All three cases need channelmap to define explicit 5.1 layout for downstream filters
                if (channel_layout is None or channel_layout == 'unknown' or channel_layout == '') and channels == 6:
                    needs_channelmap_fix = True
                    logging.info(f"Stream {surround_idx}: 6-channel with {('missing' if channel_layout is None else repr(channel_layout))} layout - will apply channelmap")
                    break
        
        # Always map the original surround stream to preserve it alongside any created tracks
        map_original_surround = True
        
        if needs_channelmap_fix:
            # Use filter_complex with channelmap to fix unknown 6-channel layout
            if not filter_complex:
                filter_complex = ['-filter_complex']
            
            # Add channelmap filter to fix the unknown 6-channel layout to 5.1
            # Use audio-relative index to handle files where audio streams come before video
            audio_idx = audio_stream_map.get(surround_idx, surround_idx)
            
            # CRITICAL FIX: When creating stereo from channelmap output, must use asplit
            # Problem: Some 6-channel files have missing channel_layout metadata (not "unknown", just missing)
            # Solution: Apply channelmap to define layout, then asplit to create two branches:
            #   1. [fixed_surround] - for preserving the original 5.1 audio
            #   2. [for_stereo] - for passing to the pan filter to create enhanced stereo
            # Without asplit, trying to map [fixed_surround] fails because it's consumed by the pan filter
            # Fixed: Nov 2025 - Issue with Luca (2021) and other files with missing channel_layout
            if should_create_stereo:
                channelmap_filter = f'[0:a:{audio_idx}]channelmap=0-FL|1-FR|2-FC|3-LFE|4-BL|5-BR:channel_layout=5.1,asplit=2[fixed_surround][for_stereo]'
                logging.info(f"Using channelmap with asplit to preserve original and create stereo from stream {surround_idx}")
            else:
                channelmap_filter = f'[0:a:{audio_idx}]channelmap=0-FL|1-FR|2-FC|3-LFE|4-BL|5-BR:channel_layout=5.1[fixed_surround]'
            
            if len(filter_complex) == 1:  # Only has '-filter_complex'
                filter_complex.append(channelmap_filter)
            else:
                # Append to existing filter_complex
                filter_complex[1] = filter_complex[1] + ';' + channelmap_filter
                
            if map_original_surround:
                audio_maps += ['-map', '[fixed_surround]']
                logging.info(f"Mapping surround stream {surround_idx} (audio stream {audio_idx}) with channelmap filter to fix unknown 6-channel layout to 5.1")
        else:
            if map_original_surround:
                audio_idx = audio_stream_map.get(surround_idx, surround_idx)
                audio_maps += ['-map', f'0:a:{audio_idx}']
                if surround_has_processable_layout:
                    logging.info(f"Mapping surround stream {surround_idx} (audio stream {audio_idx}) with processable channel layout (will re-encode)")
                else:
                    logging.info(f"Mapping surround stream {surround_idx} (audio stream {audio_idx}) with unknown channel layout (will stream copy to preserve quality)")
            # Original surround stream is always preserved alongside any created tracks
        
        # Add metadata for original surround if we're mapping it
        if map_original_surround:
            # Set title based on channel count
            if surround_channels == 8:
                surround_title = '7.1 Surround'
            elif surround_channels == 7:
                surround_title = '6.1 Surround'
            elif surround_channels == 6:
                surround_title = '5.1 Surround'
            else:
                surround_title = 'Surround'
            audio_labels += ['-metadata:s:a:0', f'title={surround_title}', '-metadata:s:a:0', f'language={surround_lang}']
            next_audio_idx = 1
        else:
            next_audio_idx = 0  # Start from 0 if we're not mapping original surround
        
        # Create 5.1 from 7.1 if needed (done first so stereo can use it)
        audio_idx = audio_stream_map.get(surround_idx, surround_idx)
        # If channelmap was used with asplit, use the [for_stereo] branch
        if needs_channelmap_fix and should_create_stereo:
            surround_source_for_stereo = '[for_stereo]'
        elif needs_channelmap_fix:
            surround_source_for_stereo = '[fixed_surround]'
        else:
            surround_source_for_stereo = f'[0:a:{audio_idx}]'
        
        if should_create_51_from_71:
            # Create 5.1 from 7.1 or 6.1 by folding the extra channels into the
            # back pair (mix from five_one_pan; front channels untouched)
            source_for_51 = '[fixed_surround]' if needs_channelmap_fix else f'[0:a:{audio_idx}]'
            
            if should_create_stereo:
                # Need to create both 5.1 and stereo - use asplit to duplicate the 5.1 signal
                create_51_filter = f'{source_for_51}pan=5.1|{fold_to_51}[surround_51_tmp]; [surround_51_tmp]asplit=2[surround_51][for_stereo]'
                surround_source_for_stereo = '[for_stereo]'
            else:
                # Only creating 5.1, no need for asplit
                create_51_filter = f'{source_for_51}pan=5.1|{fold_to_51}[surround_51]'
                surround_source_for_stereo = '[surround_51]'
            
            if not filter_complex:
                filter_complex = ['-filter_complex', create_51_filter]
            else:
                filter_complex[1] = filter_complex[1] + '; ' + create_51_filter
                
            audio_maps += ['-map', '[surround_51]']
            audio_labels += [f'-metadata:s:a:{next_audio_idx}', 'title=5.1 Surround', f'-metadata:s:a:{next_audio_idx}', f'language={surround_lang}']
            next_audio_idx += 1
            
            logging.info(f"Created 5.1 surround track from {surround_channels}-channel source, will use for stereo creation")
        
        # Create enhanced stereo from surround if conditions are met
        if should_create_stereo:
            # Enhanced stereo downmix with boosted center channel for better dialogue clarity
            # Original formula: c0=0.4*c0+0.283*c2+0.4*c4|c1=0.4*c1+0.283*c3+0.4*c5
            # Enhanced formula: boost center from 0.283 to 0.5 for better dialogue, reduce surrounds slightly
            # Note: Center channel boost only applied to stereo downmix, not to 5.1 creation
            stereo_filter = f'{surround_source_for_stereo}pan=stereo|c0={FRONT_MIX}*c0+{CENTER_BOOST}*c2+{SURROUND_MIX}*c4|c1={FRONT_MIX}*c1+{CENTER_BOOST}*c2+{SURROUND_MIX}*c5,acompressor=level_in=1.5:threshold={COMPRESSOR_THRESHOLD}:ratio={COMPRESSOR_RATIO}:attack={COMPRESSOR_ATTACK}:release={COMPRESSOR_RELEASE}[aout]'
            
            if surround_channels == 8:
                logging.info(f"Creating enhanced stereo from 7.1/5.1 with boosted center channel ({CENTER_BOOST}) and compression (R{COMPRESSOR_RATIO}) for better dialogue")
            else:  # 5.1 or 6-channel input
                logging.info(f"Creating enhanced stereo from 5.1 with boosted center channel ({CENTER_BOOST}) and compression (R{COMPRESSOR_RATIO}) for better dialogue")
            
            if not filter_complex:
                filter_complex = ['-filter_complex', stereo_filter]
            else:
                # Append to existing filter_complex
                filter_complex[1] = filter_complex[1] + '; ' + stereo_filter
                
            audio_maps += ['-map', '[aout]']
            # Generated stereo track gets English language tag and appropriate title with filter settings
            if force_stereo:
                stereo_title = FORCE_STEREO_TITLE
            else:
                stereo_title = ENHANCED_STEREO_TITLE
            audio_labels += [f'-metadata:s:a:{next_audio_idx}', f'title={stereo_title}', f'-metadata:s:a:{next_audio_idx}', 'language=eng']
    
    if surround_idx is None and audio_source is not None:
        # No surround source: keep the one best English (or unlabeled) track
        audio_idx = audio_stream_map[audio_source['index']]
        logging.info(f"Using audio stream {audio_source['index']} (audio stream {audio_idx}) as the only audio track")
        audio_maps += ['-map', f'0:a:{audio_idx}']
        audio_labels += ['-metadata:s:a:0', f'title={STANDARD_STEREO_TITLE}', '-metadata:s:a:0', 'language=eng']

    # Subtitle mapping (English only, text-based), in source order
    subtitle_maps = []
    subtitle_codecs = []
    for sub_idx, idx in enumerate(kept_subs):
        subtitle_maps += ['-map', f'0:{idx}']
        subtitle_codecs += [f'-c:s:{sub_idx}', 'mov_text']

    # Detect video resolution and determine if scaling is needed
    video_width = 0
    video_height = 0
    needs_scaling = False
    scale_filter = ''
    
    if downgrade_resolution:
        for stream in probe['streams']:
            if stream['codec_type'] == 'video':
                video_width = int(stream.get('width', 0))
                video_height = int(stream.get('height', 0))
                break
        
        # Check if resolution is higher than 1080p
        if video_height > 1080:
            needs_scaling = True
            # Calculate scaling while preserving aspect ratio
            # Scale to 1080p height, let width adjust proportionally
            scale_filter = 'scale=-2:1080'  # -2 ensures width is even number
            logging.info(f"Video resolution {video_width}x{video_height} will be downgraded to 1080p")
        elif video_width > 1920:  # Handle ultra-wide scenarios
            needs_scaling = True
            scale_filter = 'scale=1920:-2'  # Scale width to 1920, adjust height proportionally
            logging.info(f"Video resolution {video_width}x{video_height} will be downgraded to 1920px width")
    
    # Detect HDR content
    hdr_info = detect_hdr_video(probe)
    
    # Build tone mapping filter if HDR detected
    video_filter = None
    if hdr_info['is_hdr']:
        logging.info(f"🎨 HDR content detected: {hdr_info['hdr_type']}")
        logging.info(f"   Color: {hdr_info['color_primaries']}, Transfer: {hdr_info['color_transfer']}, {hdr_info['bit_depth']}-bit")
        
        # Build tone mapping filter (with optional scaling)
        video_filter = build_hdr_tonemap_filter(hdr_info, scale_filter if needs_scaling else None)
        
        # Reset scaling flag since it's now in the tone map filter
        if needs_scaling:
            needs_scaling = False
            scale_filter = None
            
        logging.info(f"✅ HDR→SDR tone mapping will be applied")
    elif needs_scaling:
        # No HDR, but we have scaling
        video_filter = scale_filter
    
    # Detect hardware acceleration capabilities
    hwaccel = detect_hardware_acceleration()
    
    # Check if source is 2160p (4K) - these often have color space issues with hardware encoding
    is_2160p_source = (video_height >= 2160 or video_width >= 3840)
    
    # Build video encoding args based on available acceleration
    # NOTE: HDR tone mapping AND 2160p downscaling require software encoding for proper color handling
    video_args = []
    if hdr_info['is_hdr']:
        # Force software encoding for HDR tone mapping (zscale not supported in VAAPI)
        if video_filter:
            video_args = ['-c:v', 'libx264', '-vf', video_filter, '-crf', '23', '-preset', 'medium',
                         '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        else:
            video_args = ['-c:v', 'libx264', '-crf', '23', '-preset', 'medium',
                         '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        logging.info(f"Using software encoding for HDR tone mapping with BT.709 color correction")
    elif is_2160p_source:
        # Force software encoding for ALL 2160p sources to prevent color issues (pink gradients)
        # VAAPI has color space handling issues with WEBDL 2160p sources that have missing/incorrect metadata
        # This applies whether downscaling to 1080p OR keeping at 2160p
        if video_filter:
            video_args = ['-c:v', 'libx264', '-vf', video_filter, '-crf', '23', '-preset', 'medium',
                         '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        else:
            video_args = ['-c:v', 'libx264', '-crf', '23', '-preset', 'medium',
                         '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        if needs_scaling:
            logging.info(f"Using software encoding for 2160p→1080p downscaling with BT.709 color correction (prevents pink gradients)")
        else:
            logging.info(f"Using software encoding for 2160p with BT.709 color correction (prevents pink gradients)")
    elif hwaccel['method'] == 'vaapi':
        if needs_scaling:
            # VAAPI scaling - insert scale before hwupload
            vaapi_extra_args = ['-vaapi_device', vaapi_device(), '-vf', f'{scale_filter},format=nv12,hwupload']
        else:
            vaapi_extra_args = hwaccel['extra_args']
        video_args = ['-c:v', hwaccel['encoder']] + vaapi_extra_args + ['-qp', '23',
                     '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        logging.info(f"Using VAAPI hardware acceleration{' with resolution scaling' if needs_scaling else ''}")
    elif hwaccel['method'] == 'software_optimized':
        if needs_scaling:
            software_extra_args = hwaccel['extra_args'] + ['-vf', scale_filter]
        else:
            software_extra_args = hwaccel['extra_args']
        video_args = ['-c:v', hwaccel['encoder']] + software_extra_args + ['-crf', '23',
                     '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        logging.info(f"Using optimized software encoding{' with resolution scaling' if needs_scaling else ''}")
    else:
        # Basic fallback
        if needs_scaling:
            video_args = ['-c:v', 'libx264', '-vf', scale_filter, '-crf', '23', '-preset', 'fast',
                         '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        else:
            video_args = ['-c:v', 'libx264', '-crf', '23', '-preset', 'fast',
                         '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv']
        logging.info(f"Using basic software encoding{' with resolution scaling' if needs_scaling else ''}")

    # Software x264 keeps a 10-bit source 10-bit (High 10 profile, which most
    # TVs and streaming boxes can't decode, and which breaks the 8-bit rule, so
    # the library scan would queue the file again and again): always 8-bit 4:2:0
    if video_args[:2] == ['-c:v', 'libx264'] and '-pix_fmt' not in video_args:
        video_args += ['-pix_fmt', 'yuv420p']

    # 8-bit SDR H.264 that needs no scaling or tone mapping is already the
    # target video: copy it (only the tracks change) and stamp BT.709 color
    # tags in the bitstream, which is what the re-encode would have written
    src_video = next((s for s in probe['streams'] if s['codec_type'] == 'video'), None)
    if (src_video and src_video.get('codec_name') == 'h264' and src_video.get('pix_fmt') == 'yuv420p'
            and not hdr_info['is_hdr'] and not video_filter):
        video_args = ['-c:v', 'copy', '-bsf:v',
                      'h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1']
        logging.info("Source video is already 8-bit SDR H.264: copying it, no re-encode")

    # Check if we have any audio to process
    has_audio = bool(audio_maps)
    
    # Build ffmpeg args
    # Build individual codec and channel layout args for each mapped audio stream
    audio_codec_args = []
    channel_layout_args = []
    output_audio_idx = 0
    
    # Map input streams to their output positions and set appropriate codecs/layouts
    for i in range(0, len(audio_maps), 2):
        if audio_maps[i] == '-map':
            map_spec = audio_maps[i+1]
            if map_spec.startswith('0:') and not map_spec.startswith('['):  # Direct stream mapping (not filter output)
                # Every mapped track occupies an output slot, even if we can't
                # resolve it below - otherwise later tracks' codec/layout args
                # land on the wrong output stream
                this_output_idx = output_audio_idx
                output_audio_idx += 1
                # Maps are audio-relative ('0:a:N', the Nth audio stream), but
                # accept absolute ('0:N') too
                parts = map_spec.split(':')
                audio_streams = [st for st in probe['streams'] if st['codec_type'] == 'audio']
                try:
                    if len(parts) == 3 and parts[1] == 'a':
                        matched = [audio_streams[int(parts[2])]]
                    else:
                        matched = [st for st in audio_streams if st['index'] == int(parts[1])]
                except (ValueError, IndexError):
                    logging.warning(f"Could not resolve audio map '{map_spec}'; leaving ffmpeg defaults for output audio stream {this_output_idx}")
                    matched = []
                for stream in matched:
                    original_layout = stream.get('channel_layout', '')
                            
                    # Decide codec: fix unknown/missing layouts using channelmap filter for 6-channel audio, aac for known layouts
                    if original_layout == 'unknown' or original_layout == '':
                        # For 6-channel audio with unknown layout, use channelmap filter to fix to 5.1
                        if stream.get('channels', 0) == 6:
                            audio_codec_args.extend([f'-c:a:{this_output_idx}', 'aac', f'-b:a:{this_output_idx}', AAC_BITRATE_51])
                            logging.info(f"Fixing unknown 6-channel layout using channelmap filter to 5.1 for output audio stream {this_output_idx}")
                        else:
                            # For other channel counts with unknown layout, use stream copy
                            audio_codec_args.extend([f'-c:a:{this_output_idx}', 'copy'])
                            logging.info(f"Using stream copy for output audio stream {this_output_idx} (unknown layout, not 6-channel)")
                    else:
                        # Re-encode with AAC and preserve channel layout
                        audio_codec_args.extend([f'-c:a:{this_output_idx}', 'aac', f'-b:a:{this_output_idx}',
                                                 aac_bitrate(stream.get('channels'))])
                        if original_layout:
                            # Normalize common layout names for FFmpeg compatibility
                            if original_layout == '5.1(side)':
                                original_layout = '5.1'
                            elif original_layout == '7.1(wide)':
                                original_layout = '7.1'
                                    
                            channel_layout_args.extend([f'-ch_layout:a:{this_output_idx}', original_layout])
                            logging.info(f"Re-encoding and preserving channel layout '{original_layout}' for output audio stream {this_output_idx}")
                    break
            elif map_spec.startswith('['):  # Filter output (created tracks like 5.1 from 7.1, stereo, etc.)
                # Filter-generated tracks always use AAC with quality settings
                if map_spec == '[aout]':  # Enhanced stereo track
                    audio_codec_args.extend([f'-c:a:{output_audio_idx}', 'aac', f'-q:a:{output_audio_idx}', AAC_QUALITY_VBR])
                else:  # Other generated tracks (5.1 from 7.1, fixed 5.1 layouts)
                    audio_codec_args.extend([f'-c:a:{output_audio_idx}', 'aac', f'-b:a:{output_audio_idx}', AAC_BITRATE_51])
                
                # Set appropriate channel layout for filter outputs
                if map_spec in ('[surround_51]', '[fixed_surround]'):
                    channel_layout_args.extend([f'-ch_layout:a:{output_audio_idx}', '5.1'])
                    logging.info(f"Setting 5.1 channel layout for created 5.1 track (output stream {output_audio_idx})")
                elif map_spec == '[aout]':
                    channel_layout_args.extend([f'-ch_layout:a:{output_audio_idx}', 'stereo'])
                    logging.info(f"Setting stereo channel layout for created stereo track (output stream {output_audio_idx})")
                
                output_audio_idx += 1
    
    args = [
        '-map', '0:v:0',  # First video stream
        *filter_complex,
        *audio_maps,
        *audio_labels,
        *subtitle_maps,
        *subtitle_codecs,
        *video_args,
        '-threads', FFMPEG_THREADS,
        *audio_codec_args,  # Individual codec settings per audio stream
        *channel_layout_args,  # Preserve original channel layouts
        '-y',  # Overwrite output
        '-movflags', 'faststart'
    ]
    
    return args, has_audio

def build_audio_ffmpeg_command(input_file, probe=None):
    """
    Build ffmpeg command-line arguments for converting audio files to MP3.
    Args:
        input_file (str): Path to the input audio file.
        probe (dict, optional): ffmpeg.probe result. If None, probe will be called.
    Returns:
        list: A list of ffmpeg command-line arguments (excluding 'ffmpeg' and '-i' input).
    """
    if probe is None:
        try:
            probe = ffmpeg.probe(input_file)
        except ffmpeg.Error as e:
            print("ffprobe error:", e.stderr.decode())
            logging.error(f"ffprobe error for {input_file}: {e.stderr.decode()}")
            raise

    # Build ffmpeg args for MP3 conversion with high quality settings
    args = [
        '-map', '0:a',  # Only map audio streams, skip cover art (often corrupted)
        '-vn',  # Explicitly disable video/cover art output
        '-c:a', 'libmp3lame',
        '-b:a', '320k',
        '-y'  # Overwrite output
    ]
    
    # Preserve metadata if available
    for stream in probe.get('streams', []):
        if stream['codec_type'] == 'audio':
            # Copy common audio metadata
            break
    
    # Copy metadata tags
    args.extend(['-map_metadata', '0'])
    
    return args

def transcode_file(input_file, force_stereo=False, downgrade_resolution=False,
                   file_lock=None, on_poll=None):
    """Convert one file. Returns a status string:
    'converted', 'skipped' (nothing to do), 'locked' (another process has it),
    'failed' (see transcode_file.last_error), 'rejected' (the source can't be
    converted at all, e.g. Dolby Vision profile 5; reason in last_error) or
    'aborted' (on_poll asked to stop).

    file_lock: a FileLock the caller already holds (the transcode worker owns the
    lock so it can delete its job file before releasing it). When given, this
    function neither takes nor releases a lock.
    on_poll: passed to busy_guard.run_guarded (worker heartbeat / takeover).
    """
    transcode_file.last_error = None
    # Nothing in the library stays above 1080p: 4K is scaled down whatever the
    # job asked (re-encoding 4K at 4K takes many hours and makes bigger files)
    downgrade_resolution = True
    owns_lock = file_lock is None
    # Step 1: Try to acquire lock file
    if owns_lock and FILELOCK_AVAILABLE:
        file_lock = FileLock(input_file, timeout=1800)  # 30 minute timeout

        if not file_lock.acquire(wait=False):
            # Lock exists - skip this file
            lock_info = file_lock.get_lock_info()
            if lock_info:
                locked_by = lock_info.get('hostname', 'unknown')
                logging.info(f"⏭️  Skipping {os.path.basename(input_file)} - locked by {locked_by}")
                print(f"⏭️  Skipping {os.path.basename(input_file)} - already being processed by {locked_by}")
            else:
                logging.info(f"⏭️  Skipping {os.path.basename(input_file)} - lock exists")
                print(f"⏭️  Skipping {os.path.basename(input_file)} - already being processed")
            return 'locked'

        logging.info(f"🔒 Lock acquired for: {os.path.basename(input_file)}")
    
    try:
        # Step 2: Check if file needs conversion using rule-based evaluation
        conversion_needed = True
        conversion_reasons = []

        # Check cache and evaluate current rules against cached file properties
        if DATABASE_AVAILABLE and hasattr(transcode_file, 'db'):
            fingerprint = transcode_file.db.get_file_fingerprint(input_file)
            if fingerprint and transcode_file.db.has_cached_probe(fingerprint):
                # Use the new needs_conversion() function that evaluates rules dynamically
                conversion_needed, conversion_reasons = transcode_file.db.needs_conversion(
                    fingerprint,
                    force_stereo=force_stereo,
                    downgrade_resolution=downgrade_resolution
                )
                if conversion_needed:
                    logging.info(f"Conversion needed for {os.path.basename(input_file)}: {', '.join(conversion_reasons)}")
            else:
                # No cache entry, needs processing
                conversion_needed = True
                conversion_reasons = ['not_cached']
        else:
            # No database, assume needs processing
            conversion_needed = True
            conversion_reasons = ['no_database']

        # Step 3: Verify lock is still ours (critical check)
        if file_lock and not file_lock._verify_our_lock():
            # Someone else took over our lock - abort
            logging.info(f"⏭️  Lock no longer ours for {os.path.basename(input_file)} - aborting")
            print(f"⏭️  Lock changed ownership - skipping {os.path.basename(input_file)}")
            return 'locked'
        
        # Step 4: Take action based on conversion need and lock ownership
        if not conversion_needed:
            # File doesn't need conversion - remove lock and skip
            logging.info(f"⏭️  No conversion needed for {os.path.basename(input_file)}")
            print(f"⏭️  Skipping {os.path.basename(input_file)} - already converted")
            return 'skipped'
        
        # File needs conversion and we own the lock - proceed
        logging.info(f"� Processing {os.path.basename(input_file)} - conversion needed")
        
        # Continue with normal conversion logic...
        # Determine if this is a video or audio file
        is_video = input_file.lower().endswith(VIDEO_EXTS)
        is_audio = input_file.lower().endswith(AUDIO_EXTS)
        
        if not is_video and not is_audio:
            logging.warning(f"Unsupported file format: {input_file}")
            print(f"Unsupported file format: {input_file}")
            return 'skipped'

        # Determine target format and extension
        if is_video:
            target_ext = '.mp4'
        else:  # is_audio
            target_ext = '.mp3'
        
        # Update filename for resolution downgrade if needed
        base = os.path.splitext(input_file)[0]
        if is_video and downgrade_resolution:
            # Check if we actually need to downgrade (will be determined later from probe data)
            potential_new_path = update_filename_resolution(input_file, '1080p')
            potential_base = os.path.splitext(potential_new_path)[0]
            # We'll finalize this decision after we check the actual video resolution
            base_for_resolution_downgrade = potential_base
        else:
            base_for_resolution_downgrade = base
        
        final_output_file = base + target_ext
        
        # Always use temp file for atomic operations to prevent corrupted files
        # This addresses Issue #30 - incomplete output files after interruption
        
        # TRANSCODE_TEMP_DIR: encode to local disk (the mercury worker sets it so
        # the share only ever sees the finished file, copied in by move_into_place)
        forced_temp_dir = os.environ.get('TRANSCODE_TEMP_DIR')
        if forced_temp_dir:
            forced_temp_dir = roomy_temp_dir(forced_temp_dir, input_file)
            temp_filename = os.path.basename(base)
            output_file = os.path.join(forced_temp_dir, f"{temp_filename}.tmp{target_ext}")
            logging.info(f"Using local temp dir: {output_file}")
        # Windows network drive fix: Use local temp dir for large transcoding operations
        elif is_network_drive(input_file):
            # Network drive detected - use local temp directory to avoid SMB/CIFS muxing issues
            temp_dir = tempfile.gettempdir()
            temp_filename = os.path.basename(input_file)
            if temp_filename.endswith(target_ext):
                temp_filename = temp_filename[:-len(target_ext)]
            temp_output_file = os.path.join(temp_dir, f"{temp_filename}.tmp{target_ext}")
            output_file = temp_output_file
            logging.info(f"🌐 Network drive detected - using local temp: {temp_output_file}")
        else:
            # Local drive - use same directory temp file
            temp_output_file = base + '.tmp' + target_ext
            output_file = temp_output_file
        
        # Check if we're transcoding to the same filename (for logging purposes)
        try:
            same_file = os.path.samefile(input_file, final_output_file)
        except Exception:
            # Fallback to case-insensitive comparison if samefile fails (e.g., file doesn't exist yet)
            same_file = input_file.lower() == final_output_file.lower()
            
        global unfinished_output_file
        unfinished_output_file = output_file

        # Check if conversion is needed
        try:
            # Try to use cached probe data if available
            fingerprint = None
            probe = None
            using_cache = False
        
            if DATABASE_AVAILABLE and hasattr(transcode_file, 'db'):
                fingerprint = transcode_file.db.get_file_fingerprint(input_file)
                if fingerprint and transcode_file.db.has_cached_probe(fingerprint):
                    probe = transcode_file.db.get_cached_probe(fingerprint)
                    if probe:
                        using_cache = True
                        logging.info(f"Using cached probe data for: {input_file}")
                        print(f"📦 Using cached metadata for: {os.path.basename(input_file)}")
        
            # If no cache, do normal ffmpeg probe
            if probe is None:
                probe = ffmpeg.probe(input_file)
                logging.info(f"Probed file (no cache): {input_file}")
            
                # Store probe in database for future use
                if DATABASE_AVAILABLE and hasattr(transcode_file, 'db') and fingerprint:
                    try:
                        transcode_file.db.store_probe(fingerprint, probe)
                        logging.info(f"📦 Cached probe data for future use")
                    except Exception as e:
                        logging.warning(f"Failed to cache probe data: {e}")
        
            if is_video:
                # No track tagged English: listen to what's really spoken before
                # trusting "untagged = English" or rejecting a "foreign" one
                heard_changes = []
                hear = streams_to_hear(probe)
                if hear:
                    heard = detect_language.ask(input_file, hear)
                    if heard is None:
                        logging.info("Couldn't listen to the audio (no Whisper here); going by the tags")
                    else:
                        heard_changes = apply_heard(probe, heard)
                        for change in heard_changes or ['tags match what is spoken']:
                            logging.info(f"🎧 {change}")
                        logging.info("🎧 heard: " + "; ".join(f"stream {k}: {v.get('lang') or 'not sure'} ({', '.join(v.get('votes', []))})"
                                                             for k, v in heard.items()))

                # A source no conversion can fix: the worker asks the *arr app for another release
                reject = unconvertible_reason(probe, video_file=True)
                if reject:
                    logging.warning(f"Rejecting {input_file}: {reject}")
                    transcode_file.last_error = reject
                    return 'rejected'

                # Video file logic (existing)
                vcodec = next((s['codec_name'] for s in probe['streams'] if s['codec_type'] == 'video'), None)
                audio_codecs = [s['codec_name'] for s in probe['streams'] if s['codec_type'] == 'audio']
                all_aac = all(codec == 'aac' for codec in audio_codecs) if audio_codecs else True
            
                # Initialize processing flags that will be checked later
                needs_resolution_downgrade = False
                needs_color_metadata_fix = False
                needs_audio_metadata_fix = False
                has_non_english_audio = False
                
                # Check if we have surround sound and what additional tracks might be needed
                has_surround = False
                has_stereo = False
                has_51 = False
                has_71 = False
                has_processable_surround = False
            
                for stream in probe['streams']:
                    if stream['codec_type'] == 'audio':
                        channels = int(stream.get('channels', 0))
                        channel_layout = stream.get('channel_layout', 'unknown')
                    
                        if channels == 2:
                            has_stereo = True
                        elif channels == 6:
                            has_surround = True
                            has_51 = True
                            if channel_layout != 'unknown':
                                has_processable_surround = True
                        elif channels == 8:
                            has_surround = True
                            has_71 = True
                            if channel_layout != 'unknown':
                                has_processable_surround = True
            
                # Determine what tracks need to be created
                # Check if we need enhanced stereo based on existing tracks with current settings
                has_enhanced_stereo = False
                if has_stereo:
                    for stream in probe['streams']:
                        if (stream['codec_type'] == 'audio' and 
                            int(stream.get('channels', 0)) == 2):
                            track_title = stream.get('tags', {}).get('title', '')
                            current_settings_pattern = f'C{CENTER_BOOST}-R{COMPRESSOR_RATIO}'
                            if current_settings_pattern in track_title or 'Dialogue-' + current_settings_pattern in track_title:
                                has_enhanced_stereo = True
                                logging.info(f"Found existing enhanced stereo with current settings: '{track_title}'")
                                break
                            elif 'English Stereo' in track_title and ('AAC-VBR' in track_title or 'Enhanced' in track_title):
                                logging.info(f"Found enhanced stereo with outdated settings: '{track_title}' - will re-process")
            
                needs_stereo_track = has_processable_surround and (not has_enhanced_stereo or force_stereo)
                needs_51_from_71 = has_71 and not has_51 and has_processable_surround
            
                # Check if audio metadata needs fixing or non-English audio present
                for stream in probe['streams']:
                    if stream['codec_type'] == 'audio':
                        lang = stream.get('tags', {}).get('language', '').lower()
                    
                        # Check for non-English audio that should be removed
                        # Treat 'und' (undefined) as unlabeled, not non-English
                        if _language(stream) not in ('eng', ''):
                            has_non_english_audio = True
                            logging.info(f"Found non-English audio stream (language: {lang}) that needs removal")
                    
                        # Check for missing language tags on English-compatible streams
                        elif not lang or lang == 'und':  # Unlabeled or undefined stream that should be tagged as English
                            needs_audio_metadata_fix = True
                            logging.info(f"Found unlabeled audio stream that needs English language tag")
            
                # Check if resolution downgrading is needed
                if downgrade_resolution:
                    for stream in probe['streams']:
                        if stream['codec_type'] == 'video':
                            video_width = int(stream.get('width', 0))
                            video_height = int(stream.get('height', 0))
                            if video_height > 1080 or video_width > 1920:
                                needs_resolution_downgrade = True
                                logging.info(f"Resolution {video_width}x{video_height} exceeds 1080p - downgrading needed")
                            
                                # Update final output filename to reflect new resolution
                                final_output_file = base_for_resolution_downgrade + target_ext
                                temp_output_file = base_for_resolution_downgrade + '.tmp' + target_ext
                                if forced_temp_dir:
                                    temp_output_file = os.path.join(
                                        forced_temp_dir, os.path.basename(temp_output_file))
                                output_file = temp_output_file
                                unfinished_output_file = output_file
                                logging.info(f"Output filename updated for resolution downgrade: {os.path.basename(final_output_file)}")
                            break
            
                # Check if video has proper color metadata (bt709 for SDR content)
                needs_10bit_conversion = False
                for stream in probe['streams']:
                    if stream['codec_type'] == 'video':
                        color_primaries = stream.get('color_primaries', '')
                        color_trc = stream.get('color_transfer', '')
                        colorspace = stream.get('color_space', '')
                        pix_fmt = stream.get('pix_fmt', '')
                        
                        # Check for 10-bit pixel format (causes pink screens on many players)
                        # IMPORTANT: yuv420p10le must be converted to yuv420p (8-bit)
                        if '10le' in pix_fmt or '10be' in pix_fmt:
                            needs_10bit_conversion = True
                            logging.info(f"10-bit pixel format detected ({pix_fmt}) - needs conversion to 8-bit")
                        
                        # Check if this is HDR content (which will be tone-mapped)
                        is_hdr_content = (color_trc in ['smpte2084', 'arib-std-b67'] or 
                                         (color_primaries == 'bt2020' and '10' in pix_fmt))
                        
                        # For SDR content, verify bt709 colorspace is set
                        if not is_hdr_content:
                            if (color_primaries != 'bt709' or color_trc != 'bt709' or colorspace != 'bt709'):
                                needs_color_metadata_fix = True
                                logging.info(f"Color metadata needs correction: primaries={color_primaries}, trc={color_trc}, space={colorspace}")
                        break
                
                # Enhanced skip logic - only skip if format AND metadata are perfect AND not forcing stereo AND not downgrading resolution
                # IMPORTANT: Only skip .mp4 files - always convert .mkv to .mp4 for space savings
                is_already_mp4 = input_file.lower().endswith('.mp4')
                track_issues = track_rule_issues(probe)
                if (vcodec == 'h264' and all_aac and is_already_mp4 and not track_issues and
                    not needs_stereo_track and not needs_51_from_71 and not needs_audio_metadata_fix and not has_non_english_audio and
                    not force_stereo and not needs_resolution_downgrade and not needs_color_metadata_fix and not needs_10bit_conversion):
                    if heard_changes:
                        # Only the language tags were wrong: write what was heard
                        # into the file (a stream copy, seconds), or the library
                        # scan finds the same untagged file again and again
                        write_audio_languages(input_file, probe)
                        logging.info(f"🎧 Wrote the heard audio languages into {os.path.basename(input_file)}")
                        processed_files.append(input_file)
                        return 'converted'
                    print(f"Skipping: {input_file} is already H.264/AAC MP4 with proper audio and color metadata.")
                    logging.info(f"Skipping: {input_file} is already H.264/AAC MP4 with proper audio and color metadata.")
                    # When running from import.sh (container), still notify Plex about this new import
                    is_container, _ = env_config.detect_container_environment()
                    if is_container:
                        processed_files.append(input_file)
                    return 'skipped'
                elif not is_already_mp4 and vcodec == 'h264' and all_aac:
                    print(f"Remuxing: {input_file} - converting container from MKV to MP4 (no re-encoding needed).")
                    logging.info(f"Remuxing: {input_file} - converting container from MKV to MP4 (no re-encoding needed).")
                elif needs_10bit_conversion:
                    print(f"Transcoding: {input_file} - converting 10-bit to 8-bit to fix pink screen issues.")
                    logging.info(f"Transcoding: {input_file} - converting 10-bit to 8-bit to fix pink screen issues.")
                elif needs_resolution_downgrade:
                    print(f"Transcoding: {input_file} - downgrading resolution from high definition to 1080p.")
                    logging.info(f"Transcoding: {input_file} - downgrading resolution from high definition to 1080p.")
                elif force_stereo and has_stereo:
                    print(f"Transcoding: {input_file} - forcing enhanced stereo creation with boosted dialogue (--force-stereo).")
                    logging.info(f"Transcoding: {input_file} - forcing enhanced stereo creation with boosted dialogue (--force-stereo).")
                elif needs_51_from_71:
                    print(f"Transcoding: {input_file} has 7.1 surround - will create 5.1 and enhanced stereo tracks.")
                    logging.info(f"Transcoding: {input_file} has 7.1 surround - will create 5.1 and enhanced stereo tracks.")
                elif needs_stereo_track:
                    print(f"Transcoding: {input_file} has surround sound - will create enhanced stereo track with boosted dialogue.")
                    logging.info(f"Transcoding: {input_file} has surround sound - will create enhanced stereo track with boosted dialogue.")
                elif needs_audio_metadata_fix:
                    print(f"Transcoding: {input_file} needs audio language metadata fixes.")
                    logging.info(f"Transcoding: {input_file} needs audio language metadata fixes.")
                elif has_non_english_audio:
                    print(f"Transcoding: {input_file} has non-English audio tracks to remove.")
                    logging.info(f"Transcoding: {input_file} has non-English audio tracks to remove.")
                elif needs_color_metadata_fix:
                    print(f"Transcoding: {input_file} needs color metadata correction (BT.709 colorspace).")
                    logging.info(f"Transcoding: {input_file} needs color metadata correction (BT.709 colorspace).")
                elif track_issues:
                    logging.info(f"Transcoding: {input_file} - tracks break the rules: {', '.join(track_issues)}")
        
            else:  # is_audio
                # Audio file logic
                acodec = next((s['codec_name'] for s in probe['streams'] if s['codec_type'] == 'audio'), None)
            
                if acodec == 'mp3' and input_file.lower().endswith('.mp3'):
                    print(f"Skipping: {input_file} is already MP3.")
                    logging.info(f"Skipping: {input_file} is already MP3.")
                    # When running from import.sh (container), still notify Plex about this new import
                    is_container, _ = env_config.detect_container_environment()
                    if is_container:
                        processed_files.append(input_file)
                    return 'skipped'

                print(f"Converting: {input_file} ({acodec}) -> MP3")
                logging.info(f"Converting: {input_file} ({acodec}) -> MP3")
            
        except ffmpeg.Error as e:
            print(f"ffprobe error for {input_file}: {e.stderr.decode()}")
            logging.warning(f"ffprobe error for {input_file}: {e.stderr.decode()}")
            broken = broken_file_reason(e.stderr) if is_video else None
            if broken:
                # A damaged download: the worker asks the *arr app for another release
                logging.warning(f"Rejecting {input_file}: {broken}")
                transcode_file.last_error = broken
                return 'rejected'
            raise  # <--- This will prevent transcoding invalid files
        except Exception as e:
            print(f"Unexpected error probing {input_file}, will attempt to transcode. Reason: {e}")
            logging.warning(f"Unexpected error probing {input_file}, will attempt to transcode. Reason: {e}")
            probe = None

        print(f"Transcoding: {input_file} -> {final_output_file}")
    
        # Extract PGS subtitles if this is a video file
        if is_video and probe:
            extracted_subtitles = extract_pgs_subtitles(input_file, probe)
            if extracted_subtitles:
                print(f"Extracted {len(extracted_subtitles)} PGS subtitle file(s)")
    
        # Build appropriate command based on file type
        if is_video:
            args, has_audio = build_ffmpeg_command(input_file, probe, force_stereo, downgrade_resolution)
            # Skip conversion if no audio streams will be processed
            if not has_audio:
                logging.warning(f"Skipping {input_file}: No English or unlabeled audio streams found")
                print(f"Skipping {input_file}: No English or unlabeled audio streams found")
                return 'skipped'
        else:  # is_audio
            args = build_audio_ffmpeg_command(input_file, probe)
            has_audio = True  # Audio files always have audio to process
    
        cmd = ['ffmpeg', '-i', input_file] + args + [output_file]
        logging.info(f"Transcoding: {input_file} -> {final_output_file}")
        if output_file != final_output_file:
            logging.info(f"Using temporary file: {output_file}")
        logging.info("Command: " + " ".join(cmd))
        transcode_file.current_temp = output_file  # the worker records it for crash cleanup
        try:
            # Pauses ffmpeg while Plex/Tunarr are transcoding for viewers (see busy_guard.py)
            result = busy_guard.run_guarded(cmd, file_lock=file_lock, on_poll=on_poll)
            # Decode with error handling for non-UTF8 metadata (e.g., Windows-1252 smart quotes)
            stdout_text = result.stdout.decode('utf-8', errors='replace')
            stderr_text = result.stderr.decode('utf-8', errors='replace')
            logging.info("ffmpeg output:\n" + stdout_text)
            logging.info("ffmpeg errors:\n" + stderr_text)
            if result.returncode == 0:
                # Atomically move temp file to final location (always required now)
                if output_file != final_output_file:
                    try:
                        # os.replace overwrites atomically; removing the old file first
                        # would leave a moment with no file at all
                        if move_into_place(output_file, final_output_file):
                            logging.info(f"🌐 Copied temp file from local to network drive: {final_output_file}")
                            print(f"🌐 Copied temp file from local to network drive: {final_output_file}")
                        else:
                            logging.info(f"Atomically moved temp file to final location: {final_output_file}")
                            print(f"Atomically moved temp file to final location: {final_output_file}")
                    
                        # Handle supporting file renaming if resolution was downgraded
                        if is_video and downgrade_resolution and needs_resolution_downgrade:
                            original_base_file = base + target_ext
                            if final_output_file != original_base_file:
                                renamed_supporting_files = find_and_rename_supporting_files(original_base_file, final_output_file)
                                if renamed_supporting_files:
                                    print(f"Renamed {len(renamed_supporting_files)} supporting file(s) to match new resolution filename")
                                    logging.info(f"Renamed {len(renamed_supporting_files)} supporting files for resolution downgrade")
                    
                    except Exception as e:
                        logging.error(f"Failed to atomically move temp file to final location: {e}")
                        print(f"Failed to atomically move temp file to final location: {e}")
                        _remove_partial(output_file, input_file)
                        transcode_file.last_error = f"moving output into place failed: {e}"
                        return 'failed'
                else:
                    # This should not happen with always-temp logic, but handle gracefully
                    logging.warning(f"Unexpected: temp file same as final file: {final_output_file}")
                unfinished_output_file = None

                logging.info(f"Success: {final_output_file}")
                print(f"Success: {final_output_file}")
            
                # Update database with conversion results
                if DATABASE_AVAILABLE and hasattr(transcode_file, 'db') and fingerprint:
                    try:
                        action_taken = []
                        if is_video:
                            # Track container remux (mkv to mp4)
                            if input_file.lower().endswith('.mkv') and final_output_file.lower().endswith('.mp4'):
                                action_taken.append('container_remuxed')
                            if needs_resolution_downgrade:
                                action_taken.append('resolution_downgraded')
                            if needs_stereo_track or force_stereo:
                                action_taken.append('stereo_created')
                            if needs_51_from_71:
                                action_taken.append('5.1_from_7.1')
                            if needs_audio_metadata_fix:
                                action_taken.append('metadata_fixed')
                            if has_non_english_audio:
                                action_taken.append('non_english_removed')
                            if not action_taken:
                                action_taken.append('video_converted')
                        else:
                            action_taken.append('audio_converted')
                    
                        # Update database: pass final_output_file (converted file location)
                        # If input_file will be deleted, original_fingerprint + final_output_file
                        # handles the cache cleanup automatically
                        transcode_file.db.update_after_conversion(
                            fingerprint,
                            new_filepath=final_output_file,
                            success=True,
                            action_taken=', '.join(action_taken)
                        )
                        logging.info(f"✅ Database updated: {', '.join(action_taken)}")

                        # Re-probe converted file so cache reflects actual post-conversion
                        # state (e.g. has_stereo_track=True after stereo creation).
                        # Without this, needs_conversion() reads stale pre-conversion
                        # probe data on the next run and reprocesses the file again.
                        try:
                            new_probe = ffmpeg.probe(final_output_file)
                            new_fingerprint = transcode_file.db.get_file_fingerprint(final_output_file)
                            if new_fingerprint:
                                transcode_file.db.store_probe(new_fingerprint, new_probe)
                                logging.info(f"📦 Cache refreshed with post-conversion probe data")
                        except Exception as reprobe_err:
                            logging.warning(f"Failed to refresh cache after conversion: {reprobe_err}")
                    except Exception as e:
                        logging.warning(f"Failed to update database after conversion: {e}")
            
                # Add to batch notification list instead of immediate notification
                processed_files.append(final_output_file)
            
                # Only remove source file if it's different from final output file
                # Database update above will handle cache cleanup for deleted original
                if input_file != final_output_file:
                    try:
                        os.remove(input_file)
                        logging.info(f"Removed source file: {input_file}")
                        print(f"Removed source file: {input_file}")
                    except Exception as e:
                        logging.error(f"Could not remove source file: {e}")
                        print(f"Could not remove source file: {e}")
                return 'converted'
            else:
                logging.error(f"Failed: {input_file}")
                print(f"Failed: {input_file}")
                _remove_partial(output_file, input_file)
                broken = broken_file_reason(stderr_text) if is_video else None
                if broken:
                    logging.warning(f"Rejecting {input_file}: {broken}")
                    transcode_file.last_error = broken
                    return 'rejected'
                transcode_file.last_error = f"ffmpeg exited {result.returncode}: {ffmpeg_error_summary(stderr_text)}"
                return 'failed'
        except busy_guard.Aborted:
            _remove_partial(output_file, input_file)
            transcode_file.last_error = 'stopped on request'
            return 'aborted'
        except Exception as e:
            logging.error(f"Exception during transcoding: {e}")
            print(f"Exception during transcoding: {e}")
            _remove_partial(output_file, input_file)
            transcode_file.last_error = f"exception during transcoding: {e}"
            return 'failed'
    finally:
        transcode_file.current_temp = None
        # Release the file lock (unless the caller owns it)
        if owns_lock and file_lock and FILELOCK_AVAILABLE:
            file_lock.release()
            logging.info(f"🔓 Lock released for: {os.path.basename(input_file)}")


transcode_file.last_error = None
transcode_file.current_temp = None


def ffmpeg_error_summary(stderr_text, lines=3):
    """The last few meaningful lines of ffmpeg's stderr. Skips the encoder's
    end-of-run statistics (e.g. "[aac @ 0x..] Qavg: 236.000"), which ffmpeg
    prints even after a failure and which used to hide the real error."""
    noise = ('Qavg:', 'Last message repeated', 'frame=', 'size=', 'video:', 'kb/s:', '[libx264 @')
    keep = [l.strip() for l in stderr_text.splitlines()
            if l.strip() and not any(n in l for n in noise)]
    return ' | '.join(keep[-lines:]) or stderr_text.strip()[-300:]


def _remove_partial(output_file, input_file):
    """Delete a temp output left by a failed/stopped conversion (never the source)."""
    global unfinished_output_file
    if output_file and output_file != input_file and os.path.exists(output_file):
        try:
            os.remove(output_file)
            logging.info(f"Removed partial output: {output_file}")
        except OSError as e:
            logging.warning(f"Could not remove partial output {output_file}: {e}")
    unfinished_output_file = None

def cleanup_orphaned_temp_files():
    """Clean up any orphaned .tmp.mp4 or .tmp.mp3 files from previous interrupted runs."""
    temp_files_cleaned = 0
    try:
        queue_index = transcode_queue.QueueIndex()
    except OSError:
        queue_index = None  # is_busy() then reads the queue itself (or assumes busy)

    # Search all library directories for orphaned temp files
    for lib_dir in MEDIA_LIBRARY_DIRS:
        if not os.path.exists(lib_dir):
            continue
            
        for root, dirs, files in os.walk(lib_dir):
            for file in files:
                if file.endswith(('.tmp.mp4', '.tmp.mp3')):
                    temp_file_path = os.path.join(root, file)
                    # A paused conversion stops writing, so its temp file can look
                    # an hour old while its job is still alive: ask the lock/queue
                    if transcode_queue.is_busy(temp_file_path, index=queue_index):
                        continue
                    try:
                        # Check if temp file is old (more than 1 hour) to avoid removing active conversions
                        file_age = time.time() - os.path.getmtime(temp_file_path)
                        if file_age > 3600:  # 1 hour
                            os.remove(temp_file_path)
                            temp_files_cleaned += 1
                            logging.info(f"Cleaned up orphaned temp file: {temp_file_path}")
                            print(f"Cleaned up orphaned temp file: {temp_file_path}")
                    except Exception as e:
                        logging.warning(f"Could not clean up temp file {temp_file_path}: {e}")
    
    if temp_files_cleaned > 0:
        logging.info(f"Startup cleanup: removed {temp_files_cleaned} orphaned temp files")
        print(f"Startup cleanup: removed {temp_files_cleaned} orphaned temp files")

def main():
    global DATABASE_AVAILABLE
    
    # Initialize database for caching if available
    if DATABASE_AVAILABLE:
        try:
            transcode_file.db = MediaDatabase()
            logging.info(f"📦 Database caching enabled: {transcode_file.db.db_path}")
            print(f"📦 Database caching enabled")
        except Exception as e:
            logging.warning(f"Failed to initialize database: {e}")
            print(f"⚠️  Database caching disabled: {e}")
            DATABASE_AVAILABLE = False
    
    # Clean up any orphaned temp files from previous interrupted runs
    cleanup_orphaned_temp_files()
    
    parser = argparse.ArgumentParser(description="Transcode media files.")
    parser.add_argument('--dir', type=str, help='Directory to search for media files')
    parser.add_argument('--file', type=str, help='Single media file to convert')
    parser.add_argument('--type', type=str, choices=['video', 'audio', 'both'], default='both', 
                       help='Type of media to process: video, audio, or both (default: both)')
    parser.add_argument('--force-stereo', action='store_true', 
                       help='Force creation of enhanced stereo track even if stereo already exists (useful for dialogue enhancement)')
    parser.add_argument('--downgrade-resolution', action='store_true',
                       help='Downgrade video resolution to 1080p maximum (scales down 4K/higher resolutions while preserving aspect ratio and updating filename to reflect new resolution)')
    args = parser.parse_args()

    if args.file:
        if not os.path.isfile(args.file):
            logging.error("Invalid file.")
            print("Invalid file.")
            sys.exit(1)
        transcode_file(args.file, args.force_stereo, args.downgrade_resolution)
        
        # Perform batch Plex notification for single file
        if processed_files:
            print("Notifying Plex about processed file...")
            batch_notify_plex()
            
        logging.info("Transcoding complete.")
        print("Transcoding complete.")
        return

    if args.dir:
        root_dir = args.dir
    else:
        choice = input("Enter 'd' for directory or 'f' for file: ").strip().lower()
        if choice == 'd':
            root_dir = input("Enter the root directory of your media library: ").strip()
            if not os.path.isdir(root_dir):
                logging.error("Invalid directory.")
                print("Invalid directory.")
                sys.exit(1)
                
            # Ask for media type if not specified
            if args.type == 'both':
                media_choice = input("Process (v)ideo, (a)udio, or (b)oth types? [b]: ").strip().lower()
                if media_choice == 'v':
                    args.type = 'video'
                elif media_choice == 'a':
                    args.type = 'audio'
                else:
                    args.type = 'both'
                    
        elif choice == 'f':
            file_path = input("Enter the path to the media file: ").strip()
            if not os.path.isfile(file_path):
                logging.error("Invalid file.")
                print("Invalid file.")
                sys.exit(1)
            transcode_file(file_path, args.force_stereo, args.downgrade_resolution)
            
            # Perform batch Plex notification for single file  
            if processed_files:
                print("Notifying Plex about processed file...")
                batch_notify_plex()
                
            logging.info("Transcoding complete.")
            print("Transcoding complete.")
            return
        else:
            print("Invalid choice.")
            sys.exit(1)

    files = get_media_files(root_dir, args.type)
    if not files:
        media_type_str = args.type if args.type != 'both' else 'media'
        logging.info(f"No {media_type_str} files found.")
        print(f"No {media_type_str} files found.")
        sys.exit(0)

    # Clean up stale cache entries for directories we're about to process
    if DATABASE_AVAILABLE and hasattr(transcode_file, 'db'):
        directories_to_clean = set(os.path.dirname(f) for f in files)
        total_stale = 0
        for directory in directories_to_clean:
            stale_count = transcode_file.db.cleanup_stale_entries(directory)
            total_stale += stale_count
        if total_stale > 0:
            logging.info(f"🧹 Cleaned up {total_stale} stale cache entries")
            print(f"🧹 Cleaned up {total_stale} stale cache entries")

    media_type_str = args.type if args.type != 'both' else 'media'
    print(f"Found {len(files)} {media_type_str} files to process.")
    
    for idx, f in enumerate(files, 1):
        print(f"[{idx}/{len(files)}] Processing: {f}")
        try:
            transcode_file(f, args.force_stereo, args.downgrade_resolution)
        except Exception as e:
            logging.error(f"Error processing {f}: {e}")
            print(f"Error processing {f}: {e}")
    
    # Perform batch Plex notifications after all files are processed
    if processed_files:
        print(f"Notifying Plex about {len(processed_files)} processed files...")
        batch_notify_plex()
    
    # Close database connection if it was opened
    if DATABASE_AVAILABLE and hasattr(transcode_file, 'db'):
        try:
            transcode_file.db.close()
            logging.info("📦 Database connection closed")
        except Exception as e:
            logging.warning(f"Error closing database: {e}")
    
    logging.info("Transcoding complete.")
    print("Transcoding complete.")

if __name__ == "__main__":
    main()