"""Self-contained tests for journal_to_html.py.  Run:  python -m unittest -v test_journal_to_html
All fixtures are synthetic; no real journal data is involved."""
import json
import re
import tempfile
import unittest
from pathlib import Path

import journal_to_html as j

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None
try:
    import pillow_heif
except ImportError:
    pillow_heif = None

HDR = ("{\\rtf1\\ansi\\ansicpg1252\\cocoartf2908\n\\cocoatextscaling1\\cocoaplatform1"
       "{\\fonttbl\\f0\\fswiss\\fcharset0 Helvetica;\\f1\\fswiss\\fcharset0 Helvetica-Bold;}\n"
       "{\\colortbl;\\red255\\green255\\blue255;\\red0\\green0\\blue0;}\n"
       "{\\*\\expandedcolortbl;;\\csgray\\c0\\cname labelColor;}\n"
       "{\\*\\listtable{\\list\\listtemplateid1\\listhybrid{\\listlevel\\levelnfc23\\levelnfcn23\\leveljc0"
       "{\\*\\levelmarker \\{disc\\}}{\\leveltext\\leveltemplateid1\\'01\\uc0\\u8226 ;}{\\levelnumbers;}"
       "\\fi-360\\li720\\lin720 }{\\listname ;}\\listid1}"
       "{\\list\\listtemplateid2\\listhybrid{\\listlevel\\levelnfc0\\levelnfcn0\\leveljc0"
       "{\\leveltext\\leveltemplateid2\\'01\\'00;}{\\levelnumbers\\'01;}\\fi-360\\li720\\lin720 }"
       "{\\listname ;}\\listid2}}\n"
       "{\\*\\listoverridetable{\\listoverride\\listid1\\listoverridecount0\\ls1}"
       "{\\listoverride\\listid2\\listoverridecount0\\ls2}}\n"
       "\\pard\\tx560\\pardeftab720\\partightenfactor0\n\\f0\\fs24 \\cf2 ")

BODY_RICH = (
    HDR + "Plain \\b bold\\b0  \\i italic\\i0  \\'93quoted\\'94 caf\\'e9\\\n"
    "\\uc0\\u8237 \\u8237 Ref 1\\u8236  \\u8237 2\\u8236 \\\n"
    "Emoji \\uc0\\u-10179 \\u-8704  done\\\n"
    "See {\\field{\\*\\fldinst{HYPERLINK \"https://example.org/a?b=1&c=2\"}}{\\fldrslt the site}} and "
    "{\\field{\\*\\fldinst{HYPERLINK \"javascript:alert(1)\"}}{\\fldrslt evil}}\\\n"
    "\\\n"
    "\\pard\\pardeftab720\\li720\\fi-720\\partightenfactor0\n\\ls1\\ilvl0\\cf2 {\\listtext\\f0 \\uc0\\u8226 \\tab}One\\\n"
    "\\ls1\\ilvl0\\cf2 {\\listtext\\f0 \\uc0\\u8226 \\tab}Two\\\n"
    "\\pard\\pardeftab720\\li720\\fi-720\\partightenfactor0\n\\ls2\\ilvl0\\cf2 {\\listtext\\f0 1.\\tab}First\\\n"
    "\\ls2\\ilvl0\\cf2 {\\listtext\\f0 2.\\tab}Second}")
TITLE = HDR.replace("\\fs24", "\\fs34") + "A <b>title</b> & more}"
EVIL_TITLE = HDR + "<script>alert(1)</script>}"


def write(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode("latin-1"))


def photo_asset(aid, rel, order, place=None):
    return {"asset_id": aid, "asset_type": "photo", "asset_row": {"ZASSETTYPE": "photo"},
            "decoded_metadata": {"placeName": place} if place else {},
            "media": {"status": "extracted", "file": rel}, "attachment_order": order}


def make_fixture(root: Path):
    ex = root / "extract"
    write(ex / "entry_text/entry-1.rtf", BODY_RICH)
    write(ex / "entry_titles/entry-1.rtf", TITLE)
    write(ex / "entry_text/entry-7.rtf", HDR.replace("\\red0\\green0\\blue0;}", "\\red0\\green0\\blue0;\\red226\\green36\\blue0;}") + "Body \\cf3 seven\\cf2 }")
    for pk in (2, 3, 4, 5, 6):
        write(ex / f"entry_text/entry-{pk}.rtf", HDR + f"Body {pk}}}")
    write(ex / "entry_titles/entry-6.rtf", EVIL_TITLE)
    heic_ok = Image is not None and pillow_heif is not None
    if Image:
        big = Image.new("RGB", (3000, 2000), (200, 80, 40))
        (ex / "media/photos").mkdir(parents=True)
        big.save(ex / "media/photos/a.jpg")
        Image.new("RGBA", (40, 30), (0, 0, 255, 128)).save(ex / "media/photos/b.png")
        Image.new("RGB", (80, 60), (0, 128, 0)).save(ex / "media/photos/c.jpg")
        if heic_ok:
            pillow_heif.from_pillow(Image.new("RGB", (400, 300), (10, 200, 200))).save(ex / "media/photos/h.heic")
            (ex / "media/photos/fake.jpeg").write_bytes((ex / "media/photos/h.heic").read_bytes())  # HEIC bytes, .jpeg name
        (ex / "media/link_previews").mkdir(parents=True)
        Image.new("RGB", (64, 64), (90, 90, 200)).save(ex / "media/link_previews/art.jpg")
        Image.new("RGB", (16, 16), (1, 1, 1)).save(ex / "media/link_previews/icon.png")
    write(ex / "media/drawings/d.drawingdata", b"\x00\x01binary")
    link = {"asset_id": 20, "asset_type": "link", "asset_row": {"ZASSETTYPE": "link"},
            "link_preview": {"status": "decoded", "url": "https://music.example/song",
                             "title": "Song", "summary": "Artist", "site_name": "Music",
                             "image": {"status": "extracted", "file": "media/link_previews/art.jpg"},
                             "icon": {"status": "extracted", "file": "media/link_previews/icon.png"}}}
    drawing = {"asset_id": 21, "asset_type": "drawing", "drawing": {"status": "extracted",
               "file": "media/drawings/d.drawingdata"}}
    streak = {"asset_id": 22, "asset_type": "streakEvent", "asset_row": {"ZASSETTYPE": "streakEvent"}}
    first_photo = "media/photos/h.heic" if heic_ok else "media/photos/c.jpg"
    entries = [
        {"Z_PK": 1, "ZFLAGGED": 1, "ZSHOWTITLE": 1, "entry_date_utc": "2024-11-30T23:30:00.123456+00:00",
         "ZTEXT": {"_file": "entry_text/entry-1.rtf"}, "ZTITLE": {"_file": "entry_titles/entry-1.rtf"},
         "assets": [photo_asset(10, first_photo, 0, "Test Place"), link, drawing, streak]},
        {"Z_PK": 2, "ZISFULLYREMOVED": 1, "entry_date_utc": "2024-12-05T10:00:00+00:00",
         "ZTEXT": {"_file": "entry_text/entry-2.rtf"}, "assets": []},
        {"Z_PK": 3, "entry_date_utc": "2023-01-15T10:00:00+00:00",
         "ZTEXT": {"_file": "entry_text/entry-3.rtf"},
         "assets": [photo_asset(40, "media/photos/fake.jpeg", 0)] if heic_ok else []},
        {"Z_PK": 4, "ZISDRAFT": 1, "entry_date_utc": "2023-01-16T10:00:00+00:00",
         "ZTEXT": {"_file": "entry_text/entry-4.rtf"}, "assets": []},
        {"Z_PK": 5, "ZTEXT": {"_file": "entry_text/entry-5.rtf"}, "assets": []},
        {"Z_PK": 6, "ZSHOWTITLE": 1, "entry_date_utc": "2023-01-20T10:00:00+00:00",
         "ZTEXT": {"_file": "entry_text/entry-6.rtf"}, "ZTITLE": {"_file": "entry_titles/entry-6.rtf"},
         "assets": [photo_asset(30, "media/photos/a.jpg", 0), photo_asset(31, "media/photos/b.png", 1),
                    photo_asset(32, "media/photos/c.jpg", 2),
                    photo_asset(33, "../extract-outside.jpg", 3)]},
        {"Z_PK": 7, "entry_date_utc": "2023-01-22T10:00:00+00:00", "ZTEXT": {"_file": "entry_text/entry-7.rtf"},
         "assets": [dict(drawing, asset_id=50)]},
    ]
    (ex / "merged_entries.json").write_text(json.dumps(
        {"format": j.EXPECTED_FORMAT, "entry_count": len(entries), "entries": entries}))
    return ex, heic_ok


class RtfTests(unittest.TestCase):
    def parse(self, rtf):
        p = j.RtfParser()
        paras = p.parse(rtf.encode("latin-1"))
        return p, paras

    def test_formatting_and_escapes(self):
        p, paras = self.parse(BODY_RICH)
        html_ = j.render_body(paras, p)
        self.assertIn("<strong>bold</strong>", html_)
        self.assertIn("<em>italic</em>", html_)
        self.assertIn("\u201cquoted\u201d caf\u00e9", html_)
        self.assertIn("\U0001F600", html_)
        self.assertNotIn("\u202d", html_)
        self.assertIn("Ref 1 2", html_)
        self.assertIn('<a href="https://example.org/a?b=1&amp;c=2" rel="noopener noreferrer">the site</a>', html_)
        self.assertNotIn("javascript", html_)
        self.assertIn("evil", html_)
        self.assertIn("<ul><li", html_)
        self.assertIn('<ol type="1"><li', html_)
        self.assertNotIn("\u2022", html_)  # list marker text is generated, not copied

    def test_plain_urls_become_links(self):
        rtf = HDR + ("Go to https://example.com/a_(b)?x=1&y=2. Also (http://example.org/p), "
                     "\\b https://bold.example/\\b0 \\\n" "and not http:// alone or ftp://x.y}")
        p = j.RtfParser()
        h = j.render_body(p.parse(rtf.encode("latin-1")), p)
        self.assertIn('<a href="https://example.com/a_(b)?x=1&amp;y=2" rel="noopener noreferrer">'
                      'https://example.com/a_(b)?x=1&amp;y=2</a>.', h)
        self.assertIn('(<a href="http://example.org/p" rel="noopener noreferrer">http://example.org/p</a>),', h)
        self.assertIn('<a href="https://bold.example/" rel="noopener noreferrer"><strong>https://bold.example/</strong></a>', h)
        self.assertNotIn('href="http://"', h)
        self.assertNotIn("ftp", h.split("href")[-1].split(">")[0])
        self.assertEqual(h.count("<a "), 3)

    def test_text_colour(self):
        rtf = HDR.replace("\\red0\\green0\\blue0;}", "\\red0\\green0\\blue0;\\red226\\green36\\blue0;}") \
            + "black \\cf3 red\\cf2  black \\cf1 white \\cf9 unknown}"
        p = j.RtfParser()
        h = j.render_body(p.parse(rtf.encode("latin-1")), p)
        self.assertIn('<span class="c" style="--c:#e22400">red</span>', h)
        self.assertEqual(h.count("<span"), 1)  # black, white and unknown indexes stay default

    def test_keep_bidi(self):
        p = j.RtfParser(strip_bidi=False)
        paras = p.parse(BODY_RICH.encode("latin-1"))
        self.assertIn("\u202d", j.render_body(paras, p))

    def test_title_plain(self):
        _, paras = self.parse(TITLE)
        self.assertEqual(j.plain_text(paras), "A <b>title</b> & more")

    def test_bare_backslash_at_eof(self):
        self.assertEqual(j.RtfParser().parse(b"{\\rtf1 abc\\"), [j.Para([j.Run("abc")])])


@unittest.skipUnless(Image, "Pillow required")
class SiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ex, self.heic = make_fixture(self.root)
        self.site = self.root / "site"

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, *extra, quiet=True):
        args = ["--input-dir", str(self.ex), "--output-dir", str(self.site), *extra]
        return j.main(args + (["--quiet"] if quiet else []))

    def test_layout_and_filtering(self):
        self.assertEqual(self.build("--timezone", "UTC"), 0)
        names = {str(p.relative_to(self.site)) for p in self.site.rglob("*.html")}
        self.assertEqual(names, {"index.html", "undated.html", "2024/2024-11.html", "2023/2023-01.html"})
        jan = (self.site / "2023/2023-01.html").read_text()
        self.assertEqual(jan.count('<article class="entry"'), 3)  # 3, 6 and 7; draft 4 skipped
        self.assertIn('id="entry-3"', jan)
        self.assertNotIn('id="entry-4"', jan)
        self.assertNotIn('id="entry-2"', (self.site / "2024/2024-11.html").read_text())

    def test_timezone_decides_month(self):
        self.assertEqual(self.build("--timezone", "Pacific/Auckland"), 0)
        self.assertTrue((self.site / "2024/2024-12.html").exists())
        self.assertFalse((self.site / "2024/2024-11.html").exists())

    def test_content_and_safety(self):
        self.assertEqual(self.build("--timezone", "UTC"), 0)
        nov = (self.site / "2024/2024-11.html").read_text()
        jan = (self.site / "2023/2023-01.html").read_text()
        for page in (nov, jan):
            self.assertNotIn("<script", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", jan)
        self.assertIn('class="flag"', nov)
        self.assertIn("Saturday, 30 November 2024", nov)
        self.assertIn("Test Place", nov)
        self.assertIn('href="https://music.example/song"', nov)
        self.assertIn("lc-art", nov)
        self.assertNotIn("Drawing", nov)  # drawing assets are hidden by default
        self.assertIn('class="media odd"', jan)
        self.assertNotIn("outside", jan)  # path traversal asset ignored
        self.assertNotIn("streak", nov.lower())
        self.assertNotIn("src=\"http", nov + jan)

    def test_drawings_option(self):
        self.assertEqual(self.build("--timezone", "UTC"), 0)
        pages = lambda: (self.site / "2024/2024-11.html").read_text() + (self.site / "2023/2023-01.html").read_text()
        self.assertNotIn("Drawing", pages())  # hidden by default, raw files not copied
        self.assertFalse(list(self.site.rglob("*.drawingdata")))
        rep = json.loads((self.site / "export-report.json").read_text())
        self.assertEqual(rep["counts"]["drawings_hidden"], 2)
        self.assertIn("--c:#e22400", (self.site / "2023/2023-01.html").read_text())  # colour comes from the RTF
        self.assertEqual(self.build("--timezone", "UTC", "--replace", "--drawings", "show"), 0)
        self.assertEqual(pages().count("Drawing"), 2)
        self.assertEqual(len(list(self.site.rglob("*.drawingdata"))), 2)

    def test_media_layout_and_conversion(self):
        self.assertEqual(self.build("--timezone", "UTC", "--max-image-px", "800"), 0)
        m = self.site / "media/2023/01/6"
        with Image.open(m / "photo-1.jpg") as big:
            self.assertEqual(max(big.size), 800)
        self.assertTrue((m / "photo-1-original.jpg").exists())
        self.assertTrue((m / "photo-2-original.png").exists())  # small web-safe image is used as-is
        if self.heic:
            self.assertTrue((self.site / "media/2024/11/1/photo-1.jpg").exists())
            self.assertTrue((self.site / "media/2024/11/1/photo-1-original.heic").exists())
        self.assertEqual(self.build("--timezone", "UTC", "--replace", "--originals", "none"), 0)
        self.assertFalse(list(self.site.rglob("*-original*")))

    @unittest.skipUnless(pillow_heif, "pillow-heif required")
    def test_mislabelled_jpeg_is_converted(self):
        self.assertEqual(self.build("--timezone", "UTC"), 0)
        d = self.site / "media/2023/01/3"
        self.assertEqual((d / "photo-1.jpg").read_bytes()[:3], b"\xff\xd8\xff")
        self.assertTrue((d / "photo-1-original.heic").exists())
        self.assertFalse(list(d.glob("*.jpeg")))

    def test_links_resolve(self):
        self.assertEqual(self.build("--timezone", "UTC"), 0)
        for page in self.site.rglob("*.html"):
            for ref in re.findall(r'(?:src|href)="([^"#]+)"', page.read_text()):
                if ref.startswith(("http", "mailto")):
                    continue
                self.assertTrue((page.parent / ref).resolve().exists(), f"{page.name}: {ref}")

    def test_output_guard_and_idempotence(self):
        self.assertEqual(self.build("--timezone", "UTC"), 0)
        first = {p.name: p.read_bytes() for p in self.site.rglob("*.html")}
        self.assertEqual(self.build("--timezone", "UTC"), 2)  # exists, no --replace
        self.assertEqual(self.build("--timezone", "UTC", "--replace"), 0)
        self.assertEqual(first, {p.name: p.read_bytes() for p in self.site.rglob("*.html")})
        self.assertEqual(j.main(["--input-dir", str(self.ex), "--output-dir", str(self.ex / "out")]), 1)

    def test_report_has_no_content(self):
        self.assertEqual(self.build("--timezone", "UTC"), 0)
        rep = json.loads((self.site / "export-report.json").read_text())
        self.assertEqual(rep["counts"]["skipped_deleted"], 1)
        self.assertEqual(rep["counts"]["skipped_drafts"], 1)
        self.assertEqual(rep["counts"]["undated"], 1)
        self.assertNotIn("title", json.dumps(rep).lower().replace("timezone", ""))

    def test_strict_exit_code(self):
        self.assertEqual(self.build("--timezone", "UTC", "--strict"), 3)  # missing traversal asset warns


if __name__ == "__main__":
    unittest.main()
