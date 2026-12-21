"""用真实 Qt 输入事件、页面工作进程和临时 PDF 验证页面管理内容区。"""

import os
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from pypdf import PdfReader
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import UserError
from pagefold.page_editor import Box, PageId, PagePlan, PageState
from pagefold.page_grid import PageCanvas, PageGrid
from pagefold.page_preview import MAX_VISIBLE, PreviewFrame, PreviewSession
from pagefold.page_workspace import PageWorkspace
from pagefold.preferences import Preferences, resolve_limits
from pagefold.task_queue import Phase, TaskEvent, TaskKind, TaskQueue
from pagefold.visual import configure


def _wait(condition: Callable[[], bool], seconds: float = 20) -> None:
    deadline = monotonic() + seconds
    while not condition() and monotonic() < deadline:
        QApplication.processEvents()
        sleep(0.005)
    if not condition():
        raise AssertionError("等待页面工作区状态超时")


def _drag(widget: PageGrid, source: int, target: QPoint) -> None:
    area = widget.viewport()
    QTest.mousePress(area, Qt.MouseButton.LeftButton, pos=widget.cell(source).center())
    QTest.mouseMove(area, target)
    QTest.mouseRelease(area, Qt.MouseButton.LeftButton, pos=target)


class _QtCase(unittest.TestCase):
    app: QApplication

    @classmethod
    def setUpClass(cls) -> None:
        existing = QApplication.instance()
        if existing is None:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            cls.app = QApplication([])
            configure(cls.app)
        elif isinstance(existing, QApplication):
            cls.app = existing
        else:
            raise RuntimeError("页面工作区需要 QApplication")


class GridTests(_QtCase):
    def setUp(self) -> None:
        self.session = PreviewSession()
        self.grid = PageGrid(self.session)
        self.addCleanup(self.grid.close)
        self.grid.resize(440, 344)
        self.grid.show()
        self.app.processEvents()
        self.plan = PagePlan(
            [PageState(PageId("a" * 64, i), Box(10, 20, 190, 300)) for i in range(20)]
        )
        self.grid.display(self.plan, 0)
        self.app.processEvents()

    def test_five_thousand_pages_use_visible_range_even_on_large_screens(self) -> None:
        plan = PagePlan([PageState(PageId("a" * 64, i), Box(0, 0, 300, 200)) for i in range(5000)])
        self.grid.display(plan, 0)
        self.assertEqual(self.grid.visible_range(), (0, 9))
        self.assertEqual(len(self.grid.viewport().children()), 0)
        self.grid.select(4999)
        first, stop = self.grid.visible_range()
        self.assertEqual(stop, 5000)
        self.assertLessEqual(stop - first, 12)
        self.grid.resize(1200, 1600)
        self.app.processEvents()
        self.grid.verticalScrollBar().setValue(1111)
        first, stop = self.grid.visible_range()
        self.assertLessEqual(stop - first, MAX_VISIBLE)
        self.assertGreater(first, 0)
        self.assertEqual(self.session.cached_bytes, 0)

    def test_drag_uses_insertion_position_and_does_not_fire_on_click(self) -> None:
        moved: list[tuple[int, int]] = []
        self.grid.moved.connect(lambda start, stop: moved.append((start, stop)))
        area = self.grid.viewport()
        QTest.mouseClick(area, Qt.MouseButton.LeftButton, pos=self.grid.cell(1).center())
        self.assertEqual(self.grid.current, 1)
        self.assertEqual(moved, [])
        _drag(self.grid, 1, self.grid.cell(2).center() + QPoint(15, 0))
        _drag(self.grid, 2, self.grid.cell(0).center() - QPoint(15, 0))
        _drag(self.grid, 0, QPoint(-15, 50))
        self.assertEqual(moved, [(1, 2), (2, 0)])

    def test_auto_scroll_and_escape_cancel_drag_without_reorder(self) -> None:
        moves: list[int] = []
        self.grid.moved.connect(lambda _start, stop: moves.append(stop))
        area = self.grid.viewport()
        bottom = QPoint(area.width() // 2, area.height() - 6)
        QTest.mousePress(area, Qt.MouseButton.LeftButton, pos=self.grid.cell(0).center())
        QTest.mouseMove(area, bottom)
        _wait(lambda: self.grid.verticalScrollBar().value() > 0, 2)
        QTest.keyClick(self.grid, Qt.Key.Key_Escape)
        QTest.mouseRelease(area, Qt.MouseButton.LeftButton, pos=bottom)
        self.assertFalse(moves)
        self.assertFalse(self.grid._scroll.isActive())

    def test_keyboard_boundaries_and_scroll_follow_selected_page(self) -> None:
        QTest.keyClick(self.grid, Qt.Key.Key_Left)
        self.assertEqual(self.grid.current, 0)
        QTest.keyClick(self.grid, Qt.Key.Key_Down)
        self.assertEqual(self.grid.current, self.grid.columns)
        QTest.keyClick(self.grid, Qt.Key.Key_End)
        self.assertEqual(self.grid.current, 19)
        self.assertTrue(self.grid.viewport().rect().contains(self.grid.cell(19)))
        QTest.keyClick(self.grid, Qt.Key.Key_Home)
        self.assertEqual(self.grid.current, 0)
        self.assertEqual(self.grid.verticalScrollBar().value(), 0)

    def test_crop_clamps_to_page_bounds_and_handles_all_orientations(self) -> None:
        canvas = PageCanvas(self.session)
        self.addCleanup(canvas.close)
        canvas.resize(350, 370)
        canvas.show()
        self.app.processEvents()
        for angle in (0, 90, 180, 270):
            with self.subTest(angle=angle):
                state = PageState(PageId("b" * 64, 0), Box(-30, 15, 210, 295), angle, 2)
                plan = PagePlan([state], angle)
                (key,) = self.session.update(plan, 0, 0, selected=0)
                ticket = self.session.take()
                assert ticket is not None
                self.session.accept(ticket, [PreviewFrame(key, 1, 1, b"\xff\xff\xff")])
                canvas.display(state, angle)
                canvas.set_cropping(True)
                view = canvas.view()
                begin = QPointF(*view.to_screen(80, 115)).toPoint()
                QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=begin)
                QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(349, 369))
                x, y = view.to_pdf(begin.x(), begin.y())
                right, bottom = view.to_pdf(view.left + view.size[0], view.top + view.size[1])
                self.assertEqual(
                    canvas.selection,
                    Box(min(x, right), min(y, bottom), max(x, right), max(y, bottom)),
                )
                QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=begin)
                self.assertIsNone(canvas.selection)


class WorkspaceTests(_QtCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}))
        self.path = self.root / "原始文档.pdf"
        canvas = Canvas(str(self.path), pagesize=(240, 300))
        for index in range(12):
            canvas.drawString(50, 160, f"Original {index + 1}")
            canvas.setFillColorRGB(1, 0, 0)
            canvas.rect(80, 90, 20, 20, fill=1, stroke=0)
            canvas.showPage()
        canvas.save()
        self.original = self.path.read_bytes()
        self.events: list[TaskEvent] = []
        self.queue = TaskQueue()
        self.queue.changed.connect(self.events.append)
        limits = resolve_limits(Preferences(limits={"timeout": 15}), environment={})
        self.view = PageWorkspace(self.queue, limits)
        self.addCleanup(self._close)
        self.view.resize(780, 425)
        self.view.show()
        self.app.processEvents()

    def _close(self) -> None:
        self.view.hide()
        self.queue.shutdown()
        _wait(lambda: self.queue.is_stopped and self.queue.recovery is not None)
        self.view.deleteLater()
        self.queue.deleteLater()
        self.app.processEvents()

    def _open(self, ready: bool = False) -> None:
        self.assertTrue(self.view.open_document(self.path))
        _wait(lambda: self.view.can_export)
        if ready:
            self._ready()

    def _ready(self) -> None:
        _wait(
            lambda: (
                self.view.canvas.ready
                and not self.queue.active
                and not self.view._refresh.isActive()
            )
        )

    def _plan(self) -> PagePlan:
        plan = self.view.plan
        assert plan is not None
        return plan

    def test_drop_rejects_remote_multiple_and_invalid_files(self) -> None:
        data = QMimeData()
        local = QUrl.fromLocalFile(str(self.path))
        for urls in (
            [local, local],
            [QUrl("https://example.invalid/a.pdf")],
            [QUrl.fromLocalFile(str(self.root / "note.txt"))],
            [],
        ):
            data.setUrls(urls)
            self.assertIsNone(PageWorkspace._dropped(data))
        data.setUrls([local])
        args = (
            Qt.DropAction.CopyAction,
            data,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        enter = QDragEnterEvent(QPointF(10, 10), *args)
        self.app.sendEvent(self.view, enter)
        self.assertTrue(enter.isAccepted())
        self.assertTrue(self.view.drop.highlight)
        drop = QDropEvent(QPointF(10, 10), *args)
        self.app.sendEvent(self.view, drop)
        self.assertTrue(drop.isAccepted())
        self.assertFalse(self.view.drop.highlight)
        _wait(lambda: self.view.can_export)
        self.assertEqual(self.view.path, self.path)
        self.assertEqual(len(self._plan().pages), 12)

    def test_drag_rotation_and_history_keep_original_page_selected(self) -> None:
        self._open()
        grid = self.view.grid
        original = self._plan().pages[0].page_id
        _drag(grid, 0, grid.cell(2).center() + QPoint(20, 0))
        self.assertEqual(grid.current, 2)
        self.assertEqual(self._plan().pages[2].page_id, original)
        QTest.mouseClick(self.view.right, Qt.MouseButton.LeftButton)
        self.assertEqual(self._plan().pages[2].rotation, 90)
        self.assertTrue(self.view.dirty)
        self.view.undo.click()
        self.assertEqual(self._plan().pages[2].rotation, 0)
        grid.setFocus()
        QTest.keyClick(grid, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(grid.current, 0)
        self.assertFalse(self.view.dirty)
        QTest.keyClick(grid, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(grid.current, 2)
        QTest.keyClick(grid, Qt.Key.Key_Left, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(grid.current, 1)
        self.assertEqual(self._plan().pages[1].page_id, original)
        self.view.left.click()
        self.assertEqual(self._plan().pages[1].rotation, 270)
        self.assertFalse(self.view.redo.isEnabled())
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_compact_layout_and_switching_away_release_pixels(self) -> None:
        self.view.resize(650, 240)
        self._open(ready=True)
        self.assertLessEqual(self.view.width(), 650)
        self.assertLessEqual(self.view.height(), 240)
        self.assertTrue(self.view.grid.viewport().rect().contains(self.view.grid.cell(0)))
        self.assertTrue(self.view.crop.isEnabled())
        self.assertGreater(self.view.session.cached_bytes, 0)
        self.view.grid.select(1)
        self.view.hide()
        self.assertEqual(self.view.session.cached_bytes, 0)
        self.assertFalse(self.view._refresh.isActive())
        self.view.show()
        self._ready()
        self.assertEqual(self.view.grid.current, 1)
        self.assertGreater(self.view.session.cached_bytes, 0)

    def test_fast_selection_renders_latest_page_and_visible_thumbnails(self) -> None:
        self._open()
        for index in range(1, 12):
            self.view.grid.select(index)
        self._ready()
        self.assertEqual(self.view.grid.current, 11)
        frames = [frame for event in self.events if event.result for frame in event.result.frames]
        self.assertEqual(frames[0].key.page.page_id.source_index, 11)
        first, stop = self.view.grid.visible_range()
        self.assertEqual(stop, 12)
        self.assertEqual(
            {frame.key.page.page_id.source_index for frame in frames},
            set(range(max(0, first - 1), stop)),
        )
        self.assertLess(len(frames), 12)

    def test_cancel_inspection_and_failed_replacement_preserve_current_plan(self) -> None:
        self._open()
        original = self._plan()
        self.assertTrue(self.view.open_document(self.path))
        self.view.cancel_open.click()
        _wait(lambda: self.view.can_export)
        self.assertIs(self._plan(), original)
        missing = self.root / "missing.pdf"
        errors: list[str] = []
        self.view.message.connect(errors.append)
        self.assertTrue(self.view.open_document(missing))
        _wait(lambda: self.view.can_export)
        self.assertTrue(errors)
        self.assertIs(self._plan(), original)
        self.assertEqual(self.view.path, self.path)

    def test_dirty_close_requires_confirmation_and_clears_session(self) -> None:
        self._open()
        self.view.left.click()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.view.close_file.click()
            self.assertIsNotNone(self.view.plan)
            self.assertFalse(self.view.open_document(self.path))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.view.close_file.click()
        self.assertIsNone(self.view.path)
        self.assertIsNone(self.view.plan)
        self.assertIs(self.view.currentWidget(), self.view.drop)
        self.assertFalse(self.view.can_export)
        self.assertEqual(self.view.session.cached_bytes, 0)

    def test_failed_preview_stops_until_retry(self) -> None:
        self._open()
        self.path.write_bytes(self.original + b"\n")
        _wait(lambda: self.view.retry.isVisible() and not self.queue.active)
        self.view.resize(680, 310)
        self.app.processEvents()
        self.assertFalse(self.view._refresh.isActive())
        self.assertFalse(self.view.canvas.ready)
        self.path.write_bytes(self.original)
        self.view.retry.click()
        self._ready()
        self.assertFalse(self.view.retry.isVisible())

    @unittest.skipUnless(sys.platform == "win32", "页面导出需要 Windows 任务登记")
    def test_rotated_crop_cancel_apply_export_and_restore(self) -> None:
        self._open()
        self.view.right.click()
        self._ready()
        self.view.crop.click()
        self.assertFalse(self.view.can_export)
        with self.assertRaises(UserError):
            self.view.export_to(self.root)
        self.assertFalse(self.view.grid.isEnabled())
        self.assertFalse(self.view.apply_crop.isEnabled())
        QTest.keyClick(self.view.canvas, Qt.Key.Key_Escape)
        self.assertTrue(self.view.can_export)
        self.view.crop.click()
        self.app.processEvents()
        canvas = self.view.canvas
        view = canvas.view()
        start = QPointF(*view.to_screen(200, 250)).toPoint()
        end = QPointF(*view.to_screen(30, 50)).toPoint()
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(canvas, end)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=end)
        expected = view.selection((start.x(), start.y()), (end.x(), end.y()))
        self.assertEqual(canvas.selection, expected)
        self.assertTrue(self.view.apply_crop.isEnabled())
        self.view.apply_crop.click()
        self.assertEqual(self._plan().pages[0].crop, expected)
        self.assertIn("仍可恢复", self.view.notice.text())
        task_id = self.view.export_to(self.root)
        self._ready()
        terminal = [e for e in self.events if e.task_id == task_id and e.terminal]
        self.assertEqual(len(terminal), 1)
        self.assertIs(terminal[0].phase, Phase.COMPLETED, terminal[0].message)
        self.assertIs(terminal[0].kind, TaskKind.EXECUTE)
        result = terminal[0].result
        assert result and result.directory
        with PdfReader(result.directory / "页面管理.pdf") as reader:
            self.assertEqual(reader.pages[0].rotation, 90)
            actual = reader.pages[0].cropbox
            for value, wanted in zip(
                actual, (expected.left, expected.bottom, expected.right, expected.top), strict=True
            ):
                self.assertAlmostEqual(float(value), wanted, places=4)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.view.crop.click()
        self.view.reset_crop.click()
        self.assertIsNone(self._plan().pages[0].crop)
        self.assertEqual(self._plan().pages[0].rotation, 90)


if __name__ == "__main__":
    unittest.main()
