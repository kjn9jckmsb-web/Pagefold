import hashlib
import tempfile
import unittest
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pypdfium2 as pdfium
from pypdf import PdfWriter
from pypdf.generic import NameObject, NumberObject, RectangleObject
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Job, Limits, Options, Tool, UserError
from pagefold.page_editor import Box, PageEditor, PageId, PagePlan, PageState, PageView
from pagefold.page_export import RESULT_NAME, export_pages, inspect_pages
from pagefold.page_preview import (
    MAX_BATCH,
    MAX_CACHE_BYTES,
    MAX_ENTRIES,
    MAX_PIXELS,
    MAX_VISIBLE,
    THUMBNAIL,
    PreviewBatch,
    PreviewFrame,
    PreviewKey,
    PreviewSession,
    PreviewSize,
    PreviewTicket,
)
from pagefold.preview_renderer import render_previews
from pagefold.sources import InputSnapshot, Output, Snapshot, open_sources


def _report(_percent: int, _message: str) -> None:
    """忽略测试中无需检查的进度。"""


def _plan(count: int, digest: str = "a" * 64) -> PagePlan:
    return PagePlan([PageState(PageId(digest, i), Box(0, 0, 10, 10)) for i in range(count)])


def _ticket(session: PreviewSession) -> PreviewTicket:
    ticket = session.take()
    if ticket is None:
        raise AssertionError("应有可执行的预览批次")
    return ticket


def _frames(ticket: PreviewTicket) -> list[PreviewFrame]:
    return [PreviewFrame(key, 2, 2, bytes(12)) for key in ticket.batch.keys]


def _indices(keys: Sequence[PreviewKey]) -> list[int]:
    return [item.page.page_id.source_index for item in keys]


class PreviewSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = _plan(5)
        self.session = PreviewSession()

    def test_large_plan_only_requests_selected_visible_and_neighbors(self) -> None:
        plan = _plan(5000)
        keys = self.session.update(plan, 2345, 2348, selected=4999)
        self.assertEqual(_indices(keys), [4999, 2345, 2346, 2347, 2344, 2348])
        ticket = _ticket(self.session)
        self.assertEqual(_indices(ticket.batch.keys), [4999])
        self.assertIsNone(self.session.take())
        self.session.update(plan, 2345, 2348, selected=4999)
        self.assertFalse(ticket.cancelled)
        self.assertTrue(self.session.accept(ticket, _frames(ticket)))
        rest = _ticket(self.session)
        self.assertEqual(rest.batch.keys, keys[1:])
        self.assertTrue(self.session.accept(rest, _frames(rest)))
        self.session.update(plan, 2345, 2348, selected=4999)
        self.assertIsNone(self.session.take())

    def test_empty_and_edge_windows_do_not_wrap_or_duplicate(self) -> None:
        self.assertFalse(self.session.update(self.plan, 2, 2))
        self.assertIsNone(self.session.take())
        keys = self.session.update(self.plan, 0, 2, selected=1, detail=THUMBNAIL)
        self.assertEqual(_indices(keys), [1, 0, 2])
        keys = self.session.update(self.plan, 4, 5, prefetch=2)
        self.assertEqual(_indices(keys), [4, 3, 2])

    def test_batches_obey_count_and_pixel_limits_even_without_cache(self) -> None:
        plan = _plan(MAX_VISIBLE)
        for size in (THUMBNAIL, PreviewSize(800, 900)):
            session = PreviewSession(cache_bytes=0)
            session.update(plan, 0, MAX_VISIBLE, thumbnail=size)
            seen: list[int] = []
            while ticket := session.take():
                keys = ticket.batch.keys
                self.assertLessEqual(len(keys), MAX_BATCH)
                self.assertLessEqual(len(keys) * size.pixels, MAX_PIXELS)
                seen.extend(_indices(keys))
                self.assertTrue(session.accept(ticket, _frames(ticket)))
                self.assertLessEqual(len(seen), MAX_VISIBLE)
            self.assertEqual(seen, list(range(MAX_VISIBLE)))
            self.assertEqual(session.cached_bytes, 0)

    def test_cache_charges_actual_bytes_and_promotes_hits(self) -> None:
        session = PreviewSession(cache_bytes=24)
        a, b = session.update(self.plan, 0, 2, prefetch=0)
        first = _ticket(session)
        session.accept(first, _frames(first))
        self.assertEqual(session.cached_bytes, 24)
        self.assertIsNotNone(session.cached(a))
        (c,) = session.update(self.plan, 2, 3, prefetch=0)
        next_ticket = _ticket(session)
        session.accept(next_ticket, _frames(next_ticket))
        self.assertIsNone(session.cached(b))
        self.assertIsNotNone(session.cached(a))
        self.assertIsNotNone(session.cached(c))
        self.assertEqual(session.cached_bytes, 24)

    def test_cache_has_entry_limit_for_tiny_frames(self) -> None:
        plan = _plan(MAX_ENTRIES + 1)
        oldest = PreviewKey(plan.pages[0], 0, THUMBNAIL)
        for i in range(0, len(plan.pages), MAX_VISIBLE):
            self.session.update(plan, i, min(i + MAX_VISIBLE, len(plan.pages)), prefetch=0)
            while ticket := self.session.take():
                self.session.accept(ticket, _frames(ticket))
        self.assertIsNone(self.session.cached(oldest))
        self.assertEqual(self.session.cached_bytes, MAX_ENTRIES * 12)

    def test_oversized_result_can_display_without_evicting_cached_images(self) -> None:
        session = PreviewSession(12)
        (small,) = session.update(self.plan, 0, 1, prefetch=0)
        ticket = _ticket(session)
        session.accept(ticket, _frames(ticket))
        (large,) = session.update(self.plan, 0, 0, selected=1)
        self.assertTrue(session.accept(_ticket(session), [PreviewFrame(large, 3, 3, bytes(27))]))
        self.assertIsNone(session.cached(large))
        self.assertIsNotNone(session.cached(small))
        self.assertIsNone(session.take())

    def test_new_document_and_clear_release_data_and_cancel_work(self) -> None:
        key = self.session.update(self.plan, 0, 1, selected=2)[0]
        first = _ticket(self.session)
        self.session.accept(first, _frames(first))
        active = _ticket(self.session)
        self.session.update(_plan(5, "b" * 64), 0, 2, selected=1)
        self.assertTrue(active.cancelled)
        self.assertIsNone(self.session.cached(key))
        self.assertEqual(self.session.cached_bytes, 0)
        other = _ticket(self.session)
        self.session.clear()
        self.assertTrue(other.cancelled)
        self.assertFalse(self.session.accept(other, _frames(other)))
        self.assertIsNone(self.session.take())

    def test_revisit_same_page_discards_late_and_duplicate_callbacks(self) -> None:
        self.session.update(self.plan, 0, 1)
        old = _ticket(self.session)
        self.session.update(self.plan, 3, 5)
        self.session.update(self.plan, 0, 1)
        current = _ticket(self.session)
        self.assertEqual(old.batch, current.batch)
        self.assertFalse(self.session.accept(old, _frames(old)))
        self.session.fail(old)
        self.assertFalse(current.cancelled)
        self.assertEqual(self.session.cached_bytes, 0)
        self.assertTrue(self.session.accept(current, _frames(current)))
        self.assertFalse(self.session.accept(current, _frames(current)))

    def test_edit_reorder_and_undo_cannot_reuse_previous_ticket(self) -> None:
        editor = PageEditor(self.plan)
        page_id = editor.plan.pages[2].page_id
        self.session.update(editor.plan, 0, 2)
        initial = _ticket(self.session)
        self.session.accept(initial, _frames(initial))
        editor.move(page_id, 0)
        keys = self.session.update(editor.plan, 0, 2)
        self.assertEqual(self.session.cached_bytes, 0)
        self.assertEqual(_indices(keys), [2, 0, 1])
        old = _ticket(self.session)
        editor.rotate(page_id, 90)
        editor.crop(page_id, Box(1, 2, 6, 8))
        self.session.update(editor.plan, 0, 2)
        self.assertTrue(old.cancelled)
        editor.undo()
        editor.undo()
        restored = self.session.update(editor.plan, 0, 2)
        self.assertEqual(restored[0].page, keys[0].page)
        self.assertNotEqual(restored[0].revision, keys[0].revision)
        self.assertFalse(self.session.accept(old, _frames(old)))

    def test_cache_key_covers_pixel_bounds_zoom_rotation_and_crop(self) -> None:
        key = PreviewKey(self.plan.pages[0], 0, THUMBNAIL)
        keys = {
            key,
            replace(key, size=replace(THUMBNAIL, width=128)),
            replace(key, size=replace(THUMBNAIL, zoom=1.5)),
            replace(key, page=replace(key.page, rotation=90)),
            replace(key, page=replace(key.page, crop=Box(1, 1, 4, 5))),
        }
        self.assertEqual(len(keys), 5)

    def test_invalid_reply_never_partially_populates_cache(self) -> None:
        for malformed in ("truncated", "swapped", "duplicate"):
            self.session.update(self.plan, 0, 2)
            ticket = _ticket(self.session)
            frames = _frames(ticket)
            if malformed == "truncated":
                frames.pop()
            elif malformed == "swapped":
                frames.reverse()
            else:
                frames[1] = frames[0]
            with self.assertRaises(UserError):
                self.session.accept(ticket, frames)
            self.assertEqual(self.session.cached_bytes, 0)
            self.assertIsNone(self.session.take())

    def test_invalid_window_does_not_disrupt_active_request(self) -> None:
        self.session.update(self.plan, 0, 1)
        ticket = _ticket(self.session)
        for first, stop in ((-1, 1), (1, 0), (True, 2), (0, 6), (0, False)):
            with self.assertRaises(UserError):
                self.session.update(self.plan, first, stop)
        with self.assertRaises(UserError):
            self.session.update(self.plan, 0, 1, selected=5)
        with self.assertRaises(UserError):
            self.session.update(self.plan, 0, 1, prefetch=3)
        with self.assertRaises(UserError):
            self.session.update(_plan(100), 0, MAX_VISIBLE + 1)
        self.assertFalse(ticket.cancelled)
        self.session.fail(ticket)
        self.assertTrue(ticket.cancelled)
        self.assertIsNone(self.session.take())

    def test_rejects_mixed_duplicate_and_over_budget_batches(self) -> None:
        a, b, c = self.session.update(self.plan, 0, 2)
        foreign = replace(b, page=_plan(2, "b" * 64).pages[1])
        large = PreviewSize(1024, 1024)
        for keys in (
            [],
            [a, a],
            [a, c],
            [a, foreign],
            [a, replace(b, revision=1)],
            [replace(a, size=large), replace(b, size=large)],
        ):
            with self.assertRaises(UserError):
                PreviewBatch(2, keys)
        mutable = [a, b]
        batch = PreviewBatch(2, mutable)
        mutable.clear()
        self.assertEqual(batch.keys, (a, b))

    def test_invalid_sizes_scales_and_buffers_are_rejected(self) -> None:
        key = PreviewKey(self.plan.pages[0], 0, THUMBNAIL)
        for budget in (True, -1, MAX_CACHE_BYTES + 1):
            with self.assertRaises(UserError):
                PreviewSession(budget)
        for width, height in ((0, 1), (True, 1), (4097, 1), (1500, 1500)):
            with self.assertRaises(UserError):
                PreviewSize(width, height)
        for zoom in (0, True, -1, 65, float("nan"), float("inf")):
            with self.assertRaises(UserError):
                PreviewSize(64, 64, zoom)
        for width, height, size in ((1, 1, 4), (145, 1, 435), (True, 1, 3), (1, 0, 0)):
            with self.assertRaises(UserError):
                PreviewFrame(key, width, height, bytes(size))


class PreviewRenderingTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        original = self.root / "颜色.pdf"
        canvas = Canvas(str(original), pagesize=(300, 400))
        for i in range(4):
            canvas.setFillColorRGB(1, 0, 0)
            canvas.rect(75, 95, 10, 10, fill=1, stroke=0)
            canvas.setFillColorRGB(0, 0, 1)
            canvas.rect(100, 115, 10 + 10 * i, 30, fill=1, stroke=0)
            canvas.showPage()
        canvas.save()
        path = self.root / "方向.pdf"
        with closing(PdfWriter(clone_from=original)) as writer:
            for i, page in enumerate(writer.pages):
                page.mediabox = RectangleObject((-10, 10, 300, 390))
                page.cropbox = RectangleObject((20, 30, 240, 350))
                page.rotation = 90 * i
                page[NameObject("/UserUnit")] = NumberObject(2)
            writer.write(path)
        data = path.read_bytes()
        self.source = Snapshot(path, data, hashlib.sha256(data).hexdigest())
        self.limits = Limits()
        self.plan = inspect_pages(self.source, self.limits, _report)
        self.session = PreviewSession()
        self.session.update(self.plan, 1, 2, prefetch=0)
        self.ticket = _ticket(self.session)

    def test_all_rotations_match_export_pixels_and_screen_coordinates(self) -> None:
        editor = PageEditor(self.plan)
        for state in self.plan.pages:
            editor.rotate(state.page_id, 90)
            editor.crop(state.page_id, Box(40, 60, 200, 180))
        editor.move(self.plan.pages[2].page_id, 0)
        plan = editor.plan
        size = PreviewSize(600, 600, zoom=0.75)
        self.session.update(plan, 0, 4, thumbnail=size)
        ticket = _ticket(self.session)
        progress: list[int] = []
        frames = render_previews(
            self.source, ticket.batch, self.limits, lambda p, _msg: progress.append(p)
        )
        self.assertTrue(self.session.accept(ticket, frames))
        self.assertEqual(progress, sorted(progress))
        self.assertLess(progress[-1], 100)
        output = Output(self.root, self.limits.output_bytes)
        export_pages(self.source, plan, self.limits, output, _report)
        with pdfium.PdfDocument(str(self.root / RESULT_NAME)) as document:
            for index, frame in enumerate(frames):
                view = PageView(plan.pages[index], zoom=0.75)
                self.assertEqual((frame.width, frame.height), view.size)
                x, y = view.to_screen(80, 100)
                offset = (int(y) * frame.width + int(x)) * 3
                self.assertEqual(frame.rgb[offset : offset + 3], b"\xff\x00\x00")
                with (
                    closing(document[index]) as page,
                    closing(page.render(scale=view.scale)) as bitmap,
                    bitmap.to_pil() as image,
                ):
                    self.assertEqual(frame.rgb, image.tobytes())
        self.assertEqual(self.source.path.read_bytes(), self.source.data)

    def test_only_requested_page_is_opened_and_fit_respects_bounds(self) -> None:
        with patch.object(
            pdfium.PdfDocument,
            "__getitem__",
            autospec=True,
            side_effect=pdfium.PdfDocument.__getitem__,
        ) as opened:
            (frame,) = render_previews(self.source, self.ticket.batch, self.limits, _report)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened.call_args.args[1], 1)
        self.assertEqual((frame.width, frame.height), (144, 99))

    def test_file_snapshot_survives_replacement_and_releases_handles(self) -> None:
        job = Job(Tool.TEXT, [self.source.path], [self.source.digest], self.root, Options())
        work = self.root / "私有快照"
        work.mkdir()
        expected = render_previews(self.source, self.ticket.batch, self.limits, _report)
        with open_sources(
            job, self.limits, work=work, progress=lambda _done, _total: None
        ) as inputs:
            self.source.path.write_bytes(b"changed")
            actual = render_previews(inputs[0], self.ticket.batch, self.limits, _report)
            self.assertEqual(actual, expected)
        self.assertEqual(list(work.iterdir()), [])

    def test_cancel_before_open_and_during_render_discards_partial_results(self) -> None:
        self.session.update(self.plan, 0, 4)
        with (
            patch("pagefold.preview_renderer._render_document") as opened,
            self.assertRaisesRegex(UserError, "取消"),
        ):
            render_previews(
                self.source, self.ticket.batch, self.limits, self.ticket.guarded(_report)
            )
        opened.assert_not_called()
        ticket = _ticket(self.session)
        render = pdfium.PdfPage.render

        def change_view(page: pdfium.PdfPage, **kwargs: object) -> pdfium.PdfBitmap:
            bitmap = render(page, **kwargs)
            self.session.update(self.plan, 2, 3, prefetch=0)
            return bitmap

        with (
            patch.object(
                pdfium.PdfPage, "render", autospec=True, side_effect=change_view
            ) as called,
            self.assertRaisesRegex(UserError, "取消"),
        ):
            render_previews(self.source, ticket.batch, self.limits, ticket.guarded(_report))
        self.assertEqual(called.call_count, 1)
        self.assertEqual(self.session.cached_bytes, 0)
        self.assertEqual(_indices(_ticket(self.session).batch.keys), [2])

    def test_rejects_stale_snapshot_geometry_page_count_and_invalid_pdf(self) -> None:
        batch = self.ticket.batch
        key = batch.keys[0]
        wrong = replace(key.page, original_box=Box(1, 1, 10, 10))
        for source, request in (
            (replace(self.source, digest="a" * 64), batch),
            (replace(self.source, data=b"broken"), batch),
            (self.source, replace(batch, page_count=3)),
            (self.source, replace(batch, keys=[replace(key, page=wrong)])),
        ):
            with self.assertRaises(UserError):
                render_previews(source, request, self.limits, _report)

    def test_limits_enforced_before_native_allocation(self) -> None:
        with patch.object(pdfium.PdfPage, "render") as render:
            for limits in (Limits(max_bytes=1), Limits(pages=3), Limits(pixels=100)):
                with self.assertRaises(UserError):
                    render_previews(self.source, self.ticket.batch, limits, _report)
            render.assert_not_called()

    def test_late_snapshot_read_failure_prevents_result_delivery(self) -> None:
        @contextmanager
        def failing(_source: InputSnapshot) -> Iterator[pdfium.PdfDocument]:
            with pdfium.PdfDocument(self.source.data) as document:
                yield document
            raise UserError("快照读取失败")

        with (
            patch("pagefold.preview_renderer._render_document", failing),
            self.assertRaisesRegex(UserError, "快照读取失败"),
        ):
            render_previews(self.source, self.ticket.batch, self.limits, _report)
        self.assertEqual(self.session.cached_bytes, 0)


if __name__ == "__main__":
    unittest.main()
