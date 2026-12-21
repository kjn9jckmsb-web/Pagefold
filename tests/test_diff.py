import hashlib
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from pagefold.comparison import _changes, compare
from pagefold.model import Limits
from pagefold.sources import Snapshot


def sample(labels: list[str], shift: int) -> Snapshot:
    with BytesIO() as buf:
        c = Canvas(buf, pagesize=(200, 300))
        for label in labels:
            if label == "scan":
                c.rect(20 + shift, 55, 90, 95, fill=1)
            else:
                c.drawString(20 + (shift if label == "layout" else 0), 120, label)
            c.showPage()
        c.save()
        raw = buf.getvalue()
    return Snapshot(Path("比对.pdf"), raw, hashlib.sha256(raw).hexdigest())


class DiffTests(unittest.TestCase):
    def test_text_changes_not_truncated(self) -> None:
        same = "保持原格式" * 40
        edits = "".join(_changes("甲" + same + "丙", "乙" + same + "丁"))
        for piece in ("【甲】", "【乙】", "【丙】", "【丁】"):
            self.assertIn(piece, edits)

    def test_alignment_and_visual_only(self) -> None:
        old = sample(["one", "layout", "two", "removed", "anchor", "scan", "old"], 0)
        new = sample(["one", "added", "layout", "two", "anchor", "scan", "new"], 25)
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "报告.pdf"
            compare([old, new], Limits(), path, lambda p, m: None)
            with PdfReader(path) as pdf:
                text = [p.extract_text().split()[0] for p in pdf.pages]
                self.assertEqual(
                    text,
                    [
                        "未发现差异",
                        "插入页",
                        "排版或图像变化",
                        "未发现差异",
                        "删除页",
                        "未发现差异",
                        "扫描页变化",
                        "文字内容变化",
                    ],
                )
                self.assertIn("old", pdf.pages[-1].extract_text())
                self.assertIn("new", pdf.pages[-1].extract_text())
                image = pdf.pages[2].images[0].image
                assert image
                self.assertIn((237, 81, 56), image.get_flattened_data())
