"""验证具备页面能力的桌面目录和真实主窗口，旧目录仍可供外部工作进程使用。"""

import os
import sys
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from pypdf import PdfReader
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QMessageBox
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Limits, Tool
from pagefold.page_workspace import PageWorkspace
from pagefold.preferences import PreferencesStore
from pagefold.registry import (
    DEFAULT_REGISTRY,
    Availability,
    GroupSpec,
    PrivacyPolicy,
    RegistryError,
    ToolRegistry,
    ToolSpec,
)
from pagefold.requests_v2 import PAGE_TOOL, Capabilities
from pagefold.task_queue import Phase, TaskEvent, TaskKind, TaskQueue
from pagefold.ui import Window
from pagefold.visual import configure


class DesktopCatalogTests(unittest.TestCase):
    def test_capabilities_enable_only_pages_without_mutating_legacy_specs(self) -> None:
        with self.assertRaises(RegistryError):
            DEFAULT_REGISTRY.resolve(PAGE_TOOL)
        catalog = DEFAULT_REGISTRY.for_desktop((PAGE_TOOL, "ai.plan", "edit.future"))
        page = catalog.resolve(PAGE_TOOL)
        self.assertEqual(catalog.tools_for("edit"), (page,))
        self.assertEqual((page.handler_key, page.workspace_key), ("editor.pages", "pages"))
        self.assertIs(page.privacy_policy, PrivacyPolicy.LOCAL_ONLY)
        self.assertFalse(page.accepts_encrypted)
        self.assertFalse(page.supports_batch)
        self.assertIsNone(page.legacy_tool)
        self.assertIsNotNone(page.input_policy)
        assert page.input_policy is not None
        self.assertEqual(page.input_policy.extensions, frozenset({".pdf"}))
        self.assertFalse(page.input_policy.multiple)
        self.assertIs(catalog.freeze(), catalog)
        for group in DEFAULT_REGISTRY.groups():
            for spec in DEFAULT_REGISTRY.tools_for(group.id):
                self.assertIs(catalog.resolve(spec.id), spec)
        self.assertEqual(DEFAULT_REGISTRY.tools_for("edit"), ())
        self.assertEqual(catalog.tools_for("ai"), ())

    def test_absent_duplicate_and_invalid_capabilities_do_not_unlock_tools(self) -> None:
        self.assertIs(DEFAULT_REGISTRY.for_desktop(()), DEFAULT_REGISTRY)
        self.assertIs(DEFAULT_REGISTRY.for_desktop(("edit.future",)), DEFAULT_REGISTRY)
        for capabilities in (PAGE_TOOL, (PAGE_TOOL, PAGE_TOOL), ("edit.pages ",)):
            with self.assertRaises(RegistryError):
                DEFAULT_REGISTRY.for_desktop(capabilities)

    def test_frozen_registry_rejects_invalid_page_bindings(self) -> None:
        catalog = DEFAULT_REGISTRY.for_desktop((PAGE_TOOL,))
        page = catalog.resolve(PAGE_TOOL)
        assert page.input_policy is not None
        entries: list[GroupSpec | ToolSpec] = list(catalog.groups())
        for group in catalog.groups():
            entries.extend(
                spec
                for spec in catalog.tools_for(group.id, include_unavailable=True)
                if spec.id != PAGE_TOOL
            )
        for invalid in (
            replace(page, workspace_key="legacy"),
            replace(page, handler_key="documents.split"),
            replace(page, icon_key=None),
            replace(page, accepts_encrypted=True),
            replace(page, supports_batch=True),
            replace(page, legacy_tool=Tool.TEXT),
            replace(page, privacy_policy=PrivacyPolicy.AI_OPTIONAL),
            replace(page, input_policy=replace(page.input_policy, max_files=2)),
        ):
            with self.subTest(spec=invalid), self.assertRaises(RegistryError):
                ToolRegistry([*entries, invalid]).freeze()

    def test_explicitly_disabled_entry_is_not_promoted(self) -> None:
        custom = ToolRegistry(DEFAULT_REGISTRY.groups())
        for group in DEFAULT_REGISTRY.groups():
            for spec in DEFAULT_REGISTRY.tools_for(group.id, include_unavailable=True):
                if spec.id == PAGE_TOOL:
                    spec = replace(spec, availability=Availability.DISABLED)
                custom.register(spec)
        self.assertFalse(custom.freeze().for_desktop((PAGE_TOOL,)).tools_for("edit"))


def _until(predicate: Callable[[], bool]) -> None:
    deadline = monotonic() + 25
    while not predicate() and monotonic() < deadline:
        QApplication.processEvents()
        sleep(0.005)
    if not predicate():
        raise AssertionError("等待主窗口任务超时")


class PageWindowTests(unittest.TestCase):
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
            raise RuntimeError("需要 QApplication")

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}))
        self.source = self.root / "原件.pdf"
        canvas = Canvas(str(self.source), pagesize=(240, 320))
        for index in range(4):
            canvas.drawString(20, 145, f"Page {index + 1}")
            canvas.showPage()
        canvas.save()
        self.original = self.source.read_bytes()
        self.target = self.root / "输出"
        self.target.mkdir()
        self.store = PreferencesStore(self.root / "settings.json")
        self.win = self._window()
        self.events: list[TaskEvent] = []
        self.win.queue.changed.connect(self.events.append)

    def _window(
        self, queue: TaskQueue | None = None, capabilities: Capabilities | None = None
    ) -> Window:
        win = Window(
            Limits(timeout=20), store=self.store, queue=queue, worker_capabilities=capabilities
        )
        self.addCleanup(self._dispose, win)
        win.resize(930, 540)
        win.show()
        self.app.processEvents()
        return win

    def _dispose(self, win: Window) -> None:
        win.hide()
        win.queue.shutdown()
        _until(lambda: win.queue.is_stopped and win.queue.recovery is not None)
        win.close()
        win.deleteLater()
        self.app.sendPostedEvents(win, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def _select(self) -> PageWorkspace:
        win = self.win
        win.rail.set_expanded("edit", True)
        QTest.mouseClick(win.rail.tool_button(PAGE_TOOL), Qt.MouseButton.LeftButton)
        self.app.processEvents()
        page = win.page_workspace
        assert page is not None
        self.assertIs(win.workspace_stack.currentWidget(), page)
        return page

    def _open(self) -> PageWorkspace:
        page = self._select()
        self.win.inspect([str(self.source)])
        _until(lambda: page.can_export)
        self.assertTrue(self.win.action.isEnabled())
        return page

    def _result(self) -> TaskEvent:
        _until(lambda: not self.win.queue.active and self.win.current_task_id is None)
        events = [
            event for event in self.events if event.terminal and event.kind is TaskKind.EXECUTE
        ]
        self.assertEqual(len(events), 1)
        return events[0]

    def test_unconfirmed_external_queue_preserves_legacy_navigation(self) -> None:
        legacy = self._window(TaskQueue())
        with self.assertRaises(RegistryError):
            legacy.select_tool(PAGE_TOOL)
        self.assertIsNone(legacy.page_workspace)
        self.assertEqual(legacy.rail.current_tool_id, "documents.merge")
        enabled = self._window(TaskQueue(), Capabilities((PAGE_TOOL,)))
        enabled.select_tool(PAGE_TOOL)
        self.assertIsNotNone(enabled.page_workspace)

    def test_lazy_navigation_and_settings_round_trip(self) -> None:
        win = self.win
        self.assertEqual(win.workspace_stack.count(), 2)
        self.assertIsNone(win.page_workspace)
        page = self._select()
        self.assertEqual(win.workspace_stack.count(), 3)
        self.assertEqual(win.title.text(), "页面管理")
        self.assertNotIn("待开放", win.rail.group_button("edit").accessibleName())
        self.assertTrue(
            any(
                label.text() == "仅在本机处理" and label.isVisible()
                for label in win.findChildren(QLabel)
            )
        )
        self.assertTrue(page.drop.isVisible())
        self.assertTrue(win.output_box.isVisible())
        self.assertFalse(win.action.isEnabled())
        self.assertEqual(win.action.text(), "导出副本")
        win.rail.settings_button.click()
        self.assertTrue(win.editing_preferences)
        self.assertFalse(win.output_box.isVisible())
        self.assertFalse(win.rail.tool_button(PAGE_TOOL).isChecked())
        win.cancel_preferences.click()
        self.assertTrue(win.rail.tool_button(PAGE_TOOL).isChecked())
        self.assertIs(win.workspace_stack.currentWidget(), page)
        win.select(Tool.STAMP)
        self.assertTrue(win.acceptDrops())
        self.assertTrue(win.drop.isVisible())
        self.assertIs(self._select(), page)
        self.assertEqual(win.workspace_stack.count(), 3)

    def test_settings_default_manual_and_legacy_paths_are_independent(self) -> None:
        win = self.win
        page = self._open()
        self.assertEqual(win.location.text(), str(self.root))
        win.rail.settings_button.click()
        win.preferences_page.directory.setText(str(self.target))
        win.save_preferences.click()
        self.assertIs(win.workspace_stack.currentWidget(), page)
        self.assertEqual(win.location.text(), str(self.target))
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(self.root)):
            win.browse.click()
        self.assertTrue(win.reset.isVisible())
        self.assertEqual(win.location.text(), str(self.root))
        win.select(Tool.TEXT)
        self.assertEqual(win.location.text(), str(self.target))
        self.assertFalse(win.reset.isVisible())
        self._select()
        self.assertEqual(win.location.text(), str(self.root))
        win.reset.click()
        self.assertEqual(win.location.text(), str(self.target))

    def test_legacy_completion_does_not_overwrite_pages(self) -> None:
        win = self.win
        win.select(Tool.TEXT)
        win.inspect([str(self.source)])
        page = self._select()
        _until(lambda: not win.queue.active)
        self.assertTrue(page.drop.isVisible())
        self.assertFalse(win.action.isEnabled())
        self.assertEqual(win.title.text(), "页面管理")
        self.assertEqual(win.location.text(), "")
        win.select(Tool.TEXT)
        self.assertEqual(len(win.sources), 1)
        self.assertTrue(win.action.isEnabled())
        self.assertEqual(win.location.text(), str(self.root))

    def test_controls_follow_crop_mode_and_ignore_stale_button_press(self) -> None:
        win = self.win
        page = self._open()
        _until(lambda: page.canvas.ready and not win.queue.active)
        page.crop.click()
        self.assertFalse(win.action.isEnabled())
        page.cancel_crop.click()
        self.assertTrue(win.action.isEnabled())
        win._capture_action()
        page.right.click()
        win._action()
        self.assertFalse(any(e.kind is TaskKind.EXECUTE for e in self.events))
        self.assertEqual(win.history.listing.topLevelItemCount(), 1)
        self.assertEqual((win.width(), win.height()), (930, 540))
        self.assertLess(win.workspace_stack.geometry().bottom(), win.output_box.y())
        win._capture_action()
        win.select(Tool.MERGE)
        win._action()
        self.assertFalse(any(e.kind is TaskKind.EXECUTE for e in self.events))
        self.assertEqual(page.session.cached_bytes, 0)

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 受保护的导出登记")
    def test_export_via_shared_bar_and_reopen_result(self) -> None:
        win = self.win
        page = self._open()
        page.right.click()
        win._set_destination(self.target)
        win.action.click()
        self.assertTrue(win.task_row.isVisible())
        self.assertIn("页面管理", win.running_label.text())
        self.assertTrue(win.cancel_current.isEnabled())
        event = self._result()
        self.assertIs(event.phase, Phase.COMPLETED, event.message)
        self.assertTrue(win.open_folder.isVisible())
        self.assertEqual(win.status.objectName(), "success")
        self.assertEqual(win.history.listing.topLevelItemCount(), 2)
        self.assertEqual(win.bar.value(), 100)
        directory = win.result_path
        assert directory is not None
        self.assertEqual(directory.parent, self.target)
        with PdfReader(directory / "页面管理.pdf") as reader:
            self.assertEqual(reader.pages[0].rotation, 90)
        self.assertEqual(self.source.read_bytes(), self.original)
        win.select(Tool.SPLIT)
        self.assertIsNone(win.result_path)
        self._select()
        self.assertEqual(win.result_path, directory)
        self.assertFalse(win._unsaved_pages)
        page.left.click()
        self.assertIsNone(win.result_path)
        self.assertFalse(win.open_folder.isVisible())

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 受保护的导出登记")
    def test_export_finished_after_revision_change_stays_in_history(self) -> None:
        win = self.win
        page = self._open()
        win._set_destination(self.target)
        win.action.click()
        page.right.click()
        win._set_destination(self.root)
        win.select(Tool.TEXT)
        event = self._result()
        self.assertIs(event.phase, Phase.COMPLETED, event.message)
        self.assertFalse(win.open_folder.isVisible())
        self.assertEqual(win.title.text(), "提取文字")
        saved = win.history._paths[event.task_id]
        self.assertEqual(saved.parent, self.target)
        with PdfReader(saved / "页面管理.pdf") as reader:
            self.assertEqual(reader.pages[0].rotation, 0)
        self._select()
        self.assertIsNone(win.result_path)
        assert page.plan is not None
        self.assertEqual(page.plan.pages[0].rotation, 90)
        self.assertTrue(win._unsaved_pages)

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 受保护的导出登记")
    def test_cancel_from_footer_does_not_publish(self) -> None:
        win = self.win
        self._open()
        win._set_destination(self.target)
        win.action.click()
        win.cancel_current.click()
        event = self._result()
        self.assertIs(event.phase, Phase.CANCELLED)
        self.assertFalse(win.task_row.isVisible())
        self.assertTrue(win.action.isEnabled())
        self.assertFalse(win.open_folder.isVisible())
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_hidden_unsaved_edits_require_confirmation_before_exit(self) -> None:
        win = self.win
        page = self._open()
        page.left.click()
        win.select(Tool.TEXT)
        self.assertFalse(win.close())
        prompt = win.findChild(QMessageBox)
        assert prompt is not None
        self.assertIn("尚未导出", prompt.text())
        prompt.defaultButton().click()
        self.assertTrue(win.isVisible())
        self.assertIs(self._select(), page)
        self.assertTrue(page.dirty)
        self.assertFalse(win.close())
        prompt = win._close_prompt
        assert prompt is not None
        leave = next(control for control in prompt.buttons() if control.text() == "放弃编辑并退出")
        leave.click()
        _until(lambda: win.queue.is_stopped and not win.isVisible())
