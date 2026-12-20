#!/usr/bin/env python3
"""
Extract and merge Apple Journal data from an iPhone Finder backup.

Supports encrypted and unencrypted Finder backups.
Requires:
    python -m pip install iphone-backup-decrypt

The script never writes or logs the backup password. For encrypted backups it
prompts with getpass unless --password-prompt is disabled (not recommended).

Output:
    merged_entries.json
    entry_text/entry-<Z_PK>.rtf
    entry_titles/entry-<Z_PK>.rtf
    media/photos/...
    media/drawings/...
    media/link_previews/...
    reconciliation.json
    issues.log

The original backup is read-only and is never modified.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import plistlib
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


APPLE_EPOCH_UNIX = 978307200
JOURNAL_DOMAIN = "AppDomainGroup-group.com.apple.moments"
REQUIRED_TABLES = {
    "ZJOURNALENTRYMO",
    "ZJOURNALENTRYASSETMO",
    "ZJOURNALENTRYASSETFILEATTACHMENTMO",
}
RTF_PREFIX = b"{\\rtf"
EXTRACTOR_VERSION = "1.1.0"
# Link preview handling treats every payload as untrusted data. Nothing is fetched or executed.
MAX_METADATA_BYTES = 8 * 1024 * 1024
MAX_PREVIEW_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_EXTENSIONS = {"jpeg": ".jpg", "png": ".png", "gif": ".gif", "webp": ".webp"}
EXTERNAL_REF_RE = re.compile(r"^[0-9A-Fa-f-]{32,40}$")


class IssueLog:
    def __init__(self, path: Path):
        self.path = path
        self.messages: list[str] = []

    def add(self, level: str, message: str) -> None:
        line = f"[{level}] {message}"
        self.messages.append(line)
        print(line, file=sys.stderr if level in {"ERROR", "WARN"} else sys.stdout)

    def write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("\n".join(self.messages) + ("\n" if self.messages else ""),
                             encoding="utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_safe(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"_encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: json_safe(row[key]) for key in row.keys()}


def read_plist(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        return plistlib.load(f)


class BackupReader:
    """Small adapter for encrypted iphone-backup-decrypt and plain Finder backups."""

    def __init__(self, backup_dir: Path, issues: IssueLog):
        self.backup_dir = backup_dir
        self.issues = issues
        self.encrypted = False
        self._decryptor = None
        self._manifest_conn: sqlite3.Connection | None = None
        self._manifest_rows: list[dict[str, Any]] = []

        info_path = backup_dir / "Info.plist"
        manifest_plist = backup_dir / "Manifest.plist"
        if not manifest_plist.exists():
            raise RuntimeError(f"Manifest.plist not found in backup folder: {backup_dir}")

        manifest_info = read_plist(manifest_plist)
        self.encrypted = bool(manifest_info.get("IsEncrypted", False))

        if self.encrypted:
            try:
                from iphone_backup_decrypt import EncryptedBackup
            except ImportError as exc:
                raise RuntimeError(
                    "Missing dependency. Activate your venv and run: "
                    "python -m pip install iphone-backup-decrypt"
                ) from exc

            password = getpass.getpass("Finder backup password: ")
            self.issues.add("INFO", "Opening encrypted backup (password is not stored).")
            self._decryptor = EncryptedBackup(
                backup_directory=str(backup_dir),
                passphrase=password,
            )
            if not self._decryptor.test_decryption():
                raise RuntimeError("Backup password/decryption test failed.")
            self.issues.add("PASS", "Encrypted backup password accepted.")
            # Load the decrypted manifest into a plain list for reliable lookup.
            with self._decryptor.manifest_db_cursor() as cursor:
                cursor.execute("SELECT fileID, domain, relativePath, flags, file FROM Files")
                self._manifest_rows = [
                    {
                        "fileID": r[0], "domain": r[1], "relativePath": r[2],
                        "flags": r[3], "file": r[4],
                    }
                    for r in cursor.fetchall()
                ]
        else:
            manifest_db = backup_dir / "Manifest.db"
            if not manifest_db.exists():
                raise RuntimeError("Unencrypted backup has no Manifest.db.")
            self._manifest_conn = sqlite3.connect(f"file:{manifest_db}?mode=ro", uri=True)
            self._manifest_conn.row_factory = sqlite3.Row
            rows = self._manifest_conn.execute(
                "SELECT fileID, domain, relativePath, flags, file FROM Files"
            ).fetchall()
            self._manifest_rows = [dict(r) for r in rows]
            self.issues.add("PASS", "Opened unencrypted Finder backup manifest.")

        self.issues.add("INFO", f"Backup encrypted: {self.encrypted}")
        self.issues.add("INFO", f"Manifest records: {len(self._manifest_rows)}")

    def files(self) -> list[dict[str, Any]]:
        return self._manifest_rows

    def read_file(self, record: dict[str, Any]) -> bytes:
        if self.encrypted:
            assert self._decryptor is not None
            return self._decryptor.extract_file_as_bytes(
                record["relativePath"],
                domain_like=record["domain"],
            )

        file_id = record["fileID"]
        if not file_id:
            raise RuntimeError(f"Manifest record has no fileID: {record}")
        path = self.backup_dir / str(file_id)
        if not path.is_file():
            raise FileNotFoundError(f"Backup payload missing: {path}")
        return path.read_bytes()

    def close(self) -> None:
        if self._manifest_conn is not None:
            self._manifest_conn.close()


def find_journal_database(reader: BackupReader, temp_dir: Path, issues: IssueLog) -> Path:
    candidates = [
        r for r in reader.files()
        if Path(str(r.get("relativePath", ""))).name.lower() in {
            "moments.sqlite", "journal.sqlite"
        }
    ]
    if not candidates:
        # Broader fallback: inspect SQLite files in the known Journal container.
        candidates = [
            r for r in reader.files()
            if str(r.get("domain", "")).lower() == JOURNAL_DOMAIN.lower()
            and str(r.get("relativePath", "")).lower().endswith((".sqlite", ".sqlite3", ".db"))
        ]

    issues.add("INFO", f"Journal database candidates in manifest: {len(candidates)}")
    for i, record in enumerate(candidates, start=1):
        try:
            data = reader.read_file(record)
            if not data.startswith(b"SQLite format 3"):
                issues.add("WARN", f"Candidate {i} is not SQLite: {record.get('relativePath')}")
                continue
            candidate_path = temp_dir / f"candidate-{i}.sqlite"
            candidate_path.write_bytes(data)
            conn = sqlite3.connect(f"file:{candidate_path}?mode=ro", uri=True)
            names = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            conn.close()
            if REQUIRED_TABLES.issubset(names):
                issues.add("PASS", f"Located Journal database: {record.get('relativePath')}")
                return candidate_path
            issues.add("WARN", f"SQLite candidate lacks expected Journal tables: "
                               f"{record.get('relativePath')}")
        except Exception as exc:
            issues.add("WARN", f"Could not inspect candidate {record.get('relativePath')}: {exc}")

    raise RuntimeError(
        "Could not locate a Journal Core Data database containing the expected tables. "
        "This backup may use a different Journal schema or the database may not be included."
    )


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def get_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}


def fetch_all(conn: sqlite3.Connection, table: str) -> list[sqlite3.Row]:
    return conn.execute(f'SELECT * FROM "{table}"').fetchall()


def decode_asset_metadata(blob: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return None, "no metadata blob"
    raw = bytes(blob)
    # In the observed Journal schema the JSON payload starts after a 1-byte marker.
    for candidate in (raw, raw[1:]):
        try:
            parsed = json.loads(candidate.decode("utf-8"))
            if isinstance(parsed, dict):
                return parsed, None
        except Exception:
            pass
    return None, "metadata blob was not recognised as JSON"


def uuid_text(blob: Any) -> str | None:
    """Canonical lower-case UUID text for a 16-byte Core Data UUID BLOB, else None."""
    if isinstance(blob, (bytes, bytearray)) and len(blob) == 16:
        return str(uuid.UUID(bytes=bytes(blob)))
    return None


def resolve_asset_metadata(
    blob: Any,
    manifest_by_basename: dict[str, list[dict[str, Any]]],
    reader: "BackupReader",
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Decode ZASSETMETADATA, following Core Data external-storage references.

    Returns (metadata, issue, source). source is "inline", "external", or None when
    the metadata could not be recovered. A first byte of 0x02 marks an external
    reference: the rest of the BLOB names a file in the Journal group container's
    _EXTERNAL_DATA folder, which holds the same JSON that inline metadata (marker
    0x01) would hold.
    """
    if isinstance(blob, (bytes, bytearray)) and bytes(blob[:1]) == b"\x02":
        name = bytes(blob[1:]).split(b"\x00")[0].decode("ascii", "replace").strip()
        if not EXTERNAL_REF_RE.match(name):
            return None, "external metadata reference has an unexpected shape", None
        matches = [
            m for m in manifest_by_basename.get(name, [])
            if m.get("domain") == JOURNAL_DOMAIN
            and "_EXTERNAL_DATA" in str(m.get("relativePath", ""))
        ]
        if not matches:
            return None, "external metadata file not found in the backup", None
        if len(matches) > 1:
            return None, "external metadata reference matches several backup files", None
        try:
            payload = reader.read_file(matches[0])
        except Exception as exc:
            return None, f"external metadata file unreadable ({type(exc).__name__})", None
        if len(payload) > MAX_METADATA_BYTES:
            return None, "external metadata file exceeds the size limit", None
        metadata, issue = decode_asset_metadata(payload)
        if metadata is None:
            return None, "external metadata file was not recognised as JSON", None
        return metadata, None, "external"
    metadata, issue = decode_asset_metadata(blob)
    return metadata, issue, ("inline" if metadata is not None else None)


def sniff_image(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def unarchive(objs: list[Any], ref: Any, depth: int = 0, seen: frozenset = frozenset()) -> Any:
    """Convert an NSKeyedArchiver object graph into plain Python data.

    Data only: no classes are instantiated and no code is executed.
    """
    if depth > 12:
        return None
    obj = objs[ref.data] if isinstance(ref, plistlib.UID) else ref
    if isinstance(ref, plistlib.UID):
        if ref.data in seen:
            return None
        seen = seen | {ref.data}
    if isinstance(obj, str):
        return None if obj == "$null" else obj
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj)
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, list):
        return [unarchive(objs, item, depth + 1, seen) for item in obj]
    if isinstance(obj, dict):
        if "NS.keys" in obj and "NS.objects" in obj:
            return {
                str(unarchive(objs, k, depth + 1, seen)): unarchive(objs, v, depth + 1, seen)
                for k, v in zip(obj["NS.keys"], obj["NS.objects"])
            }
        if "NS.objects" in obj:
            return [unarchive(objs, v, depth + 1, seen) for v in obj["NS.objects"]]
        if "NS.data" in obj:
            return unarchive(objs, obj["NS.data"], depth + 1, seen)
        if "NS.relative" in obj:
            relative = unarchive(objs, obj["NS.relative"], depth + 1, seen)
            base = unarchive(objs, obj.get("NS.base"), depth + 1, seen)
            if isinstance(relative, str) and isinstance(base, str):
                from urllib.parse import urljoin
                return urljoin(base, relative)
            return relative
        if "NS.string" in obj:
            return unarchive(objs, obj["NS.string"], depth + 1, seen)
        return {k: unarchive(objs, v, depth + 1, seen) for k, v in obj.items() if k != "$class"}
    return None


def decode_link_preview(data: Any, asset_id: int, output_dir: Path, issues: IssueLog) -> dict[str, Any]:
    """Decode the archived LPLinkMetadata preview of a link asset.

    Writes the thumbnail and site icon (only if they are real JPEG/PNG/GIF/WebP data within
    the size limit) under media/link_previews/. Never fetches or opens any URL.
    """
    if not isinstance(data, str) or not data:
        return {"status": "no_preview_data"}
    if len(data) > MAX_METADATA_BYTES * 2:
        return {"status": "too_large"}
    try:
        raw = base64.b64decode(data)
    except Exception:
        return {"status": "not_base64"}
    if len(raw) > MAX_METADATA_BYTES:
        return {"status": "too_large"}
    if not raw.startswith(b"bplist00"):
        return {"status": "unsupported_format"}
    try:
        archive = plistlib.loads(raw)
        objs = archive["$objects"]
        root = unarchive(objs, archive["$top"]["root"])
    except Exception as exc:
        return {"status": "decode_failed", "error": type(exc).__name__}
    if not isinstance(root, dict):
        return {"status": "decode_failed", "error": "unexpected archive root"}

    def text(value: Any) -> str | None:
        return value if isinstance(value, str) else None

    def url_of(value: Any) -> str | None:
        return value if isinstance(value, str) else None

    preview: dict[str, Any] = {
        "status": "decoded",
        "url": url_of(root.get("URL")),
        "original_url": url_of(root.get("originalURL")),
        "title": text(root.get("title")),
        "original_title": text(root.get("originalTitle")),
        "summary": text(root.get("summary")),
        "site_name": text(root.get("siteName")),
        "item_type": text(root.get("itemType")),
        "image": None,
        "icon": None,
        "image_source_url": None,
        "icon_source_url": None,
    }
    for part, meta_key in (("image", "imageMetadata"), ("icon", "iconMetadata")):
        meta = root.get(meta_key)
        if isinstance(meta, dict):
            preview[f"{part}_source_url"] = url_of(meta.get("URL"))
        item = root.get(part)
        if not isinstance(item, dict):
            continue
        payload = item.get("data")
        declared = text(item.get("MIMEType"))
        if not isinstance(payload, bytes) or not payload:
            preview[part] = {"status": "rejected", "reason": "no image bytes"}
            continue
        kind = sniff_image(payload)
        if kind is None:
            preview[part] = {"status": "rejected", "reason": "not a supported image type"}
            issues.add("WARN", f"Link asset {asset_id}: {part} was not a supported image type.")
            continue
        if len(payload) > MAX_PREVIEW_IMAGE_BYTES:
            preview[part] = {"status": "rejected", "reason": "image exceeds the size limit"}
            issues.add("WARN", f"Link asset {asset_id}: {part} exceeded the size limit.")
            continue
        rel = Path("media") / "link_previews" / f"asset-{asset_id}-{part}{IMAGE_EXTENSIONS[kind]}"
        write_bytes(output_dir / rel, payload)
        preview[part] = {
            "status": "extracted",
            "file": rel.as_posix(),
            "detected_type": kind,
            "declared_mime_type": declared,
            "size_bytes": len(payload),
            "sha256": sha256(payload),
        }
    return preview


def write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def coredata_date(value: Any) -> str | None:
    if value is None:
        return None
    try:
        dt = datetime.fromtimestamp(float(value) + APPLE_EPOCH_UNIX, tz=timezone.utc)
        return dt.isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Merge Apple Journal entries and their media from a Finder backup."
    )
    parser.add_argument("--backup-dir", required=True, help="Finder backup directory")
    parser.add_argument("--output-dir", required=True, help="New output directory")
    parser.add_argument(
        "--replace", action="store_true",
        help="Delete the output directory first if it already exists (use carefully)."
    )
    args = parser.parse_args()

    backup_dir = Path(args.backup_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    if not backup_dir.is_dir():
        print(f"ERROR: Backup folder does not exist: {backup_dir}", file=sys.stderr)
        return 2
    if output_dir.exists():
        if not args.replace:
            print(
                f"ERROR: Output folder already exists: {output_dir}\n"
                "Choose a new output folder or pass --replace.",
                file=sys.stderr,
            )
            return 2
        shutil.rmtree(output_dir)

    output_dir.mkdir(parents=True)
    issues = IssueLog(output_dir / "issues.log")
    issues.add("INFO", f"Starting extraction from: {backup_dir}")
    issues.add("INFO", f"Output folder: {output_dir}")

    reader = None
    try:
        with tempfile.TemporaryDirectory(prefix="journal_backup_") as tmp:
            temp_dir = Path(tmp)
            reader = BackupReader(backup_dir, issues)
            db_path = find_journal_database(reader, temp_dir, issues)
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row

            entries = fetch_all(conn, "ZJOURNALENTRYMO")
            assets = fetch_all(conn, "ZJOURNALENTRYASSETMO")
            file_rows = fetch_all(conn, "ZJOURNALENTRYASSETFILEATTACHMENTMO")
            issues.add("PASS", f"Read {len(entries)} journal entry rows.")
            issues.add("PASS", f"Read {len(assets)} asset rows.")
            issues.add("PASS", f"Read {len(file_rows)} file attachment rows.")

            entry_by_pk = {int(r["Z_PK"]): r for r in entries}
            asset_by_pk = {int(r["Z_PK"]): r for r in assets}
            if len(entry_by_pk) != len(entries):
                issues.add("ERROR", "Duplicate entry primary keys detected.")
            if len(asset_by_pk) != len(assets):
                issues.add("ERROR", "Duplicate asset primary keys detected.")

            # Index backup files by basename. The observed Journal photo paths
            # differ by directory prefix, so basename matching is deliberate.
            manifest_by_basename: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for rec in reader.files():
                basename = Path(str(rec.get("relativePath", ""))).name
                if basename:
                    manifest_by_basename[basename].append(rec)

            file_by_asset: dict[int, sqlite3.Row] = {}
            attachment_duplicates = 0
            for row in file_rows:
                asset_id = row["ZASSET"]
                if asset_id is None:
                    issues.add("ERROR", f"File attachment row {row['Z_PK']} has no ZASSET.")
                    continue
                asset_id = int(asset_id)
                if asset_id in file_by_asset:
                    attachment_duplicates += 1
                    issues.add("ERROR", f"Multiple file attachment rows map to asset {asset_id}.")
                file_by_asset[asset_id] = row

            media_root = output_dir / "media"
            photo_dir = media_root / "photos"
            drawing_dir = media_root / "drawings"
            text_dir = output_dir / "entry_text"
            title_dir = output_dir / "entry_titles"

            # Resolve and extract photo/file attachment payloads.
            media_by_asset: dict[int, dict[str, Any]] = {}
            extracted_media_paths: set[str] = set()
            missing_media = 0
            ambiguous_media = 0
            zero_byte_media = 0

            for asset_id, file_row in file_by_asset.items():
                source_path = str(file_row["ZFILEPATH"] or "")
                basename = Path(source_path).name
                matches = manifest_by_basename.get(basename, [])
                preferred = [m for m in matches if m.get("domain") == JOURNAL_DOMAIN]
                selected_pool = preferred if preferred else matches

                if not basename or not selected_pool:
                    missing_media += 1
                    issues.add("ERROR", f"No backup payload found for asset {asset_id}: {source_path}")
                    media_by_asset[asset_id] = {
                        "status": "missing", "source_path": source_path,
                    }
                    continue
                if len(selected_pool) > 1:
                    ambiguous_media += 1
                    issues.add("ERROR", f"Ambiguous backup payload for asset {asset_id} "
                                         f"({basename}): {len(selected_pool)} manifest matches.")
                    media_by_asset[asset_id] = {
                        "status": "ambiguous", "source_path": source_path,
                    }
                    continue

                record = selected_pool[0]
                try:
                    payload = reader.read_file(record)
                    if not payload:
                        zero_byte_media += 1
                        issues.add("ERROR", f"Zero-byte media payload for asset {asset_id}: {basename}")
                        status = "empty"
                    else:
                        status = "extracted"
                    suffix = Path(basename).suffix.lower()
                    if not suffix:
                        suffix = ".bin"
                    rel = Path("media") / "photos" / f"asset-{asset_id}{suffix}"
                    write_bytes(output_dir / rel, payload)
                    extracted_media_paths.add(rel.as_posix())
                    media_by_asset[asset_id] = {
                        "status": status,
                        "file": rel.as_posix(),
                        "original_filename": basename,
                        "sha256": sha256(payload),
                        "size_bytes": len(payload),
                        "manifest_domain": record.get("domain"),
                        "manifest_relative_path": record.get("relativePath"),
                    }
                except Exception as exc:
                    missing_media += 1
                    issues.add("ERROR", f"Failed extracting media for asset {asset_id}: {exc}")
                    media_by_asset[asset_id] = {
                        "status": "failed", "source_path": source_path, "error": str(exc),
                    }

            # Prepare nested asset lists for each entry.
            assets_by_entry: dict[int, list[dict[str, Any]]] = defaultdict(list)
            unattached_assets: list[dict[str, Any]] = []
            orphan_assets = 0
            unattached_asset_count = 0
            drawing_payloads = 0
            drawing_missing = 0
            link_stats: Counter = Counter()
            all_merged_assets: list[dict[str, Any]] = []
            asset_type_counts = Counter(str(r["ZASSETTYPE"] or "unknown") for r in assets)
            for asset_row in assets:
                asset = row_to_dict(asset_row)
                asset_id = int(asset_row["Z_PK"])
                entry_id = asset_row["ZENTRY"]
                entry_id_int = int(entry_id) if entry_id is not None else None
                relationship_status = "linked" if entry_id_int in entry_by_pk else (
                    "unattached" if entry_id is None else "orphan_reference"
                )
                if relationship_status == "orphan_reference":
                    orphan_assets += 1
                    issues.add("ERROR", f"Asset {asset_id} references non-existent entry {entry_id}.")
                elif relationship_status == "unattached":
                    unattached_asset_count += 1

                metadata, metadata_issue, metadata_source = resolve_asset_metadata(
                    asset_row["ZASSETMETADATA"], manifest_by_basename, reader
                )
                asset_type_lower = str(asset_row["ZASSETTYPE"] or "").lower()
                if metadata_issue and asset_type_lower == "drawing":
                    issues.add("WARN", f"Drawing asset {asset_id}: {metadata_issue}.")

                link_preview = None
                if asset_type_lower == "link":
                    link_stats["assets"] += 1
                    if metadata_source == "inline":
                        link_stats["inline"] += 1
                    elif metadata_source == "external":
                        link_stats["external_resolved"] += 1
                    else:
                        link_stats["unresolved"] += 1
                        issues.add("WARN", f"Link asset {asset_id}: {metadata_issue or 'no metadata'}.")
                    if metadata is not None:
                        link_preview = decode_link_preview(
                            metadata.get("data"), asset_id, output_dir, issues
                        )
                        status = link_preview["status"]
                        if status == "decoded":
                            link_stats["previews_decoded"] += 1
                            for part in ("image", "icon"):
                                pointer = link_preview.get(part)
                                if pointer and pointer["status"] == "extracted":
                                    link_stats[f"{part}s_extracted"] += 1
                                elif pointer and pointer["status"] == "rejected":
                                    link_stats[f"{part}s_rejected"] += 1
                        elif status == "no_preview_data":
                            link_stats["previews_absent"] += 1
                        else:
                            link_stats["previews_failed"] += 1
                            issues.add("WARN", f"Link asset {asset_id}: preview {status}.")

                media = media_by_asset.get(asset_id)
                if media is None and asset_id in file_by_asset:
                    media = {"status": "not_processed"}

                drawing_info = None
                if str(asset_row["ZASSETTYPE"] or "").lower() == "drawing":
                    drawing_data = metadata.get("drawingData") if metadata else None
                    if isinstance(drawing_data, str) and drawing_data:
                        try:
                            raw_drawing = base64.b64decode(drawing_data, validate=True)
                            rel = Path("media") / "drawings" / f"asset-{asset_id}.drawingdata"
                            write_bytes(output_dir / rel, raw_drawing)
                            drawing_payloads += 1
                            drawing_info = {
                                "status": "extracted",
                                "file": rel.as_posix(),
                                "size_bytes": len(raw_drawing),
                                "sha256": sha256(raw_drawing),
                                "encoding": "base64 decoded from ZASSETMETADATA.drawingData",
                            }
                        except Exception as exc:
                            drawing_missing += 1
                            issues.add("ERROR", f"Could not decode drawing asset {asset_id}: {exc}")
                            drawing_info = {"status": "decode_failed", "error": str(exc)}
                    else:
                        drawing_missing += 1
                        issues.add("WARN", f"Drawing asset {asset_id} has no recoverable drawingData.")
                        drawing_info = {"status": "payload_not_recovered"}

                # Preserve full original asset row, plus decoded metadata/media pointers.
                merged_asset = {
                    "asset_id": asset_id,
                    "entry_id": entry_id_int,
                    "relationship_status": relationship_status,
                    "asset_type": asset_row["ZASSETTYPE"],
                    "source": asset_row["ZSOURCE"],
                    "content_type": asset_row["ZCONTENTTYPE"],
                    "asset_row": asset,
                    "decoded_metadata": metadata,
                    "media": media,
                    "drawing": drawing_info,
                    "asset_uuid": uuid_text(asset_row["ZID"]) if "ZID" in asset_row.keys() else None,
                    "metadata_source": metadata_source,
                }
                if link_preview is not None:
                    merged_asset["link_preview"] = link_preview
                if asset_id in file_by_asset:
                    frow = file_by_asset[asset_id]
                    merged_asset["file_attachment"] = row_to_dict(frow)
                    merged_asset["attachment_order"] = frow["ZINDEX"]
                all_merged_assets.append(merged_asset)
                if relationship_status == "linked":
                    assets_by_entry[entry_id_int].append(merged_asset)
                elif relationship_status == "unattached":
                    unattached_assets.append(merged_asset)

            # Export RTF fields exactly as stored; do not decode/rewrite user text.
            rtf_entry_count = 0
            rtf_title_count = 0
            invalid_rtf = 0
            merged_entries = []
            entry_cols = get_columns(conn, "ZJOURNALENTRYMO")
            for entry_row in entries:
                entry_id = int(entry_row["Z_PK"])
                entry = row_to_dict(entry_row)
                text_blob = entry_row["ZTEXT"]
                title_blob = entry_row["ZTITLE"]

                if isinstance(text_blob, bytes):
                    rel = Path("entry_text") / f"entry-{entry_id}.rtf"
                    write_bytes(output_dir / rel, text_blob)
                    rtf_entry_count += 1
                    if not text_blob.startswith(RTF_PREFIX):
                        invalid_rtf += 1
                        issues.add("WARN", f"Entry {entry_id} text does not have an RTF header.")
                    entry["ZTEXT"] = {"_file": rel.as_posix(), "size_bytes": len(text_blob),
                                      "sha256": sha256(text_blob)}
                elif text_blob is None:
                    entry["ZTEXT"] = None
                else:
                    issues.add("WARN", f"Entry {entry_id} ZTEXT is not a BLOB.")
                    entry["ZTEXT"] = json_safe(text_blob)

                if isinstance(title_blob, bytes):
                    rel = Path("entry_titles") / f"entry-{entry_id}.rtf"
                    write_bytes(output_dir / rel, title_blob)
                    rtf_title_count += 1
                    if not title_blob.startswith(RTF_PREFIX):
                        invalid_rtf += 1
                        issues.add("WARN", f"Entry {entry_id} title does not have an RTF header.")
                    entry["ZTITLE"] = {"_file": rel.as_posix(), "size_bytes": len(title_blob),
                                       "sha256": sha256(title_blob)}
                elif title_blob is None:
                    entry["ZTITLE"] = None
                else:
                    entry["ZTITLE"] = json_safe(title_blob)

                entry["created_date_utc"] = coredata_date(entry_row["ZCREATEDDATE"])
                entry["modified_date_utc"] = coredata_date(entry_row["ZMODIFIEDDATE"]) \
                    if "ZMODIFIEDDATE" in entry_cols else None
                entry["entry_uuid"] = uuid_text(entry_row["ZID"]) if "ZID" in entry_cols else None
                entry["entry_date_utc"] = coredata_date(entry_row["ZENTRYDATE"]) \
                    if "ZENTRYDATE" in entry_cols else None
                entry["updated_date_utc"] = coredata_date(entry_row["ZUPDATEDDATE"]) \
                    if "ZUPDATEDDATE" in entry_cols else None
                entry["assets"] = sorted(
                    assets_by_entry.get(entry_id, []),
                    key=lambda a: (
                        a.get("attachment_order") is None,
                        a.get("attachment_order") if a.get("attachment_order") is not None else 0,
                        a["asset_id"],
                    ),
                )
                merged_entries.append(entry)

            # Preserve journal rows and the entry/journal relationship table if present.
            journals = fetch_all(conn, "ZJOURNALMO") if table_exists(conn, "ZJOURNALMO") else []
            links = fetch_all(conn, "Z_5JOURNALS") if table_exists(conn, "Z_5JOURNALS") else []
            with (output_dir / "journals.json").open("w", encoding="utf-8") as f:
                json.dump([row_to_dict(r) for r in journals], f, ensure_ascii=False, indent=2)
            with (output_dir / "entry_journal_links.json").open("w", encoding="utf-8") as f:
                json.dump([row_to_dict(r) for r in links], f, ensure_ascii=False, indent=2)

            conn.close()

            # Count reconciliation.
            linked_asset_count = sum(len(v) for v in assets_by_entry.values())
            entry_asset_relationships = sum(
                1 for r in assets if r["ZENTRY"] is not None and int(r["ZENTRY"]) in entry_by_pk
            )
            accounted_asset_count = linked_asset_count + len(unattached_assets) + orphan_assets
            photo_asset_count = sum(
                1 for r in assets if str(r["ZASSETTYPE"] or "").lower() == "photo"
            )
            drawing_asset_count = sum(
                1 for r in assets if str(r["ZASSETTYPE"] or "").lower() == "drawing"
            )
            reconciliation = {
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "backup": {
                    "path": str(backup_dir),
                    "encrypted": reader.encrypted,
                    "manifest_file_count": len(reader.files()),
                    "database_path_in_manifest": None,
                },
                "counts": {
                    "entries_source": len(entries),
                    "entries_output": len(merged_entries),
                    "entry_primary_keys_unique": len(entry_by_pk),
                    "assets_source": len(assets),
                    "assets_attached_to_valid_entries": linked_asset_count,
                    "asset_entry_relationships_reconciled": entry_asset_relationships,
                    "unattached_assets_preserved": len(unattached_assets),
                    "orphan_assets_with_broken_non_null_entry_reference": orphan_assets,
                    "all_asset_rows_preserved": len(all_merged_assets),
                    "asset_type_counts": dict(asset_type_counts),
                    "file_attachment_rows_source": len(file_rows),
                    "file_attachment_asset_ids_unique": len(file_by_asset),
                    "media_payloads_extracted_or_empty": len(extracted_media_paths),
                    "media_missing_or_failed": missing_media,
                    "media_ambiguous": ambiguous_media,
                    "media_zero_byte": zero_byte_media,
                    "photo_assets_source": photo_asset_count,
                    "drawing_assets_source": drawing_asset_count,
                    "drawing_payloads_extracted": drawing_payloads,
                    "drawing_payloads_missing_or_failed": drawing_missing,
                    "entry_text_rtf_files": rtf_entry_count,
                    "entry_title_rtf_files": rtf_title_count,
                    "invalid_rtf_headers": invalid_rtf,
                    "journals": len(journals),
                    "entry_journal_link_rows": len(links),
                    "link_assets_source": link_stats["assets"],
                    "link_metadata_inline": link_stats["inline"],
                    "link_metadata_external_resolved": link_stats["external_resolved"],
                    "link_metadata_unresolved": link_stats["unresolved"],
                    "link_previews_decoded": link_stats["previews_decoded"],
                    "link_previews_without_data": link_stats["previews_absent"],
                    "link_previews_failed": link_stats["previews_failed"],
                    "link_preview_images_extracted": link_stats["images_extracted"],
                    "link_preview_images_rejected": link_stats["images_rejected"],
                    "link_preview_icons_extracted": link_stats["icons_extracted"],
                    "link_preview_icons_rejected": link_stats["icons_rejected"],
                },
                "checks": {},
            }

            checks = reconciliation["checks"]
            checks["entry_count_matches"] = len(entries) == len(merged_entries)
            checks["entry_primary_keys_unique"] = len(entry_by_pk) == len(entries)
            checks["asset_relationships_reconciled"] = (
                linked_asset_count == entry_asset_relationships
            )
            checks["all_asset_rows_accounted_for"] = (
                accounted_asset_count == len(assets) == len(all_merged_assets)
            )
            checks["rtf_text_count_matches_blob_count"] = rtf_entry_count == sum(
                1 for r in entries if isinstance(r["ZTEXT"], bytes)
            )
            checks["media_extraction_accounted_for"] = (
                len(extracted_media_paths) + missing_media + ambiguous_media == len(file_by_asset)
            )
            checks["no_broken_non_null_asset_entry_references"] = orphan_assets == 0
            checks["no_missing_media"] = missing_media == 0 and ambiguous_media == 0
            checks["all_rtf_headers_valid"] = invalid_rtf == 0
            checks["link_metadata_accounted_for"] = (
                link_stats["inline"] + link_stats["external_resolved"] + link_stats["unresolved"]
                == link_stats["assets"]
            )
            checks["link_previews_accounted_for"] = (
                link_stats["previews_decoded"] + link_stats["previews_absent"] + link_stats["previews_failed"]
                == link_stats["inline"] + link_stats["external_resolved"]
            )

            with (output_dir / "merged_entries.json").open("w", encoding="utf-8") as f:
                json.dump(
                    {
                        "format": "sojournal.apple-journal-merged.v1",
                        "source": {
                            "backup_encrypted": reader.encrypted,
                            "coredata_date_epoch": "2001-01-01T00:00:00Z",
                            "extractor_version": EXTRACTOR_VERSION,
                            "extracted_at_utc": datetime.now(timezone.utc).isoformat(),
                        },
                        "entry_count": len(merged_entries),
                        "entries": merged_entries,
                        "unattached_assets": unattached_assets,
                        "asset_count": len(all_merged_assets),
                        "assets": all_merged_assets,
                    },
                    f, ensure_ascii=False, indent=2,
                )
            with (output_dir / "reconciliation.json").open("w", encoding="utf-8") as f:
                json.dump(reconciliation, f, ensure_ascii=False, indent=2)

            issues.add("INFO", "--- Reconciliation ---")
            for name, value in reconciliation["counts"].items():
                issues.add("INFO", f"{name}: {value}")
            for name, passed in checks.items():
                issues.add("PASS" if passed else "ERROR", f"Check {name}: {passed}")

            failed = [name for name, passed in checks.items() if not passed]
            if failed:
                issues.add("ERROR", f"Completed with {len(failed)} failed reconciliation check(s): "
                                    + ", ".join(failed))
            else:
                issues.add("PASS", "All reconciliation checks passed.")
            issues.add("INFO", f"Merged output: {output_dir}")
            issues.write()

            print("\n--- Final result ---")
            print(f"Entries merged: {len(merged_entries)}")
            print(f"Assets: {len(assets)} (linked: {linked_asset_count}, unattached: {len(unattached_assets)}, broken refs: {orphan_assets})")
            print(f"Photo/file attachments: {len(file_rows)}")
            print(f"Photo payloads written: {len(extracted_media_paths)}")
            print(f"Drawing payloads written: {drawing_payloads}")
            print(f"Links: {link_stats['assets']} (inline metadata: {link_stats['inline']}, "
                  f"external resolved: {link_stats['external_resolved']}, unresolved: {link_stats['unresolved']}, "
                  f"previews decoded: {link_stats['previews_decoded']})")
            print(f"Output: {output_dir}")
            print(f"Reconciliation: {output_dir / 'reconciliation.json'}")
            print(f"Issues log: {output_dir / 'issues.log'}")
            return 1 if failed else 0

    except Exception as exc:
        issues.add("FATAL", f"{type(exc).__name__}: {exc}")
        issues.write()
        print(f"\nExtraction stopped. See: {output_dir / 'issues.log'}", file=sys.stderr)
        return 1
    finally:
        if reader is not None:
            reader.close()


if __name__ == "__main__":
    raise SystemExit(main())
