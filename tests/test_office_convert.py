import hashlib
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook

from pagefold.model import Limits, UserError
from pagefold.office_convert import convert, extract_rows
from pagefold.office_plan import FORMATS
from pagefold.sources import Snapshot


def snapshot(path: Path) -> Snapshot:
    data = path.read_bytes()
    return Snapshot(path, data, hashlib.sha256(data).hexdigest())


class ConvertTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.md = self.root / "原稿.md"
        self.md.write_text("# Summary\nPageFold 2026\n中文办公\n=2+2\t普通文字\n", encoding="utf-8")

    def test_directions(self) -> None:
        for ext in FORMATS:
            if ext != "md":
                convert(
                    snapshot(self.md), Limits(), self.md.with_suffix("." + ext), lambda p, m: None
                )
        for ext in FORMATS:
            for dest in FORMATS:
                if ext == dest:
                    continue
                with self.subTest(ext=ext, target=dest):
                    target = self.root / ("输出." + dest)
                    convert(
                        snapshot(self.md.with_suffix("." + ext)),
                        Limits(),
                        target,
                        lambda p, m: None,
                    )
                    text = "\n".join(extract_rows(snapshot(target), Limits(), lambda p, m: None))
                    self.assertIn("PageFold", text)
                    self.assertIn("中文办公", text)
                    target.unlink()
        with closing(load_workbook(self.md.with_suffix(".xlsx"), read_only=True)) as wb:
            self.assertEqual(wb.active["A4"].data_type, "s")
            self.assertEqual(wb.active["B4"].value, "普通文字")

    def test_unsafe_packages(self) -> None:
        path = self.root / "输入.docx"
        for name, xml in (
            ("word/vbaProject.bin", "X"),
            ("_rels/.rels", '<R><r TargetMode="External" Target="https://example.org"/></R>'),
            ("content.xml", '<!DOCTYPE x [<!ENTITY a "v">]><x>&a;</x>'),
        ):
            with ZipFile(path, "w") as z:
                z.writestr(name, xml)
            with self.assertRaises(UserError):
                extract_rows(snapshot(path), Limits(), lambda p, m: None)
