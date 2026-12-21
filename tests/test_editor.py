"""页面编辑、坐标变换和真实 PDF 输出回读测试。"""

import hashlib
import math
import tempfile
import unittest
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import patch

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.generic import Destination, NameObject, NumberObject, RectangleObject
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Job, Limits, Options, Report, Tool, UserError
from pagefold.page_editor import Box, PageEditor, PageId, PagePlan, PageState, PageView
from pagefold.page_export import RESULT_NAME, export_pages, inspect_pages
from pagefold.sources import Output, Snapshot, open_sources


def _report(_percent: int, _message: str) -> None:
    """本用例允许处理完成。"""


def _state(index: int, rotation: int = 0) -> PageState:
    return PageState(PageId("a" * 64, index), Box(-20, 30, 180, 330), rotation)


class PageViewTests(unittest.TestCase):
    def test_known_top_left_and_bottom_right_for_every_rotation(self) -> None:
        corners = {
            0: ((-20, 330), (180, 30)),
            90: ((-20, 30), (180, 330)),
            180: ((180, 30), (-20, 330)),
            270: ((180, 330), (-20, 30)),
        }
        for rotation, (first, last) in corners.items():
            with self.subTest(rotation=rotation):
                view = PageView(_state(0, rotation), zoom=1.5, left=12, top=18)
                width, height = view.size
                self.assertEqual(view.size, (450, 300) if rotation % 180 else (300, 450))
                self.assertEqual(view.to_pdf(12, 18), first)
                self.assertEqual(view.to_pdf(12 + width, 18 + height), last)
                self.assertEqual(view.to_screen(*first), (12, 18))
                self.assertEqual(view.to_screen(*last), (12 + width, 18 + height))

    def test_nested_crops_reverse_drag_zoom_scroll_and_user_unit(self) -> None:
        for rotation in range(0, 360, 90):
            page = replace(_state(0, rotation), crop=Box(-10, 50, 145, 302), user_unit=2.5)
            for zoom in (0.125, 1.2, 3.75):
                with self.subTest(rotation=rotation, zoom=zoom):
                    view = PageView(page, zoom=zoom, left=-43.5, top=108.25)
                    for point in ((-10, 50), (20, 150), (145, 302), (13.6, 78.4)):
                        x, y = view.to_pdf(*view.to_screen(*point))
                        self.assertAlmostEqual(x, point[0])
                        self.assertAlmostEqual(y, point[1])
                    start, end = view.to_screen(-5, 75), view.to_screen(125, 300)
                    self.assertEqual(view.selection(end, start), Box(-5, 75, 125, 300))
                    self.assertEqual(view.selection(start, end), view.selection(end, start))

    def test_far_scrolled_small_thumbnail_keeps_exact_page_edges(self) -> None:
        for rotation in range(0, 360, 90):
            page = _state(0, rotation)
            view = PageView(page, zoom=0.051, left=1000, top=-2000)
            w, h = view.size
            self.assertEqual(view.selection((1000, -2000), (1000 + w, -2000 + h)), page.visible)
            with self.assertRaises(UserError):
                view.to_pdf(1000 + w + 0.001, -2000 + h)

    def test_bad_geometry_and_unusable_selections(self) -> None:
        for value in (math.nan, math.inf, -math.inf, True, 10**400):
            with self.assertRaises(UserError):
                Box(0, 0, value, 30)
        for zoom in (0, -0.5, True, math.nan, math.inf):
            with self.assertRaises(UserError):
                PageView(_state(0), zoom)
        for unit in (0, -1, 75001, math.inf):
            with self.assertRaises(UserError):
                replace(_state(0), user_unit=unit)
        with self.assertRaises(UserError):
            _state(0, 45)
        view = PageView(_state(0))
        with self.assertRaises(UserError):
            view.to_screen(-21, 60)
        with self.assertRaises(UserError):
            view.selection((0, 0), (201, 1))
        with self.assertRaises(UserError):
            view.selection((10, 10), (10, 80))
        with self.assertRaises(UserError):
            view.page.visible.intersect(Box(500, 500, 501, 501))


class PageEditorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pages = [_state(0), _state(1, 90), _state(2, 180)]
        self.ids = [page.page_id for page in self.pages]
        self.original = PagePlan(self.pages)
        self.editor = PageEditor(self.original)

    def test_drag_uses_final_index_and_edits_follow_original_identity(self) -> None:
        editor = self.editor
        key = self.ids[0]
        editor.move(key, 2)
        editor.rotate(key, -90)
        box = Box(10, 40, 80, 190)
        editor.crop(key, box)
        self.assertEqual([p.page_id for p in editor.plan.pages], self.ids[1:] + [key])
        self.assertEqual(editor.plan.pages[2].rotation, 270)
        self.assertEqual(editor.plan.pages[2].visible, box)
        editor.reorder(self.ids)
        self.assertEqual(editor.plan.pages[0].crop, box)
        self.assertIs(editor.plan.pages[1], self.pages[1])
        editor.crop(key, None)
        self.assertEqual(editor.plan.pages[0].visible, self.pages[0].visible)
        self.assertEqual(self.original.pages, tuple(self.pages))

    def test_undo_redo_and_branch_invalidation(self) -> None:
        editor = self.editor
        editor.rotate(self.ids[1], 90)
        rotated = editor.plan
        editor.move(self.ids[0], 1)
        moved = editor.plan
        self.assertTrue(editor.undo())
        self.assertEqual(editor.plan.pages, rotated.pages)
        self.assertEqual(editor.plan.revision, 3)
        editor.rotate(self.ids[1], 360)
        self.assertTrue(editor.can_redo)
        self.assertTrue(editor.redo())
        self.assertEqual(editor.plan.pages, moved.pages)
        self.assertEqual(editor.plan.revision, 4)
        editor.undo()
        editor.crop(self.ids[2], Box(1, 50, 100, 150))
        self.assertFalse(editor.redo())
        self.assertEqual(editor.plan.revision, 6)
        self.assertTrue(editor.undo())
        self.assertTrue(editor.undo())
        self.assertFalse(editor.undo())
        self.assertEqual(editor.plan.pages, self.original.pages)
        self.assertFalse(editor.can_undo)

    def test_history_limit_and_frozen_state(self) -> None:
        self.pages.clear()
        self.assertEqual(len(self.original.pages), 3)
        field_name = "rotation"
        with self.assertRaises(FrozenInstanceError):
            setattr(self.original.pages[0], field_name, 90)
        editor = PageEditor(self.original, history_limit=2)
        for _ in range(3):
            editor.rotate(self.ids[0], 90)
        self.assertTrue(editor.undo())
        self.assertTrue(editor.undo())
        self.assertFalse(editor.undo())
        self.assertEqual(editor.plan.pages[0].rotation, 90)
        with self.assertRaises(UserError):
            PageEditor(self.original, history_limit=0)

    def test_invalid_actions_and_noops_never_change_history(self) -> None:
        foreign = PageId("b" * 64, 1)
        for order in ([], [self.ids[1]] * 3, [self.ids[0], foreign, self.ids[2]]):
            with self.assertRaises(UserError):
                self.editor.reorder(order)
        for index in (-1, 3, True):
            with self.assertRaises(UserError):
                self.editor.move(self.ids[0], index)
        with self.assertRaises(UserError):
            self.editor.rotate(foreign, 90)
        with self.assertRaises(UserError):
            self.editor.rotate(self.ids[0], 91)
        with self.assertRaises(UserError):
            self.editor.crop(self.ids[1], Box(-21, 40, 100, 200))
        self.editor.reorder(self.ids)
        self.editor.move(self.ids[0], 0)
        self.editor.crop(self.ids[0], self.pages[0].visible)
        self.assertIs(self.editor.plan, self.original)
        self.assertFalse(self.editor.can_undo)

    def test_plan_rejects_foreign_duplicate_and_missing_pages(self) -> None:
        foreign = replace(self.pages[1], page_id=PageId("b" * 64, 1))
        for pages in ([], [self.pages[0], foreign], [self.pages[0]] * 2, self.pages[1:]):
            with self.assertRaises(UserError):
                PagePlan(pages)
        for index in (-1, True, 5000):
            with self.assertRaises(UserError):
                PageId("a" * 64, index)
        with self.assertRaises(UserError):
            PageId("invalid", 1)

    def test_large_page_list_shares_unedited_entries(self) -> None:
        plan = PagePlan([_state(i) for i in range(5000)])
        editor = PageEditor(plan)
        last = plan.pages[-1]
        editor.move(last.page_id, 0)
        editor.rotate(last.page_id, 90)
        self.assertIs(editor.plan.pages[1], plan.pages[0])
        self.assertIs(editor.plan.pages[-1], plan.pages[-2])
        self.assertEqual(editor.plan.pages[0].page_id, last.page_id)


def _snapshot(path: Path) -> Snapshot:
    data = path.read_bytes()
    return Snapshot(path, data, hashlib.sha256(data).hexdigest())


class PageExportTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "工作"
        self.stage = self.root / "暂存"
        self.work.mkdir()
        self.stage.mkdir()
        self.target = self.stage / RESULT_NAME
        self.limits = Limits()
        self.output = Output(self.stage, self.limits.output_bytes)
        pdf = self.root / "原始.pdf"
        canvas = Canvas(str(pdf), pagesize=(300, 400))
        canvas.setTitle("Preserve title")
        for index in range(4):
            canvas.bookmarkPage(str(index))
            canvas.addOutlineEntry(f"Page {index}", str(index))
            if index == 0:
                canvas.linkAbsolute("last", "3", Rect=(50, 100, 150, 130))
            canvas.drawString(40, 300, f"Page {index}")
            canvas.drawString(50, 220, "Outside crop")
            canvas.setFillColorRGB(1, 0, 0)
            canvas.rect(75, 95, 10, 10, fill=1, stroke=0)
            canvas.showPage()
        canvas.save()
        path = self.root / "混合方向.pdf"
        with closing(PdfWriter(clone_from=pdf)) as writer:
            for index, page in enumerate(writer.pages):
                page.rotation = index * 90
                page.mediabox = RectangleObject((-10, 10, 300, 390))
                page.cropbox = RectangleObject((20, 30, 240, 350))
            writer.write(path)
        self.source = _snapshot(path)
        self.plan = inspect_pages(self.source, self.limits, _report)

    def _save(self, plan: PagePlan) -> str:
        return export_pages(self.source, plan, self.limits, self.output, _report)

    def test_reorder_preserves_bookmarks_internal_links_metadata_and_source(self) -> None:
        editor = PageEditor(self.plan)
        page_id = self.plan.pages[3].page_id
        editor.move(page_id, 0)
        editor.rotate(page_id, 180)
        self.assertEqual(self._save(editor.plan), "")
        self.assertEqual(self.output.count, 1)
        self.assertEqual(self.source.path.read_bytes(), self.source.data)
        with PdfReader(self.target) as reader:
            self.assertEqual([p.rotation for p in reader.pages], [90, 0, 90, 180])
            self.assertEqual(
                [p.extract_text().splitlines()[0] for p in reader.pages],
                ["Page 3", "Page 0", "Page 1", "Page 2"],
            )
            targets = []
            for item in reader.outline:
                assert isinstance(item, Destination)
                targets.append(reader.get_destination_page_number(item))
            self.assertEqual(targets, [1, 2, 3, 0])
            links = reader.pages[1].annotations
            assert links is not None
            link = links[0].get_object()
            self.assertEqual(link["/Dest"][0], reader.pages[0].indirect_reference)
            metadata = reader.metadata
            assert metadata is not None
            self.assertEqual(metadata.title, "Preserve title")

    def test_screen_crop_agrees_with_rendered_pixels_at_all_rotations(self) -> None:
        editor = PageEditor(self.plan)
        for page in self.plan.pages:
            self.assertEqual(page.visible, Box(20, 30, 240, 350))
            view = PageView(page, zoom=1.25, left=17, top=39)
            box = view.selection(view.to_screen(200, 180), view.to_screen(40, 60))
            editor.crop(page.page_id, box)
        self.assertIn("仍可恢复", self._save(editor.plan))
        with PdfReader(self.target) as reader, pdfium.PdfDocument(str(self.target)) as document:
            for index, state in enumerate(editor.plan.pages):
                with self.subTest(rotation=state.rotation):
                    pdf_page = reader.pages[index]
                    self.assertEqual(list(pdf_page.cropbox), [40, 60, 200, 180])
                    self.assertEqual(list(pdf_page.mediabox), [-10, 10, 300, 390])
                    self.assertIn("Outside crop", pdf_page.extract_text())
                    view = PageView(state)
                    x, y = view.to_screen(80, 100)
                    with (
                        closing(document[index]) as page,
                        closing(page.render(scale=1)) as bitmap,
                        bitmap.to_pil() as image,
                    ):
                        self.assertEqual(image.size, view.size)
                        self.assertEqual(image.getpixel((int(x), int(y)))[:3], (255, 0, 0))

    def test_export_reads_verified_snapshot_even_if_original_is_replaced(self) -> None:
        job = Job(Tool.TEXT, [self.source.path], [self.source.digest], self.stage, Options())
        with open_sources(
            job, self.limits, work=self.work, progress=lambda _done, _total: None
        ) as inputs:
            plan = inspect_pages(inputs[0], self.limits, _report)
            self.source.path.write_bytes(b"new content")
            events: list[int] = []
            export_pages(
                inputs[0], plan, self.limits, self.output, lambda p, _msg: events.append(p)
            )
        self.assertEqual(events, sorted(events))
        self.assertLess(events[-1], 100)
        self.assertEqual(self.source.path.read_bytes(), b"new content")
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(self.output.count, 1)

    def test_mismatched_digest_count_and_geometry_cannot_create_files(self) -> None:
        with self.assertRaises(UserError):
            export_pages(
                replace(self.source, digest="f" * 64), self.plan, self.limits, self.output, _report
            )
        with self.assertRaises(UserError):
            self._save(PagePlan(self.plan.pages[:3]))
        altered = replace(self.plan.pages[0], original_box=Box(0, 0, 500, 500))
        with self.assertRaises(UserError):
            self._save(PagePlan([altered, *self.plan.pages[1:]]))
        self.assertFalse(self.target.exists())

    def test_encrypted_interactive_and_malformed_inputs_are_rejected(self) -> None:
        unsafe = self.root / "unsafe.pdf"
        with closing(PdfWriter(clone_from=self.source.path)) as writer:
            writer.encrypt("test password")
            writer.write(unsafe)
        with self.assertRaisesRegex(UserError, "加密"):
            inspect_pages(_snapshot(unsafe), self.limits, _report)
        canvas = Canvas(str(unsafe))
        canvas.acroForm.textfield(name="field", x=50, y=100)
        canvas.showPage()
        canvas.save()
        with self.assertRaisesRegex(UserError, "表单"):
            inspect_pages(_snapshot(unsafe), self.limits, _report)
        with closing(PdfWriter(clone_from=self.source.path)) as writer:
            writer.pages[1][NameObject("/Rotate")] = NumberObject(45)
            writer.write(unsafe)
        with self.assertRaisesRegex(UserError, "角度"):
            inspect_pages(_snapshot(unsafe), self.limits, _report)
        self.assertFalse(self.target.exists())

    def test_preflight_rejects_input_size_and_page_count_overflow(self) -> None:
        for limits in (Limits(max_bytes=1), Limits(pages=2)):
            with self.assertRaises(UserError):
                inspect_pages(self.source, limits, _report)

    def test_cancel_before_or_after_writing_never_leaves_a_copy(self) -> None:
        for stop in (20, 40, 85, 90, 95):

            def cancel(percent: int, _message: str, threshold: int = stop) -> None:
                if percent >= threshold:
                    raise UserError("已取消")

            with self.subTest(stop=stop), self.assertRaisesRegex(UserError, "已取消"):
                export_pages(self.source, self.plan, self.limits, self.output, cancel)
            self.assertFalse(self.target.exists())
            self.assertEqual(self.output.count, 0)

    def test_large_object_write_can_be_cancelled_midstream(self) -> None:
        path = self.root / "带附件.pdf"
        with closing(PdfWriter(clone_from=self.source.path)) as writer:
            writer.add_attachment("payload.bin", bytes(5 * 1024**2))
            writer.write(path)
        source = _snapshot(path)
        plan = inspect_pages(source, self.limits, _report)

        def cancel(percent: int, _message: str) -> None:
            if percent == 85 and self.target.exists():
                raise UserError("写入时取消")

        with self.assertRaisesRegex(UserError, "写入时取消"):
            export_pages(source, plan, self.limits, self.output, cancel)
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(self.output.count, 0)

    def test_output_limit_and_verification_error_remove_only_owned_file(self) -> None:
        with self.assertRaisesRegex(UserError, "输出上限"):
            export_pages(self.source, self.plan, Limits(output_bytes=64), self.output, _report)
        self.assertFalse(self.target.exists())
        with (
            patch.object(Output, "verify", side_effect=OSError("disk error")),
            self.assertRaises(OSError),
        ):
            self._save(self.plan)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.output.count, 0)

    def test_identical_page_count_does_not_allow_replacement_after_validation(self) -> None:
        def swap(percent: int, _message: str) -> None:
            if percent == 95:
                self.target.rename(self.root / "original-output.pdf")
                self.target.write_bytes(self.source.data)

        with self.assertRaisesRegex(UserError, "变化"):
            export_pages(self.source, self.plan, self.limits, self.output, swap)
        self.assertEqual(self.target.read_bytes(), self.source.data)
        self.assertEqual(self.output.count, 0)

    def test_collision_or_replacement_is_never_deleted(self) -> None:
        self.target.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            self._save(self.plan)
        self.assertEqual(self.target.read_bytes(), b"existing")
        self.target.unlink()

        def replace_file(path: Path, plan: PagePlan, ids: list[int], report: Report) -> None:
            path.rename(self.root / "moved.pdf")
            path.write_bytes(b"unrelated")
            raise UserError("校验失败")

        with patch("pagefold.page_export._verify", replace_file), self.assertRaises(UserError):
            self._save(self.plan)
        self.assertEqual(self.target.read_bytes(), b"unrelated")


if __name__ == "__main__":
    unittest.main()
