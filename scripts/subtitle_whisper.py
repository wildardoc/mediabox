#!/usr/bin/env python3
"""
Whisper subtitles: forced English subtitles for foreign-language scenes, and
full English subtitles for files that have none.

For one video file:
  forced  If it has no real English forced subtitle, find the stretches of
          non-English speech (voice detection, then Whisper's language guess
          per stretch) and translate them into <name>.en.forced.srt. A
          "forced" .srt that is really a full subtitle (Bazarr sometimes
          downloads those) becomes <name>.en.srt, or is removed when a full
          one exists.
  full    If it has no English subtitle at all and is older than
          SUBTITLE_FULL_AFTER_DAYS (Bazarr gets the first chance), transcribe
          it into <name>.en.srt.

Works with faster-whisper 1.x (CTranslate2 4, media's CPU) and 0.10
(CTranslate2 3.24 + CUDA 11, mercury's GTX 745, which CTranslate2 4 dropped).
The work happens in pieces; between pieces `wait_if_busy` may pause it
(media: viewers or a conversion running there).

Result per file goes in the folder's .mediabox_subs.json (see subtitle_worker.py).
"""

import json
import os
import re
import subprocess
import time

SR = 16000
FORCED_MIN_PROB = 0.9        # language guess confidence for "this stretch is foreign"
FORCED_MIN_SECONDS = 4.0     # less foreign speech than this in total: no forced file
FORCED_MIN_PIECES = 2        # ... and at least this many stretches (one is usually a misfire)
MISLABELED_SHARE = 0.6       # a "forced" .srt with this share of the full one's lines is a full one
MISLABELED_LINES = 200       # ... or this many lines when there's no full one to compare
CUE_MAX_SECONDS = 6.0
CUE_MAX_CHARS = 84
SUB_EXTS = ('.srt', '.sup', '.ass', '.ssa', '.vtt', '.sub', '.idx')
ENGLISH = {'en', 'eng', 'english'}


def is_english(tag):
    """A stream language tag in any English spelling: en, eng, English, or a
    regional form such as en-US / en_GB (some releases tag tracks that way)."""
    tag = (tag or '').strip().lower().replace('_', '-')
    return tag in ENGLISH or tag.startswith('en-')
FORCED_TAGS = {'forced', 'foreign'}


# ------------------------------------------------------------ what's there

def _probe_subs(path):
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 's', '-show_entries',
                              'stream=codec_name:stream_tags=language,title:stream_disposition=forced',
                              '-of', 'json', path], capture_output=True, text=True, timeout=120).stdout
        return json.loads(out or '{}').get('streams', [])
    except (subprocess.SubprocessError, ValueError):
        return []


def srt_cues(path):
    try:
        with open(path, errors='ignore') as f:
            return f.read().count('-->')
    except OSError:
        return 0


def sidecars(video):
    """[(path, tags, ext)] for subtitle files named after this video
    (<stem>.<tags...>.<ext>), tags lower-cased."""
    folder, name = os.path.split(video)
    stem = os.path.splitext(name)[0]
    out = []
    try:
        names = os.listdir(folder)
    except OSError:
        return out
    for n in names:
        if not n.startswith(stem + '.'):
            continue
        base, ext = os.path.splitext(n)
        if ext.lower() not in SUB_EXTS:
            continue
        tags = [t.lower() for t in base[len(stem) + 1:].split('.') if t]
        out.append((os.path.join(folder, n), tags, ext.lower()))
    return out


def existing_subs(video, probe_streams=None):
    """What English subtitles the file has: {'full': [...], 'forced': [...],
    'mislabeled_forced': [...]} (descriptions or paths)."""
    have = {'full': [], 'forced': [], 'mislabeled_forced': []}
    streams = _probe_subs(video) if probe_streams is None else probe_streams
    for s in streams:
        if not is_english((s.get('tags') or {}).get('language')):
            continue
        forced = (s.get('disposition') or {}).get('forced') == 1 or \
            'forced' in ((s.get('tags') or {}).get('title') or '').lower()
        have['forced' if forced else 'full'].append(f"embedded {s.get('codec_name')}")
    side = [(p, t, e) for p, t, e in sidecars(video) if ENGLISH.intersection(t)]
    full_srt = [p for p, t, e in side if e == '.srt' and not FORCED_TAGS.intersection(t)]
    full_lines = max((srt_cues(p) for p in full_srt), default=0)
    for p, tags, ext in side:
        if not FORCED_TAGS.intersection(tags):
            have['full'].append(p)
            continue
        if ext == '.srt':
            n = srt_cues(p)
            if (full_lines and n >= MISLABELED_SHARE * full_lines) or (not full_lines and n >= MISLABELED_LINES):
                have['mislabeled_forced'].append(p)
                continue
        have['forced'].append(p)
    return have


def fix_mislabeled(video, have, log=print):
    """A "forced" .srt that is a full subtitle: make it the .en.srt when there
    is none, else remove it. Returns True if the file now has full English."""
    for p in have['mislabeled_forced']:
        target = os.path.join(os.path.dirname(video), os.path.splitext(os.path.basename(video))[0] + '.en.srt')
        if not have['full'] and not os.path.exists(target):
            os.rename(p, target)
            have['full'].append(target)
            log(f"  {os.path.basename(p)} is a full subtitle: renamed to {os.path.basename(target)}")
        else:
            os.remove(p)
            log(f"  {os.path.basename(p)} is a full subtitle labeled forced: removed")
    have['mislabeled_forced'] = []
    return bool(have['full'])


# ------------------------------------------------------------ audio, models

def load_audio(video, stream=0):
    pcm = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', video, '-map', f'0:a:{stream}',
                          '-ac', '1', '-ar', str(SR), '-f', 's16le', '-'],
                         capture_output=True, check=True).stdout
    import numpy as np
    return np.frombuffer(pcm, np.int16).astype(np.float32) / 32768


def english_audio_index(video):
    """Index (among audio streams) of the first English track, else 0."""
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a', '-show_entries',
                              'stream_tags=language', '-of', 'json', video],
                             capture_output=True, text=True, timeout=120).stdout
        for i, s in enumerate(json.loads(out or '{}').get('streams', [])):
            if is_english((s.get('tags') or {}).get('language')):
                return i
    except (subprocess.SubprocessError, ValueError):
        pass
    return 0


class Models:
    """Whisper models, loaded on first use. device: 'cuda' or 'cpu'."""

    def __init__(self, device='cpu', threads=8, detect='base', translate=None, transcribe=None):
        self.device = device
        self.threads = threads
        self.names = {'detect': detect,
                      'translate': translate or ('small' if device == 'cuda' else 'medium'),
                      'transcribe': transcribe or 'small'}
        self.loaded = {}

    def get(self, role):
        name = self.names[role]
        if name not in self.loaded:
            from faster_whisper import WhisperModel
            # CUDA on a compute-capability-5 card only does float32
            ctype = os.environ.get('SUBTITLE_COMPUTE_TYPE') or ('float32' if self.device == 'cuda' else 'int8')
            self.loaded[name] = WhisperModel(name, device=self.device, compute_type=ctype,
                                             cpu_threads=self.threads)
        return self.loaded[name]


def detect_language(model, audio):
    """(language, probability) for up to 30 s of audio, through CTranslate2
    directly (faster-whisper 0.10 has no detect_language helper)."""
    import numpy as np
    import ctranslate2
    chunk = audio[:30 * SR]
    if len(chunk) < 30 * SR:
        chunk = np.pad(chunk, (0, 30 * SR - len(chunk)))
    feats = model.feature_extractor(chunk)[:, :3000]
    sv = ctranslate2.StorageView.from_array(np.ascontiguousarray(feats[None]).astype(np.float32))
    token, prob = model.model.detect_language(sv)[0][0]
    return token.strip('<|>'), prob


def speech_pieces(audio):
    """Speech stretches (start, end) in samples, split to <= 30 s, >= 1.5 s."""
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    out = []
    for s in get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=700)):
        a, b = s['start'], s['end']
        while b - a > 30 * SR:
            out.append((a, a + 30 * SR))
            a += 30 * SR
        if b - a >= 1.5 * SR:
            out.append((a, b))
    return out


# ------------------------------------------------------------ srt

def ts(sec):
    ms = max(0, int(round(sec * 1000)))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def wrap(text, width=42):
    """At most two lines, split near the middle at a space."""
    text = re.sub(r'\s+', ' ', text).strip()
    if len(text) <= width:
        return text
    mid = len(text) // 2
    spaces = [i for i, c in enumerate(text) if c == ' ']
    if not spaces:
        return text
    cut = min(spaces, key=lambda i: abs(i - mid))
    return text[:cut] + '\n' + text[cut + 1:]


def cues_from_segments(segments, offset=0.0):
    """Subtitle cues [(start, end, text)] from Whisper segments, splitting long
    segments at word boundaries (needs word timestamps) into short cues."""
    cues = []
    for seg in segments:
        words = getattr(seg, 'words', None) or []
        if not words or (seg.end - seg.start <= CUE_MAX_SECONDS and len(seg.text) <= CUE_MAX_CHARS):
            if seg.text.strip():
                cues.append((offset + seg.start, offset + seg.end, seg.text.strip()))
            continue
        cur, start = [], None
        for w in words:
            if start is None:
                start = w.start
            cur.append(w)
            text = ''.join(x.word for x in cur).strip()
            # End a cue at a sentence end, at a comma once it's a line long,
            # or when it gets too long to read
            if (text.endswith(('.', '?', '!')) or (len(text) >= 42 and text.endswith((',', ';', ':')))
                    or w.end - start >= CUE_MAX_SECONDS or len(text) >= CUE_MAX_CHARS):
                cues.append((offset + start, offset + w.end, text))
                cur, start = [], None
        if cur:
            cues.append((offset + start, offset + cur[-1].end, ''.join(x.word for x in cur).strip()))
    return [c for c in cues if c[2] and not _hallucination(c[2])]


_JUNK = re.compile(r'^(thanks? (you )?for watching|thank you for watching|subtitles? by.*|please subscribe'
                   r'|like and subscribe)[\s.!]*$|^\W*$', re.I)


def _hallucination(text):
    return bool(_JUNK.match(text.strip()))


def write_srt(path, cues):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        for i, (a, b, text) in enumerate(cues, 1):
            f.write(f"{i}\n{ts(a)} --> {ts(max(b, a + 0.5))}\n{wrap(text)}\n\n")
    os.replace(tmp, path)


# ------------------------------------------------------------ the work

def find_foreign(models, audio, wait_if_busy=lambda: None):
    """[(start, end, language)] in samples, adjacent pieces of one language merged."""
    det = models.get('detect')
    found = []
    for a, b in speech_pieces(audio):
        wait_if_busy()
        lang, prob = detect_language(det, audio[a:b])
        if lang != 'en' and prob >= FORCED_MIN_PROB:
            if found and found[-1][2] == lang and a - found[-1][1] <= 2 * SR:
                found[-1] = (found[-1][0], b, lang)
            else:
                found.append((a, b, lang))
    return found


def forced_cues(models, audio, foreign, wait_if_busy=lambda: None):
    tr = models.get('translate')
    cues = []
    for a, b, lang in foreign:
        wait_if_busy()
        segs, _ = tr.transcribe(audio[a:b], task='translate', language=lang, beam_size=5,
                                condition_on_previous_text=False, word_timestamps=True)
        cues += cues_from_segments(list(segs), offset=a / SR)
    return cues


def full_cues(models, audio, wait_if_busy=lambda: None):
    tr = models.get('transcribe')
    segs, _ = tr.transcribe(audio, task='transcribe', language='en', beam_size=5, vad_filter=True,
                            word_timestamps=True)
    out = []
    for seg in segs:          # a generator: decoding happens as we iterate
        wait_if_busy()
        out.append(seg)
    return cues_from_segments(out)


GOOD_TRANSLATORS = ('medium', 'large', 'large-v2', 'large-v3')


def load_audio_range(video, start, end, stream=0):
    """Audio between start and end seconds, without decoding the rest."""
    pcm = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-ss', f'{start:.2f}', '-t', f'{end - start:.2f}',
                          '-i', video, '-map', f'0:a:{stream}', '-ac', '1', '-ar', str(SR), '-f', 's16le', '-'],
                         capture_output=True, check=True).stdout
    import numpy as np
    return np.frombuffer(pcm, np.int16).astype(np.float32) / 32768


def retranslate(video, models, foreign, wait_if_busy=lambda: None, log=print):
    """Translate known foreign stretches [[start_s, end_s, lang]] again with
    this host's (better) translation model and replace the forced file."""
    tr = models.get('translate')
    stream = english_audio_index(video)
    cues = []
    for start, end, lang in foreign:
        wait_if_busy()
        audio = load_audio_range(video, start, end, stream)
        segs, _ = tr.transcribe(audio, task='translate', language=lang, beam_size=5,
                                condition_on_previous_text=False, word_timestamps=True)
        cues += cues_from_segments(list(segs), offset=start)
    stem = os.path.splitext(video)[0]
    if cues:
        write_srt(stem + '.en.forced.srt', cues)
    log(f"  forced re-translated with {models.names['translate']}: {len(cues)} lines")
    return len(cues)


def needs(video, have, full_after_days=7):
    """(need_forced, need_full) for a file, given existing_subs(video)."""
    age_days = (time.time() - os.path.getmtime(video)) / 86400
    return not have['forced'], not have['full'] and age_days >= full_after_days


def needs_audio(video, full_after_days=7):
    """Whether process() will have to listen to this file."""
    have = existing_subs(video)
    if have['mislabeled_forced'] and not have['full']:
        have = dict(have, full=have['mislabeled_forced'])   # process() renames it to the .en.srt
    return any(needs(video, have, full_after_days))


def prepare_audio(video, out):
    """Write the English audio track as 16 kHz mono Opus (~15 MB/hour), so a
    host that sees the library over a slow network link can fetch that
    instead of the whole video."""
    tmp = out + '.tmp'
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', video, '-map',
                    f'0:a:{english_audio_index(video)}', '-vn', '-ac', '1', '-ar', str(SR),
                    '-c:a', 'libopus', '-b:a', '32k', '-f', 'ogg', tmp],
                   capture_output=True, check=True, timeout=3600)
    os.replace(tmp, out)


def process(video, models, full_after_days=7, wait_if_busy=lambda: None, log=print, audio_file=None):
    """Do what this file needs. Returns a result dict for the marker file.
    audio_file: the audio already extracted by prepare_audio, if any."""
    stem = os.path.splitext(video)[0]
    result = {'forced': None, 'full': None}
    have = existing_subs(video)
    if have['mislabeled_forced']:
        fix_mislabeled(video, have, log=log)
        result['fixed_mislabeled'] = True
    need_forced, need_full = needs(video, have, full_after_days)
    if have['forced']:
        result['forced'] = 'had'
    if have['full']:
        result['full'] = 'had'
    elif not need_full:
        result['full'] = 'waiting'      # Bazarr's turn first
    if not need_forced and not need_full:
        return result

    t0 = time.time()
    if audio_file:
        audio = load_audio(audio_file)
    else:
        audio = load_audio(video, english_audio_index(video))
    log(f"  audio {len(audio) / SR / 60:.0f} min loaded in {time.time() - t0:.0f}s")
    if need_forced:
        t1 = time.time()
        foreign = find_foreign(models, audio, wait_if_busy)
        secs = sum(b - a for a, b, _ in foreign) / SR
        if len(foreign) >= FORCED_MIN_PIECES and secs >= FORCED_MIN_SECONDS:
            cues = forced_cues(models, audio, foreign, wait_if_busy)
            if cues:
                write_srt(stem + '.en.forced.srt', cues)
                langs = sorted({l for _, _, l in foreign})
                result['forced'] = f"made: {len(cues)} lines ({', '.join(langs)})"
                result['forced_model'] = models.names['translate']
                result['foreign'] = [[round(a / SR, 2), round(b / SR, 2), l] for a, b, l in foreign]
            else:
                result['forced'] = 'none'
        else:
            result['forced'] = 'none'
        log(f"  forced: {result['forced']} ({len(foreign)} foreign stretches, {secs:.0f}s; "
            f"{time.time() - t1:.0f}s)")
    if need_full:
        t2 = time.time()
        cues = full_cues(models, audio, wait_if_busy)
        if cues:
            write_srt(stem + '.en.srt', cues)
            result['full'] = f"made: {len(cues)} lines"
        else:
            result['full'] = 'no speech'
        log(f"  full: {result['full']} ({time.time() - t2:.0f}s)")
    return result
