#!/usr/bin/env python3
"""
What language is actually spoken on an audio track? Whisper listens to a few
spots and votes.

The converter (media_update.transcode_file) uses this when a file has no
audio track tagged English: untagged tracks used to be assumed English, and a
track tagged with another language was rejected unheard. Now each such track
is heard at three spots (20%, 50% and 80% of the way in, 30 seconds each);
if those don't settle it (music, action, no speech), five more random spots
between 10% and 90% are heard and all eight vote. An untagged Portuguese dub
is rejected instead of being labelled English, and an English track mis-tagged
"por" is kept. Only if even that can't tell do the tags decide.

Runs under the Whisper venv (.venv-whisper next to this file); the converter's
own venv calls it as a subprocess and gets JSON back:

  detect_language.py FILE --streams 1 2 [--spots 3] [--seconds 30]
  -> {"1": {"lang": "por", "votes": ["por", "por", "por"]}, "2": {...}}

"lang" is an ISO 639-2 code like the files' own tags ("eng", "por"), or ""
when the spots don't agree or nothing clear was heard.
"""

import argparse
import json
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WHISPER_PYTHON = os.path.join(HERE, '.venv-whisper', 'bin', 'python')
MODEL = 'small'
SURE = 0.6          # Whisper's own confidence needed for a spot to count
SPOTS = (0.2, 0.5, 0.8)
MORE = 5            # random spots when the first ones don't settle it

# Whisper's codes -> the ISO 639-2 tags files carry
ISO3 = {'en': 'eng', 'pt': 'por', 'es': 'spa', 'fr': 'fre', 'de': 'ger', 'it': 'ita', 'pl': 'pol',
        'ru': 'rus', 'ja': 'jpn', 'ko': 'kor', 'zh': 'chi', 'nl': 'dut', 'sv': 'swe', 'no': 'nor',
        'nn': 'nor', 'da': 'dan', 'fi': 'fin', 'hu': 'hun', 'cs': 'cze', 'tr': 'tur', 'el': 'gre',
        'ar': 'ara', 'he': 'heb', 'hi': 'hin', 'th': 'tha', 'uk': 'ukr', 'ro': 'rum', 'vi': 'vie',
        'id': 'ind', 'ms': 'may', 'hr': 'hrv', 'sr': 'srp', 'bg': 'bul', 'ca': 'cat', 'fa': 'per'}


def vote(heard):
    """heard: [(whisper code, probability)] per spot -> ISO 639-2 code or ''.
    A language wins with a clear majority of the confident spots."""
    sure = [ISO3.get(code, code) for code, p in heard if code and p >= SURE]
    if not sure:
        return ''
    best = max(set(sure), key=sure.count)
    return best if sure.count(best) * 2 > len(sure) and sure.count(best) >= min(2, len(heard)) else ''


def duration(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
                         capture_output=True, text=True, timeout=120).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def clip(path, stream, start, seconds):
    import numpy as np
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-ss', f'{start:.1f}', '-t', str(seconds), '-i', path,
                          '-map', f'0:{stream}', '-ac', '1', '-ar', '16000', '-f', 'f32le', '-'],
                         capture_output=True, timeout=600).stdout
    return np.frombuffer(raw, dtype=np.float32)


def listen(path, streams, seconds=30):
    from faster_whisper import WhisperModel
    model = WhisperModel(MODEL, device='cpu', compute_type='int8', cpu_threads=4)
    length = duration(path)
    out = {}
    for s in streams:
        heard = []

        def hear(at):
            audio = clip(path, s, max(0.0, length * at - seconds / 2), seconds)
            if len(audio) >= 16000 * 5:
                _, info = model.transcribe(audio, beam_size=1)   # language only: segments never read
                heard.append((info.language, float(info.language_probability)))

        for at in SPOTS:
            hear(at)
        if not vote(heard):
            rng = random.Random(f"{os.path.basename(path)}:{s}")   # the same spots if it's asked again
            for at in sorted(rng.uniform(0.1, 0.9) for _ in range(MORE)):
                hear(at)
        out[str(s)] = {'lang': vote(heard), 'votes': [f"{ISO3.get(c, c)} {p:.2f}" for c, p in heard]}
    return out


def ask(path, streams, timeout=900):
    """From any venv: run this under the Whisper venv. Returns {stream index: result}
    or None when Whisper isn't installed here or it failed."""
    if not streams or not os.path.exists(WHISPER_PYTHON):
        return None
    try:
        r = subprocess.run(['nice', '-n', '10', WHISPER_PYTHON, os.path.abspath(__file__), path,
                            '--streams', *[str(s) for s in streams]],
                           capture_output=True, text=True, timeout=timeout)
        return {int(k): v for k, v in json.loads(r.stdout.strip().splitlines()[-1]).items()}
    except (subprocess.SubprocessError, ValueError, IndexError, OSError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('file')
    ap.add_argument('--streams', nargs='+', type=int, required=True, help='audio stream indexes (ffprobe numbering)')
    ap.add_argument('--seconds', type=int, default=30)
    a = ap.parse_args()
    print(json.dumps(listen(a.file, a.streams, a.seconds)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
