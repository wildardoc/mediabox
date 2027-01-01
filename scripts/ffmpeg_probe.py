#!/usr/bin/env python3
"""
FFmpeg/ffprobe-related helpers shared by mediabox automation scripts:
HDR detection and HDR->SDR tone mapping, hardware acceleration detection,
and network-drive detection (used to avoid SMB/CIFS quirks during transcoding).
"""

import os
import platform
import subprocess
import logging


def detect_hdr_video(probe):
    """
    Detect if video stream contains HDR content (HDR10, HDR10+, Dolby Vision, HLG).

    Args:
        probe (dict): ffmpeg.probe() result dictionary

    Returns:
        dict: HDR information with keys:
            - is_hdr (bool): True if HDR content detected
            - hdr_type (str): Type of HDR (HDR10, HDR10+, Dolby Vision, HLG, or None)
            - color_transfer (str): Transfer characteristic (smpte2084, arib-std-b67, etc.)
            - color_primaries (str): Color primaries (bt2020, bt709, etc.)
            - color_space (str): Color space (bt2020nc, bt709, etc.)
            - pix_fmt (str): Pixel format (yuv420p10le, yuv420p, etc.)
            - bit_depth (int): Bit depth (8, 10, 12)
    """
    hdr_info = {
        'is_hdr': False,
        'hdr_type': None,
        'color_transfer': None,
        'color_primaries': None,
        'color_space': None,
        'pix_fmt': None,
        'bit_depth': 8
    }

    try:
        video_stream = next((s for s in probe['streams'] if s['codec_type'] == 'video'), None)
        if not video_stream:
            return hdr_info

        color_transfer = video_stream.get('color_transfer', '')
        color_primaries = video_stream.get('color_primaries', '')
        color_space = video_stream.get('color_space', '')
        pix_fmt = video_stream.get('pix_fmt', '')

        hdr_info['color_transfer'] = color_transfer
        hdr_info['color_primaries'] = color_primaries
        hdr_info['color_space'] = color_space
        hdr_info['pix_fmt'] = pix_fmt

        if '10le' in pix_fmt or '10be' in pix_fmt or 'p10' in pix_fmt:
            hdr_info['bit_depth'] = 10
        elif '12le' in pix_fmt or '12be' in pix_fmt or 'p12' in pix_fmt:
            hdr_info['bit_depth'] = 12
        else:
            hdr_info['bit_depth'] = 8

        if color_transfer == 'smpte2084':
            # PQ transfer function = HDR10/HDR10+
            hdr_info['is_hdr'] = True
            hdr_info['hdr_type'] = 'HDR10'
            logging.info(f"HDR10 content detected (PQ/SMPTE ST 2084 transfer)")
        elif color_transfer == 'arib-std-b67':
            # HLG transfer function
            hdr_info['is_hdr'] = True
            hdr_info['hdr_type'] = 'HLG'
            logging.info(f"HLG (Hybrid Log-Gamma) HDR content detected")
        elif color_primaries == 'bt2020' and hdr_info['bit_depth'] > 8:
            # BT.2020 color primaries with 10/12-bit = likely HDR even without explicit transfer
            hdr_info['is_hdr'] = True
            hdr_info['hdr_type'] = 'HDR (BT.2020)'
            logging.info(f"HDR content detected (BT.2020 color primaries, {hdr_info['bit_depth']}-bit)")

        # Check for Dolby Vision (side_data or codec-specific markers)
        if 'side_data_list' in video_stream:
            for side_data in video_stream['side_data_list']:
                if side_data.get('side_data_type') == 'DOVI configuration record':
                    hdr_info['is_hdr'] = True
                    hdr_info['hdr_type'] = 'Dolby Vision'
                    logging.info(f"Dolby Vision HDR content detected")
                    break

        return hdr_info

    except Exception as e:
        logging.warning(f"Error detecting HDR: {e}")
        return hdr_info


def _stream_bitrate(stream):
    tags = stream.get('tags') or {}
    for value in (stream.get('bit_rate'), tags.get('BPS'), tags.get('BPS-eng')):
        try:
            return int(value)
        except (TypeError, ValueError):
            pass
    return 0


ENGLISH_TAGS = {'eng', 'en', 'english'}


def _language(stream):
    """The stream's language tag, lower case; English in any spelling
    (en, en-US, en-GB, English) is 'eng', and 'und' is ''."""
    lang = ((stream.get('tags') or {}).get('language') or '').strip().lower().replace('_', '-')
    if lang in ('und', ''):
        return ''
    if lang in ENGLISH_TAGS or lang.startswith('en-'):
        return 'eng'
    return lang


def is_commentary(stream):
    title = ((stream.get('tags') or {}).get('title') or '').lower()
    return 'commentary' in title or (stream.get('disposition') or {}).get('comment', 0) == 1


def select_audio_source(probe):
    """The audio stream every output audio track is built from, or None.

    Commentary never qualifies. Tracks tagged English beat unlabeled ones
    ('und' counts as unlabeled), which are used only when nothing is tagged
    English; other languages never qualify. Among those: most channels, then
    highest bitrate (so TrueHD/DTS-HD beats a same-layout lossy track).
    """
    audio = [s for s in (probe or {}).get('streams', [])
             if s.get('codec_type') == 'audio' and not is_commentary(s)]
    english = [s for s in audio if _language(s) == 'eng']
    candidates = english or [s for s in audio if _language(s) == '']
    if not candidates:
        return None
    return max(candidates, key=lambda s: (int(s.get('channels', 0)), _stream_bitrate(s)))


def streams_to_hear(probe, limit=4):
    """Audio tracks whose language should be checked by ear (detect_language.py):
    all non-commentary ones, when none is tagged English. With an English-tagged
    track there's nothing to decide, since only that one is kept."""
    audio = [st for st in (probe or {}).get('streams', [])
             if st.get('codec_type') == 'audio' and not is_commentary(st)]
    if any(_language(st) == 'eng' for st in audio):
        return []
    return [st['index'] for st in audio][:limit]


def apply_heard(probe, heard):
    """Retag the probe's audio tracks with the language Whisper heard, so the
    usual rules (select_audio_source, unconvertible_reason) decide on what's
    really spoken. heard: {stream index: {"lang": "por" or "" ...}}; "" (not
    sure) leaves the tag alone. Returns the changes, for the log."""
    changes = []
    for st in (probe or {}).get('streams', []):
        got = (heard or {}).get(st.get('index'), {}).get('lang')
        if st.get('codec_type') != 'audio' or not got:
            continue
        before = _language(st) or 'unlabeled'
        if before != got:
            changes.append(f"stream {st['index']}: tagged {before}, sounds {got}")
        st.setdefault('tags', {})['language'] = got
        st['language_heard'] = True
    return changes


def track_rule_issues(probe):
    """Ways a file's audio and subtitle tracks break the house rules.

    A finished file carries only English tracks built from one source: the
    7.1 or 6.1 (when the source has one), a 5.1 and the dialogue stereo, all AAC, no
    commentary; and only English subtitles. Returns reason strings (empty
    when the file already complies).
    """
    streams = (probe or {}).get('streams', [])
    audio = [s for s in streams if s.get('codec_type') == 'audio']
    subs = [s for s in streams if s.get('codec_type') == 'subtitle']
    issues = []
    source = select_audio_source(probe)
    if source is None:
        return ['no_english_audio']
    if any(is_commentary(s) for s in audio):
        issues.append('commentary_audio')
    if any(_language(s) != 'eng' for s in audio):
        issues.append('audio_not_english_tagged')
    if any(s.get('codec_name') != 'aac' for s in audio):
        issues.append('audio_not_aac')
    channels = sorted((int(s.get('channels', 0)) for s in audio), reverse=True)
    top = channels[0] if channels else 0
    expected = {8: [8, 6, 2], 7: [7, 6, 2], 6: [6, 2]}.get(top, [top])
    if channels != expected:
        issues.append('audio_tracks_not_' + '_'.join(str(c) for c in expected) + 'ch')
    if any(_language(s) != 'eng' for s in subs):
        issues.append('non_english_subtitles')
    return issues


# ffmpeg messages that mean the file itself is damaged (an incomplete or
# corrupt download), never a disk or network problem: those say "Input/output
# error", "No such file" or "Permission denied" and are not rejected.
BROKEN_FILE_SIGNS = (
    ('moov atom not found', "MP4 is incomplete (no moov atom)"),
    ('EBML header parsing failed', "MKV header can't be read"),
    ('Invalid data found when processing input', "ffmpeg can't read it (invalid data)"),
)
NOT_THE_FILE = ('Input/output error', 'No such file', 'Permission denied', 'Stale file handle',
                'Connection', 'timed out')


def broken_file_reason(stderr_text):
    """'broken file: ...' when ffmpeg/ffprobe's stderr shows the file itself is
    damaged, else None."""
    text = stderr_text.decode(errors='replace') if isinstance(stderr_text, bytes) else (stderr_text or '')
    if any(n in text for n in NOT_THE_FILE):
        return None
    for sign, why in BROKEN_FILE_SIGNS:
        if sign in text:
            return f"broken file: {why}"
    return None


def unconvertible_reason(probe, video_file=False):
    """Why this source can't become a proper file here, or None.

    video_file: the path is a video file (movies/tv), so a release with no
    video track or no audio track at all is rejected too.

    A release with audio but no usable English track (only other languages,
    or only commentary) is rejected so the *arr app fetches another.

    Dolby Vision profile 5 (dv_bl_signal_compatibility_id 0) has no HDR10/SDR
    base layer: the picture is in Dolby's IPTPQc2 color space and ffmpeg
    reports no color tags, so the zscale tone mapping fails with "no path
    between colorspaces" (and forcing tags gives purple/green output). Only
    libplacebo with Vulkan can map it, and neither host has that.
    """
    audio = [s for s in (probe or {}).get('streams', []) if s.get('codec_type') == 'audio']
    if video_file and probe and not (probe.get('streams') or []):
        return "broken file: no audio or video tracks"
    if video_file and probe and not audio:
        return "no audio track"
    if audio and select_audio_source(probe) is None:
        found = ', '.join(f"{_language(s) or 'unlabeled'}{' commentary' if is_commentary(s) else ''}"
                          for s in audio)
        return f"no English audio (only: {found})"
    video = next((s for s in (probe or {}).get('streams', []) if s.get('codec_type') == 'video'), None)
    if not video:
        return "no video track (audio only)" if video_file and probe else None
    for sd in video.get('side_data_list') or []:
        if sd.get('side_data_type') != 'DOVI configuration record':
            continue
        try:
            compat = int(sd.get('dv_bl_signal_compatibility_id', -1))
        except (TypeError, ValueError):
            compat = -1
        has_base_layer_tags = video.get('color_transfer') in ('smpte2084', 'arib-std-b67', 'bt709')
        if compat == 0 and not has_base_layer_tags:
            return (f"Dolby Vision profile {sd.get('dv_profile', '?')} with no HDR10/SDR base layer "
                    f"can't be tone-mapped to SDR here")
    return None


def build_hdr_tonemap_filter(hdr_info, scale_filter=None):
    """
    Build FFmpeg filter for HDR to SDR tone mapping.

    Args:
        hdr_info (dict): HDR information from detect_hdr_video()
        scale_filter (str, optional): Existing scale filter (e.g., 'scale=1920:-2')

    Returns:
        str: FFmpeg video filter string for tone mapping, or None if no tone mapping needed
    """
    if not hdr_info['is_hdr']:
        return scale_filter  # Return existing scale filter if provided, otherwise None

    # Build tone mapping filter using zscale - handles color space conversion
    # better than scale for HDR.
    tonemap_filters = []

    # Step 1: Convert to linear light (required for tone mapping)
    tonemap_filters.append('zscale=t=linear:npl=100')

    # Step 2: Apply tone mapping to compress HDR range to SDR.
    # Use Hable (filmic) tone mapping for natural results.
    tonemap_filters.append('format=gbrpf32le')
    tonemap_filters.append('zscale=p=bt709')
    tonemap_filters.append('tonemap=tonemap=hable:desat=0')

    # Step 3: Convert to SDR color space (BT.709)
    tonemap_filters.append('zscale=t=bt709:m=bt709:r=tv')

    # Step 4: Convert to 8-bit YUV 4:2:0 for compatibility
    tonemap_filters.append('format=yuv420p')

    # Step 5: Add scaling if requested
    if scale_filter:
        tonemap_filters.append(scale_filter.replace('scale=', 'scale=w=').replace(':', ':h='))

    filter_string = ','.join(tonemap_filters)
    logging.info(f"Built HDR→SDR tone mapping filter for {hdr_info['hdr_type']}")
    logging.debug(f"Tone mapping filter: {filter_string}")

    return filter_string


def vaapi_device():
    """Render node for VAAPI: FFMPEG_VAAPI_DEVICE if set, else the Intel GPU's
    node (a box with an NVIDIA card too has two nodes, and the NVIDIA one
    can't do VAAPI), else renderD128."""
    override = os.environ.get('FFMPEG_VAAPI_DEVICE')
    if override:
        return override
    try:
        for node in sorted(os.listdir('/sys/class/drm')):
            if not node.startswith('renderD'):
                continue
            with open(f'/sys/class/drm/{node}/device/vendor') as f:
                if f.read().strip().lower() == '0x8086':  # Intel
                    return f'/dev/dri/{node}'
    except OSError:
        pass
    return '/dev/dri/renderD128'


def detect_hardware_acceleration():
    """
    Detect available hardware acceleration methods for FFmpeg.
    Returns a dict with available acceleration options.
    """
    hwaccel_options = {
        'available': False,
        'method': 'software',
        'encoder': 'libx264',
        'extra_args': []
    }

    try:
        if not os.path.exists('/dev/dri'):
            logging.info("No GPU devices found (/dev/dri missing)")
            return hwaccel_options

        # Test VAAPI support
        device = vaapi_device()
        test_cmd = [
            'ffmpeg', '-hide_banner', '-f', 'lavfi', '-i', 'testsrc2=duration=0.1:size=64x64:rate=1',
            '-vaapi_device', device, '-vf', 'format=nv12,hwupload',
            '-c:v', 'h264_vaapi', '-t', '0.1', '-f', 'null', '-'
        ]

        result = subprocess.run(test_cmd, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            logging.info("VAAPI hardware acceleration available")
            hwaccel_options.update({
                'available': True,
                'method': 'vaapi',
                'encoder': 'h264_vaapi',
                'extra_args': ['-vaapi_device', device, '-vf', 'format=nv12,hwupload']
            })
            return hwaccel_options

    except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError) as e:
        logging.debug(f"VAAPI test failed: {e}")

    try:
        # Test software encoding with optimized settings
        test_cmd = [
            'ffmpeg', '-hide_banner', '-f', 'lavfi', '-i', 'testsrc2=duration=0.1:size=64x64:rate=1',
            '-c:v', 'libx264', '-preset', 'medium', '-crf', '23', '-t', '0.1', '-f', 'null', '-'
        ]

        result = subprocess.run(test_cmd, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            logging.info("Software encoding with x264 available")
            hwaccel_options.update({
                'available': True,
                'method': 'software_optimized',
                'encoder': 'libx264',
                'extra_args': ['-preset', 'medium']  # thread count set by media_update (FFMPEG_THREADS)
            })
            return hwaccel_options

    except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
        logging.debug(f"Software encoding test failed: {e}")

    logging.warning("No suitable encoding method found, using basic software fallback")
    return hwaccel_options


def is_network_drive(path):
    """
    Detect if a path is on a network drive in a cross-platform way.
    Returns True if the path is on a network drive that might have SMB/CIFS issues on Windows.
    """
    try:
        abs_path = os.path.abspath(path)

        if platform.system() == "Windows":
            # Windows: Check if path starts with \\server\ (UNC) or is a mapped network drive
            if abs_path.startswith('\\\\'):
                return True

            # Check if it's a mapped network drive (like M:)
            drive_letter = abs_path[:2]  # e.g., "M:"
            if len(drive_letter) == 2 and drive_letter[1] == ':':
                try:
                    result = subprocess.run(['net', 'use', drive_letter],
                                          capture_output=True, text=True, timeout=5)
                    if result.returncode == 0 and ('Remote' in result.stdout or 'Microsoft Windows Network' in result.stdout):
                        return True
                except Exception:
                    pass
        else:
            # Linux/Unix: Check if path is mounted as NFS, SMB/CIFS, or other network FS
            try:
                result = subprocess.run(['mount'], capture_output=True, text=True, timeout=5)
                if result.returncode == 0:
                    mount_lines = result.stdout.split('\n')
                    for line in mount_lines:
                        if abs_path in line and ('nfs' in line or 'cifs' in line or 'smb' in line):
                            # NFS works fine, only return True for problematic ones
                            if 'cifs' in line or 'smb' in line:
                                return True
            except Exception:
                pass

        return False
    except Exception:
        return False
