import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, RectangleObject
from reportlab.pdfgen.canvas import Canvas

from pagefold.engine import execute
from pagefold.images import pdf_preview
from pagefold.model import Job, Limits, Options, Tool, UserError
from pagefold.sources import Output


def record(_percent: int, _message: str) -> None:
    """不触发取消，直接验证落盘结果。"""


def make_pdf(path: Path, pages: list[str]) -> Path:
    canvas = Canvas(str(path), pagesize=(320, 480))
    for text in pages:
        if text:
            canvas.drawString(30, 420, text)
        canvas.showPage()
    canvas.save()
    return path


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / "输出"
        self.target.mkdir()
        self.source = make_pdf(self.root / "测试.pdf", ["One", "Two", "Three"])

    def job(self, tool: Tool, paths: list[Path] | None = None, **options: object) -> Job:
        files = paths or [self.source]
        return Job(
            tool,
            files,
            [hashlib.sha256(path.read_bytes()).hexdigest() for path in files],
            self.target,
            Options.parse(tool, options),
        )

    def files(self, job: Job) -> list[Path]:
        result = execute(job, Limits(), record)
        directory = Path(str(result["directory"]))
        self.assertEqual(directory.parent, self.target)
        items = sorted(directory.iterdir())
        self.assertEqual(result["count"], len(items))
        return items

    def test_preflight_preview_and_source_replacement(self) -> None:
        job = self.job(Tool.TEXT)
        event = execute(Job(Tool.TEXT, job.paths, [], None, Options()), Limits(), record)
        rows = event["sources"]
        assert isinstance(rows, list)
        self.assertEqual(rows[0]["pages"], 3)
        self.assertEqual(rows[0]["digest"], job.digests[0])
        self.assertTrue(rows[0]["thumbnail"].startswith("iVBOR"))
        self.source.write_bytes(b"new")
        with self.assertRaisesRegex(UserError, "变化"):
            self.files(job)
        self.assertFalse(list(self.target.iterdir()))

    def test_merge_order_and_no_overwrite(self) -> None:
        second = make_pdf(self.root / "b.pdf", ["First"])
        job = self.job(Tool.MERGE, [second, self.source])
        original = self.source.read_bytes()
        first = self.files(job)[0]
        another = self.files(job)[0]
        self.assertNotEqual(first.parent, another.parent)
        self.assertEqual(original, self.source.read_bytes())
        with PdfReader(first) as reader:
            self.assertEqual(
                [page.extract_text().strip() for page in reader.pages],
                ["First", "One", "Two", "Three"],
            )

    def test_split_ranges_and_intervals(self) -> None:
        files = self.files(self.job(Tool.SPLIT, pages="3,1-2"))
        with PdfReader(files[0]) as one, PdfReader(files[1]) as two:
            self.assertIn("Three", one.pages[0].extract_text())
            self.assertEqual(len(two.pages), 2)
        self.assertEqual(len(self.files(self.job(Tool.SPLIT, every=2))), 2)

    def test_text_with_image_only_page(self) -> None:
        path = make_pdf(self.root / "mixed.pdf", ["One", "", "Three"])
        target = self.files(self.job(Tool.TEXT, [path], pages="2-3"))[0]
        content = target.read_text(encoding="utf-8-sig")
        self.assertIn("未检测到", content)
        self.assertIn("Three", content)
        self.assertNotIn("One", content)
        with self.assertRaisesRegex(UserError, "OCR"):
            self.files(self.job(Tool.TEXT, [path], pages="2"))
        self.assertEqual(len(list(self.target.iterdir())), 1)

    def test_chinese_watermark_rotated_cropped_page(self) -> None:
        path = self.root / "rot.pdf"
        writer = PdfWriter()
        with PdfReader(self.source) as reader:
            writer.append(reader)
            writer.pages[0].rotate(90)
            writer.pages[0].cropbox.lower_left = (20, 30)
            writer.write(path)
        output = self.files(self.job(Tool.STAMP, [path], text="项目资料", pages="1"))[0]
        with PdfReader(output) as reader:
            self.assertGreaterEqual(reader.pdf_header, "%PDF-1.4")
            self.assertIn("项目资料", reader.pages[0].extract_text())
            self.assertIn("One", reader.pages[0].extract_text())
            self.assertNotIn("项目资料", reader.pages[1].extract_text())
            self.assertEqual(len(reader.pages), 3)

    def test_watermark_round_trip_and_page_selection(self) -> None:
        marked = self.files(self.job(Tool.STAMP, text="内部资料"))[0]
        before = marked.read_bytes()
        removed = self.files(self.job(Tool.UNSTAMP, [marked], pages="2"))[0]
        self.assertEqual(before, marked.read_bytes())
        with PdfReader(removed) as reader:
            self.assertEqual(len(reader.pages), 3)
            self.assertIn("内部资料", reader.pages[0].extract_text())
            self.assertEqual(reader.pages[1].extract_text().strip(), "Two")
            self.assertIn("内部资料", reader.pages[2].extract_text())
        self.assertEqual(pdf_preview(str(self.source), 1), pdf_preview(str(removed), 1))
        self.assertEqual(pdf_preview(str(marked), 0), pdf_preview(str(removed), 0))

    def test_legacy_unmarked_overlay(self) -> None:
        path = self.root / "legacy.pdf"
        canvas = Canvas(str(path), pagesize=(320, 480))
        canvas.drawString(40, 320, "Keep me")
        canvas.addLiteral(
            "q 1 0 0 1 0 0 cm 0 0 320 480 re W n 1 0 0 1 0 0 cm "
            "BT /F1 12 Tf 14.4 TL ET 1 0 0 1 160 240 cm 0.68 0.13 0.09 rg "
            "BT 1 0 0 1 -40 -6.8 Tm /F1 20 Tf 24 TL (Legacy) Tj T* ET Q"
        )
        canvas.save()
        result = self.files(self.job(Tool.UNSTAMP, [path]))[0]
        with PdfReader(result) as reader:
            self.assertEqual(reader.pages[0].extract_text().strip(), "Keep me")

    def test_exact_chinese_and_multiple_overlays(self) -> None:
        first = self.files(self.job(Tool.STAMP, text="内部资料", pages="2"))[0]
        second = self.files(self.job(Tool.STAMP, [first], text="试阅", pages="2"))[0]
        one = self.files(self.job(Tool.UNSTAMP, [second], text="内部资料"))[0]
        with PdfReader(one) as reader:
            self.assertIn("试阅", reader.pages[1].extract_text())
            self.assertNotIn("内部资料", reader.pages[1].extract_text())
        both = self.files(self.job(Tool.UNSTAMP, [second]))[0]
        with PdfReader(both) as reader:
            self.assertEqual(reader.pages[1].extract_text().strip(), "Two")
        self.assertEqual(pdf_preview(str(self.source), 1), pdf_preview(str(both), 1))

    def test_explicit_text_is_not_substring_search(self) -> None:
        path = self.root / "words.pdf"
        canvas = Canvas(str(path))
        canvas.drawString(20, 450, "DRAFT 2026")
        canvas.drawString(20, 340, "DRAFT")
        canvas.addLiteral("BT /F1 12 Tf 30 90 Td [(DR) 0 (AFT)] TJ ET")
        canvas.drawString(60, 90, "Appendix")
        canvas.save()
        with self.assertRaises(UserError):
            self.files(self.job(Tool.UNSTAMP, [path]))
        result = self.files(self.job(Tool.UNSTAMP, [path], text="DRAFT"))[0]
        with PdfReader(result) as reader:
            body = reader.pages[0].extract_text()
            self.assertEqual(body.count("DRAFT"), 1)
            self.assertIn("DRAFT 2026", body)
            self.assertIn("Appendix", body)

    def test_annotation_preserves_link(self) -> None:
        path = self.root / "annotation.pdf"
        writer = PdfWriter(clone_from=self.source)
        for kind in ("/Watermark", "/Link"):
            writer.add_annotation(
                0,
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject(kind),
                        NameObject("/Rect"): RectangleObject((20, 20, 100, 70)),
                    }
                ),
            )
        writer.write(path)
        result = self.files(self.job(Tool.UNSTAMP, [path]))[0]
        with PdfReader(result) as reader:
            subtypes = [a.get_object()["/Subtype"] for a in reader.pages[0].annotations or []]
            self.assertEqual(subtypes, ["/Link"])
            self.assertIn("One", reader.pages[0].extract_text())

    def test_preserves_image_and_ordinary_artifact(self) -> None:
        path = self.root / "image.pdf"
        canvas = Canvas(str(path), pagesize=(300, 300))
        canvas.addLiteral("/Artifact << /Subtype /Header >> BDC")
        canvas.drawString(10, 270, "Keep the header")
        canvas.addLiteral("EMC")
        with Image.new("RGB", (45, 50), "orange") as image:
            canvas.drawInlineImage(image, 40, 50)
        canvas.showPage()
        canvas.save()
        stamped = self.files(self.job(Tool.STAMP, [path], text="样本"))[0]
        final = self.files(self.job(Tool.UNSTAMP, [stamped]))[0]
        self.assertEqual(pdf_preview(str(path), 0), pdf_preview(str(final), 0))
        with PdfReader(final) as reader:
            self.assertIn("Keep the header", reader.pages[0].extract_text())

    def test_shared_page_contents_are_not_destroyed(self) -> None:
        stamped = self.files(self.job(Tool.STAMP, text="Watermark"))[0]
        path = self.root / "shared.pdf"
        writer = PdfWriter(clone_from=stamped)
        writer.pages[1][NameObject("/Contents")] = writer.pages[0]["/Contents"]
        writer.write(path)
        final = self.files(self.job(Tool.UNSTAMP, [path], pages="1"))[0]
        with PdfReader(final) as reader:
            self.assertEqual(reader.pages[0].extract_text().strip(), "One")
            self.assertIn("Watermark", reader.pages[1].extract_text())
            self.assertIn("One", reader.pages[1].extract_text())

    def test_malformed_marker_never_publishes(self) -> None:
        path = self.root / "broken.pdf"
        canvas = Canvas(str(path))
        canvas.addLiteral("/Artifact << /Subtype /Watermark >> BDC")
        canvas.drawString(45, 300, "Do not remove")
        canvas.save()
        with self.assertRaisesRegex(UserError, "边界"):
            self.files(self.job(Tool.UNSTAMP, [path]))
        self.assertFalse(list(self.target.iterdir()))

    def test_no_match_no_copy(self) -> None:
        for options in ({}, {"text": "nonexistent"}):
            with self.subTest(options=options), self.assertRaises(UserError):
                self.files(self.job(Tool.UNSTAMP, None, **options))
        self.assertFalse(list(self.target.iterdir()))
        with self.assertRaises(UserError):
            self.job(Tool.UNSTAMP, text="   ")

    def test_render_both_formats(self) -> None:
        for fmt in ("PNG", "JPEG"):
            with self.subTest(fmt=fmt):
                files = self.files(self.job(Tool.RENDER, pages="3,1", format=fmt, dpi=72))
                self.assertEqual(len(files), 2)
                self.assertIn("第3页", files[0].stem)
                with Image.open(files[0]) as image:
                    self.assertEqual(image.size, (320, 480))
                    self.assertEqual(image.format, fmt)

    def test_transparent_and_oriented_images(self) -> None:
        first, second = self.root / "a.png", self.root / "b.jpg"
        with Image.new("RGBA", (30, 60), (0, 0, 0, 0)) as rgba:
            rgba.save(first)
        exif = Image.Exif()
        exif[274] = 6
        with Image.new("RGB", (60, 30), "red") as rgb:
            rgb.save(second, exif=exif)
        target = self.files(self.job(Tool.COMPOSE, [first, second], paper="natural"))[0]
        with PdfReader(target) as reader:
            self.assertEqual(len(reader.pages), 2)
            for page in reader.pages:
                self.assertEqual(page.mediabox.width, 15)
                self.assertEqual(page.mediabox.height, 30)
        preview = self.files(self.job(Tool.RENDER, [target], pages="1", dpi=144))[0]
        with Image.open(preview) as image:
            self.assertEqual(image.convert("RGB").getpixel((10, 10)), (255, 255, 255))

    def test_reject_encrypted_and_invalid_inputs(self) -> None:
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("test-password")
        path = self.root / "encrypted.pdf"
        writer.write(path)
        with self.assertRaisesRegex(UserError, "加密"):
            self.files(self.job(Tool.SPLIT, [path], every=1))
        path.write_bytes(b"invalid")
        with self.assertRaisesRegex(UserError, "文件头"):
            self.files(self.job(Tool.RENDER, [path]))

    def test_reject_form(self) -> None:
        path = self.root / "form.pdf"
        canvas = Canvas(str(path))
        canvas.acroForm.textfield(name="memo", x=50, y=100)
        canvas.showPage()
        canvas.save()
        with self.assertRaisesRegex(UserError, "表单"):
            self.files(self.job(Tool.STAMP, [path], text="Confidential"))

    def test_limits_cleanup(self) -> None:
        for limits in [
            Limits(max_bytes=1),
            Limits(pages=1),
            Limits(pixels=50),
            Limits(output_bytes=1),
        ]:
            with self.subTest(limits=limits), self.assertRaises(UserError):
                execute(self.job(Tool.RENDER), limits, record)
            self.assertFalse(list(self.target.iterdir()))

    def test_disk_failure_rolls_back(self) -> None:
        with (
            patch.object(Output, "verify", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            self.files(self.job(Tool.SPLIT, every=1))
        self.assertFalse(list(self.target.iterdir()))

    def test_cooperative_cancellation_rolls_back(self) -> None:
        def interrupt(percent: int, _message: str) -> None:
            if percent > 30:
                raise UserError("cancelled")

        with self.assertRaisesRegex(UserError, "cancelled"):
            execute(self.job(Tool.SPLIT, every=1), Limits(), interrupt)
        self.assertFalse(list(self.target.iterdir()))
