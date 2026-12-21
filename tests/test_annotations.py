import hashlib
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader, PdfWriter

from pagefold.annotations import annotate
from pagefold.images import _render_document
from pagefold.marks import Mark
from pagefold.model import Limits, UserError
from pagefold.page_editor import Box
from pagefold.sources import Snapshot


class AnnotationTests(unittest.TestCase):
    def test_reopen_and_render_marks(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp, BytesIO() as data:
            writer = PdfWriter()
            page = writer.add_blank_page(200, 300)
            page.cropbox.lower_left = (10, 15)
            page.rotate(90)
            writer.write(data)
            writer.close()
            path = Path(tmp) / "原件.pdf"
            path.write_bytes(data.getvalue())
            box = Box(39, 59, 101, 101)
            for ink in (False, True):
                raw = path.read_bytes()
                source = Snapshot(path, raw, hashlib.sha256(raw).hexdigest())
                mark = (
                    Mark(0, box, "", ((40, 60), (70, 80), (100, 100)))
                    if ink
                    else Mark(0, box, "中文批注")
                )
                target = path.with_name("签名.pdf" if ink else "批注.pdf")
                annotate(source, [mark], ink, Limits(), target, lambda p, m: None)
                self.assertEqual(path.read_bytes(), raw)
                with PdfReader(target) as doc:
                    entries = doc.pages[0].annotations
                    assert entries is not None
                    self.assertEqual(len(entries), 1 + int(ink))
                    self.assertEqual(entries[0].get_object()["/Contents"], "中文批注")
                with (
                    _render_document(str(target)) as pdf,
                    closing(pdf[0]) as rendered,
                    closing(rendered.render(scale=2, draw_annots=True)) as bitmap,
                    bitmap.to_pil() as image,
                ):
                    pixel = image.getpixel((130, 120))
                    self.assertLess(pixel[0] if ink else pixel[2], 220)
                path = target
            with self.assertRaises(UserError):
                annotate(
                    source, [Mark(0, Box(1, 1, 9, 8))], False, Limits(), target, lambda p, m: None
                )
