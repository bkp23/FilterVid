#!/usr/bin/env python3
r"""filtervid - mute profanity in a video and write subtitles for the muted lines.

Standard library only.  External tools: ffmpeg and ffprobe, looked up next to
this script (or in its bin\ or ffmpeg\bin\ folder) before falling back to PATH.
Double-click to process .\input into .\output (the window stays open at the end).

Usage:
  filtervid.py [--jobs N] [--threads N]       (every video in .\input -> .\output)
  filtervid.py --batch INPUT_DIR OUTPUT_DIR [--jobs N] [--threads N]
  filtervid.py VIDEO [SRT] [-o OUT_VIDEO] [--subs-output OUT_SRT]
  filtervid.py --preview [SRT_OR_DIR ...]      (show replacements, touch nothing;
                                               default: .\input)

Word lists: one entry per line, "phrase|replacement".  Several replacements
("phrase|one|two") are picked at random, reproducibly per subtitle file.  An
empty replacement ("phrase|") deletes the phrase; no "|" at all gives "****".
"^phrase" matches only at the start of a sentence or clause; "*word*" matches
any word containing "word"; "(word)" before or after a phrase must be there but
isn't replaced; "{a,b}" lists alternatives.  Entries are tried in file order and
the first match wins.  Lines starting with # are comments.  See 1_mute_words.txt.

2_subtitle_words.txt (same syntax) is the second pass: milder words that never cause
muting, cleaned only in the lines 1_mute_words.txt caught, i.e. the ones on screen.

Each output .srt opens with a short message ("FilterVid cleaned 23 lines"), which shows
that the player is reading it.  --no-intro leaves the message out.
"""

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, wait

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
VIDEO_EXTS = ('.mkv', '.mp4', '.m4v', '.avi', '.mov', '.webm')
DEFAULT_MASK = '****'
MUTE_CHUNK = 50  # mute intervals per ffmpeg volume filter
INTRO_MS = 3000      # how long the opening message shows
INTRO_MIN_MS = 1000  # leave it out if the first subtitle allows less time than this

_print_lock = threading.Lock()


def _short(name, width=30):
    return name if len(name) <= width else name[:width - 3] + '...'


def _hms(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f'{h}:{m:02}:{s:02}' if h else f'{m}:{s:02}'


class Status:
    """A self-updating line at the bottom of the console showing how far along
    each running video is; log() prints above it.  Only on a real console."""

    def __init__(self):
        self.enabled = sys.stdout.isatty()
        self.total = self.done = 0
        self.jobs = {}      # name -> [fraction, start time]
        self.shown = ''     # text currently on the status line
        self.last_draw = 0.0

    def clear(self):  # caller holds _print_lock
        if self.shown:
            sys.stdout.write('\r' + ' ' * len(self.shown) + '\r')
            sys.stdout.flush()
            self.shown = ''

    def draw(self):  # caller holds _print_lock
        if not self.enabled or not self.jobs:
            return self.clear()
        now = time.monotonic()
        parts = []
        for name, (frac, t0) in self.jobs.items():
            s = f'{_short(name)} {frac:4.0%}'
            if frac >= 0.01:
                s += f' ({_hms((now - t0) * (1 - frac) / frac)} left)'
            parts.append(s)
        text = (f'[{self.done}/{self.total} done] ' if self.total > 1 else '') + ' | '.join(parts)
        text = text[:max(10, shutil.get_terminal_size().columns - 1)]  # never wrap
        sys.stdout.write('\r' + text + ' ' * max(0, len(self.shown) - len(text)))
        sys.stdout.flush()
        self.shown, self.last_draw = text, now

    def start(self, name):
        with _print_lock:
            self.jobs[name] = [0.0, time.monotonic()]
            self.draw()

    def update(self, name, frac):
        with _print_lock:
            if name in self.jobs:
                self.jobs[name][0] = frac
                if time.monotonic() - self.last_draw >= 0.5:
                    self.draw()

    def finish(self, name):
        with _print_lock:
            self.jobs.pop(name, None)
            self.done += 1
            self.draw()


STATUS = Status()


def log(*args):
    with _print_lock:
        STATUS.clear()
        print(*args, flush=True)
        STATUS.draw()


# --------------------------------------------------------------------------- SRT

TIMING_RE = re.compile(
    r'(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)'
)


class Cue:
    __slots__ = ('start', 'end', 'text')

    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text  # times in ms


def read_text(path):
    raw = open(path, 'rb').read()
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16')
    for enc in ('utf-8-sig', 'cp1252'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode('latin-1')


def _ms(h, m, s, frac):
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(frac.ljust(3, '0')[:3])


def parse_srt(text):
    """Tolerant SRT parser: ignores index numbers, tolerates missing/extra blank
    lines, returns cues sorted by start time."""
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    timing_idx = [i for i, l in enumerate(lines) if TIMING_RE.search(l)]
    cues = []
    for n, i in enumerate(timing_idx):
        stop = timing_idx[n + 1] if n + 1 < len(timing_idx) else len(lines)
        body = lines[i + 1:stop]
        while body and not body[-1].strip():
            body.pop()
        # the line before the next timing line is that cue's index number
        if n + 1 < len(timing_idx) and body and body[-1].strip().isdigit() \
                and (len(body) == 1 or not body[-2].strip()):
            body.pop()
            while body and not body[-1].strip():
                body.pop()
        g = TIMING_RE.search(lines[i]).groups()
        cues.append(Cue(_ms(*g[:4]), _ms(*g[4:]), '\n'.join(l.rstrip() for l in body)))
    cues.sort(key=lambda c: c.start)
    return cues


def fmt_time(ms):
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f'{h:02}:{m:02}:{s:02},{ms:03}'


def write_srt(path, cues):
    with open(path, 'w', encoding='utf-8', newline='\r\n') as f:
        for n, c in enumerate(cues, 1):
            f.write(f'{n}\n{fmt_time(c.start)} --> {fmt_time(c.end)}\n{c.text}\n\n')


def add_intro(cues):
    """Put the opening message before the cleaned cues (sorted by start time).  It
    ends early if the first one starts early, and is left out if there's no room."""
    end = min(INTRO_MS, cues[0].start) if cues else INTRO_MS
    if end < INTRO_MIN_MS:
        return cues
    n = len(cues)
    text = (f'FilterVid cleaned {n} line{"" if n == 1 else "s"}' if n
            else 'FilterVid: No cleanup needed')
    return [Cue(0, end, text)] + cues


# ------------------------------------------------------------------ replacement

APOS = "'\u2019\u2018"
CAP_NEXT = '\x01'  # marks "capitalize the next word" after a deletion at sentence start
DELETED = '\x02'   # marks any other deletion

# where a "^" entry may match: a capitalized first word of a subtitle, or right
# after sentence/clause punctuation, a closing tag/bracket/parenthetical, an
# opening quote or a dialogue dash.  A plain line break doesn't count: subtitle
# lines often wrap in the middle of a sentence.
CLAUSE_START = (r'(?:\A(?=(?-i:[A-Z]))|(?<=^-)|(?<=[.!?,;:"\u201c)\]}>\u2026\u266a])'
                r'|(?<=[.!?,;:)\]}>\u2026\u266a\-\u2013\u2014]\s))')


def _norm(s):
    s = re.sub(r'\s+', ' ', s.strip().lower())
    return re.sub(f'[{APOS}]', "'", s)


TAG = r'(?:<[^>]*>|\{[^}]*\})'   # <i>, </i>, {\an8} ...
GAP = rf'(?:\s|{TAG})*\s(?:\s|{TAG})*|{TAG}+'   # between words: spaces and/or tags


def _words_pattern(text, sep=f'(?:{GAP})'):
    return sep.join(''.join(f'[{APOS}]' if ch in APOS else re.escape(ch) for ch in word)
                    for word in text.split())


def _key_pattern(key):
    """Regex for one word-list key.
      ^key            only at the start of a sentence or clause
      *word*          "*" first/last: any letters there ("*fuck*")
      (before) key    "before" must come right before the key; it is not replaced
      key (after)     "after" must come right after the key; it is not replaced"""
    before = after = ''
    m = re.match(r'\(([^)]+)\)\s*', key)
    if m:
        before, key = m.group(1).strip(), key[m.end():]
    m = re.search(r'\s*\(([^)]+)\)$', key)
    if m:
        after, key = m.group(1).strip(), key[:m.start()]
    clause = key.startswith('^')
    if clause:
        key = key[1:].lstrip()
    pre, post = key.startswith('*'), key.endswith('*') and len(key) > 1
    key = key[1 if pre else 0:len(key) - 1 if post else len(key)]
    pat = (r'\w*' if pre else '') + _words_pattern(key) + (r'\w*' if post else '')
    if clause:
        pat = CLAUSE_START + pat
    elif pre or key[:1].isalnum():
        pat = r'(?<!\w)' + pat
    if post or key[-1:].isalnum():
        pat += r'(?!\w)'
    if before:  # lookbehind must be fixed-width: one whitespace character per gap
        b = _words_pattern(before, r'\s')
        edge = r'(?<!\w)' if before[:1].isalnum() else ''
        pat = f'(?<={edge}{b}\\s)' + pat
    if after:
        a = _words_pattern(after) + (r'(?!\w)' if after[-1:].isalnum() else '')
        pat += rf'(?=\s+{a})'
    return pat


def _core_words(key):
    """The words a key's match must contain: no context words, "^", catch-all
    "*" or edge punctuation."""
    key = re.sub(r'^\([^)]*\)\s*|\s*\([^)]*\)$', '', key).lstrip('^').strip()
    if key.startswith('*'):
        key = key[1:]
    if key.endswith('*') and len(key) > 1:
        key = key[:-1]
    edge = r'[^\w*' + APOS + ']+'
    words = (re.sub(f'^{edge}|{edge}$', '', w) for w in key.split())
    return [w for w in words if w]


def expand_braces(key):
    """"{fucking,fuckin'} idiot" -> ["fucking idiot", "fuckin' idiot"]"""
    m = re.search(r'\{([^{}]*)\}', key)
    if not m:
        return [key]
    return [k for alt in m.group(1).split(',')
            for k in expand_braces(key[:m.start()] + alt.strip() + key[m.end():])]


def match_case(orig, repl):
    """Carry the original's capitalization over to the replacement."""
    letters = [c for c in orig if c.isalpha()]
    if not letters or not any(c.isalpha() for c in repl):
        return repl
    if len(letters) > 1 and all(c.isupper() for c in letters):
        return repl.upper()
    i = next(k for k, c in enumerate(repl) if c.isalpha())
    if letters[0].isupper():
        return repl[:i] + repl[i].upper() + repl[i + 1:]
    if re.match(r"I\b", repl[i:]):          # "I", "I'm", ... stay capitalized
        return repl
    return repl[:i] + repl[i].lower() + repl[i + 1:]


def keep_line_break(orig, repl):
    """If the matched phrase spanned a line break, put one back in roughly the
    same place in the replacement."""
    if '\n' not in orig:
        return repl
    words_before = len(orig[:orig.index('\n')].split())
    spaces = [m.start() for m in re.finditer(' ', repl)]
    if not spaces:
        return repl
    pos = spaces[min(words_before, len(spaces)) - 1] if words_before else spaces[0]
    return repl[:pos] + '\n' + repl[pos + 1:]


class Swears:
    def __init__(self, path):
        self.keys, self.repls = [], []  # file order = priority
        self.cleanup = None             # follow-up Swears for the lines this one changes
        index = {}
        for lineno, line in enumerate(read_text(path).splitlines(), 1):
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            parts = line.split('|')
            key = parts[0].strip()
            if not key.strip('^* '):
                continue
            repls = [p.strip() for p in parts[1:]] if len(parts) > 1 else [DEFAULT_MASK]
            for key in expand_braces(key):
                nk = _norm(key)
                if nk in index:
                    log(f'warning: {os.path.basename(path)} line {lineno}: duplicate entry "{key}" '
                        f'(the later replacement wins; use "phrase|a|b" for variants)')
                    self.repls[index[nk]] = repls
                    continue
                index[nk] = len(self.keys)
                self.keys.append(key)
                self.repls.append(repls)
        # Speed: Python tries every alternative of one big pattern at every
        # position, so each entry gets an anchor, the word of it most entries
        # share ("fuck", "shit"...), and a line is only matched against entries
        # whose anchor it contains.  An entry whose anchor is absent can't
        # match, so the result is the same as matching against all of them.
        # the catch-all entries ("*fuck*") name the stems every other entry is built on
        stems = {w.lower() for k in self.keys if k.lstrip('^').startswith('*') or k.endswith('*')
                 for w in _core_words(k)}
        freq = {}
        for k in self.keys:
            for w in set(map(str.lower, _core_words(k))):
                freq[w] = freq.get(w, 0) + 1
        anchors, self.key_anchor = {}, []
        for k in self.keys:
            words = _core_words(k) or [k.strip('^*')]
            a = max(words, key=lambda w: (any(st in w.lower() for st in stems),
                                          freq.get(w.lower(), 0), len(w))).lower()
            self.key_anchor.append(anchors.setdefault(a, len(anchors)))
        self.anchor_res = [re.compile(_words_pattern(a), re.IGNORECASE) for a in anchors]
        self.prefilter = re.compile('|'.join(_words_pattern(a) for a in anchors),
                                    re.IGNORECASE) if anchors else None
        self._regexes = {}

    def _regex_for(self, text):
        """The pattern of every entry whose anchor occurs in text, or None."""
        if not self.prefilter or not self.prefilter.search(text):
            return None
        present = frozenset(i for i, r in enumerate(self.anchor_res) if r.search(text))
        rx = self._regexes.get(present)
        if rx is None:
            rx = self._regexes[present] = re.compile(
                '|'.join(f'(?P<k{i}>{_key_pattern(k)})' for i, k in enumerate(self.keys)
                         if self.key_anchor[i] in present),
                re.IGNORECASE | re.MULTILINE)
        return rx

    def clean(self, text, rng):
        regex = self._regex_for(text)
        if regex is None:
            return text
        # one pick per subtitle line for entries offering the same words, so
        # "Shit, shit, shit." -> "Dang, dang, dang." rather than "Dang, darn, dang."
        chosen = {}

        def sub(m):
            i = int(m.lastgroup[1:])
            orig = m.group(0)
            tags = ''.join(re.findall(TAG, orig))  # keep formatting found inside the phrase
            orig = re.sub(TAG, '', orig)
            options = self.repls[i]
            family = tuple(re.sub(r'\W', '', r.lower()) for r in options)
            if family not in chosen:
                chosen[family] = rng.randrange(len(options))
            repl = options[chosen[family]]
            if '\u2019' in orig:  # match the file's apostrophe style
                repl = repl.replace("'", '\u2019')
            if not repl:
                first = next((c for c in orig if c.isalpha()), '')
                return (CAP_NEXT if first.isupper() else DELETED) + tags
            return keep_line_break(orig, match_case(orig, repl)) + tags

        new = regex.sub(sub, text)
        if new != text:  # tidy up after deletions
            # "a fucking idiot" -> "an idiot"
            new = re.sub(r'\b([Aa]) +([' + CAP_NEXT + DELETED + r'] *)(?=[aeioAEIO]|[uU](?!s|ni|r))',
                         lambda m: m.group(1) + 'n ' + m.group(2), new)
            new = re.sub(CAP_NEXT + r'([^\w\n]*)(\w)', lambda m: m.group(1) + m.group(2).upper(), new)
            new = new.replace(CAP_NEXT, '').replace(DELETED, '')
            new = '\n'.join(re.sub(r'(?<=\w) +(?=[,.!?;:])', '', re.sub(r'[ \t]{2,}', ' ', l)).strip()
                            for l in new.split('\n'))
        return new


def clean_cues(cues, swears, seed_name):
    """[(cue, cleaned text)] for every cue 1_mute_words.txt changes (those get muted);
    the second list (2_subtitle_words.txt, swears.cleanup) is applied only to those lines."""
    seed = zlib.crc32(os.path.basename(seed_name).lower().encode())
    rng = random.Random(seed)
    rng2 = random.Random(seed + 1)  # its own picks, so the main pass's don't shift
    changed = []
    for c in cues:
        new = swears.clean(c.text, rng)
        if new != c.text:
            if swears.cleanup:
                new = swears.cleanup.clean(new, rng2)
            changed.append((c, new))
    return changed


def needs_attention(new):
    """A cleaned line that still shows the mask or lost all its words."""
    return (DEFAULT_MASK in new or not any(ch.isalpha() for ch in new)
            or re.search(r'(^|\s)[.,!?]+(\s|<|$)', re.sub(TAG, '', new), re.M) is not None)


def mute_intervals(changed, pad_ms):
    spans = sorted((max(0, c.start - pad_ms), c.end + pad_ms) for c, _ in changed)
    merged = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


# ---------------------------------------------------------------------- ffmpeg

def find_tool(name):
    exe = name + ('.exe' if os.name == 'nt' else '')
    for d in (SCRIPT_DIR, os.path.join(SCRIPT_DIR, 'bin'), os.path.join(SCRIPT_DIR, 'ffmpeg', 'bin')):
        p = os.path.join(d, exe)
        if os.path.isfile(p):
            return p
    return shutil.which(name)


def run(args):
    return subprocess.run(args, capture_output=True, text=True, encoding='utf-8',
                          errors='replace', stdin=subprocess.DEVNULL)


AAC_FRAME = 1024          # samples per AAC frame
ROLL_SECONDS = 2.0        # extra audio encoded on each side of a chunk, then dropped
MIN_CHUNK_SECONDS = 30


def _bitrate(channels):
    return '192k' if channels <= 2 else f'{min(64 * channels, 640)}k'


def _float(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def adts_frames(data):
    """Split an ADTS (.aac) byte stream into its frames."""
    frames, i = [], 0
    while i + 7 <= len(data):
        if data[i] != 0xFF or data[i + 1] & 0xF0 != 0xF0:
            raise RuntimeError('bad ADTS stream')
        n = ((data[i + 3] & 3) << 11) | (data[i + 4] << 3) | (data[i + 5] >> 5)
        if n < 7:
            raise RuntimeError('bad ADTS frame')
        if ((data[i + 2] & 1) << 2 | data[i + 3] >> 6) == 0:
            # the layout is described in a block only the first frame carries
            raise RuntimeError('audio layout cannot be split into chunks')
        frames.append(data[i:i + n])
        i += n
    return frames


# layouts AAC can only describe in a block the .aac format writes once; the
# same channels in the same order, labelled the standard way (side surrounds
# as rear surrounds), split fine.  Players send both to the surround speakers.
STANDARD_LAYOUT = {'5.1(side)': '5.1', '5.0(side)': '5.0', 'quad(side)': 'quad'}


class FFmpeg:
    """Audio is encoded in chunks on all CPU cores at once: ffmpeg's AAC encoder
    uses one core, so one file at a time would take minutes.  Each chunk starts
    on an AAC frame boundary and is encoded with ROLL_SECONDS of the neighbouring
    audio on each side, which is then dropped, so the frames join seamlessly
    (decoded, the result matches a single-pass encode)."""

    def __init__(self, threads=None):
        self.ffmpeg, self.ffprobe = find_tool('ffmpeg'), find_tool('ffprobe')
        missing = [n for n, p in (('ffmpeg', self.ffmpeg), ('ffprobe', self.ffprobe)) if not p]
        if missing:
            sys.exit(f'error: {" and ".join(missing)} not found. Put ffmpeg.exe and ffprobe.exe '
                     f'next to filtervid.py (or in its bin folder), or add them to PATH.')
        m = re.search(r'version n?(\d+)\.', run([self.ffmpeg, '-version']).stdout)
        # "-/opt file" reads an option value from a file (ffmpeg 7+); older builds
        # use -filter_script.  Git builds have no version number: treat as new.
        self.file_opt = '-/filter:a' if (not m or int(m.group(1)) >= 7) else '-filter_script:a'
        self.threads = max(1, threads or os.cpu_count() or 4)
        self.pool = ThreadPoolExecutor(max_workers=self.threads)  # shared by all files

    def audio_streams(self, video):
        """([{channels, rate, start}, ...] for each audio stream, duration in s)"""
        r = run([self.ffprobe, '-v', 'error', '-select_streams', 'a', '-show_entries',
                 'stream=channels,channel_layout,sample_rate,start_time:format=duration',
                 '-of', 'json', video])
        if r.returncode != 0:
            raise RuntimeError(f'ffprobe failed on {video}: {r.stderr.strip()}')
        info = json.loads(r.stdout or '{}')
        streams = [{'channels': int(_float(s.get('channels'), 2)) or 2,
                    'layout': s.get('channel_layout', ''),
                    'rate': int(_float(s.get('sample_rate'), 48000)) or 48000,
                    'start': _float(s.get('start_time'))} for s in info.get('streams', [])]
        return streams, _float(info.get('format', {}).get('duration'))

    def _run_with_progress(self, args, duration, on_progress):
        """Run ffmpeg, calling on_progress(fraction done) as it reports its
        position.  Returns (returncode, stderr)."""
        proc = subprocess.Popen([args[0], '-nostats', '-progress', 'pipe:1'] + args[1:],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True,
                                encoding='utf-8', errors='replace')
        err = []
        reader = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
        reader.start()
        try:
            for line in proc.stdout:
                key, _, val = line.strip().partition('=')
                # out_time_ms is microseconds too (a long-standing ffmpeg quirk)
                if key in ('out_time_us', 'out_time_ms') and val.isdigit() and duration > 0:
                    on_progress(min(1.0, int(val) / 1e6 / duration))
            proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        reader.join()
        return proc.returncode, ''.join(err)

    def _script(self, work, name, filters):
        path = os.path.join(work, name)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(',\n'.join(filters))
        return path

    def _encode_chunk(self, video, track, filters, start, end, roll, est_end, rate,
                      st, work, on_progress):
        """Encode samples [start, end) of one audio track (end None: to the end)
        and return the path of an ADTS file holding exactly those frames."""
        pre = min(roll, start // AAC_FRAME)   # whole frames of lead-in
        first = start - pre * AAC_FRAME
        last = None if end is None else end + roll * AAC_FRAME
        trim = f'atrim=start_sample={first}' + ('' if last is None else f':end_sample={last}')
        tag = f'a{track}_{start}'
        relabel = ([f'channelmap=channel_layout={STANDARD_LAYOUT[st["layout"]]}']
                   if st['layout'] in STANDARD_LAYOUT else [])
        script = self._script(work, tag + '.txt',
                              filters + relabel + ['asetpts=N/SR/TB', trim, 'asetpts=PTS-STARTPTS'])
        path = os.path.join(work, tag + '.aac')
        args = [self.ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
                '-i', video, '-map', f'0:a:{track}', '-vn', '-sn', '-dn',
                '-c:a', 'aac', '-b:a', _bitrate(st['channels']), self.file_opt, script,
                '-f', 'adts', path]
        seconds = ((last if last is not None else est_end) - first) / rate
        rc, stderr = self._run_with_progress(args, seconds, on_progress)
        if rc != 0:
            raise RuntimeError(f'ffmpeg failed:\n{stderr.strip()[-2000:]}')
        with open(path, 'rb') as f:
            frames = adts_frames(f.read())
        # frame 0 is the encoder's priming frame and frame i holds input samples
        # [(i-1)*1024, i*1024): skip the priming and the lead-in frames
        if end is None:
            kept = frames[pre + 1:]
        else:
            want = (end - start) // AAC_FRAME
            kept = frames[pre + 1:pre + 1 + want]
            if len(kept) < want:
                raise RuntimeError('audio ended before the expected length')
        with open(path, 'wb') as f:
            f.write(b''.join(kept))
        return path

    def _encode_chunked(self, video, streams, duration, filters, work, on_progress):
        """Encode every audio track in parallel chunks; returns one ADTS file per track."""
        lock, done, jobs = threading.Lock(), {}, []
        for t, st in enumerate(streams):
            rate = st['rate']
            total = int(duration * rate)
            n = max(1, min(self.threads, int(duration // MIN_CHUNK_SECONDS)))
            step = -(-total // (n * AAC_FRAME)) * AAC_FRAME   # whole frames, rounded up
            roll = -(-int(ROLL_SECONDS * rate) // AAC_FRAME)
            for k in range(n):
                start = k * step
                end = None if k == n - 1 else start + step
                jobs.append((t, start, end, roll, total, rate, st))
        weight = {(j[0], j[1]): ((j[2] or j[4]) - j[1]) / j[5] for j in jobs}
        total_weight = sum(weight.values()) or 1

        def progress(key):
            def cb(frac):
                with lock:
                    done[key] = frac * weight[key]
                    f = sum(done.values()) / total_weight
                on_progress(f)
            return cb

        futures = [self.pool.submit(self._encode_chunk, video, t, filters, start, end, roll,
                                    total, rate, st, work, progress((t, start)))
                   for t, start, end, roll, total, rate, st in jobs]
        try:
            paths = [f.result() for f in futures]
        except BaseException:
            for f in futures:
                f.cancel()
            wait(futures)
            raise
        tracks = []
        for t in range(len(streams)):
            track = os.path.join(work, f'track{t}.aac')
            with open(track, 'wb') as out:
                for (jt, *_), p in zip(jobs, paths):
                    if jt == t:
                        with open(p, 'rb') as f:
                            shutil.copyfileobj(f, out)
                        os.remove(p)
            tracks.append(track)
        return tracks

    def _mux(self, video, tracks, streams, out):
        args = [self.ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error', '-y', '-i', video]
        for path, st in zip(tracks, streams):
            if st['start']:
                args += ['-itsoffset', f'{st["start"]:.6f}']
            args += ['-f', 'aac', '-i', path]
        args += ['-map', '0:V']
        for i in range(len(tracks)):
            args += ['-map', f'{i + 1}:a', f'-map_metadata:s:a:{i}', f'0:s:a:{i}']
        args += ['-c', 'copy', out]
        r = run(args)
        if r.returncode != 0 or not os.path.isfile(out):
            raise RuntimeError(f'ffmpeg failed muxing:\n{r.stderr.strip()[-2000:]}')

    def _single_pass(self, video, streams, duration, filters, work, out, on_progress):
        """One ffmpeg for everything: slower, but takes any audio layout."""
        script = self._script(work, 'all.txt', filters)
        args = [self.ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
                '-i', video, '-map', '0:V', '-map', '0:a', '-sn', '-dn',
                '-c:v', 'copy', '-c:a', 'aac', self.file_opt, script]
        for i, st in enumerate(streams):
            args += [f'-b:a:{i}', _bitrate(st['channels'])]
        args.append(out)
        rc, stderr = self._run_with_progress(args, duration, on_progress)
        if rc != 0 or not os.path.isfile(out):
            raise RuntimeError(f'ffmpeg failed:\n{stderr.strip()[-2000:]}')

    def mute(self, video, out, intervals, on_progress=lambda frac: None):
        """Copy video, silence every audio track during the intervals, drop the
        original (uncensored) subtitle tracks."""
        streams, duration = self.audio_streams(video)
        if not streams:
            raise RuntimeError(f'no audio streams in {video}')
        # ffmpeg's expression parser has a nesting limit, so chain one volume
        # filter per chunk of intervals rather than one giant expression
        filters = []
        for k in range(0, len(intervals), MUTE_CHUNK):
            enable = '+'.join(f'between(t,{s / 1000:.3f},{e / 1000:.3f})'
                              for s, e in intervals[k:k + MUTE_CHUNK])
            filters.append(f"volume=volume=0:enable='{enable}'")
        root, ext = os.path.splitext(out)
        tmp_out = root + '.partial' + ext
        work = tempfile.mkdtemp(prefix='filtervid_')
        try:
            tracks = None
            if duration > 0:
                try:
                    tracks = self._encode_chunked(video, streams, duration, filters, work,
                                                  on_progress)
                except RuntimeError as e:
                    log(f'[{os.path.basename(video)}] chunked encode failed, '
                        f'encoding in one piece instead (slower): {e}')
            if tracks:
                self._mux(video, tracks, streams, tmp_out)
            else:
                self._single_pass(video, streams, duration, filters, work, tmp_out, on_progress)
            os.replace(tmp_out, out)
        finally:
            shutil.rmtree(work, ignore_errors=True)
            if os.path.exists(tmp_out):
                os.remove(tmp_out)


# ------------------------------------------------------------------------ jobs

def process(video, srt, out_video, out_srt, swears, pad_ms, ff, intro=True):
    name = os.path.basename(video)
    try:
        cues = parse_srt(read_text(srt))
        changed = clean_cues(cues, swears, srt)
        if os.path.isfile(out_srt):
            os.remove(out_srt)
        if not changed:
            log(f'[{name}] no profanity found; copying unchanged')
            shutil.copy2(video, out_video)
            if intro:
                write_srt(out_srt, add_intro([]))
            return
        intervals = mute_intervals(changed, pad_ms)
        log(f'[{name}] {len(changed)} lines, muting {len(intervals)} spans...')
        STATUS.start(name)
        ff.mute(video, out_video, intervals, lambda frac: STATUS.update(name, frac))
        cleaned = [Cue(c.start, c.end, new) for c, new in changed]
        write_srt(out_srt, add_intro(cleaned) if intro else cleaned)
        log(f'[{name}] done -> {os.path.basename(out_video)}')
    finally:
        STATUS.finish(name)


def find_subs(video):
    root = os.path.splitext(video)[0]
    if os.path.isfile(root + '.srt'):
        return root + '.srt'
    folder, stem = os.path.split(root)
    near = [f for f in os.listdir(folder or '.')
            if f.lower().endswith('.srt') and f.startswith(stem + '.')]
    return os.path.join(folder, near[0]) if len(near) == 1 else None


def batch(in_dir, out_dir, swears, pad_ms, jobs, threads=None, intro=True):
    os.makedirs(out_dir, exist_ok=True)
    videos = sorted(os.path.join(in_dir, f) for f in os.listdir(in_dir)
                    if f.lower().endswith(VIDEO_EXTS) and '.partial.' not in f)
    work = []
    for v in videos:
        srt = find_subs(v)
        if not srt:
            log(f'[{os.path.basename(v)}] no matching .srt; skipped')
            continue
        stem, ext = os.path.splitext(os.path.basename(v))
        work.append((v, srt, os.path.join(out_dir, f'{stem}_filtered{ext}'),
                     os.path.join(out_dir, f'{stem}_filtered.srt')))
    if not work:
        log(f'nothing to do in {in_dir}')
        return 0
    ff = FFmpeg(threads)
    STATUS.total = len(work)
    failures = 0
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {pool.submit(process, *w, swears, pad_ms, ff, intro): w[0] for w in work}
        for fut, v in futures.items():
            try:
                fut.result()
            except Exception as e:
                failures += 1
                log(f'[{os.path.basename(v)}] FAILED: {e}')
    log(f'finished: {len(work) - failures} ok, {failures} failed')
    return 1 if failures else 0


def preview(paths, swears):
    files = []
    for p in paths:
        if os.path.isdir(p):
            files += sorted(os.path.join(p, f) for f in os.listdir(p) if f.lower().endswith('.srt'))
        else:
            files.append(p)
    flagged = 0
    for f in files:
        changed = clean_cues(parse_srt(read_text(f)), swears, f)
        print(f'===== {os.path.basename(f)}: {len(changed)} lines')
        for c, new in changed:
            mark = '!!' if needs_attention(new) else '  '
            flagged += mark == '!!'
            print(f'{mark}{c.text.replace(chr(10), " / ")}\n    -> {new.replace(chr(10), " / ")}')
    if flagged:
        print(f'\n{flagged} line(s) marked !! still show "{DEFAULT_MASK}" or lost all their words: '
              f'add 1_mute_words.txt entries for them.')


def main():
    ap = argparse.ArgumentParser(description='Mute profanity in videos using their subtitles.')
    ap.add_argument('video', nargs='?', help='input video')
    ap.add_argument('srt', nargs='?', help='input .srt (default: same name as the video)')
    ap.add_argument('-i', '--input', help='input video (same as VIDEO)')
    ap.add_argument('-s', '--subs', help='input .srt (same as SRT)')
    ap.add_argument('-o', '--output', help='output video (default: <video>_filtered.<ext>)')
    ap.add_argument('--subs-output', help='output .srt (default: <output video>.srt)')
    ap.add_argument('--batch', nargs=2, metavar=('INPUT_DIR', 'OUTPUT_DIR'),
                    help='process every video in INPUT_DIR that has a matching .srt '
                         '(the default, with input and output folders next to this script)')
    ap.add_argument('--preview', nargs='*', metavar='SRT_OR_DIR',
                    help='print what would be replaced; no video is touched '
                         '(default: the input folder next to this script)')
    ap.add_argument('-w', '--mute-words', dest='swears', metavar='FILE', default=os.path.join(SCRIPT_DIR, '1_mute_words.txt'),
                    help='first pass: words that cause muting (default: 1_mute_words.txt next to this script)')
    ap.add_argument('-c', '--subtitle-words', dest='cleanup', metavar='FILE', default=None,
                    help='second pass: words cleaned in muted lines only, never muted '
                         '(default: 2_subtitle_words.txt next to this script, if present)')
    ap.add_argument('-p', '--pad', type=float, default=0.0, help='seconds of extra mute around each line')
    ap.add_argument('-j', '--jobs', type=int, default=2, help='videos processed at once in --batch (default 2)')
    ap.add_argument('-t', '--threads', type=int, default=None,
                    help='audio encoders run at once, shared by all videos '
                         f'(default: one per CPU thread, {os.cpu_count()} here)')
    ap.add_argument('--no-intro', dest='intro', action='store_false',
                    help='leave out the message at the start of each output .srt')
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):  # subtitles contain characters like ♪
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')

    if not os.path.isfile(a.swears):
        sys.exit(f'error: word list not found: {a.swears}')
    swears = Swears(a.swears)
    cleanup = a.cleanup or os.path.join(SCRIPT_DIR, '2_subtitle_words.txt')
    if os.path.isfile(cleanup):
        swears.cleanup = Swears(cleanup)
    elif a.cleanup:
        sys.exit(f'error: word list not found: {a.cleanup}')
    pad_ms = round(a.pad * 1000)

    if a.preview is not None:
        return preview(a.preview or [os.path.join(SCRIPT_DIR, 'input')], swears)
    if a.batch:
        return batch(a.batch[0], a.batch[1], swears, pad_ms, a.jobs, a.threads, a.intro)

    video = a.input or a.video
    if not video:
        in_dir = os.path.join(SCRIPT_DIR, 'input')
        if not os.path.isdir(in_dir):
            os.makedirs(in_dir)
            log(f'created {in_dir}: put videos and their .srt files there and run again')
            return 0
        return batch(in_dir, os.path.join(SCRIPT_DIR, 'output'), swears, pad_ms, a.jobs, a.threads,
                     a.intro)
    if not os.path.isfile(video):
        sys.exit(f'error: video not found: {video}')
    srt = a.subs or a.srt or find_subs(video)
    if not srt or not os.path.isfile(srt):
        sys.exit(f'error: subtitle file not found for {video}')
    root, ext = os.path.splitext(video)
    out = a.output or f'{root}_filtered{ext}'
    if os.path.abspath(out) == os.path.abspath(video):
        sys.exit('error: output video is the same file as the input')
    out_srt = a.subs_output or os.path.splitext(out)[0] + '.srt'
    process(video, srt, out, out_srt, swears, pad_ms, FFmpeg(a.threads), a.intro)
    return 0


def own_console():
    """True when this script has a console window to itself, i.e. it was
    double-clicked rather than run from a command prompt."""
    if os.name != 'nt' or not sys.stdin or not sys.stdin.isatty():
        return False
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        procs = (wintypes.DWORD * 16)()
        n = k32.GetConsoleProcessList(procs, 16)
        if not 0 < n <= 16:
            return False
        # double-click: only python (and the py launcher) share the console;
        # from a prompt, cmd/powershell/a terminal shell is in the list too
        for pid in procs[:n]:
            h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            ok = k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
            k32.CloseHandle(h)
            name = os.path.basename(buf.value).lower() if ok else ''
            if not re.fullmatch(r'(pyw?|pythonw?[\d.]*)\.exe', name):
                return False
        return True
    except (AttributeError, OSError):
        return False


if __name__ == '__main__':
    pause = len(sys.argv) == 1 and own_console()
    try:
        rc = main()
    except SystemExit as e:
        rc = e.code
        if isinstance(rc, str):
            print(rc, file=sys.stderr)
            rc = 1
    except Exception:
        if not pause:
            raise
        import traceback
        traceback.print_exc()
        rc = 1
    if pause:
        input('\nPress Enter to close...')
    sys.exit(rc)
