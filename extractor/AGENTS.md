# AGENTS.md

Technical reference for working on this repository. It records what cannot be read off the code: source formats, observed data, design decisions, unverified assumptions and regression baselines. User-facing usage is in `README.md`.

## 1. Purpose and pipeline

```text
iPhone Finder backup ──journal_extractor.py──▶ extractor output dir ──journal_to_html.py──▶ static site
                                                (merged_entries.json,                      (YYYY/YYYY-MM.html, media/, ...)
                                                 *.rtf, media/)                  └─▶ also the import source for **sojournal**
```

Files: `journal_extractor.py`, `journal_to_html.py`, `test_journal_to_html.py`, `README.md`, `AGENTS.md`.

- The extractor produces a stable, auditable intermediate representation (`sojournal.apple-journal-merged.v1`). The converter only reads that representation and never touches the backup or the password.
- Both are based on reverse-engineering one encrypted Finder backup from an iPhone on iOS 26.7.1. Apple publishes no schema. Do not present any of this as a stable export API.
- Journal content is private. Never log, print or commit entry text, titles, Base64 payloads, passwords, place names, coordinates or device names. Logs and reports contain IDs, counts, paths and error descriptions only.

## 2. Source data: Finder backup and Journal database

### Backup layout

- `Manifest.plist` has `IsEncrypted`. Unencrypted: `Manifest.db` (SQLite, table `Files`: `fileID, domain, relativePath, flags, file`) and payload files named by `fileID`, read from `<backup_dir>/<fileID>` per the current implementation. iOS backups normally shard payloads into `<backup_dir>/<first two hex chars of fileID>/<fileID>`; verify this against a real unencrypted backup, since the documented path omits the subfolder. Encrypted: use `iphone-backup-decrypt`.
- Reference backup: encrypted, about 86,207 manifest records. Usable database: `Library/moments.sqlite`. A second candidate, `Library/Application Support/Databases/Moments.sqlite`, is not the Journal Core Data store and lacks the required tables.
- Journal group-container domain: `AppDomainGroup-group.com.apple.moments`.

`iphone-backup-decrypt` API notes:

```python
from iphone_backup_decrypt import EncryptedBackup
backup = EncryptedBackup(backup_directory=str(path), passphrase=password)
backup.test_decryption()
with backup.manifest_db_cursor() as cursor:   # context manager
    cursor.execute("SELECT fileID, domain, relativePath, flags, file FROM Files")
data = backup.extract_file_as_bytes(relative_path, domain_like=domain)
```

The library may print a decrypted-byte-count line; that is not a failure. Prompt with `getpass.getpass`; never accept the password as an argument, log it or store it.

### Core Data tables (reference backup row counts)

| Table | Rows | Notes |
|---|---:|---|
| `ZJOURNALENTRYMO` | 497 | Entries |
| `ZJOURNALENTRYASSETMO` | 4,295 | All assets, attached or not |
| `ZJOURNALENTRYASSETFILEATTACHMENTMO` | 151 | File-backed attachments (the photos) |
| `ZJOURNALENTRYASSETATTACHMENTMO` | 0 | In schema, empty; its `ZDATA` BLOBs are **not** extracted if a backup has rows |
| `ZJOURNALMO` | 1 | Journals |
| `Z_5JOURNALS` | 202 | Join table, exported raw. Do not assume its row count equals entries per journal without confirming column directions |

Asset type counts: `streakEvent` 4,065, `photo` 151, `link` 74, `drawing` 5. 230 assets reference a valid entry; 4,065 have `ZENTRY = NULL`; 0 have a dangling reference.

### Relationship rules

- `ZENTRY IS NULL` is an **unattached asset**, legitimate data (mostly streak events), not an orphan. A non-null `ZENTRY` matching no `ZJOURNALENTRYMO.Z_PK` is an `orphan_reference` and an error.
- Every asset is in the global `assets`. Linked assets are also nested in their entry's `assets` (convenience denormalisation, counted once in reconciliation). Unattached ones are also in `unattached_assets`.

### Core Data dates

Seconds since `2001-01-01T00:00:00Z`: `unix = value + 978307200`. Stored as UTC ISO-8601 strings; raw values kept alongside.

**The entry table has no timezone column** (entry 1 of a 520-entry export was complete and showed none). Month bucketing in the converter therefore needs a user-supplied timezone. Photo assets carry latitude/longitude, which could in principle infer a zone; this is not implemented.

### Entry row fields (observed)

Booleans/ints: `ZFLAGGED` (bookmark), `ZISDRAFT`, `ZISFULLYREMOVED`, `ZISREMOVEDFROMCLOUD`, `ZISTIP`, `ZISUPLOADEDTOCLOUD`, `ZRECENTLYDELETED`, `ZSHOWPHOTOMEMORYBANNER`, `ZSHOWTITLE`, `ZTEXTLENGTH`, `ZMINIMUMSUPPORTEDAPPVERSION(MODE)`, `Z_ENT`, `Z_OPT`, `Z_PK`.
Dates (Core Data seconds): `ZCREATEDDATE`, `ZENTRYDATE` (the user-visible date; equals `ZMOMENTDATEFORSORTING` in samples), `ZMOMENTDATEFORSORTING`, `ZUPDATEDDATE`, `ZBUNDLEDATE`, `ZBUNDLEENDDATE`, `ZDELETEDONDATE`, `ZENTRYDATAUPDATEDATE`, `ZRECENTLYDELETEDENTRYDATE`.
Text: `ZENTRYTYPE` (only `blankEntry` seen; others probably exist), `ZREFLECTIONTYPE`, `ZREFLECTIONICON`, `ZREFLECTIONPROMPT`, `ZPROMPT`, `ZBUNDLEID`, `ZDATESOURCE`.
BLOBs: `ZID` (16-byte UUID, becomes `entry_uuid`), `ZASSETORDERING` (base64 of the JSON text `[]` in samples; probably a list of asset IDs giving display order, unverified for non-empty), `ZMERGEABLEATTRIBUTES`, `ZRECORDSYSTEMFIELDS`, `ZTEXT`, `ZTITLE`.

`ZRECORDSYSTEMFIELDS` (on entries and assets) is an archived CloudKit record. **It contains the device name** and sync metadata. Never render, log or share it.

Added by the extractor: `created_date_utc`, `modified_date_utc` (always null; no such column), `entry_uuid`, `entry_date_utc`, `updated_date_utc`, `assets`.

### Asset record shapes (observed)

Common: `asset_id, entry_id, relationship_status, asset_type, source, content_type, asset_row, decoded_metadata, media, drawing, asset_uuid, metadata_source`. `asset_row` keys include `ZASSETTYPE, ZSOURCE, ZCONTENTTYPE, ZENTRY, ZFILEATTACHMENT, ZASSETMETADATA, ZISHIDDEN, ZISFULLYREMOVED, ZISUNDOABLYDELETED, ZMINIMUMSUPPORTEDAPPVERSION, ZSUGGESTION*, ZTITLE, ZOSVERSION`.

- `streakEvent`: `ZSOURCE` `unknown`; `decoded_metadata` = `{entryID, date}`; no media.
- `photo`: `ZSOURCE` `imagePicker`; `decoded_metadata` = `{squareCropRect, landscapeCropRect, portraitCropRect, assetIdentifier, date, latitude, longitude, placeName}`; `media` = `{status, file, original_filename, sha256, size_bytes, manifest_domain, manifest_relative_path}`; `file_attachment` = the attachment row (`ZINDEX`, `ZFILEPATH`, `ZNAME`, ...); `attachment_order`.
- `link`: `ZSOURCE` `shareSheet`, `ZCONTENTTYPE` `music`; `ZASSETMETADATA` can be very large (about 140 KB of Base64 seen); `decoded_metadata` = `{url, data, date}`; plus `link_preview` (section 4).
- `drawing`: `ZSOURCE` `drawingCanvas`, `ZMINIMUMSUPPORTEDAPPVERSION` 1010 seen. **Not necessarily a drawing**: the user says none of the three payload-bearing records (entries dated 6 Nov 2025, 29 Mar 2026, 29 Sep 2026) are drawings; the 29 Sep 2026 one accompanies red text (the colour itself is in the entry's RTF, see section 4), the other two have no coloured text and no known drawing. Red text on another entry (10 Feb 2026) has no drawing asset. What the records actually encode is unknown. The two payload-less records (entry dated 9 Nov 2025) are not drawings either, per the user, so **none of the five drawing assets in the reference backup is a user-made drawing**; `decoded_metadata` = `{drawingData (Base64), indexableContent}`; `drawing` = `{status, file, size_bytes, sha256, encoding}`.

Exact `status` string values were not inspected in the samples (only their lengths); do not hard-code them. The converter ignores `status` and keys on file existence.

## 3. Extractor internals that code alone does not explain

### RTF text and titles
- `ZTEXT`/`ZTITLE` are RTF BLOBs starting `{\rtf`. Write them unchanged: no decode/re-encode, no newline normalisation. In `merged_entries.json` the BLOB field becomes `{"_file", "size_bytes", "sha256"}`. Other BLOBs become `{"_encoding": "base64", "data"}` via `json_safe`.
- Reference run: 497 entries all have `ZTEXT`; 120 have `ZTITLE`. A later 520-entry export scanned 641 RTF files (consistent with 520 text + 121 titles).

### Photo/file attachment resolution
`ZFILEPATH` does not match manifest paths. Match by basename in the manifest `Files` rows, prefer domain `AppDomainGroup-group.com.apple.moments`; if still more than one candidate, report ambiguity and do not choose. Tighten with domain/path context if collisions appear, and keep an explicit count. Extension of the extracted file follows the original name; observed: HEIC, JPEG, PNG, GIF, JPG.

### Drawings
Identified by `ZASSETTYPE == "drawing"`. `ZASSETMETADATA` is JSON, sometimes preceded by a one-byte marker; try the whole BLOB then BLOB[1:]. `drawingData` is Base64; write the bytes unchanged to `media/drawings/asset-<id>.drawingdata`. The binary format is **unidentified**. Observed payloads (244, 1,284 and 2,609 bytes, from entries dated Nov 2025, Sep 2026 and Mar 2026) all start with the ASCII magic `%PPK` followed by `07 00 01 00` and what looks like protobuf-style length-prefixed fields; the two larger files share a long common prefix. None of the three is a user-made drawing, per the user. Do not label them PNG/JPEG or any standard image, and treat any PencilKit/PaperKit link as a guess. Two of five drawings in the reference backup had no recoverable payload (warning, record kept).

### Link metadata and previews
- Link assets are shared music items. `ZASSETMETADATA` marker byte: `0x01` = inline JSON follows; `0x02` = Core Data external storage: the rest is a 36-character name of a file at `Library/.moments_SUPPORT/_EXTERNAL_DATA/<name>` in the Journal group domain, containing JSON.
- JSON: `url`, `date`, `data`. `data` is Base64 of an `NSKeyedArchiver` binary plist whose root is `LPLinkMetadata` (`URL, originalURL, title, originalTitle, summary, siteName, itemType, image, icon, imageMetadata, iconMetadata`); `image`/`icon` are `LPImage` objects with `MIMEType` and bytes.
- Decode with `plistlib` and a small graph walker. Nothing is instantiated, fetched, executed or opened. Treat all values as untrusted: write image bytes only if JPEG/PNG/GIF/WebP **by content**, within `MAX_PREVIEW_IMAGE_BYTES` (5 MiB); skip metadata above `MAX_METADATA_BYTES` (8 MiB). Count and log rejections without content.
- `link_preview`: `status`, `url`, `original_url` (longer, with share parameters), `title`, `original_title`, `summary`, `site_name`, `item_type`, `image` and `icon` (`status, file, detected_type, declared_mime_type, size_bytes, sha256`), `image_source_url`, `icon_source_url` (recorded, never fetched).

### Output contract
Arguments: `--backup-dir`, `--output-dir` (must not exist unless `--replace`, which recursively deletes it first), `--replace`.

```text
<out>/ merged_entries.json  journals.json  entry_journal_links.json  reconciliation.json  issues.log
       entry_text/entry-<pk>.rtf   entry_titles/entry-<pk>.rtf
       media/photos/asset-<pk>.<ext>   media/drawings/asset-<pk>.drawingdata
       media/link_previews/asset-<pk>-image.<jpg|png|gif|webp>   asset-<pk>-icon.<...>
```

`merged_entries.json` top level: `format` (`sojournal.apple-journal-merged.v1`), `source` (`backup_encrypted`, epoch note, `extractor_version`, `extracted_at_utc`), `entry_count`, `entries`, `unattached_assets`, `asset_count`, `assets`. All `file` paths are relative to the output dir. `entry.assets` are valid linked assets sorted by attachment order then asset ID. `relationship_status` is `linked`, `unattached` or `orphan_reference`.

### Reconciliation
Maintain source-to-output accounting for entries, unique entry PKs, assets (linked + unattached + orphan == source rows == global merged count), asset types, file attachments, media (extracted + missing + ambiguous == unique attachment asset IDs; zero-byte payloads are flagged separately but counted as extracted), drawings, RTF files with header checks, journals and join rows. Checks: `entry_count_matches`, `entry_primary_keys_unique`, `asset_relationships_reconciled`, `all_asset_rows_accounted_for`, `rtf_text_count_matches_blob_count`, `media_extraction_accounted_for`, `no_broken_non_null_asset_entry_references`, `no_missing_media`, `all_rtf_headers_valid`, `link_metadata_accounted_for`, `link_previews_accounted_for`. Never require "all assets linked to entries". Exit `0` only if all pass.

Logging: INFO/PASS to stdout, WARN/ERROR/FATAL to stderr, everything in `issues.log`. Paths are logged; add redaction if that matters.

## 4. RTF as written by Journal (reference for the converter)

Generator: Cocoa (`\cocoartf2908`, `\cocoatextscaling1`, `\cocoaplatform1`), `\ansi\ansicpg1252`. Observed constructs, from a control-word census of 641 files (counts are occurrences):

- **Header groups to skip:** `\fonttbl` (Helvetica variants: Regular, Oblique, BoldOblique, Bold), `\colortbl`, `\*\expandedcolortbl` (`\csgray`, `\cname labelColor`), `\*\listtable`, `\*\listoverridetable`.
- **Paragraphs** end with a backslash followed by a newline (a control symbol equal to `\par`). Bare newlines are whitespace. Blank paragraphs act as spacing. `\pard` resets paragraph properties; `\partightenfactor0`, `\pardeftab*`, `\tqr`/`\tx*` are layout noise.
- **Character formatting:** `\b`/`\b0` (3,465), `\i`/`\i0` (3,220), `\ul`/`\ulnone` (172, with `\ulc`), also expressed redundantly through the font (Bold/Oblique).
- **Colour:** `\colortbl` is indexed (0 auto, 1 white, 2 black = `labelColor`, then custom). Body text is `\cf2` (black), which is invisible on dark backgrounds. Custom colours appear as extra table entries, e.g. red `226,36,0` used via `\cf3`/`\cf4` on the entry confirmed to be the red-text one; `\*\expandedcolortbl` repeats them as `\cssrgb` (33 occurrences). `\cb` (337) sets backgrounds; ignored. `\expnd`/`\expndtw`/`\kerning` (107) appear on titles; ignored.
- **Sizes:** `\fs24` body (488 files), `\fs34` titles (121). No other sizes. Titles also use `\fnil`.
- **Characters:** `\'hh` cp1252 escapes (curly quotes, em dash, accents); `\uc0\uN` Unicode with `\uc0` (skip 0 fallback chars); values above 32767 are negative (signed 16-bit) and astral characters arrive as two surrogate escapes. A single space after a control word is a delimiter, a second is text.
- **Hidden bidi controls:** scripture-style reference lines are wrapped in U+202D/U+202C (`\u8237`/`\u8236`); invisible but they break search/copy and render as junk in some fonts.
- **Lists:** `\listtable` defines lists (`\listid`, per-level `\levelnfc`: 0 decimal, 1/2 upper/lower roman, 3/4 upper/lower alpha, 23 bullet) and `\listoverridetable` maps `\listid` to `\ls`. Paragraphs carry `\ls<n>\ilvl<m>`; each has a `{\listtext ...}` group holding the visible marker, which must be skipped and regenerated. Seen: 21 list definitions, 92 `\listtext` groups.
- **No inline attachment markers:** `\u65532` (U+FFFC) count was 0, so attachments are not positioned inside the text.
- **Hyperlinks:** Cocoa normally writes `{\field{\*\fldinst{HYPERLINK "url"}}{\fldrslt text}}`. `\field` was not in the 60 most frequent control words of the census, so link fields were **not observed**; support follows the Cocoa convention and is untested against real data.

## 5. `journal_to_html.py`

Single file, standard library; Pillow and pillow-heif optional (tested with Python 3.12, Pillow 13.0.0, pillow-heif 1.9.0). Python 3.9+ (`zoneinfo`; Windows needs `tzdata`).

### CLI and behaviour
`--input-dir --output-dir [--title] [--timezone local|UTC|<IANA>] [--order newest|oldest] [--media-position top|bottom] [--max-image-px 1600] [--jpeg-quality 85] [--originals copy|none] [--include-drafts] [--include-deleted] [--no-locations] [--keep-bidi] [--replace] [--strict] [--quiet]`. Never prompts.

Exit codes: 0 ok; 1 `ExportError` (bad input, unknown timezone, unsafe output path); 2 output exists and is non-empty without `--replace`; 3 warnings with `--strict`.

Output dir handling: build in sibling `<out>.partial`, write `export-report.json`, then delete the old `<out>` (if any) and rename. Failed builds leave the old site alone. Refuses output equal to, containing or inside the input dir (exit 1), and `--replace` on the home directory, filesystem root or paths with fewer than 3 parts. The final delete+rename is not truly atomic.

Output layout: `index.html`, `assets/style.css`, `YYYY/YYYY-MM.html`, `undated.html`, `media/YYYY/MM/<entry pk>/`, `media/undated/<pk>/`, `export-report.json` (counts such as `drawings_hidden, rendered, skipped_deleted, skipped_drafts, undated, photos, links, drawings, drawings_without_data, missing_rtf, missing_media, other_media, unsupported_assets, pages, warnings, media_converted, media_unconverted_heic`). All links relative; month pages prefix `../`.

### Selection and bucketing
- Skipped by default: `ZISFULLYREMOVED`, `ZRECENTLYDELETED` truthy, any non-null `ZDELETEDONDATE`/`ZRECENTLYDELETEDENTRYDATE`; `ZISDRAFT`.
- Date used: `entry_date_utc`, else `created_date_utc`, else raw `ZENTRYDATE`/`ZCREATEDDATE`; none gives the `undated` bucket. Converted with `astimezone(tz)`; `local` uses the system zone with correct DST per date. A late-evening entry can change month with the zone; this is the main correctness knob.
- Index lists years and months newest first. Month page entry order follows `--order`. Previous/next links are chronological (older on the left), with `undated` last.

### Entry rendering
- Title shown when `ZSHOWTITLE` is 1/true/null; plain text (paragraphs joined by spaces), not autolinked. `ZREFLECTIONPROMPT` or `ZPROMPT` shown as a muted line if a string. Bookmark icon if `ZFLAGGED`. The time is only in the `<time title>` tooltip.
- Place names come from photo `decoded_metadata.placeName`, deduplicated, shown at the card foot (hide with `--no-locations`). Coordinates are never rendered or linked.
- Assets: `streakEvent` skipped; skipped if `ZISFULLYREMOVED == 1` or `ZISUNDOABLYDELETED == 1`. `ZISHIDDEN` assets are **included** (semantics unknown; revisit if suggestions leak in). Order: `attachment_order`, else `file_attachment.ZINDEX`, else asset ID.
- Layout: photo grid (`n1`, `odd` with a wide first tile, or `even`) then title and text with `--media-position top`, else after the text. Link and drawing cards always follow the text. Photo placement relative to text is a guess at Journal's look, since the data has no markers.

### RTF conversion
State machine over the Latin-1 decoded bytes (`RtfParser`): group stack of character state; skip groups for header destinations and any `\*` ignorable; `\fldinst` captured to extract a `HYPERLINK "url"` applied to the following `\fldrslt` runs; `\uN` followed by skipping `\uc` fallback characters (hex escapes count as one); `\'hh` bytes buffered and decoded with the `\ansicpg` codec; surrogate pairs rejoined per paragraph; bidi controls U+202A to U+202E and U+2066 to U+2069 stripped unless `--keep-bidi`. List kind comes from a pre-scan of `\listtable`/`\listoverridetable` and nests by `\ilvl` into `<ul>`/`<ol type=...>`. Paragraphs are `dir="auto"` with `white-space: pre-wrap` (tabs and repeated spaces survive); blank paragraphs become fixed-height spacers; leading and trailing blanks are trimmed. Fonts, sizes, tab stops, alignment and backgrounds (`\cb`) are discarded so the stylesheet controls them. Text colour (`\cfN`) is resolved through `\colortbl`; black, white, auto and unknown indexes are treated as default and dropped, anything else becomes `<span class="c" style="--c:#rrggbb">`. The stylesheet lightens `--c` with `color-mix` in dark mode (needs Chrome 111+, Safari 16.2+ or Firefox 113+; older browsers show the raw colour).

Links: only `http://`, `https://` and `mailto:` hrefs from RTF fields. Plain-text `https?://` URLs are also autolinked in bodies (regex `https?://[^\s<>"]+`, not across differently styled runs); trailing `.,;:!?'*` and curly quotes are stripped, closing brackets only when unbalanced; a bare scheme is ignored. Anchors use `rel="noopener noreferrer"`.

### Media rules
- `sniff_ext` reads the first bytes (JPEG, PNG, GIF, WebP, HEIC family) and overrides the filename extension. Reason: a `.jpeg`-named file that is not browser-displayable (suspected HEIC content) showed no preview in Chrome when the extension was trusted. The cause was inferred, not confirmed on the user's files.
- Photos: `photo-<n>-original.<real ext>` kept when `--originals copy`. Display copy: GIF copied; otherwise `exif_transpose`, then if the type is web-safe and within `--max-image-px`, used unchanged; else resized/converted to `photo-<n>.jpg` (or `.png` when alpha and the source is PNG/WebP). HEIC needs pillow-heif; without it, on macOS `sips` is tried; otherwise the original is shown as-is and `media_unconverted_heic` counts it. Re-encoded copies carry no EXIF; **unchanged copies and originals keep EXIF including GPS**.
- Other file-backed media: video (`.mov .mp4 .m4v`) and audio (`.m4a .mp3 .aac .wav`) get a player, anything else a download link.
- Link cards use `link_preview.url` (fallback `original_url`), http(s) only, else a non-clickable card. Art and icon are copied to `link-<id>-lc-art.<ext>` and `-lc-icon.<ext>`; nothing is fetched.
- Drawings: raw file copied to `drawing-<id>.drawingdata` with a download link and a "can't be displayed" note; no data gives a plain note. `--drawings hide` (default) skips the card and does not copy the file; `show` restores the placeholder. Default is `hide` because none of the five drawing assets in the reference backup is a real drawing. Count: `drawings_hidden`. An earlier colour-based heuristic was removed: the two checked entries without coloured text also had no drawing, and a red-text entry (10 Feb 2026) had no drawing asset at all.
- Path containment: every source path from JSON is resolved and must stay inside the input dir; escapes are ignored with a warning.

### Security and portability
All text and attributes are HTML-escaped; no inline script; no remote resources (`src`/`href` to media are relative); `<meta name="robots" content="noindex">` and `referrer no-referrer` are set. No CSP meta tag, because `'self'` is unreliable on `file://`. System font stack only. Styling: iOS-like grouped background (`#f2f2f7`/black), card radius 22px, accent indigo, 28px card gap, 15px date line, 680px column, `prefers-color-scheme` dark tokens, print rules.

### Tests
`python -m unittest -v test_journal_to_html` (16 tests, synthetic fixtures: RTF parsing incl. lists/fields/bidi/emoji/URLs/colours, the `--drawings` modes, month bucketing across timezones, filtering, escaping, path traversal, HEIC conversion incl. mislabelled `.jpeg`, link resolution, output guards, idempotence, report without content, strict exit code). Visual checks were done with a headless Chromium screenshot of a synthetic page, not on real data.

## 6. Known limitations / do not overclaim

- Schema-specific to the observed Core Data model; future iOS versions may differ. No pixel-identical Journal rendering.
- RTF is preserved by the extractor and converted to HTML only by the converter; no editor document model.
- Not extracted: separate HTML files in the iCloud `AppleJournalEntries/Entries/` folder (299 seen; a possible separate source), `ZJOURNALENTRYASSETATTACHMENTMO.ZDATA`, entry-type-specific behaviour (`ZENTRYTYPE` other than `blankEntry`, bundles, reflections).
- Link/music assets are never resolved or opened. Streak events are preserved but not rendered.
- Drawings: format unidentified (`%PPK` magic), not rendered, and hidden by default (`--drawings hide`) because none of the five observed records is a drawing.
- Unencrypted backups: implemented, untested on a real backup. Windows/iTunes backups untested.
- Unverified in the converter: hyperlink fields in real RTF, non-empty `ZASSETORDERING`, behaviour for asset types beyond photo/link/drawing/streakEvent, meaning of `ZISHIDDEN`, photo-vs-text order in Journal, `\cb`/`\cssrgb` semantics (ignored).

## 7. Development guidance

Extractor: keep the backup read-only; keep content out of logs; add explicit counts for every new table or payload type; keep raw fields beside decoded interpretations; never discard unknown asset types; treat null relationships as their own category; keep ambiguous matches visible as errors; reconcile source rows to output; test encrypted and unencrypted separately; compare against the reference baseline while allowing real backups to differ.

Converter: read only the documented contract; keep everything relative and offline; escape all text; resolve and contain paths; keep output deterministic (stable ordering, no timestamps); keep reports content-free; add a fixture test for each new RTF construct or asset type; do not hard-code asset `status` strings; keep the timezone explicit.

## 8. Reference runs

Validated encrypted run (iOS 26.7.1): 497 entries; 4,295 assets (230 linked, 4,065 unattached, 0 broken); 151 file attachments extracted (0 missing, 0 ambiguous, 0 zero-byte); 5 drawings (3 payloads, 2 unavailable); 497 text and 120 title RTF files, 0 invalid headers; 1 journal row, 202 `Z_5JOURNALS` rows; all reconciliation checks passed. These are regression baselines only, not requirements.

Later extractor v1.1.0 export (encrypted): 520 entries; 641 RTF files scanned (font sizes `24`: 488, `34`: 121).
