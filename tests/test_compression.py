import hashlib
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image
from pypdf import PdfReader
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from pagefold.compression import compress
from pagefold.model import Limits, UserError
from pagefold.sources import Snapshot


class CompressionTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(folder.cleanup)
        self.target = Path(folder.name) / "压缩.pdf"

    def _run(self, lossy: bool) -> None:
        with BytesIO() as buf:
            c = Canvas(buf, pageCompression=0)
            if lossy:
                with Image.new("RGB", (2400, 1200), "teal") as image:
                    c.drawImage(ImageReader(image), 40, 100, 400, 200)
            for i in range(100):
                c.drawString(32, 380 + i * 3, "PageFold document")
            c.save()
            data = buf.getvalue()
        src = Snapshot(self.target.with_name("原件.pdf"), data, hashlib.sha256(data).hexdigest())
        note = compress(src, lossy, Limits(), self.target, lambda p, m: None)
        self.assertLess(self.target.stat().st_size, src.size)
        self.assertIn("节省", note)
        with PdfReader(self.target) as doc:
            self.assertEqual(doc.pages[0].extract_text().count("PageFold"), 100)
            if lossy:
                result = doc.pages[0].images[0].image
                assert result is not None
                self.assertEqual(result.width, 1600)
        data = self.target.read_bytes()
        source = Snapshot(self.target, data, hashlib.sha256(data).hexdigest())
        with self.assertRaisesRegex(UserError, "未减小"):
            compress(source, lossy, Limits(), self.target.with_name("再次.pdf"), lambda p, m: None)

    def test_lossless(self) -> None:
        self._run(False)

    def test_opt_in_images(self) -> None:
        self._run(True)
