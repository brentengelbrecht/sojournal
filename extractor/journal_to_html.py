#!/usr/bin/env python3
"""
Turn the output of journal_extractor.py into a static, browsable website.

    python journal_to_html.py --input-dir final_merged --output-dir site

Output:
    index.html                  year / month overview
    assets/style.css            shared stylesheet (light + dark)
    YYYY/YYYY-MM.html           one page per month, one card per entry
    media/YYYY/MM/<entry>/...   photos, link-preview art, raw drawing files
    export-report.json          counts only, never journal text

The pages use relative links, no JavaScript and no remote resources, so the
folder can be opened straight from disk in Chrome, Firefox or Safari.

Requires Python 3.9+. Optional: Pillow (resizing, JPEG conversion) and
pillow-heif (HEIC conversion on any OS).  On macOS, `sips` is used for HEIC
if pillow-heif is missing.

Exit status: 0 success, 1 fatal error, 2 bad arguments / output exists,
3 finished with warnings and --strict was given.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

APPLE_EPOCH_UNIX = 978307200
EXPECTED_FORMAT = "sojournal.apple-journal-merged.v1"
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
WEB_IMG = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
HEIC_EXT = {".heic", ".heif"}
VIDEO_EXT = {".mov", ".mp4", ".m4v"}
AUDIO_EXT = {".m4a", ".mp3", ".aac", ".wav"}
# Bidi embedding/override/isolate controls (Journal wraps scripture references in them).
BIDI_STRIP = {c: None for c in list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A))}


class ExportError(Exception):
    pass


# --------------------------------------------------------------------------
# RTF -> paragraphs of styled runs
# --------------------------------------------------------------------------
@dataclass
class Run:
    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    href: str | None = None
    color: str | None = None

    @property
    def key(self):
        return (self.bold, self.italic, self.underline, self.strike, self.href, self.color)


@dataclass
class Para:
    runs: list[Run] = field(default_factory=list)
    ls: int | None = None
    ilvl: int = 0

    @property
    def text(self) -> str:
        return "".join(r.text for r in self.runs)


class _St:
    __slots__ = ("bold", "italic", "ul", "strike", "uc", "skip", "capture",
                 "capture_owner", "first", "ignorable", "is_field", "color")

    def __init__(self):
        self.bold = self.italic = self.ul = self.strike = False
        self.uc = 1
        self.color = None
        self.skip = False
        self.capture = None
        self.capture_owner = False
        self.first = True
        self.ignorable = False
        self.is_field = False

    def clone(self):
        n = _St()
        n.bold, n.italic, n.ul, n.strike = self.bold, self.italic, self.ul, self.strike
        n.uc, n.skip, n.capture, n.color = self.uc, self.skip, self.capture, self.color
        return n


SKIP_DEST = {"fonttbl", "colortbl", "expandedcolortbl", "stylesheet", "info",
             "listtable", "listoverridetable", "listtext", "pict", "header",
             "footer", "footnote", "themedata", "colorschememapping",
             "latentstyles", "datastore", "xmlnstbl", "generator", "rsidtbl",
             "private", "object", "pntext", "pntxta", "pntxtb"}
SYMBOLS = {"emdash": "\u2014", "endash": "\u2013", "lquote": "\u2018",
           "rquote": "\u2019", "ldblquote": "\u201c", "rdblquote": "\u201d",
           "bullet": "\u2022", "emspace": "\u2003", "enspace": "\u2002"}
WORD_RE = re.compile(r"\\([a-zA-Z]+)(-?\d+)?[ ]?")
LITERAL_RE = re.compile(r"[^\\{}\r\n]+")
SAFE_SCHEMES = ("http://", "https://", "mailto:")


def _group_end(s: str, start: int) -> int:
    depth, i, n = 0, start, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


class RtfParser:
    def __init__(self, strip_bidi: bool = True):
        self.strip_bidi = strip_bidi

    # list formats: ls id -> [levelnfc per level]
    def _prescan_lists(self, s: str) -> None:
        self.list_levels: dict[int, list[int]] = {}
        by_listid: dict[str, list[int]] = {}
        idx = s.find("\\listtable")
        if idx >= 0:
            start = s.rfind("{", 0, idx)
            g = s[start:_group_end(s, start)]
            for m in re.finditer(r"\{\\list\\", g):
                grp = g[m.start():_group_end(g, m.start())]
                lid = re.search(r"\\listid(\d+)", grp)
                if lid:
                    by_listid[lid.group(1)] = [int(x) for x in re.findall(r"\\levelnfc(\d+)", grp)]
        idx = s.find("\\listoverridetable")
        if idx >= 0:
            start = s.rfind("{", 0, idx)
            g = s[start:_group_end(s, start)]
            for m in re.finditer(r"\{\\listoverride\\", g):
                grp = g[m.start():_group_end(g, m.start())]
                lid, ls = re.search(r"\\listid(\d+)", grp), re.search(r"\\ls(\d+)", grp)
                if lid and ls:
                    self.list_levels[int(ls.group(1))] = by_listid.get(lid.group(1), [])

    def _prescan_colors(self, s: str) -> None:
        """Index -> (r, g, b) from the \\colortbl header (index 0 is 'auto')."""
        self.colors: dict[int, tuple[int, int, int]] = {}
        m = re.search(r"\{\\colortbl([^}]*)\}", s)
        if not m:
            return
        for idx, ent in enumerate(m.group(1).split(";")):
            c = [re.search(rf"\\{n}(\d+)", ent) for n in ("red", "green", "blue")]
            if all(c):
                self.colors[idx] = tuple(min(255, int(x.group(1))) for x in c)

    def _color(self, idx: int | None) -> str | None:
        """CSS colour for \\cfN, or None for auto / default black / white text."""
        rgb = self.colors.get(idx) if idx else None
        if not rgb or rgb in ((0, 0, 0), (255, 255, 255)):
            return None
        return "#%02x%02x%02x" % rgb

    def list_kind(self, ls: int, ilvl: int) -> tuple[str, str]:
        levels = self.list_levels.get(ls) or []
        nfc = levels[min(ilvl, len(levels) - 1)] if levels else 23
        types = {0: "1", 1: "I", 2: "i", 3: "A", 4: "a"}
        return ("ol", types[nfc]) if nfc in types else ("ul", "")

    def parse(self, data: bytes) -> list[Para]:
        s = data.decode("latin-1")
        self._prescan_lists(s)
        self._prescan_colors(s)
        m = re.search(r"\\ansicpg(\d+)", s[:2000])
        self.codec = f"cp{m.group(1)}" if m else "cp1252"
        self.paras: list[Para] = []
        self.runs: list[Run] = []
        self.ls: int | None = None
        self.ilvl = 0
        self.bytebuf = bytearray()
        self.pending_skip = 0
        self.field_url: str | None = None
        st, stack, i, n = _St(), [], 0, len(s)
        while i < n:
            c = s[i]
            if c in "\r\n":
                i += 1
            elif c == "{":
                self._flush(st)
                stack.append(st)
                st = st.clone()
                i += 1
            elif c == "}":
                self._flush(st)
                if st.capture_owner:
                    mm = re.search(r'HYPERLINK\s+"([^"]+)"', "".join(st.capture or []))
                    url = mm.group(1).strip() if mm else None
                    self.field_url = url if url and url.lower().startswith(SAFE_SCHEMES) else None
                if st.is_field:
                    self.field_url = None
                if stack:
                    st = stack.pop()
                i += 1
            elif c == "\\":
                i = self._control(s, i, st)
            else:
                mm = LITERAL_RE.match(s, i)
                chunk = mm.group(0)
                i = mm.end()
                st.first = False
                for ch in chunk:
                    if ord(ch) > 127:
                        self._hexbyte(st, ord(ch))
                    else:
                        self._flush(st)
                        self._literal(st, ch)
        self._flush(st)
        if self.runs:
            self._end_para()
        return self.paras

    # -- emission helpers ---------------------------------------------------
    def _flush(self, st: _St) -> None:
        if self.bytebuf:
            text = bytes(self.bytebuf).decode(self.codec, errors="replace")
            self.bytebuf.clear()
            self._emit(st, text)

    def _hexbyte(self, st: _St, byte: int) -> None:
        if self.pending_skip > 0:
            self.pending_skip -= 1
            return
        if not st.skip:
            self.bytebuf.append(byte)

    def _literal(self, st: _St, text: str) -> None:
        if self.pending_skip > 0:
            k = min(self.pending_skip, len(text))
            text, self.pending_skip = text[k:], self.pending_skip - k
        if text:
            self._emit(st, text)

    def _emit(self, st: _St, text: str) -> None:
        if st.skip or not text:
            return
        if st.capture is not None:
            st.capture.append(text)
            return
        if self.strip_bidi:
            text = text.translate(BIDI_STRIP)
        run = Run(text, st.bold, st.italic, st.ul, st.strike, self.field_url, st.color)
        if self.runs and self.runs[-1].key == run.key:
            self.runs[-1].text += text
        else:
            self.runs.append(run)

    def _end_para(self) -> None:
        for r in self.runs:  # join UTF-16 surrogate pairs written as two \u escapes
            r.text = r.text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
        self.paras.append(Para(self.runs, self.ls, self.ilvl))
        self.runs = []

    # -- control words / symbols --------------------------------------------
    def _control(self, s: str, i: int, st: _St) -> int:
        nxt = s[i + 1] if i + 1 < len(s) else ""
        if nxt == "'":
            try:
                self._hexbyte(st, int(s[i + 2:i + 4], 16))
            except ValueError:
                pass
            st.first = False
            return i + 4
        self._flush(st)
        if nxt.isascii() and nxt.isalpha():
            m = WORD_RE.match(s, i)
            self._word(st, m.group(1), int(m.group(2)) if m.group(2) else None)
            return m.end()
        # control symbol
        i += 2
        if not nxt:
            return i
        if nxt == "*":
            st.ignorable = True
            return i
        if nxt in "\r\n":
            if nxt == "\r" and s[i:i + 1] == "\n":
                i += 1
            nxt = "par"
            self._word(st, "par", None)
            return i
        st.first = False
        if nxt in "\\{}":
            self._literal(st, nxt)
        elif nxt == "~":
            self._literal(st, "\u00a0")
        elif nxt == "_":
            self._literal(st, "\u2011")
        return i

    def _word(self, st: _St, word: str, p: int | None) -> None:
        if st.first and not st.skip:
            if word == "fldinst":
                st.capture, st.capture_owner = [], True
            elif st.ignorable or word in SKIP_DEST:
                st.skip = True
        st.first = False
        if st.skip:
            return
        on = p != 0
        if word in ("par", "sect", "page"):
            self._end_para()
        elif word == "line":
            self._emit(st, "\u2028")
        elif word == "tab":
            self._emit(st, "\t")
        elif word == "pard":
            self.ls, self.ilvl = None, 0
        elif word == "ls":
            self.ls = p
        elif word == "ilvl":
            self.ilvl = p or 0
        elif word == "b":
            st.bold = on
        elif word == "i":
            st.italic = on
        elif word in ("ul", "uld", "uldb", "ulth", "ulw"):
            st.ul = on
        elif word == "ulnone":
            st.ul = False
        elif word == "strike":
            st.strike = on
        elif word == "cf":
            st.color = self._color(p)
        elif word == "plain":
            st.bold = st.italic = st.ul = st.strike = False
            st.color = None
        elif word == "uc":
            st.uc = 1 if p is None else p
        elif word == "u" and p is not None:
            self._emit(st, chr(p + 65536 if p < 0 else p))
            self.pending_skip = st.uc
        elif word == "field":
            st.is_field = True
        elif word in SYMBOLS:
            self._emit(st, SYMBOLS[word])


def plain_text(paras: list[Para]) -> str:
    return " ".join(t for t in (p.text.replace("\u2028", " ").strip() for p in paras) if t)


# --------------------------------------------------------------------------
# HTML rendering helpers
# --------------------------------------------------------------------------
def esc(x: Any) -> str:
    return html.escape(str(x), quote=True)


URL_RE = re.compile(r"https?://[^\s<>\"]+", re.I)
_PAIRS = {")": "(", "]": "[", "}": "{"}


def _trim_url(url: str) -> tuple[str, str]:
    """Split trailing sentence punctuation / unbalanced brackets off a matched URL."""
    tail = ""
    while url:
        c = url[-1]
        if c in ".,;:!?'\u2019\u201d*" or (c in _PAIRS and url.count(c) > url.count(_PAIRS[c])):
            tail, url = c + tail, url[:-1]
        else:
            break
    return url, tail


def _style(t: str, r: Run) -> str:
    if r.color:
        t = f'<span class="c" style="--c:{r.color}">{t}</span>'
    if r.bold:
        t = f"<strong>{t}</strong>"
    if r.italic:
        t = f"<em>{t}</em>"
    if r.underline:
        t = f"<u>{t}</u>"
    if r.strike:
        t = f"<s>{t}</s>"
    return t


def _anchor(href: str, inner: str) -> str:
    return f'<a href="{esc(href)}" rel="noopener noreferrer">{inner}</a>'


def render_runs(runs: list[Run]) -> str:
    out = []
    for r in runs:
        if not r.text:
            continue
        if r.href:
            t = html.escape(r.text, quote=False).replace("\u2028", "<br>")
            out.append(_anchor(r.href, _style(t, r)))
            continue
        pos = 0
        for m in URL_RE.finditer(r.text):
            url, tail = _trim_url(m.group(0))
            if len(url) <= len("https://"):
                continue
            before = r.text[pos:m.start()]
            if before:
                out.append(_style(html.escape(before, quote=False).replace("\u2028", "<br>"), r))
            out.append(_anchor(url, _style(html.escape(url, quote=False), r)))
            pos = m.end() - len(tail)
        rest = r.text[pos:]
        if rest:
            out.append(_style(html.escape(rest, quote=False).replace("\u2028", "<br>"), r))
    return "".join(out)


def render_body(paras: list[Para], parser: RtfParser) -> str:
    while paras and not paras[0].text.strip():
        paras = paras[1:]
    while paras and not paras[-1].text.strip():
        paras = paras[:-1]
    out: list[str] = []
    stack: list[tuple[str, int]] = []  # (tag, level)

    def close_all():
        while stack:
            out.append(f"</li></{stack.pop()[0]}>")

    for p in paras:
        inner = render_runs(p.runs)
        if p.ls is None:
            close_all()
            out.append(f'<p dir="auto">{inner}</p>' if inner.strip() else '<p class="sp"></p>')
            continue
        tag, typ = parser.list_kind(p.ls, p.ilvl)
        while stack and stack[-1][1] > p.ilvl:
            out.append(f"</li></{stack.pop()[0]}>")
        if stack and stack[-1][1] == p.ilvl:
            out.append("</li>")
            if stack[-1][0] != tag:
                out.append(f"</{stack.pop()[0]}>")
        if not stack or stack[-1][1] < p.ilvl or stack[-1][0] != tag:
            out.append(f'<{tag} type="{typ}">' if typ else f"<{tag}>")
            stack.append((tag, p.ilvl))
        out.append(f'<li dir="auto">{inner}')
    close_all()
    return "".join(out)


def to_local(dt: datetime, tz) -> datetime:
    return dt.astimezone(tz) if tz else dt.astimezone()


def parse_dt(entry: dict, iso_key: str, raw_key: str) -> datetime | None:
    v = entry.get(iso_key)
    if isinstance(v, str) and v:
        try:
            d = datetime.fromisoformat(v)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    raw = entry.get(raw_key)
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw + APPLE_EPOCH_UNIX, tz=timezone.utc)
    return None


# --------------------------------------------------------------------------
# Media handling
# --------------------------------------------------------------------------
def sniff_ext(path: Path) -> str | None:
    """Real image type from the file's first bytes (extensions can lie)."""
    try:
        with path.open("rb") as f:
            h = f.read(32)
    except OSError:
        return None
    if h.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if h.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if h[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return ".webp"
    if h[4:8] == b"ftyp" and h[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"):
        return ".heic"
    return None


class MediaStore:
    def __init__(self, in_dir: Path, out_dir: Path, opts, warn):
        self.in_dir, self.out_dir, self.o, self.warn = in_dir, out_dir, opts, warn
        self.pil = None
        try:
            from PIL import Image, ImageOps  # noqa
            self.pil = (Image, ImageOps)
            try:
                import pillow_heif
                pillow_heif.register_heif_opener()
            except Exception:
                pass
        except Exception:
            pass
        self.stats = defaultdict(int)

    def source(self, rel: Any) -> Path | None:
        if not isinstance(rel, str) or not rel:
            return None
        p = (self.in_dir / rel).resolve()
        if self.in_dir not in p.parents or not p.is_file():
            return None
        return p

    def copy(self, src: Path, dest_rel: str) -> str:
        dest = self.out_dir / dest_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        return dest_rel

    def photo(self, src: Path, folder: str, stem: str) -> dict:
        ext = sniff_ext(src) or src.suffix.lower()
        res = {"display": None, "original": None, "w": None, "h": None}
        if self.o.originals == "copy":
            res["original"] = self.copy(src, f"{folder}/{stem}-original{ext}")
        display = None
        if self.pil:
            try:
                display = self._pil(src, ext, folder, stem, res)
            except Exception:
                display = None
        if display is None and ext in HEIC_EXT and sys.platform == "darwin" and shutil.which("sips"):
            display = self._sips(src, folder, stem)
        if display == "COPY" or display is None:
            if ext in HEIC_EXT and display is None:
                self.stats["unconverted_heic"] += 1
            display = res["original"] or self.copy(src, f"{folder}/{stem}{ext}")
        else:
            self.stats["converted"] += 1
        res["display"] = display
        return res

    def _pil(self, src, ext, folder, stem, res):
        Image, ImageOps = self.pil
        with Image.open(src) as im:
            if ext == ".gif":
                res["w"], res["h"] = im.size
                return "COPY"
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            m = self.o.max_image_px
            if ext in WEB_IMG and not (m and max(w, h) > m):
                res["w"], res["h"] = w, h
                return "COPY"
            if m and max(w, h) > m:
                im.thumbnail((m, m))
            res["w"], res["h"] = im.size
            alpha = im.mode in ("RGBA", "LA") or "transparency" in im.info
            if alpha and ext in (".png", ".webp"):
                name = f"{folder}/{stem}.png"
                (self.out_dir / name).parent.mkdir(parents=True, exist_ok=True)
                im.save(self.out_dir / name, "PNG", optimize=True)
            else:
                name = f"{folder}/{stem}.jpg"
                (self.out_dir / name).parent.mkdir(parents=True, exist_ok=True)
                im.convert("RGB").save(self.out_dir / name, "JPEG",
                                       quality=self.o.jpeg_quality, optimize=True)
            return name

    def _sips(self, src, folder, stem):
        name = f"{folder}/{stem}.jpg"
        dest = self.out_dir / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(self.o.jpeg_quality)]
        if self.o.max_image_px:
            cmd += ["-Z", str(self.o.max_image_px)]
        r = subprocess.run(cmd + [str(src), "--out", str(dest)], capture_output=True)
        return name if r.returncode == 0 and dest.is_file() else None


# --------------------------------------------------------------------------
# Site builder
# --------------------------------------------------------------------------
@dataclass
class Card:
    pk: int
    when: datetime
    html: str


def page_shell(title: str, prefix: str, body: str, site_title: str) -> str:
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<meta name=\"color-scheme\" content=\"light dark\">\n"
        "<meta name=\"referrer\" content=\"no-referrer\">\n"
        "<meta name=\"robots\" content=\"noindex\">\n"
        f"<title>{esc(title)} \u2013 {esc(site_title)}</title>\n"
        f"<link rel=\"stylesheet\" href=\"{prefix}assets/style.css\">\n</head>\n<body>\n"
        f"{body}\n</body>\n</html>\n")


class Builder:
    def __init__(self, args):
        self.a = args
        self.in_dir = Path(args.input_dir).resolve()
        self.final_out = Path(args.output_dir).resolve()
        self.out = self.final_out.with_name(self.final_out.name + ".partial")
        self.warnings: list[str] = []
        self.counts: dict[str, int] = defaultdict(int)
        self.parser = RtfParser(strip_bidi=not args.keep_bidi)
        self.tz = self._tz(args.timezone)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        if not self.a.quiet:
            print(f"[WARN] {msg}", file=sys.stderr)

    @staticmethod
    def _tz(name: str):
        if not name or name.lower() == "local":
            return None
        if name.upper() == "UTC":
            return timezone.utc
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            raise ExportError(f"unknown timezone '{name}' (on Windows run: pip install tzdata)")

    # -- reading ------------------------------------------------------------
    def read_rtf(self, ref: Any) -> list[Para]:
        rel = ref.get("_file") if isinstance(ref, dict) else None
        src = self.media.source(rel)
        if not src:
            if rel:
                self.counts["missing_rtf"] += 1
            return []
        return self.parser.parse(src.read_bytes())

    # -- entry rendering ----------------------------------------------------
    def build_media(self, e: dict, folder: str, prefix: str):
        assets = [a for a in e.get("assets", [])
                  if (a.get("asset_type") or (a.get("asset_row") or {}).get("ZASSETTYPE")) != "streakEvent"]

        def order(a):
            fa = a.get("file_attachment") or {}
            o = a.get("attachment_order", fa.get("ZINDEX"))
            return (o if isinstance(o, int) else 10**6, a.get("asset_id") or 0)

        photos, extras, places = [], [], []
        n_photo = 0
        for a in sorted(assets, key=order):
            row = a.get("asset_row") or {}
            if row.get("ZISFULLYREMOVED") == 1 or row.get("ZISUNDOABLYDELETED") == 1:
                continue
            typ = a.get("asset_type") or row.get("ZASSETTYPE")
            aid = a.get("asset_id")
            meta = a.get("decoded_metadata") or {}
            if typ == "link" and isinstance(a.get("link_preview"), dict):
                extras.append(self.link_card(a["link_preview"], aid, folder, prefix))
                self.counts["links"] += 1
            elif typ == "drawing":
                if self.a.drawings == "hide":
                    self.counts["drawings_hidden"] += 1
                    continue
                extras.append(self.drawing_card(a.get("drawing") or {}, aid, folder, prefix))
            elif a.get("media"):
                m = a["media"]
                src = self.media.source(m.get("file"))
                if not src:
                    self.counts["missing_media"] += 1
                    self.warn(f"entry {e.get('Z_PK')}: media file for asset {aid} not found")
                    continue
                ext = src.suffix.lower()
                if typ == "photo" or ext in WEB_IMG or ext in HEIC_EXT:
                    n_photo += 1
                    r = self.media.photo(src, folder, f"photo-{n_photo}")
                    place = meta.get("placeName")
                    if isinstance(place, str) and place and not self.a.no_locations:
                        places.append(place)
                    photos.append(self.img_tag(r, prefix, f"Photo {n_photo}"))
                    self.counts["photos"] += 1
                else:
                    extras.append(self.file_embed(src, typ, aid, folder, prefix))
            elif typ not in ("photo", None):
                self.counts["unsupported_assets"] += 1
        grid = ""
        if photos:
            n = len(photos)
            cls = "n1" if n == 1 else ("odd" if n % 2 else "even")
            grid = f'<div class="media {cls}">{"".join(photos)}</div>'
        return grid, "".join(extras), list(dict.fromkeys(places))

    def img_tag(self, r: dict, prefix: str, alt: str) -> str:
        dims = f' width="{r["w"]}" height="{r["h"]}"' if r["w"] and r["h"] else ""
        big = prefix + (r["original"] or r["display"])
        return (f'<a class="ph" href="{esc(big)}"><img src="{esc(prefix + r["display"])}"'
                f'{dims} alt="{esc(alt)}" loading="lazy"></a>')

    def link_card(self, lp: dict, aid, folder, prefix) -> str:
        url = lp.get("url") or lp.get("original_url") or ""
        if not str(url).lower().startswith(("http://", "https://")):
            url = ""

        def pic(d, cls):
            src = self.media.source(d.get("file")) if isinstance(d, dict) else None
            if not src:
                return ""
            rel = self.media.copy(src, f"{folder}/link-{aid}-{cls}{src.suffix.lower()}")
            return f'<img class="{cls}" src="{esc(prefix + rel)}" alt="" loading="lazy">'

        art, icon = pic(lp.get("image"), "lc-art"), pic(lp.get("icon"), "lc-icon")
        title = esc(lp.get("title") or lp.get("original_title") or url or "Link")
        summary = f'<div class="lc-sum">{esc(lp["summary"])}</div>' if lp.get("summary") else ""
        site = lp.get("site_name")
        foot = f'<div class="lc-site">{icon}{esc(site)}</div>' if (site or icon) else ""
        body = f'{art}<div class="lc-body"><div class="lc-title">{title}</div>{summary}{foot}</div>'
        if url:
            return f'<a class="link-card" href="{esc(url)}" rel="noopener noreferrer">{body}</a>'
        return f'<div class="link-card">{body}</div>'

    def drawing_card(self, d: dict, aid, folder, prefix) -> str:
        src = self.media.source(d.get("file"))
        self.counts["drawings"] += 1
        if not src:
            self.counts["drawings_without_data"] += 1
            return '<div class="drawing">Drawing (no data in backup)</div>'
        rel = self.media.copy(src, f"{folder}/drawing-{aid}{src.suffix.lower()}")
        return ('<div class="drawing">Drawing \u2013 this format can\u2019t be displayed. '
                f'<a href="{esc(prefix + rel)}" download>Raw file</a></div>')

    def file_embed(self, src: Path, typ, aid, folder, prefix) -> str:
        rel = self.media.copy(src, f"{folder}/{typ or 'file'}-{aid}{src.suffix.lower()}")
        u = esc(prefix + rel)
        ext = src.suffix.lower()
        self.counts["other_media"] += 1
        if ext in VIDEO_EXT:
            return f'<video class="av" controls preload="metadata" src="{u}"></video>'
        if ext in AUDIO_EXT:
            return f'<audio class="av" controls preload="none" src="{u}"></audio>'
        return f'<div class="drawing"><a href="{u}" download>Attachment ({esc(typ or "file")})</a></div>'

    def render_entry(self, e: dict, when: datetime | None, folder: str, prefix: str) -> str:
        pk = e.get("Z_PK")
        title = ""
        if e.get("ZSHOWTITLE") in (1, True, None):
            title = plain_text(self.read_rtf(e.get("ZTITLE")))
        body = render_body(self.read_rtf(e.get("ZTEXT")), self.parser)
        grid, extras, places = self.build_media(e, folder, prefix)
        prompt = e.get("ZREFLECTIONPROMPT") or e.get("ZPROMPT")
        prompt_html = f'<p class="prompt">{esc(prompt)}</p>' if isinstance(prompt, str) and prompt else ""
        flag = ""
        if e.get("ZFLAGGED") in (1, True):
            flag = ('<span class="flag" title="Bookmarked"><svg viewBox="0 0 12 16" width="12" height="16" '
                    'aria-hidden="true"><path d="M1 1h10v14l-5-3.5L1 15z" fill="currentColor"/></svg>'
                    '<span class="sr">Bookmarked</span></span>')
        if when:
            date_txt = f"{DAYS[when.weekday()]}, {when.day} {MONTHS[when.month - 1]} {when.year}"
            tm = (f'<time datetime="{esc(when.isoformat(timespec="seconds"))}" '
                  f'title="{when:%H:%M}">{date_txt}</time>')
        else:
            tm = "<span>Undated</span>"
        head = f'<header class="entry-date">{tm}{flag}</header>'
        h = f'<h2 class="entry-title" dir="auto">{esc(title)}</h2>' if title else ""
        loc = f'<p class="place">{esc(", ".join(places))}</p>' if places else ""
        text = [h, prompt_html, f'<div class="entry-body">{body}</div>']
        parts = [head, grid, *text, extras] if self.a.media_position == "top" else [head, *text, grid, extras]
        self.counts["rendered"] += 1
        return f'<article class="entry" id="entry-{pk}">{"".join(parts)}{loc}</article>'

    # -- site ---------------------------------------------------------------
    def run(self) -> int:
        a = self.a
        if not self.in_dir.is_dir():
            raise ExportError(f"input directory not found: {self.in_dir}")
        jpath = self.in_dir / "merged_entries.json"
        if not jpath.is_file():
            raise ExportError(f"merged_entries.json not found in {self.in_dir}")
        try:
            data = json.loads(jpath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ExportError(f"cannot read merged_entries.json: {exc}")
        if data.get("format") != EXPECTED_FORMAT:
            self.warn(f"unexpected format {data.get('format')!r}; continuing")
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise ExportError("merged_entries.json has no 'entries' list")
        self._prepare_output()
        self.media = MediaStore(self.in_dir, self.out, a, self.warn)
        if not self.media.pil:
            self.warn("Pillow not installed: photos are copied unresized and HEIC may not display")

        buckets: dict[tuple, list[Card]] = defaultdict(list)
        for e in entries:
            if not a.include_deleted and (
                    e.get("ZISFULLYREMOVED") in (1, True) or e.get("ZRECENTLYDELETED") in (1, True)
                    or e.get("ZDELETEDONDATE") is not None
                    or e.get("ZRECENTLYDELETEDENTRYDATE") is not None):
                self.counts["skipped_deleted"] += 1
                continue
            if not a.include_drafts and e.get("ZISDRAFT") in (1, True):
                self.counts["skipped_drafts"] += 1
                continue
            when = (parse_dt(e, "entry_date_utc", "ZENTRYDATE")
                    or parse_dt(e, "created_date_utc", "ZCREATEDDATE"))
            if when is None:
                key, local = ("undated", 0), None
                self.counts["undated"] += 1
            else:
                local = to_local(when, self.tz)
                key = (local.year, local.month)
            folder = f"media/{key[0]}/{key[1]:02d}/{e.get('Z_PK')}" if local else f"media/undated/{e.get('Z_PK')}"
            prefix = "../" if local else ""
            buckets[key].append(Card(e.get("Z_PK"), local or datetime.min, self.render_entry(e, local, folder, prefix)))
        self.counts["entries_in_file"] = len(entries)

        keys = sorted(k for k in buckets if k[0] != "undated")
        if ("undated", 0) in buckets:
            keys.append(("undated", 0))
        (self.out / "assets").mkdir(parents=True, exist_ok=True)
        (self.out / "assets" / "style.css").write_text(CSS, encoding="utf-8")
        site = a.title
        for idx, key in enumerate(keys):
            cards = sorted(buckets[key], key=lambda c: (c.when, c.pk), reverse=(a.order == "newest"))
            self._write_month(key, cards, keys, idx, site)
        self._write_index(keys, buckets, site)
        self._finish()
        return 3 if (self.warnings and a.strict) else 0

    @staticmethod
    def month_path(key) -> str:
        return "undated.html" if key[0] == "undated" else f"{key[0]}/{key[0]}-{key[1]:02d}.html"

    @staticmethod
    def month_label(key) -> str:
        return "Undated" if key[0] == "undated" else f"{MONTHS[key[1] - 1]} {key[0]}"

    def _write_month(self, key, cards, keys, idx, site):
        undated = key[0] == "undated"
        prefix = "" if undated else "../"
        here = Path(self.month_path(key)).name

        def rel(k):
            p = self.month_path(k)
            return p if undated else (Path(p).name if p.startswith(f"{key[0]}/") else "../" + p)

        prev_k = keys[idx - 1] if idx > 0 else None
        next_k = keys[idx + 1] if idx + 1 < len(keys) else None
        older, newer = (prev_k, next_k)  # keys ascend chronologically

        def nav(cls):
            l = f'<a href="{esc(rel(older))}" rel="prev">\u2039 {esc(self.month_label(older))}</a>' if older else "<span></span>"
            r = f'<a href="{esc(rel(newer))}" rel="next">{esc(self.month_label(newer))} \u203a</a>' if newer else "<span></span>"
            return f'<nav class="{cls}" aria-label="Months">{l}{r}</nav>'

        label = self.month_label(key)
        bar = (f'<div class="bar"><div class="bar-in"><a href="{prefix}index.html">{esc(self.a.title)}</a></div></div>')
        body = (f'{bar}<main class="wrap"><h1>{esc(label)}</h1>'
                f'<p class="sub">{len(cards)} {"entry" if len(cards) == 1 else "entries"}</p>'
                f'{nav("pager")}{"".join(c.html for c in cards)}{nav("pager")}</main>')
        path = self.out / self.month_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(page_shell(label, prefix, body, self.a.title), encoding="utf-8")
        self.counts["pages"] += 1

    def _write_index(self, keys, buckets, site):
        years: dict[Any, list] = defaultdict(list)
        for k in keys:
            years[k[0]].append(k)
        sections = []
        for y in sorted((y for y in years if y != "undated"), reverse=True):
            tiles = "".join(
                f'<li><a href="{esc(self.month_path(k))}"><span class="m">{MONTHS[k[1] - 1]}</span>'
                f'<span class="count">{len(buckets[k])} {"entry" if len(buckets[k]) == 1 else "entries"}</span></a></li>'
                for k in sorted(years[y], reverse=True))
            sections.append(f'<section class="year"><h2>{y}</h2><ul class="months">{tiles}</ul></section>')
        if "undated" in years:
            sections.append('<section class="year"><h2>Other</h2><ul class="months"><li>'
                            f'<a href="undated.html"><span class="m">Undated</span><span class="count">'
                            f'{len(buckets[("undated", 0)])} entries</span></a></li></ul></section>')
        total = sum(len(v) for v in buckets.values())
        body = (f'<main class="wrap"><h1>{esc(self.a.title)}</h1><p class="sub">{total} entries</p>'
                f'{"".join(sections) or "<p>No entries.</p>"}</main>')
        (self.out / "index.html").write_text(page_shell(self.a.title, "", body, self.a.title), encoding="utf-8")

    # -- output dir handling ------------------------------------------------
    def _prepare_output(self):
        fo = self.final_out
        if fo == self.in_dir or fo in self.in_dir.parents or self.in_dir in fo.parents:
            raise ExportError("output directory must not contain, equal or sit inside the input directory")
        if fo.exists() and any(fo.iterdir()):
            if not self.a.replace:
                raise SystemExit(self._usage_err(f"output directory exists and is not empty: {fo} (use --replace)"))
            if fo == Path.home() or fo == Path(fo.anchor) or len(fo.parts) < 3:
                raise ExportError(f"refusing to replace {fo}")
        if self.out.exists():
            shutil.rmtree(self.out)
        self.out.mkdir(parents=True)

    @staticmethod
    def _usage_err(msg: str) -> int:
        print(f"error: {msg}", file=sys.stderr)
        return 2

    def _finish(self):
        c = dict(self.counts)
        c.update({f"media_{k}": v for k, v in self.media.stats.items()})
        c["warnings"] = len(self.warnings)
        report = {"generator": "journal_to_html.py", "timezone": self.a.timezone, "counts": c}
        (self.out / "export-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        fo = self.final_out
        if fo.exists():
            shutil.rmtree(fo)
        self.out.rename(fo)
        if not self.a.quiet:
            print(f"Wrote {c.get('pages', 0)} pages, {c.get('rendered', 0)} entries to {fo}")
            for k in sorted(c):
                if k not in ("pages", "rendered"):
                    print(f"  {k}: {c[k]}")


CSS = """\
:root{color-scheme:light dark;--bg:#f2f2f7;--bar:rgba(242,242,247,.86);--card:#fff;--text:#1c1c1e;
--muted:#6c6c70;--line:rgba(60,60,67,.18);--accent:#5856d6;--chip:rgba(120,120,128,.12)}
@media (prefers-color-scheme:dark){:root{--bg:#000;--bar:rgba(0,0,0,.82);--card:#1c1c1e;--text:#f2f2f7;
--muted:#98989f;--line:rgba(84,84,88,.6);--accent:#8e8cff;--chip:rgba(120,120,128,.24)}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);
font:17px/1.47 -apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",system-ui,"Segoe UI",Roboto,Arial,sans-serif}
a{color:var(--accent)}
a:focus-visible{outline:3px solid var(--accent);outline-offset:2px;border-radius:4px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.bar{position:sticky;top:0;z-index:5;background:var(--bar);-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);
border-bottom:1px solid var(--line)}
.bar-in{max-width:680px;margin:0 auto;padding:10px 16px;font-weight:600}
.bar a{text-decoration:none}
.wrap{max-width:680px;margin:0 auto;padding:8px 16px 72px}
h1{font-size:34px;line-height:1.15;margin:24px 0 2px;letter-spacing:-.01em}
.sub{margin:0 0 8px;color:var(--muted)}
.pager{display:flex;justify-content:space-between;gap:12px;margin:12px 0;font-size:15px}
.pager a{text-decoration:none;font-weight:600}
.entry{background:var(--card);border-radius:22px;padding:18px 20px 20px;margin:28px 0;overflow:hidden}
.entry-date{display:flex;justify-content:space-between;align-items:center;font-size:15px;font-weight:600;
color:var(--muted);margin-bottom:10px}
.flag{color:var(--accent);display:inline-flex}
.entry-title{font-size:22px;line-height:1.2;font-weight:700;margin:.15em 0 .45em;overflow-wrap:anywhere}
.entry-body p{margin:0;white-space:pre-wrap;overflow-wrap:anywhere}
.entry-body p.sp{height:1.47em}
.entry-body ul,.entry-body ol{margin:0;padding-inline-start:1.6em}
.c{color:var(--c)}
@media (prefers-color-scheme:dark){.c{color:color-mix(in srgb,var(--c) 65%,#fff)}}
.prompt{margin:0 0 .6em;color:var(--muted);font-style:italic}
.place{margin:14px 0 0;font-size:13px;color:var(--muted)}
.media{display:grid;grid-template-columns:1fr 1fr;gap:3px;margin:2px 0 14px;border-radius:14px;overflow:hidden}
.media.n1{grid-template-columns:1fr}
.media.odd .ph:first-child{grid-column:1/-1}
.ph{display:block;background:var(--chip);line-height:0}
.ph img{width:100%;height:auto;display:block}
.media:not(.n1) .ph img{aspect-ratio:1/1;object-fit:cover}
.media.odd .ph:first-child img{aspect-ratio:4/3}
.media.n1 .ph img{max-height:75vh;object-fit:contain}
.link-card{display:flex;gap:12px;align-items:center;margin:12px 0;padding:10px;border-radius:14px;
background:var(--chip);color:inherit;text-decoration:none}
.lc-art{width:72px;height:72px;border-radius:10px;object-fit:cover;flex:none}
.lc-body{min-width:0}
.lc-title{font-weight:600;overflow-wrap:anywhere}
.lc-sum,.lc-site{font-size:14px;color:var(--muted)}
.lc-site{display:flex;align-items:center;gap:6px;margin-top:2px}
.lc-icon{width:14px;height:14px;border-radius:3px}
.drawing{margin:12px 0;padding:12px 14px;border-radius:14px;background:var(--chip);color:var(--muted);font-size:15px}
.av{width:100%;margin:12px 0}
.year h2{font-size:22px;margin:28px 0 10px}
.months{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.months a{display:block;background:var(--card);border-radius:16px;padding:12px 14px;color:inherit;text-decoration:none}
.months .m{display:block;font-weight:600}
.count{color:var(--muted);font-size:13px}
@media print{body{background:#fff;color:#000}.bar,.pager{display:none}.entry{break-inside:avoid;border:1px solid #ccc}}
"""


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Build a static HTML site from journal_extractor.py output.")
    p.add_argument("--input-dir", required=True, help="folder containing merged_entries.json")
    p.add_argument("--output-dir", required=True, help="site folder to create")
    p.add_argument("--title", default="Journal", help="site title (default: Journal)")
    p.add_argument("--timezone", default="local",
                   help="IANA name such as Europe/Dublin, 'UTC' or 'local' (system zone, default); "
                        "decides which month an entry belongs to")
    p.add_argument("--order", choices=["newest", "oldest"], default="newest", help="entry order within a month")
    p.add_argument("--media-position", choices=["top", "bottom"], default="top",
                   help="place photos above or below the entry text")
    p.add_argument("--max-image-px", type=int, default=1600, help="longest edge of displayed photos, 0 = no resize")
    p.add_argument("--jpeg-quality", type=int, default=85)
    p.add_argument("--originals", choices=["copy", "none"], default="copy",
                   help="keep full-size originals next to the display copies (photos link to them)")
    p.add_argument("--include-drafts", action="store_true")
    p.add_argument("--include-deleted", action="store_true")
    p.add_argument("--drawings", choices=["hide", "show"], default="hide",
                   help="'hide' (default) omits 'drawing' assets: in the reference data they were not drawings "
                        "(e.g. coloured-text records); 'show' lists each with a link to the raw, undecoded file")
    p.add_argument("--no-locations", action="store_true", help="omit place names taken from photo metadata")
    p.add_argument("--keep-bidi", action="store_true", help="keep invisible bidi control characters")
    p.add_argument("--replace", action="store_true", help="delete an existing, non-empty output dir first")
    p.add_argument("--strict", action="store_true", help="exit 3 if any warning was raised")
    p.add_argument("--quiet", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return Builder(args).run()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
