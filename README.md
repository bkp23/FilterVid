# FilterVid

Sophisticated and flexible audio filtering for videos with subtitles.

FilterVid removes objectionable language from a video over three steps:
1. FilterVid searches a video's `.srt` subtitles for "mute words" (by default, the f-word and the s-word).
2. It mutes the audio during those lines and writes a new subtitle file that contains only the muted lines, with the language cleaned up.
3. A second pass cleans "subtitle words" (milder words that don't warrant muting) from the subtitles.

The system is completely customizable and the rest of the time you're watching the video exactly as it was.

## Examples
| Original                 | Subtitle shown        |
|--------------------------|-----------------------|
| F\*\*\* off!                 | Get lost!              |
| Holy s\*\*\*!                | Holy cow!              |
| I don't give a f\*\*\*.      | I don't care.          |
| You're so full of s\*\*\*.   | You're so full of it.  |
| I'm a f\*\*\*ing idiot.      | I'm a real idiot.      |
| Don't f\*\*\* this up.       | Don't mess this up.    |

## Technical features
- Pure Python, standard library only: no packages to install.
- Uses ffmpeg for the audio. The video stream is copied untouched, so there's no quality loss and it's fast.
- Every audio track is muted (for example, several languages).
- Capitalization, line breaks, italics and positioning tags in the subtitles are kept.

## Installation

1. **Python 3.8 or newer** ([python.org](https://www.python.org/downloads/)).
2. **Get FilterVid**: clone this repository, or download it as a ZIP and extract it.
3. **ffmpeg and ffprobe** (version 7 or newer recommended):
   - **Windows:** download a release build, such as the "essentials" build from
     [gyan.dev](https://www.gyan.dev/ffmpeg/builds/). Copy `ffmpeg.exe` and
     `ffprobe.exe` from its `bin` folder into FilterVid's `bin` folder.
     Alternatively, install ffmpeg system-wide (`winget install Gyan.FFmpeg`).
   - **macOS:** `brew install ffmpeg`
   - **Linux:** `sudo apt install ffmpeg` (or your distribution's equivalent)

The folder should look like this:

```
FilterVid/
  filtervid.py
  1_mute_words.txt         first pass: words that cause muting
  2_subtitle_words.txt     second pass: milder words, cleaned in the subtitles only
  bin/
    ffmpeg.exe
    ffprobe.exe
```

## Usage

### The easy way: input and output folders

1. Run `filtervid.py`. It creates an `input` folder next to itself.
2. Put your videos in `input`, each with its subtitle file. The subtitles must
   share the video's name: `Movie.mkv` with `Movie.srt` or `Movie.en.srt`.
3. Run `filtervid.py` again. The results are written to `output`:
   - `Movie_filtered.mkv`: the video with the language muted
   - `Movie_filtered.srt`: subtitles for the muted lines only

Turn on your player's subtitles for the filtered video. They appear only while the audio is muted.

### From the command line

```
python filtervid.py                          process .\input into .\output
python filtervid.py --batch IN_DIR OUT_DIR   process another pair of folders
python filtervid.py Movie.mkv                one video (subtitles found by name)
python filtervid.py Movie.mkv Movie.srt -o Clean.mkv
python filtervid.py --preview                show what would change in .\input; touch nothing
python filtervid.py --preview Movie.srt      the same, for one subtitle file
python filtervid.py --preview subs_folder    the same, for every .srt in a folder
```

| Option | Meaning |
|---|---|
| `-o`, `--output FILE` | Output video (default: `<video>_filtered.<ext>`) |
| `--subs-output FILE` | Output subtitles (default: the output video's name with `.srt`) |
| `--batch IN OUT` | Process every video in `IN` that has a matching `.srt` |
| `--preview [SRT_OR_DIR...]` | Print each changed line and its replacement; no video is touched (default: the `input` folder) |
| `-w`, `--mute-words FILE` | Use a different first-pass list (default: `1_mute_words.txt`) |
| `-c`, `--subtitle-words FILE` | Use a different second-pass list (default: `2_subtitle_words.txt`, if present) |
| `-p`, `--pad SECONDS` | Extra silence around each muted line, if the subtitle timing is a bit off |
| `-j`, `--jobs N` | Videos processed at once in a batch (default 2) |
| `-t`, `--threads N` | Audio encoders run at once, shared by all videos (default: one per CPU thread) |
| `--no-intro` | Leave out the message at the start of each output `.srt` (a video with nothing to mute then gets no `.srt`) |

While videos are processing, a status line shows each one's progress and the
time remaining.

## How it works

1. The subtitles are matched against `1_mute_words.txt`. Each line that changes is a
   line to mute, from its start time to its end time.
2. Those lines are then run through `2_subtitle_words.txt`, which cleans milder words.
   This list never causes muting. It only tidies the subtitles that appear.
3. ffmpeg silences every audio track during the muted lines and re-encodes the
   audio as AAC, split across all CPU cores. The video stream is copied as is.
   The original subtitle tracks inside the video are dropped, since they would
   show the uncensored text.

Muting is only as accurate as the subtitle timing. If words slip through at the
edges of a line, use `--pad 0.3` or fix the subtitle timing. Subtitles that
don't match the video's audio (a different cut, or different frame rate) won't
line up.

## Customizing the word lists

Both lists are plain text files with one entry per line, in the form
`phrase|replacement`. Use `--preview` after editing to check the results before
processing any video.

| Syntax | Meaning |
|---|---|
| `phrase\|replacement` | Replace the phrase |
| `phrase\|one\|two\|three` | Pick one replacement at random (the same picks every time for a given file) |
| `phrase\|` | Delete the phrase |
| `phrase` | No replacement given: shows `****` |
| `^phrase` | Only at the start of a sentence or clause |
| `*word*` | Any word containing `word` (`*` at either end) |
| `(before) phrase` | `before` must come right before the phrase; it isn't replaced |
| `phrase (after)` | `after` must come right after the phrase; it isn't replaced |
| `{a,b,c}` | Alternatives: `{fucking,fuckin'} idiot` is two entries |
| `# comment` | Ignored |

Rules worth knowing:

- **Order matters.** Entries are tried top to bottom, and among matches starting
  at the same place, the first entry wins. Put longer phrases before shorter
  ones (`the f*** up` before `the f***`). A match that starts earlier in
  the line always wins, whatever the order.
- Matching ignores case, and the original's capitalization is carried over to
  the replacement.
- Straight and curly apostrophes are treated alike.
- Phrases match across line breaks and formatting tags.
- After a deletion, FilterVid tidies the spacing, capitalizes a new sentence
  start, and fixes "a"/"an".
- `--preview` marks with `!!` any line that still shows `****`, has no words
  left, or has stray punctuation. Those are the ones that need new entries.

## License

MIT: see [LICENSE](LICENSE).

ffmpeg is a separate project with its own license and is not included in this
repository.
