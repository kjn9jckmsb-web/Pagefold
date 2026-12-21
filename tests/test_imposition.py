import hashlib
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image
from pypdf import PdfReader

from pagefold.imposition import MM, Layout, compose
from pagefold.model import Limits, UserError
from pagefold.sources import Snapshot


class LayoutTests(unittest.TestCase):
    def test_physical_positions(self) -> None:
        shots = []
        for color in ("red", "blue"):
            with BytesIO() as buf, Image.new("RGB", (856, 540), color) as im:
                im.save(buf, "PNG")
                data = buf.getvalue()
            shots.append(Snapshot(Path(color + ".png"), data, hashlib.sha256(data).hexdigest()))
        content = compose(shots, Layout(), Limits(), lambda p, m: None)
        with PdfReader(BytesIO(content)) as reader:
            page = reader.pages[0]
            self.assertAlmostEqual(float(page.mediabox.height) / MM, 297, places=3)
            ops = page.get_contents()
            assert ops is not None
            matrices = [
                list(map(float, operands))
                for operands, op in ops.operations
                if op == b"cm" and float(operands[0]) > 1
            ]
            self.assertEqual(len(matrices), 2)
            for index, matrix in enumerate(matrices):
                for pos, expected in zip(
                    (0, 3, 4, 5), (85.6, 54, 62.2, 203 - 74 * index), strict=True
                ):
                    self.assertAlmostEqual(matrix[pos] / MM, expected, places=3)

    def test_reject_overflow(self) -> None:
        for count in (0, 2, 3):
            with self.assertRaises(UserError):
                Layout(height=1200, margin=500, gap=400).slots(count)
        with self.assertRaises(UserError):
            Layout(width=True)
