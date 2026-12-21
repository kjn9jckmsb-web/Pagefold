import hashlib
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Limits, UserError
from pagefold.office_plan import Plan
from pagefold.paper import font
from pagefold.printing import impose_pages, sheets
from pagefold.recognition import engine, ocr
from pagefold.scans import angle, preview, scan
from pagefold.sources import Snapshot


def quiet(percent: int, message: str) -> None:
    if not 0 <= percent < 100:
        raise AssertionError(message)


def sample(path: Path, count: int = 1) -> Snapshot:
    with BytesIO() as buf:
        c = Canvas(buf, pagesize=(500, 270))
        for n in range(count):
            c.setFont("Helvetica-Bold", 25)
            c.drawString(30, 140, f"INVOICE {2026 + n}")
            c.drawString(285, 140, "PAID")
            c.showPage()
        c.save()
        raw = buf.getvalue()
    return Snapshot(path, raw, hashlib.sha256(raw).hexdigest())


class PaperTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = sample(self.root / "原件.pdf")
        self.target = self.root / "副本.pdf"

    def test_scan_then_ocr(self) -> None:
        scan(self.source, Plan(split=50), Limits(), self.target, quiet)
        raw = self.target.read_bytes()
        src = Snapshot(self.target, raw, hashlib.sha256(raw).hexdigest())
        records = self.root / "ocr.json"
        output = self.root / "ocr.pdf"
        ocr(src, Plan(language="eng"), Limits(), output, records, quiet)
        rows = json.loads(records.read_text("utf-8"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["source_sha256"], src.digest)
        for i, row in enumerate(rows):
            self.assertEqual(row["page"], i + 1)
            for word in row["words"]:
                self.assertTrue(0 <= word["confidence"] <= 100)
                self.assertTrue(
                    0
                    <= word["original"]["left"]
                    < word["original"]["right"]
                    <= row["visible"]["right"]
                )
        with PdfReader(output) as pdf:
            self.assertIn("INVOICE", pdf.pages[0].extract_text())
            self.assertIn("PAID", pdf.pages[1].extract_text())

    def test_language_absent(self) -> None:
        with (
            patch("pagefold.recognition.DATA", self.root),
            self.assertRaisesRegex(UserError, "语言包"),
            engine("eng"),
        ):
            self.fail()

    def test_simplified_chinese_layer(self) -> None:
        path = self.root / "中文.pdf"
        pdf = Canvas(str(path), pagesize=(500, 300))
        pdf.setFont(font(), 30)
        pdf.drawString(50, 180, "中文文字识别测试")
        pdf.drawString(50, 100, "合同编号 2026")
        pdf.save()
        raw = path.read_bytes()
        src = Snapshot(path, raw, hashlib.sha256(raw).hexdigest())
        ocr(src, Plan(language="chi_sim"), Limits(), self.target, None, quiet)
        with PdfReader(self.target) as result:
            text = "".join(result.pages[0].extract_text().split())
            self.assertIn("文字识别", text)
            self.assertIn("合同编号2026", text)

    def test_correct_tilt_and_show_split_line(self) -> None:
        with Image.new("RGB", (800, 600), "#cccccc") as image:
            draw = ImageDraw.Draw(image)
            for j in range(12):
                draw.rectangle((60, 70 + j * 30, 640, 78 + j * 30), fill="black")
            with image.rotate(4, fillcolor="white") as rotated:
                self.assertAlmostEqual(angle(rotated), -4, delta=0.5)
            with preview(image, Plan(split=40, straighten=False), Limits()) as pair:
                self.assertEqual(pair.getpixel((1132, 100)), (239, 87, 61))
                pixel = pair.getpixel((820, 10))
                assert isinstance(pixel, tuple)
                self.assertGreater(pixel[0], 230)

    def test_booklet_and_duplex(self) -> None:
        booklet = Plan(mode="booklet")
        self.assertEqual(sheets(5, booklet), [(None, 0), (1, None), (None, 2), (3, 4)])
        self.assertEqual(sheets(3, Plan(mode="duplex", nup=4)), [[0, 1, 2, None], [None] * 4])
        impose_pages(sample(self.source.path, 4), booklet, Limits(), self.target, quiet)
        with PdfReader(self.target) as doc:
            self.assertEqual(len(doc.pages), 2)
            self.assertAlmostEqual(float(doc.pages[0].mediabox.width) * 25.4 / 72, 297, places=3)
            text = doc.pages[0].extract_text()
            self.assertLess(text.index("2029"), text.index("2026"))
