"""从主窗口到独立进程、暂存和发布的完整路径。"""

import gc
import json
import os
import tempfile
import unittest
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from PIL import Image
from pypdf import PdfReader
from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QMessageBox, QPushButton
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Limits, UserError
from pagefold.office_plan import DIFF, OCR, OFFICE, PIPELINE, PRINT, SCAN, Plan, parse_plan
from pagefold.offline import (
    COMPRESS,
    IDENTITY,
    OFFLINE,
    READER,
    REDACT,
    SIGNATURE,
    OfflineRequest,
    prepare,
)
from pagefold.offline_workspace import OfflineWorkspace
from pagefold.preferences import PreferencesStore
from pagefold.ui import Window
from pagefold.visual import configure


class OfflineTests(unittest.TestCase):
    app: QApplication

    @classmethod
    def setUpClass(cls) -> None:
        app = QApplication.instance()
        if app is None:
            app = QApplication([])
            configure(app)
        assert isinstance(app, QApplication)
        cls.app = app

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}))
        self.path = self.root / "原件.pdf"
        c = Canvas(str(self.path), pagesize=(300, 400), pageCompression=0)
        for _ in range(2):
            for i in range(70):
                c.drawString(50, 160 + i, "confidential")
            c.showPage()
        c.save()
        self.raw = self.path.read_bytes()
        self.win = Window(Limits(timeout=30), store=PreferencesStore(self.root / "settings.json"))
        self.addCleanup(self._dispose)
        self.win.resize(930, 540)
        self.win.show()
        self.app.processEvents()

    def _dispose(self) -> None:
        self.win.hide()
        self.win.queue.shutdown()
        end = monotonic() + 30
        while not self.win.queue.is_stopped and monotonic() < end:
            self.app.processEvents()
            sleep(0.01)
        self.assertTrue(self.win.queue.is_stopped)
        self.win.deleteLater()
        self.app.sendPostedEvents(self.win, QEvent.Type.DeferredDelete)
        # 对话框信号可能使 Python 包装器成环。下一例启动调度线程前在 Qt 主线程回收。
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        gc.collect()

    def _wait(self, w: OfflineWorkspace) -> None:
        end = monotonic() + 40
        while w.busy and monotonic() < end:
            self.app.processEvents()
            sleep(0.01)
        self.assertFalse(w.busy)
        self.app.processEvents()
        self.assertIsNone(self.win.current_task_id)

    def _open(self, tool: str, paths: list[str] | None = None) -> OfflineWorkspace:
        self.win.select_tool(tool)
        w = self.win.offline_workspaces[tool]
        self.win.inspect(paths or [str(self.path)])
        self._wait(w)
        self.assertIsNotNone(w.sheet, w.notice)
        self.assertTrue(w.form.isVisible())
        self.assertGreater(w.view.canvas.height(), 40)
        return w

    def _save(self, w: OfflineWorkspace) -> Path:
        self.assertTrue(self.win.action.isEnabled(), w.notice)
        self.win.action.click()
        self._wait(w)
        folder = self.win.result_path
        self.assertIsNotNone(folder, w.notice)
        assert folder
        self.assertEqual(folder.parent, self.root)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.assertFalse(w.dirty)
        target = folder / (OFFLINE[w.tool].value + ".pdf")
        self.assertTrue(target.is_file())
        return target

    def _paper(self, n: int = 0) -> Path:
        path = self.root / f"账单{n}.pdf"
        c = Canvas(str(path), pagesize=(400, 270))
        c.setFont("Helvetica-Bold", 32)
        c.drawString(36, 154, "INVOICE")
        c.drawString(36, 100, str(2026 + n))
        c.save()
        return path

    def test_ocr(self) -> None:
        w = self._open(OCR, [str(self._paper())])
        assert w.controls
        result = self._save(w)
        data = json.loads(result.with_suffix(".json").read_text("utf-8"))
        self.assertTrue(data[0]["words"])
        with PdfReader(result) as doc:
            self.assertIn("INVOICE", doc.pages[0].extract_text())
        w.controls.language.setCurrentIndex(2)
        w.controls.searchable.click()
        self.assertFalse(w.ready)
        w.controls.apply.click()
        self._wait(w)
        self.win.action.click()
        self._wait(w)
        folder = w.result_path
        assert folder
        self.assertEqual([p.suffix for p in folder.iterdir()], [".json"])

    def test_scan(self) -> None:
        w = self._open(SCAN)
        assert w.controls
        w.controls.split.click()
        w.controls.line.setValue(40)
        self.assertFalse(w.ready)
        w.controls.apply.click()
        self._wait(w)
        with PdfReader(self._save(w)) as pdf:
            self.assertEqual(len(pdf.pages), 4)

    def test_print(self) -> None:
        w = self._open(PRINT)
        assert w.controls
        w.controls.mode.setCurrentIndex(2)
        self.assertFalse(w.controls.nup.isEnabled())
        w.controls.apply.click()
        self._wait(w)
        with PdfReader(self._save(w)) as pdf:
            self.assertEqual(len(pdf.pages), 2)

    def test_compare(self) -> None:
        paths = [str(self._paper(i)) for i in range(2)]
        w = self._open(DIFF, paths)
        assert w.controls
        w.controls.switch.click()
        self._wait(w)
        self.assertEqual(w.paths[0], Path(paths[1]))
        with PdfReader(self._save(w)) as pdf:
            self.assertIn("文字内容变化", pdf.pages[0].extract_text())

    def test_office(self) -> None:
        path = self.root / "原件.md"
        path.write_text("# 账单\nPageFold 2026", encoding="utf-8")
        w = self._open(OFFICE, [str(path)])
        with PdfReader(self._save(w)) as pdf:
            self.assertIn("账单", pdf.pages[0].extract_text())
        assert w.controls
        for index, ext in enumerate(("docx", "xlsx", "pptx"), 1):
            w.controls.target.setCurrentIndex(index)
            self.win.action.click()
            self._wait(w)
            folder = w.result_path
            self.assertIsNotNone(folder, w.notice)
            assert folder
            output = folder / ("办公转换." + ext)
            self.assertTrue(output.is_file())
            w.open_files([output])
            self._wait(w)
            self.assertEqual(w.paths[0], output, w.notice)

    def test_pipeline_atomic(self) -> None:
        paths = [str(self._paper(i)) for i in range(2)]
        w = self._open(PIPELINE, paths)
        assert w.controls
        with patch.object(w.controls, "confirm", return_value=False):
            self.win.action.click()
            self.assertFalse(w.busy)
        with patch.object(w.controls, "confirm", return_value=True):
            self.win.action.click()
        self._wait(w)
        folder = w.result_path
        self.assertIsNotNone(folder, w.notice)
        assert folder
        self.assertEqual(
            sorted(p.name for p in folder.iterdir()), ["0001_流水线.pdf", "0002_流水线.pdf"]
        )
        for p in folder.iterdir():
            with PdfReader(p) as pdf:
                self.assertIn("INVOICE", pdf.pages[0].extract_text())

    def test_pipeline_edit_and_confirm(self) -> None:
        w = self._open(PIPELINE, [str(self._paper())])
        controls = w.controls
        assert controls

        def edit() -> None:
            dialog = self.app.activeModalWidget()
            if not isinstance(dialog, QDialog):
                return
            try:
                options = dialog.findChild(QComboBox)
                assert options
                options.setCurrentIndex(1)
                buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
                buttons["添加"].click()
                buttons["上移"].click()
                buttons["完成"].click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(10, edit)
        controls._edit()
        self.assertEqual(controls.steps, (SCAN, PRINT, OCR))

        def approve() -> None:
            dialog = self.app.activeModalWidget()
            if isinstance(dialog, QMessageBox):
                for btn in dialog.buttons():
                    if btn.text() == "执行全部":
                        btn.click()
                        return
                dialog.reject()

        QTimer.singleShot(10, approve)
        self.win.action.click()
        self._wait(w)
        self.assertIsNotNone(w.result_path, w.notice)

    def test_pipeline_failure_and_cancel(self) -> None:
        blank = self.root / "空白.pdf"
        c = Canvas(str(blank))
        c.showPage()
        c.save()
        w = self._open(PIPELINE, [str(self._paper()), str(blank)])
        assert w.controls
        with patch.object(w.controls, "confirm", return_value=True):
            for cancel in (False, True):
                self.win.action.click()
                if cancel:
                    key = self.win.current_task_id
                    assert key
                    self.assertTrue(self.win.queue.cancel(key))
                self._wait(w)
                self.assertIsNone(w.result_path)
                self.assertFalse(list(self.root.rglob("*流水线.pdf")))
                self.assertFalse(list(self.root.rglob("中间步骤*.pdf")))
                if not cancel:
                    self.assertIn("文件 2/2", w.notice)
        for steps in ([OCR, SCAN], ["ai.translate"], [SCAN, SCAN], []):
            with self.assertRaises(UserError):
                parse_plan({**Plan().body(), "steps": steps}).validate(PIPELINE, w.paths, True)

    def _draw(self, w: OfflineWorkspace) -> None:
        w.zoom.setValue(150)
        self.app.processEvents()
        widget = w.view.canvas
        end = QPoint(widget.width() * 4 // 5, widget.height() * 4 // 5)
        QTest.mousePress(widget, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))
        QTest.mouseMove(widget, end)
        QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, pos=end)
        self.assertTrue(w.dirty, w.notice)
        w.undo.click()
        self.assertFalse(w.dirty)
        w.redo.click()
        self.assertTrue(w.ready)

    def test_identity(self) -> None:
        paths = []
        for color in ("red", "blue"):
            img = self.root / (color + ".png")
            with Image.new("RGB", (170, 108), color) as picture:
                picture.save(img)
            paths.append(str(img))
        w = self._open(IDENTITY, paths)
        w._fields[0].setValue(90)
        self.assertFalse(w.ready)
        w._swap()
        self._wait(w)
        self.assertEqual(w.paths[0].stem, "blue")
        with PdfReader(self._save(w)) as doc:
            self.assertEqual(len(doc.pages), 1)
            self.assertEqual(len(doc.pages[0].images), 2)

    def test_compress(self) -> None:
        w = self._open(COMPRESS)
        self.assertFalse(w.lossy.isChecked())
        self.assertLess(self._save(w).stat().st_size, len(self.raw))
        self.assertIn("节省", w.notice)

    def test_reader(self) -> None:
        w = self._open(READER)
        w.page.setValue(2)
        self._wait(w)
        w.note.setText("复核")
        self._draw(w)
        self.win.select_tool(COMPRESS)
        self.win.select_tool(READER)
        saved = self._save(w)
        with PdfReader(saved) as pdf:
            self.assertFalse(pdf.pages[0].annotations)
            entries = pdf.pages[1].annotations
            assert entries
            self.assertEqual(entries[0].get_object()["/Contents"], "复核")
        w.open_files([saved])
        self._wait(w)
        w.page.setValue(2)
        self._wait(w)
        assert w.sheet
        self.assertEqual(w.sheet.notes, ("复核",))
        self.assertFalse(any(e.result and e.result.sheet for e in self.win.queue.snapshot()))

    def test_cancel_without_publication(self) -> None:
        w = self._open(REDACT)
        self._draw(w)
        with patch.object(w, "_confirm", return_value=True):
            self.win.action.click()
        key = self.win.current_task_id
        assert key
        self.assertTrue(self.win.queue.cancel(key))
        self._wait(w)
        self.assertTrue(w.dirty)
        self.assertIsNone(w.result_path)
        self.assertEqual(list(self.root.rglob("*.pdf")), [self.path])
        self.assertEqual(self.path.read_bytes(), self.raw)

    def test_signature(self) -> None:
        w = self._open(SIGNATURE)
        self._draw(w)
        with PdfReader(self._save(w)) as doc:
            entries = doc.pages[0].annotations
            assert entries
            self.assertIn("/InkList", entries[0].get_object())

    def test_redact(self) -> None:
        w = self._open(REDACT)
        self._draw(w)
        with patch.object(w, "_confirm", return_value=False):
            self.win.action.click()
            self.assertFalse(w.busy)
            self.assertIsNone(w.result_path)
        with patch.object(w, "_confirm", return_value=True), PdfReader(self._save(w)) as doc:
            for page in doc.pages:
                self.assertFalse(page.extract_text())
            self.assertIsNone(doc.metadata)

    def test_reject_stale_and_invalid_requests(self) -> None:
        w = self._open(READER)
        self._draw(w)
        self.path.write_bytes(self.raw + b"\n")
        self.win.action.click()
        self._wait(w)
        self.assertIsNone(w.result_path)
        self.assertTrue(w.notice)
        self.assertTrue(w.dirty)
        req = OfflineRequest(READER, [self.path], 1)
        invalid_cases: list[dict[str, object]] = [
            {"extra": True},
            {"destination": str(self.root)},
            {"index": True},
            {"marks": [{}]},
            {"downsample": 1},
            {"digests": ["bad"]},
        ]
        for invalid in invalid_cases:
            with self.assertRaises(UserError):
                prepare(READER, {**req.body(), **invalid}, Limits())
