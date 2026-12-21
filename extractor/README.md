# Apple Journal Export Tools

Two command-line scripts that turn an iPhone backup into a private, browsable website of your Apple Journal entries.

| Script | Input | Output |
|---|---|---|
| `journal_extractor.py` | iPhone Finder backup (encrypted or not) | JSON + RTF text + media files (an auditable data package, also used for importing into **sojournal**) |
| `journal_to_html.py` | The extractor's output folder | Static website: one page per month, card-style entries, photos and link cards |

> Apple does not publish the Journal storage format. Both tools are based on a real iOS 26.7.1 backup and may need updating for other iOS versions.

## Quick start

```bash
python -m pip install iphone-backup-decrypt   # encrypted backups only
python -m pip install pillow pillow-heif      # optional: photo resizing and HEIC conversion

python journal_extractor.py \
  --backup-dir "$HOME/Library/Application Support/MobileSync/Backup/<DEVICE_BACKUP_ID>" \
  --output-dir extracted

python journal_to_html.py --input-dir extracted --output-dir site --timezone <IANA zone, e.g. America/New_York>
```

Open `site/index.html` in Chrome, Firefox or Safari. The site uses relative links, no JavaScript and no remote resources, so it works straight from disk.

Requirements: Python 3.10+ for the extractor, 3.9+ for the converter (on Windows the converter also needs `pip install tzdata` for named timezones).

## 1. Extractor — `journal_extractor.py`

Reads a Finder backup and writes:

| Output | Contents |
|---|---|
| `merged_entries.json` | Entries with nested assets, plus global and unattached asset lists |
| `entry_text/`, `entry_titles/` | Original entry text and titles as `.rtf` |
| `media/photos/`, `media/drawings/`, `media/link_previews/` | Photos, drawing payloads, music-link thumbnails and icons |
| `journals.json`, `entry_journal_links.json` | Raw journal rows |
| `reconciliation.json`, `issues.log` | Integrity checks and a log (no journal content) |

| Option | Meaning |
|---|---|
| `--backup-dir` | The device's backup folder (contains `Manifest.plist`) |
| `--output-dir` | Destination; must not exist unless `--replace` is given |
| `--replace` | Delete the existing output folder first. Check the path |

Encrypted backups: the script prompts `Finder backup password:` in the terminal. Never put the password in a command line, chat or log. The backup itself is only read, never modified.

Exit status is `0` only if every reconciliation check passes. Windows (iTunes backups) is untested.

## 2. HTML converter — `journal_to_html.py`

```
site/
├── index.html              years and months with entry counts (newest first)
├── assets/style.css        light and dark mode
├── 2024/2024-11.html       one file per month, one card per entry
├── undated.html            only if some entries have no date
├── media/2024/11/<entry>/  photos, link art, raw drawings
└── export-report.json      counts only
```

What it renders: the date, bookmark flag, title, formatted text (bold, italic, underline, strikethrough, coloured text, lists, links), photo grids (click for the full-size original), music link cards, place names from photos. Plain `http(s)://` text is turned into links. Streak events, deleted entries and drafts are skipped.

| Option | Default | Meaning |
|---|---|---|
| `--input-dir`, `--output-dir` | required | Extractor output; site folder to create |
| `--timezone` | `local` | IANA name (e.g. `Europe/London`) or `UTC`. **Decides which month an entry falls in**, since entries store UTC only |
| `--title` | `Journal` | Site title |
| `--order` | `newest` | Entry order within a month (`newest` / `oldest`) |
| `--media-position` | `top` | Photos above (`top`) or below (`bottom`) the text |
| `--max-image-px` | `1600` | Longest edge of displayed photos; `0` keeps full size |
| `--jpeg-quality` | `85` | Quality of converted photos |
| `--originals` | `copy` | `none` skips full-size copies (photos then link to the display version) |
| `--drawings` | `hide` | Journal's "drawing" assets are hidden by default (see Limits); `show` lists each with a link to its raw file |
| `--no-locations` | off | Leave out place names |
| `--include-drafts`, `--include-deleted` | off | Include those entries |
| `--keep-bidi` | off | Keep invisible direction-control characters (stripped by default) |
| `--replace` | off | Replace a non-empty output folder (only after a successful build) |
| `--strict` | off | Exit `3` if any warning occurred |
| `--quiet` | off | No console output |

It never prompts, so it can run from cron or scripts. Exit codes: `0` ok, `1` fatal error, `2` bad arguments or output exists without `--replace`, `3` warnings with `--strict`. Output is deterministic: the same input gives identical HTML. The site is built in a temporary folder and swapped in only on success.

**Photos.** Without Pillow, photos are copied unchanged and HEIC images won't display in Chrome or Firefox. With `pillow-heif` (or `sips` on macOS) HEIC becomes JPEG. File types are detected from the file contents, not the extension.

## Limits

- Drawings can't be rendered (the format is unidentified). In the reference data none of the five "drawing" assets was a real drawing (one accompanies coloured text; the colour itself is in the entry's text), so they are hidden by default. `--drawings show` lists them with a link to the raw file.
- Photos can't be placed inside the text (the Journal data has no inline markers); they sit above or below it.
- Attachment types other than photos, drawings and music links are untested: file-backed ones appear as a video/audio player or download link, the rest are only counted in `export-report.json`.
- Appearance approximates the Journal app; it is not pixel-identical.

## Tests

```bash
python -m unittest -v test_journal_to_html
```

Uses synthetic data only (needs Pillow; HEIC tests need `pillow-heif`).

## Privacy

The extracted folder and the site contain your full journal. Keep them somewhere private and don't share them unless you mean to.

- Photos that are copied unchanged (the full-size originals, and any photo already within `--max-image-px`) keep their EXIF metadata, including GPS. Only resized or converted copies are stripped. `--no-locations` hides place names on the page but does not alter files, so review the folder before sharing it.
- Share only counts and redacted errors when asking for help (`reconciliation.json`, `export-report.json`).
- Technical details for developers are in [AGENTS.md](AGENTS.md).
