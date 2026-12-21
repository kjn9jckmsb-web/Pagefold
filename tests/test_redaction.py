import hashlib
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from pagefold.marks import Mark
from pagefold.model import Limits, UserError
from pagefold.page_editor import Box
from pagefold.redaction import redact
from pagefold.sources import Snapshot


class RedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "原件.pdf"
        self.target = path.with_name("副本.pdf")
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        with BytesIO() as stream, Image.new("RGB", (90, 60), "red") as photo:
            c = Canvas(stream, pagesize=(300, 200))
            for _ in range(4):
                c.drawImage(ImageReader(photo), 40, 50, 90, 60)
                c.drawString(1, 2, "cropped-secret")
                c.setFont("STSong-Light", 11)
                c.drawString(43, 65, "中文隐私")
                c.setFillAlpha(0.3)
                c.drawString(43, 65, "secret")
                text = c.beginText(40, 70)
                text.setTextRenderMode(3)
                text.textLine("ocr-secret")
                c.drawText(text)
                c.showPage()
            c.save()
            stream.seek(0)
            writer = PdfWriter(clone_from=PdfReader(stream))
            for i, page in enumerate(writer.pages):
                page.rotate(i * 90)
                page.cropbox.lower_left = (20, 30)
            writer.add_metadata({"/Title": "history-secret"})
            writer.add_attachment("secret.txt", b"secret")
            xml = DecodedStreamObject()
            xml.set_data(b"<secret/>")
            writer.root_object[NameObject("/Metadata")] = writer._add_object(xml)
            writer.write(path)
            writer.close()
        update = PdfWriter(str(path), incremental=True)
        update.add_metadata({"/Title": "updated-secret"})
        with BytesIO() as data:
            update.write(data)
            raw = data.getvalue()
        update.close()
        self.assertGreater(raw.count(b"%%EOF"), 1)
        self.source = Snapshot(path, raw, hashlib.sha256(raw).hexdigest())

    def test_sanitize_all_rotations_and_streams(self) -> None:
        redact(
            self.source,
            [Mark(i, Box(39, 49, 131, 111)) for i in range(4)],
            Limits(),
            self.target,
            lambda p, m: None,
        )
        raw = self.target.read_bytes()
        self.assertNotIn(b"secret", raw)
        self.assertEqual(raw.count(b"%%EOF"), 1)
        with PdfReader(self.target) as doc:
            self.assertIsNone(doc.metadata)
            self.assertIsNone(doc.xmp_metadata)
            self.assertFalse(doc.attachments)
            for page in doc.pages:
                self.assertFalse(page.extract_text())
                image = page.images[0].image
                assert image is not None
                self.assertEqual(set(image.get_flattened_data()), {(0, 0, 0), (255, 255, 255)})

    def test_reject_outside_crop(self) -> None:
        with self.assertRaises(UserError):
            redact(
                self.source, [Mark(0, Box(1, 1, 20, 50))], Limits(), self.target, lambda p, m: None
            )

    def test_unmarked_pages_keep_visible_content_only(self) -> None:
        redact(
            self.source, [Mark(0, Box(20, 30, 150, 150))], Limits(), self.target, lambda p, m: None
        )
        with PdfReader(self.target) as doc:
            image = doc.pages[1].images[0].image
            assert image is not None
            self.assertIn((255, 0, 0), image.get_flattened_data())
            self.assertFalse(doc.pages[1].extract_text())

    def test_appended_bytes_fail_closed(self) -> None:
        changed = False

        def corrupt(percent: int, message: str) -> None:
            nonlocal changed
            if percent == 79 and not changed:
                with self.target.open("ab") as stream:
                    stream.write(b"hidden trailing content")
                changed = True

        with self.assertRaisesRegex(UserError, "安全复核"):
            redact(self.source, [Mark(0, Box(20, 30, 150, 150))], Limits(), self.target, corrupt)
        self.assertTrue(changed)
