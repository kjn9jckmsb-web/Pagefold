"""通过 Qt 事件循环执行真实进程。可用 PAGEFOLD_TEST_EXE 验证便携版。"""

import os
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from PIL import Image
from pypdf import PdfReader
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QDesktopServices, QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QMessageBox, QPushButton
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Job, Limits, Tool, UserError, source_dict
from pagefold.preferences import Preferences, PreferencesStore
from pagefold.registry import DEFAULT_REGISTRY, RegistryError, ToolRegistry
from pagefold.runner import Runner
from pagefold.task_queue import Phase, TaskEvent, TaskKind, TaskQueue
from pagefold.ui import Window
from pagefold.visual import configure

os.environ["QT_QPA_PLATFORM"] = "offscreen"
APP = QApplication([])
configure(APP)


class _Clock:
    """正常运行时使用单调时钟，测试超时时让下一次采样跨过任务期限。"""

    def __init__(self) -> None:
        self.step = 0.0
        self.offset = 0.0

    def __call__(self) -> float:
        self.offset += self.step
        return monotonic() + self.offset


def _terminal_events(win: Window) -> list[TaskEvent]:
    return [event for event in win.queue.snapshot() if event.terminal]


class DesktopTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.inputs: list[str] = []
        for name in ("first", "second"):
            path = self.root / f"示例_{name}.pdf"
            pdf = Canvas(str(path), pagesize=(300, 240))
            pdf.drawString(20, 100, name)
            pdf.showPage()
            pdf.save()
            self.inputs.append(str(path))
        self.store = PreferencesStore(self.root / "preferences.json")
        self.clock = _Clock()
        executable = os.getenv("PAGEFOLD_TEST_EXE")
        self.executable = Path(executable).resolve(strict=True) if executable else None
        queue = TaskQueue(
            runner_factory=partial(Runner, executable=self.executable), clock=self.clock
        )
        self.window = Window(Limits(timeout=20), store=self.store, queue=queue)
        self.events: list[TaskEvent] = []
        queue.changed.connect(self.events.append)
        self.addCleanup(self._close, self.window)
        self.window.show()
        APP.processEvents()

    def _until(self, condition: Callable[[], bool], timeout: float = 25) -> None:
        end = monotonic() + timeout
        while not condition() and monotonic() < end:
            APP.processEvents()
            # 让后台调度线程在两次事件分发之间执行 Python 回调。
            sleep(0.005)
        self.assertTrue(condition(), "等待窗口或队列事件超时")

    def _close(self, win: Window) -> None:
        win.queue.shutdown()
        self._until(lambda: win.queue.is_stopped, 6)
        self.assertFalse(win.queue.active)
        win.close()
        win.deleteLater()
        APP.sendPostedEvents(win, QEvent.Type.DeferredDelete)
        APP.processEvents()

    def wait(self) -> None:
        self._until(lambda: not self.window.queue.active)
        APP.processEvents()
        self.assertFalse(self.window.queue.active, self.window.status.text())

    def successful(self) -> None:
        self.wait()
        self.assertNotEqual(
            self.window.status.objectName(),
            "error",
            self.window.status.text(),
        )
        terminal = self.events[-1]
        self.assertIs(terminal.phase, Phase.COMPLETED)
        self.assertEqual(terminal.percent, 100)
        self.assertEqual(self.window.bar.value(), 100)
        self.assertEqual(self.window.queue.snapshot()[-1], terminal)
        self.assertEqual(terminal.tool_id, self.window.workspace.spec.id)
        self.assertEqual(sum(e.terminal and e.task_id == terminal.task_id for e in self.events), 1)

    def _prompt(self) -> QMessageBox:
        self.assertFalse(self.window.close())
        prompt = self.window.findChild(QMessageBox)
        assert prompt is not None
        self.assertTrue(prompt.isVisible())
        return prompt

    def test_close_wait_keeps_processing_and_idle_close_stops_queue(self) -> None:
        win = self.window
        stops: list[bool] = []
        win.queue.stopped.connect(lambda: stops.append(win.queue.active))
        win.inspect(self.inputs)
        prompt = self._prompt()
        self.assertEqual(prompt.defaultButton().text(), "继续等待")
        prompt.defaultButton().click()
        self.assertTrue(win.isVisible())
        self.assertTrue(win.rail.isEnabled())
        self.assertFalse(win.content.isEnabled())
        self.assertTrue(win.cancel_current.isEnabled())
        self.successful()
        self.assertEqual(len(win.sources), 2)
        self.assertFalse(stops)
        win.close()
        self._until(lambda: win.queue.is_stopped and not win.isVisible())
        self.assertEqual(stops, [False])

    def test_close_cancel_waits_for_terminal_event_before_exit(self) -> None:
        win = self.window
        order: list[str] = []

        def observe(event: TaskEvent) -> None:
            if event.terminal:
                order.append(event.phase.value)

        win.queue.changed.connect(observe)
        win.queue.stopped.connect(lambda: order.append("stopped"))
        win.inspect(self.inputs)
        prompt = self._prompt()
        leave = next(btn for btn in prompt.buttons() if btn.text() == "取消任务并退出")
        leave.click()
        self.assertTrue(win.isVisible())
        self.assertFalse(win.isEnabled())
        self.assertFalse(win.close())
        self._until(lambda: win.queue.is_stopped and not win.isVisible())
        self.assertEqual(order, [Phase.CANCELLED.value, "stopped"])
        self.assertFalse(win.sources)
        self.assertFalse(win.queue.active)

    def test_completion_while_close_prompt_is_open_keeps_result(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        self.successful()
        win.action.click()
        self._prompt()
        self.successful()
        self.assertTrue(win.isVisible())
        self.assertFalse(any(box.isVisible() for box in win.findChildren(QMessageBox)))
        self.assertTrue(win.open_folder.isVisible())
        self.assertFalse(win.queue.is_stopped)

    def test_one_inspection_per_tool_and_unrelated_events_are_ignored(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        queued = self.events[0]
        self.assertIs(queued.phase, Phase.QUEUED)
        self.assertIs(queued.kind, TaskKind.INSPECT)
        self.assertEqual(win.bar.maximum(), 0)
        self.assertTrue(win.bar.isVisible())
        self.assertFalse(win.browse.isEnabled())
        win.inspect(self.inputs[:1])
        self.assertEqual(len(win.queue.snapshot()), 1)
        status = win.status.text()
        for unrelated in (
            replace(queued, task_id="another"),
            replace(queued, revision=queued.revision + 1),
            replace(queued, tool_id="documents.text"),
            replace(queued, kind=TaskKind.EXECUTE),
        ):
            # 仅向窗口注入错误回执，队列观察者仍应只收到真实任务的唯一终态。
            win._task_event(replace(unrelated, phase=Phase.FAILED, message="迟到的回执"))
            self.assertEqual(win.status.text(), status)
            self.assertTrue(win.rail.isEnabled())
            self.assertFalse(win.content.isEnabled())
        self.successful()
        self.assertFalse(win.bar.isVisible())
        self.assertTrue(win.browse.isEnabled())
        win.action.click()
        write = self.events[-1]
        self.assertIs(write.kind, TaskKind.EXECUTE)
        self.assertNotEqual(write.task_id, queued.task_id)
        self.assertEqual(win.bar.value(), 0)
        self.successful()
        self.assertEqual(self.events[-1].task_id, write.task_id)
        self.assertEqual(len(list(self.root.glob("合并 PDF_*"))), 1)

    def test_queue_submit_error_restores_controls_and_allows_retry(self) -> None:
        win = self.window
        with patch.object(win.queue, "submit", side_effect=UserError("无法提交任务")):
            win.inspect(self.inputs)
        self.assertEqual(win.status.text(), "无法提交任务")
        self.assertTrue(win.rail.isEnabled())
        self.assertTrue(win.workspace_stack.isEnabled())
        self.assertFalse(win.bar.isVisible())
        self.assertFalse(win.queue.active)
        win.inspect(self.inputs)
        self.successful()
        self.assertTrue(win.action.isEnabled())

    def test_releasing_cancel_after_preflight_does_not_start_a_write(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        QTest.mousePress(win.cancel_current, Qt.MouseButton.LeftButton)
        self.assertTrue(win.cancel_current.isDown())
        self.successful()
        QTest.mouseRelease(win.cancel_current, Qt.MouseButton.LeftButton)
        self.assertFalse(win.queue.active)
        self.assertEqual(len(win.queue.snapshot()), 1)
        self.assertIs(win.queue.snapshot()[0].kind, TaskKind.INSPECT)
        self.assertTrue(win.action.isEnabled())
        self.assertFalse(any(child.is_dir() for child in self.root.iterdir()))

    def test_window_limit_snapshot_is_independent_of_later_environment_changes(self) -> None:
        win = self.window
        with patch.dict(os.environ, {"PAGEFOLD_MAX_PAGES": "1"}):
            win.inspect(self.inputs)
            self.successful()
            win.action.click()
            self.successful()
            self.assertEqual(os.environ["PAGEFOLD_MAX_PAGES"], "1")
        self.assertEqual(len(win.sources), 2)
        self.assertTrue(win.open_folder.isVisible())

    def test_cancel_preserves_privacy_warning_and_rejects_late_progress(self) -> None:
        win = self.window
        win.privacy.enable_remote()
        win.inspect(self.inputs)
        task = self.events[-1]
        win.cancel_current.click()
        self.assertIs(self.events[-1].phase, Phase.CANCELLING)
        self.assertFalse(win.cancel_current.isEnabled())
        self.assertFalse(win.action.isEnabled())
        win._task_event(
            replace(task, phase=Phase.INSPECTING, message="过期进度", completed=90, total=100)
        )
        self.assertIn("正在取消", win.running_label.text())
        self.wait()
        self.assertIs(self.events[-1].phase, Phase.CANCELLED)
        self.assertEqual(win.privacy_badge.caption.text(), "联网 AI · 未发送")
        self.assertTrue(win.privacy_bar.isVisible())
        self.assertTrue(win.rail.isEnabled())

    def test_cross_tool_fifo_preserves_the_foreground_draft_and_status(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        merge_id = win.current_task_id
        win.select(Tool.SPLIT)
        win.inspect(self.inputs[:1])
        win.select(Tool.TEXT)
        win.settings.ranges.setText("1-")
        before = win.status.text()
        self.assertEqual(win.current_task_id, merge_id)
        self.assertIn("合并 PDF", win.running_label.text())
        self.assertIn("等待 1 项", win.waiting_label.text())
        self.assertTrue(win.content.isEnabled())
        self.assertTrue(win.settings.isEnabled())
        self.wait()
        self.assertEqual(win.settings.ranges.text(), "1-")
        self.assertEqual(win.status.text(), before)
        self.assertIs(win.tool, Tool.TEXT)
        self.assertFalse(win.sources)
        self.assertFalse(win.task_row.isVisible())
        self.assertTrue(win.show_history.isVisible())
        win.select(Tool.MERGE)
        self.assertEqual(len(win.sources), 2)
        win.action.click()
        win.select(Tool.SPLIT)
        self.assertEqual(len(win.sources), 1)
        self.assertEqual(win.action.text(), "加入队列")
        win.action.click()
        win.select(Tool.TEXT)
        self.wait()
        self.assertIsNone(win.result_path)
        self.assertFalse(win.open_folder.isVisible())
        self.assertEqual(win.settings.ranges.text(), "1-")
        terminals = [event for event in self.events if event.terminal]
        self.assertEqual(
            [event.task_id for event in terminals],
            [event.task_id for event in win.queue.snapshot()],
        )
        self.assertEqual(
            [event.kind for event in terminals],
            [TaskKind.INSPECT, TaskKind.INSPECT, TaskKind.EXECUTE, TaskKind.EXECUTE],
        )
        for tool, event in zip((Tool.MERGE, Tool.SPLIT), terminals[2:], strict=True):
            win.select(tool)
            self.assertIs(event.phase, Phase.COMPLETED)
            assert event.result is not None
            self.assertEqual(win.result_path, event.result.directory)
            self.assertTrue(win.open_folder.isVisible())

    def test_history_cancels_only_selected_waiting_task(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        first = win.current_task_id
        win.select(Tool.SPLIT)
        win.inspect(self.inputs[:1])
        win.select(Tool.TEXT)
        win.inspect(self.inputs[1:])
        win.show_history.click()
        history = win.history
        self.assertTrue(history.isVisible())
        self.assertEqual(history.listing.topLevelItemCount(), 3)
        target = history.listing.topLevelItem(1)
        assert target is not None
        history.listing.setCurrentItem(target)
        self.assertTrue(history.cancel.isEnabled())
        history.cancel.click()
        self.assertFalse(history.cancel.isEnabled())
        self.assertEqual(win.current_task_id, first)
        self.assertIn("合并 PDF", win.running_label.text())
        self.wait()
        self.assertEqual(
            [e.phase for e in _terminal_events(win)],
            [Phase.COMPLETED, Phase.CANCELLED, Phase.COMPLETED],
        )
        self.assertEqual(target.text(2), "已取消")
        self.assertFalse(history.open_folder.isEnabled())
        self.assertEqual(win.sources[0].path, self.inputs[1])
        history.close()
        win.select(Tool.SPLIT)
        self.assertIn("取消", win.status.text())
        self.assertTrue(win.content.isEnabled())
        self.assertFalse(win.sources)

    def test_switching_tools_does_not_retarget_current_cancel(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        win.select(Tool.STAMP)
        win.inspect(self.inputs[:1])
        win.cancel_current.click()
        self.assertIn("正在取消", win.running_label.text())
        self.wait()
        self.assertEqual(
            [e.phase for e in _terminal_events(win)], [Phase.CANCELLED, Phase.COMPLETED]
        )
        self.assertIs(win.tool, Tool.STAMP)
        self.assertEqual(len(win.sources), 1)
        self.assertTrue(win.action.isEnabled())
        win.select(Tool.MERGE)
        self.assertFalse(win.sources)
        self.assertIn("取消", win.status.text())

    def test_release_after_task_turnover_does_not_cancel_the_next_task(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        first, second = win.queue.snapshot()
        QTest.mousePress(win.cancel_current, Qt.MouseButton.LeftButton)
        self.assertEqual(win.current_task_id, first.task_id)
        self._until(lambda: win.current_task_id != first.task_id)
        self.assertEqual(win.current_task_id, second.task_id)
        QTest.mouseRelease(win.cancel_current, Qt.MouseButton.LeftButton)
        self.wait()
        self.assertEqual(
            [event.phase for event in _terminal_events(win)], [Phase.COMPLETED, Phase.COMPLETED]
        )

    def test_history_selection_change_while_pressed_is_safe(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        win.show_history.click()
        panel = win.history
        QTest.mousePress(panel.cancel, Qt.MouseButton.LeftButton)
        target = panel.listing.topLevelItem(1)
        assert target is not None
        panel.listing.setCurrentItem(target)
        QTest.mouseRelease(panel.cancel, Qt.MouseButton.LeftButton)
        panel.close()
        self.wait()
        self.assertEqual(
            [event.phase for event in _terminal_events(win)], [Phase.COMPLETED, Phase.COMPLETED]
        )

    def test_old_writes_use_their_own_directories_and_are_openable_from_history(self) -> None:
        win = self.window
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        self.successful()
        old = self.root / "旧目录"
        new = self.root / "新目录"
        old.mkdir()
        new.mkdir()
        with patch.object(QFileDialog, "getExistingDirectory", side_effect=[str(old), str(new)]):
            win.browse.click()
            win.action.click()
            self.assertTrue(win.browse.isEnabled())
            self.assertTrue(win.settings.isEnabled())
            win.browse.click()
            win.action.click()
        win.settings.ranges.setText("1")
        current_revision = win.workspace.revision
        self.wait()
        self.assertIsNone(win.result_path)
        self.assertFalse(win.open_folder.isVisible())
        self.assertEqual(win.workspace.revision, current_revision)
        self.assertEqual(win.location.text(), str(new))
        self.assertEqual(win.settings.ranges.text(), "1")
        win.show_history.click()
        history = win.history
        for row, destination in enumerate((old, new), 1):
            event = win.queue.snapshot()[row]
            assert event.result is not None and event.result.directory is not None
            directory = event.result.directory
            self.assertEqual(directory.parent, destination)
            self.assertEqual(len(list(directory.glob("*.txt"))), 1)
            item = history.listing.topLevelItem(row)
            assert item is not None
            history.listing.setCurrentItem(item)
            self.assertIn("草稿已变化", history.detail.toPlainText())
            self.assertTrue(history.open_folder.isEnabled())
            with patch.object(QDesktopServices, "openUrl", return_value=True) as opened:
                history.open_folder.click()
                opened.assert_called_once()
                self.assertEqual(Path(opened.call_args.args[0].toLocalFile()), directory)
        history.close()
        self.assertIsNone(win.result_path)

    def test_default_directory_change_while_queued_keeps_frozen_destination(self) -> None:
        win = self.window
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        self.successful()
        win.select(Tool.MERGE)
        win.inspect(self.inputs)
        win.select(Tool.TEXT)
        win.action.click()
        target = self.root / "新默认位置"
        target.mkdir()
        win.rail.settings_button.click()
        win.preferences_page.directory.setText(str(target))
        win.save_preferences.click()
        self.assertFalse(win.editing_preferences)
        self.assertEqual(win.location.text(), str(target))
        self.wait()
        old = win.queue.snapshot()[-1].result
        assert old is not None and old.directory is not None
        self.assertEqual(old.directory.parent, self.root)
        self.assertFalse(list(target.iterdir()))
        self.assertIsNone(win.result_path)
        win.select(Tool.MERGE)
        self.assertEqual(len(win.sources), 2)
        self.assertEqual(win.location.text(), str(target))
        win.action.click()
        self.successful()
        assert win.result_path is not None
        self.assertEqual(win.result_path.parent, target)

    def test_background_failure_does_not_overwrite_unsaved_settings(self) -> None:
        win = self.window
        win.select(Tool.TEXT)
        win.inspect([str(self.root / "缺失.pdf")])
        win.rail.settings_button.click()
        win.preferences_page.directory.setText(str(self.root))
        previous = win.status.text()
        self.wait()
        self.assertTrue(win.editing_preferences)
        self.assertEqual(win.status.text(), previous)
        self.assertEqual(win.preferences_page.directory.text(), str(self.root))
        win.cancel_preferences.click()
        self.assertEqual(win.status.objectName(), "error")
        self.assertFalse(win.sources)
        self.assertTrue(win.content.isEnabled())

    def test_exit_cancels_all_unfinished_tasks(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        win.select(Tool.STAMP)
        win.inspect(self.inputs[1:])
        win.select(Tool.COMPOSE)
        prompt = self._prompt()
        self.assertIn("全部", prompt.text())
        next(btn for btn in prompt.buttons() if btn.text() == "取消任务并退出").click()
        self._until(lambda: win.queue.is_stopped and not win.isVisible())
        self.assertEqual([e.phase for e in _terminal_events(win)], [Phase.CANCELLED] * 3)

    def test_combined_limit_failure_keeps_selection_and_new_default(self) -> None:
        queue = TaskQueue(runner_factory=partial(Runner, executable=self.executable))
        win = Window(Limits(pages=1, timeout=20), store=self.store, queue=queue)
        self.addCleanup(self._close, win)
        win.show()
        win.inspect(self.inputs[:1])
        self._until(lambda: not queue.active)
        self.assertEqual(len(win.sources), 1)
        win.inspect(self.inputs[1:])
        win.rail.settings_button.click()
        target = self.root / "新默认目录"
        target.mkdir()
        win.preferences_page.directory.setText(str(target))
        win.save_preferences.click()
        self._until(lambda: not queue.active)
        self.assertEqual([s.path for s in win.sources], self.inputs[:1])
        self.assertIn("总页数", win.status.text())
        self.assertEqual(win.location.text(), str(target))
        self.assertFalse(win.action.isEnabled())
        win.show_history.click()
        self.assertIn("总页数", win.history.detail.toPlainText())
        self.assertFalse(win.history.open_folder.isEnabled())

    def test_queue_layout_keeps_privacy_and_controls_visible(self) -> None:
        win = self.window
        win.privacy.enable_remote()
        win.inspect(self.inputs)
        win.select(Tool.UNSTAMP)
        for size in ((930, 540), (1060, 708)):
            win.resize(*size)
            APP.processEvents()
            self.assertEqual((win.width(), win.height()), size)
            for control in (
                win.drop.pick,
                win.location,
                win.action,
                win.privacy_bar,
                win.cancel_current,
                win.running_label,
                win.show_history,
            ):
                self.assertTrue(control.isVisible())
                bounds = control.rect().translated(control.mapTo(win, control.rect().topLeft()))
                self.assertTrue(win.rect().contains(bounds), control.objectName())
            self.assertLess(win.privacy_bar.geometry().bottom(), win.task_row.y())
        self.wait()
        self.assertTrue(win.privacy_bar.isVisible())
        self.assertFalse(win.task_row.isVisible())

    def test_navigation_and_shared_workspace(self) -> None:
        win = self.window
        self.assertEqual(win.rail.current_tool_id, "documents.merge")
        self.assertEqual(win.workspace_stack.count(), 2)
        self.assertTrue(win.rail.group_button("documents").isChecked())
        self.assertTrue(win.rail.settings_button.isEnabled())
        win.rail.settings_button.click()
        self.assertTrue(win.preferences_page.isVisible())
        self.assertFalse(win.output_box.isVisible())
        win.cancel_preferences.click()
        self.assertIs(win.tool, Tool.MERGE)
        self.assertTrue(win.drop.isVisible())
        with patch.object(QMessageBox, "information") as help_dialog:
            win.rail.help_button.click()
            help_dialog.assert_called_once()
        for group in DEFAULT_REGISTRY.groups():
            win.rail.set_expanded(group.id, True)
            for spec in DEFAULT_REGISTRY.tools_for(group.id):
                with self.subTest(tool=spec.id):
                    nav = win.rail.tool_button(spec.id)
                    nav.click()
                    APP.processEvents()
                    self.assertTrue(nav.isChecked())
                    self.assertIs(win.workspace.spec, spec)
                    self.assertIs(win.tool, spec.legacy_tool)
                    self.assertEqual(win.title.text(), spec.title)
                    self.assertEqual(win.subtitle.text(), spec.description)
                    self.assertEqual(win.action.text(), spec.action_label)
                    self.assertEqual(win.settings.isVisible(), win.tool != Tool.MERGE)
                    self.assertIs(win.content.currentWidget(), win.drop)
                    self.assertFalse(win.action.isEnabled())
        current = win.workspace
        with self.assertRaises(RegistryError):
            win.select_tool("ai.plan")
        with self.assertRaises(KeyError):
            win.select_tool("missing.tool")
        self.assertIs(win.workspace, current)
        self.assertEqual(win.rail.current_tool_id, current.spec.id)

    def _another_window(self) -> Window:
        other = Window(Limits(timeout=20), store=self.store)
        self.addCleanup(self._close, other)
        other.show()
        other.activateWindow()
        APP.processEvents()
        return other

    def test_settings_layout_and_unavailable_features(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        page = win.preferences_page
        self.assertEqual(win.title.text(), "设置")
        self.assertFalse(win.acceptDrops())
        self.assertFalse(win.output_box.isVisible())
        self.assertTrue(win.rail.settings_button.isChecked())
        self.assertFalse(win.nav[Tool.MERGE].isChecked())
        self.assertEqual(page.tabs.count(), 4)
        self.assertEqual(len(page.shortcuts), 7)
        self.assertFalse(page.ollama.isEnabled())
        self.assertFalse(page.byok.isEnabled())
        labels = {widget.text() for widget in page.findChildren(QLabel)}
        self.assertIn("20 秒", labels)
        self.assertIn("启动参数", labels)
        for size in ((930, 540), (1060, 708)):
            win.resize(*size)
            for index in range(page.tabs.count()):
                with self.subTest(size=size, tab=index):
                    page.tabs.setCurrentIndex(index)
                    APP.processEvents()
                    self.assertEqual((win.width(), win.height()), size)
                    bar = page.tabs.tabBar()
                    self.assertTrue(bar.rect().contains(bar.tabRect(index)))
                    self.assertTrue(win.save_preferences.isVisible())
                    self.assertTrue(win.cancel_preferences.isVisible())
                    self.assertFalse(win.action.isVisible())
                    self.assertLess(
                        win.workspace_stack.geometry().bottom(), win.preference_actions.y()
                    )
        win.inspect(self.inputs)
        self.assertFalse(win.queue.active)
        win.nav[Tool.MERGE].click()
        self.assertFalse(win.editing_preferences)
        self.assertTrue(win.acceptDrops())
        self.assertTrue(win.nav[Tool.MERGE].isChecked())

    def test_cancel_discards_only_settings_draft(self) -> None:
        win = self.window
        win.select(Tool.TEXT)
        win.settings.ranges.setText("1")
        win.inspect(self.inputs[:1])
        self.successful()
        win.action.click()
        self.successful()
        result = win.result_path
        self.assertIsNotNone(result)
        revision = win.workspace.revision
        win.rail.settings_button.click()
        page = win.preferences_page
        page.directory.setText(str(self.root))
        page.shortcuts["documents.merge"].setKeySequence(QKeySequence("Ctrl+1"))
        win.rail.settings_button.click()
        self.assertEqual(page.directory.text(), str(self.root))
        self.assertFalse(win.open_folder.isVisible())
        win.cancel_preferences.click()
        self.assertIs(win.tool, Tool.TEXT)
        self.assertEqual(win.result_path, result)
        self.assertEqual(win.workspace.revision, revision)
        self.assertTrue(win.open_folder.isVisible())
        self.assertEqual(win.settings.ranges.text(), "1")
        win.rail.settings_button.click()
        self.assertEqual(page.directory.text(), "")
        self.assertTrue(page.shortcuts["documents.merge"].keySequence().isEmpty())
        win.nav[Tool.SPLIT].click()
        self.assertIs(win.tool, Tool.SPLIT)
        self.assertFalse(win.editing_preferences)
        self.assertFalse(self.store.path.exists())

    def test_default_destination_reaches_worker_manual_choice_wins(self) -> None:
        win = self.window
        default = self.root / "默认位置"
        default.mkdir()
        manual = self.root / "手选位置"
        manual.mkdir()
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        self.successful()
        win.rail.settings_button.click()
        page = win.preferences_page
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(default)):
            page.browse.click()
        win.save_preferences.click()
        self.assertEqual(self.store.load().preferences.default_directory, default)
        self.assertEqual(win.location.text(), str(default))
        self.assertFalse(win.reset.isVisible())
        win.action.click()
        self.successful()
        assert win.result_path is not None
        self.assertEqual(win.result_path.parent, default)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(manual)):
            win.browse.click()
        win.select(Tool.SPLIT)
        self.assertEqual(win.location.text(), str(default))
        win.rail.settings_button.click()
        page.reset_directory.click()
        win.save_preferences.click()
        self.assertEqual(win.location.text(), "")
        win.select(Tool.TEXT)
        self.assertTrue(win.reset.isVisible())
        self.assertEqual(win.location.text(), str(manual))
        win.action.click()
        self.successful()
        assert win.result_path is not None
        self.assertEqual(win.result_path.parent, manual)
        win.reset.click()
        self.assertEqual(win.location.text(), str(self.root))
        self.assertIsNone(win.result_path)

    def test_invalid_default_does_not_commit_or_redirect(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        page = win.preferences_page
        for invalid in ("relative", str(self.root / "缺失"), self.inputs[0]):
            with self.subTest(path=invalid):
                page.directory.setText(invalid)
                win.save_preferences.click()
                self.assertTrue(win.editing_preferences)
                self.assertEqual(win.status.objectName(), "error")
                self.assertFalse(self.store.path.exists())
        folder = self.root / "移动前"
        folder.mkdir()
        page.directory.setText(str(folder))
        win.save_preferences.click()
        folder.rename(self.root / "移动后")
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        self.successful()
        win.action.click()
        self.wait()
        self.assertEqual(win.status.objectName(), "error")
        self.assertIsNone(win.result_path)
        self.assertEqual(win.location.text(), str(folder))
        self.assertFalse(list(self.root.glob("提取文字_*")))

    def test_shortcuts_record_validate_rebind_and_clear(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        page = win.preferences_page
        page.tabs.setCurrentIndex(1)
        edit = page.shortcuts["security.unstamp"]
        edit.setFocus()
        QTest.keyClick(edit, Qt.Key.Key_U, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(edit.keySequence().toString(), "Ctrl+U")
        second = page.shortcuts["documents.text"]
        second.setKeySequence(QKeySequence("Ctrl+U"))
        win.save_preferences.click()
        self.assertIn("同一快捷键", win.status.text())
        self.assertFalse(self.store.path.exists())
        second.setKeySequence(QKeySequence("Ctrl+C"))
        win.save_preferences.click()
        self.assertTrue(win.editing_preferences)
        self.assertEqual(win.status.objectName(), "error")
        second.clear()
        win.save_preferences.click()
        QTest.keyClick(win, Qt.Key.Key_U, Qt.KeyboardModifier.ControlModifier)
        self.assertIs(win.tool, Tool.UNSTAMP)
        win.rail.settings_button.click()
        page.tabs.setCurrentIndex(1)
        second.setFocus()
        QTest.keyClick(second, Qt.Key.Key_U, Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(win.editing_preferences)
        self.assertEqual(second.keySequence().toString(), "Ctrl+U")
        edit.clear()
        win.save_preferences.click()
        QTest.keyClick(win, Qt.Key.Key_U, Qt.KeyboardModifier.ControlModifier)
        self.assertIs(win.tool, Tool.TEXT)
        win.rail.settings_button.click()
        page.reset_shortcuts.click()
        win.save_preferences.click()
        win.select(Tool.MERGE)
        QTest.keyClick(win, Qt.Key.Key_U, Qt.KeyboardModifier.ControlModifier)
        self.assertIs(win.tool, Tool.MERGE)
        self.assertFalse(self.store.load().preferences.shortcuts)

    def test_restart_restores_approved_settings_and_collapsed_selection(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        page = win.preferences_page
        page.directory.setText(str(self.root))
        page.shortcuts["convert.compose"].setKeySequence(QKeySequence("F8"))
        win.save_preferences.click()
        win.rail.set_expanded("documents", False)
        win.rail.set_expanded("ai", True)
        win.close()
        other = self._another_window()
        self.assertEqual(other.location.text(), str(self.root))
        self.assertFalse(other.rail.group_button("documents").isChecked())
        self.assertTrue(other.rail.group_button("ai").isChecked())
        self.assertIs(other.tool, Tool.MERGE)
        QTest.keyClick(other, Qt.Key.Key_F8)
        self.assertIs(other.tool, Tool.COMPOSE)
        self.assertTrue(other.rail.group_button("convert").isChecked())

    def test_expansion_autosave_ignores_uncommitted_changes(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        win.preferences_page.directory.setText(str(self.root))
        win.rail.group_button("security").click()
        for _ in range(40):
            if self.store.path.exists():
                break
            QTest.qWait(50)
        preferences = self.store.load().preferences
        self.assertTrue(preferences.expansion["security"])
        self.assertIsNone(preferences.default_directory)
        win.save_preferences.click()
        self.assertFalse(win.editing_preferences)
        self.assertEqual(self.store.load().preferences.default_directory, self.root)

    def test_damaged_config_survives_reload_and_close(self) -> None:
        self.store.path.write_bytes(b'{"version":5}')
        win = self._another_window()
        self.assertIn("版本", win.status.text())
        win.rail.settings_button.click()
        self.assertFalse(win.save_preferences.isEnabled())
        win.rail.group_button("convert").click()
        win.close()
        self.assertEqual(self.store.path.read_bytes(), b'{"version":5}')
        self.store.path.write_bytes(b'{"version":1}')
        win.show()
        win.reload_preferences.click()
        self.assertTrue(win.save_preferences.isEnabled())
        self.assertTrue(win.preferences_page.isEnabled())

    def test_stale_settings_require_reload_and_keep_unavailable_fields(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        external = Preferences(ai_provider="byok", theme="dark", limits={"max_mb": 12})
        self.store.save(external, previous=self.store.load())
        win.save_preferences.click()
        self.assertTrue(win.editing_preferences)
        self.assertIn("重新加载", win.status.text())
        win.reload_preferences.click()
        win.preferences_page.directory.setText(str(self.root))
        win.save_preferences.click()
        self.assertFalse(win.editing_preferences)
        self.assertEqual(self.store.load().preferences.default_directory, self.root)
        self.assertEqual(win.limits.max_bytes, 128 * 1024**2)
        self.assertEqual(win.loaded.preferences.limits, external.limits)
        self.assertEqual(win.loaded.preferences.ai_provider, "byok")
        self.assertEqual(win.loaded.preferences.theme, "dark")

    def test_shortcuts_and_settings_stay_available_during_inspection(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        win.preferences_page.shortcuts["documents.text"].setKeySequence(QKeySequence("F8"))
        win.save_preferences.click()
        win.inspect(self.inputs)
        win.rail.settings_button.click()
        self.assertTrue(win.editing_preferences)
        QTest.keyClick(win, Qt.Key.Key_F8)
        self.assertIs(win.tool, Tool.MERGE)
        win.cancel_preferences.click()
        QTest.keyClick(win, Qt.Key.Key_F8)
        self.assertIs(win.tool, Tool.TEXT)
        self.assertTrue(win.content.isEnabled())
        self.wait()
        self.assertIs(win.tool, Tool.TEXT)
        self.assertFalse(win.sources)
        win.select(Tool.MERGE)
        self.assertEqual(len(win.sources), 2)

    def test_read_only_limits_use_startup_environment(self) -> None:
        with patch.dict(os.environ, {"PAGEFOLD_MAX_MB": "96", "PAGEFOLD_TIMEOUT": "90"}):
            win = Window(Limits.from_env(), store=self.store)
        self.addCleanup(self._close, win)
        win.show()
        win.rail.settings_button.click()
        page = win.preferences_page
        page.tabs.setCurrentIndex(2)
        APP.processEvents()
        panel = page.tabs.currentWidget()
        labels = {widget.text() for widget in panel.findChildren(QLabel)}
        self.assertTrue({"96 MiB", "90 秒", "PAGEFOLD_MAX_MB", "PAGEFOLD_TIMEOUT"} <= labels)
        self.assertFalse(panel.findChildren(QPushButton))
        win.cancel_preferences.click()
        self.assertIn("96 MB", win.drop.tip.text())

    def test_settings_save_failure_keeps_the_draft_and_old_bindings(self) -> None:
        win = self.window
        win.rail.settings_button.click()
        page = win.preferences_page
        page.directory.setText(str(self.root))
        page.shortcuts["documents.text"].setKeySequence(QKeySequence("F8"))
        with patch.object(self.store, "save", side_effect=UserError("磁盘空间不足")):
            win.save_preferences.click()
        self.assertTrue(win.editing_preferences)
        self.assertEqual(page.directory.text(), str(self.root))
        self.assertIn("磁盘空间不足", win.status.text())
        self.assertFalse(self.store.path.exists())
        QTest.keyClick(win, Qt.Key.Key_Escape)
        self.assertFalse(win.editing_preferences)
        self.assertEqual(win.location.text(), "")
        QTest.keyClick(win, Qt.Key.Key_F8)
        self.assertIs(win.tool, Tool.MERGE)

    def test_custom_registry_changes_display_but_preserves_protocol(self) -> None:
        registry = ToolRegistry(DEFAULT_REGISTRY.groups())
        for group in DEFAULT_REGISTRY.groups():
            for spec in DEFAULT_REGISTRY.tools_for(group.id, include_unavailable=True):
                if spec.legacy_tool is Tool.TEXT:
                    spec = replace(
                        spec,
                        title="导出正文",
                        description="读取选中的页面。",
                        action_label="生成 TXT",
                    )
                registry.register(spec)
        win = Window(Limits(), registry=registry.freeze(), store=self.store)
        self.addCleanup(self._close, win)
        win.show()
        APP.processEvents()
        nav = win.rail.tool_button("documents.text")
        QTest.mouseClick(nav, Qt.MouseButton.LeftButton)
        self.assertEqual(nav.accessibleName(), "导出正文")
        self.assertEqual(win.title.text(), "导出正文")
        self.assertEqual(win.subtitle.text(), "读取选中的页面。")
        self.assertEqual(win.action.text(), "生成 TXT")
        self.assertTrue(win.settings.ranges.isVisible())
        self.assertEqual(win.workspace.inspect(self.inputs[:1]).payload()["tool"], "提取文字")

    def test_layout_keeps_common_controls_visible(self) -> None:
        win = self.window
        badge = next(label for label in win.findChildren(QLabel) if label.text() == "仅在本机处理")
        for width, height in ((930, 540), (1060, 708)):
            for tool in Tool:
                with self.subTest(size=(width, height), tool=tool):
                    win.resize(width, height)
                    win.select(tool)
                    APP.processEvents()
                    self.assertEqual((win.width(), win.height()), (width, height))
                    for control in (
                        win.rail.settings_button,
                        win.rail.help_button,
                        badge,
                        win.drop.pick,
                        win.location,
                        win.action,
                        win.status,
                    ):
                        self.assertTrue(control.isVisible())
                        bounds = control.rect().translated(
                            control.mapTo(win, control.rect().topLeft())
                        )
                        self.assertTrue(win.rect().contains(bounds), control.objectName())
                    self.assertGreaterEqual(badge.width(), badge.sizeHint().width())
                    self.assertLess(
                        win.workspace_stack.geometry().bottom(),
                        win.action.mapTo(win, win.action.rect().topLeft()).y(),
                    )

    def test_drafts_restore_hidden_fields_and_preserve_revision(self) -> None:
        win = self.window
        panel = win.settings
        win.select(Tool.SPLIT)
        panel.interval.setValue(7)
        panel.mode.setCurrentIndex(1)
        panel.ranges.setText("1-")
        panel.mode.setCurrentIndex(0)
        self.assertEqual(win.workspace.draft.values(win.tool), {"every": 7})
        split = win.workspace
        revision = split.revision
        win.select(Tool.TEXT)
        self.assertEqual(panel.ranges.text(), "")
        panel.ranges.setText("3")
        win.select(Tool.SPLIT)
        self.assertIs(win.workspace, split)
        self.assertEqual(split.revision, revision)
        self.assertEqual(panel.interval.value(), 7)
        self.assertFalse(panel.ranges.isVisible())
        panel.mode.setCurrentIndex(1)
        self.assertEqual(panel.ranges.text(), "1-")
        self.assertEqual(win.workspace.draft.values(win.tool), {"pages": "1-"})
        win.select(Tool.TEXT)
        self.assertEqual(panel.ranges.text(), "3")
        win.select(Tool.UNSTAMP)
        panel.removal.setCurrentIndex(1)
        panel.target.setText("仅供审阅")
        panel.removal.setCurrentIndex(0)
        win.select(Tool.MERGE)
        win.select(Tool.UNSTAMP)
        self.assertEqual(win.workspace.draft.values(win.tool), {"pages": ""})
        panel.removal.setCurrentIndex(1)
        self.assertIn("正文", win.subtitle.text())
        self.assertEqual(panel.target.text(), "仅供审阅")

    def test_watermark_and_image_options_are_isolated(self) -> None:
        win = self.window
        panel = win.settings
        win.select(Tool.STAMP)
        panel.watermark.setText("审阅")
        panel.angle.setValue(-45)
        panel.opacity.setValue(50)
        panel.ranges.setText("1")
        win.select(Tool.RENDER)
        panel.format.setCurrentIndex(1)
        panel.dpi.setValue(220)
        win.select(Tool.COMPOSE)
        panel.paper.setCurrentIndex(1)
        for tool, expected in (
            (Tool.STAMP, {"text": "审阅", "angle": -45, "opacity": 50, "pages": "1"}),
            (Tool.COMPOSE, {"paper": "natural"}),
            (Tool.RENDER, {"format": "JPEG", "dpi": 220, "pages": ""}),
        ):
            with self.subTest(tool=tool):
                win.select(tool)
                self.assertEqual(panel.draft(), win.workspace.draft)
                self.assertEqual(panel.draft().values(tool), expected)

    def test_order_and_merge(self) -> None:
        win = self.window
        self.assertFalse(win.action.isEnabled())
        win.inspect(self.inputs)
        self.assertTrue(win.rail.isEnabled())
        self.assertTrue(win.workspace_stack.isEnabled())
        self.assertFalse(win.content.isEnabled())
        win.nav[Tool.SPLIT].click()
        self.assertTrue(win.content.isEnabled())
        win.select(Tool.TEXT)
        self.assertEqual(win.rail.current_tool_id, "documents.text")
        self.assertIn("合并 PDF", win.running_label.text())
        win.select(Tool.MERGE)
        self.assertIs(win.tool, Tool.MERGE)
        self.successful()
        self.assertEqual(win.files.count(), 2)
        row = win.files.itemWidget(win.files.item(1))
        arrows = [btn for btn in row.findChildren(QPushButton) if btn.accessibleName() == "上移"]
        arrows[0].click()
        self.assertEqual(Path(win.sources[0].path), Path(self.inputs[1]))
        win.files.setCurrentRow(1)
        win.action.click()
        self.successful()
        self.assertTrue(win.open_folder.isVisible())
        assert win.result_path is not None
        merged = win.result_path
        with PdfReader(next(win.result_path.glob("*.pdf"))) as reader:
            self.assertIn("second", reader.pages[0].extract_text())
        win.nav[Tool.SPLIT].click()
        self.assertFalse(win.sources)
        self.assertIsNone(win.result_path)
        self.assertFalse(win.open_folder.isVisible())
        win.nav[Tool.MERGE].click()
        self.assertEqual(len(win.sources), 2)
        self.assertEqual(win.files.currentRow(), 1)
        self.assertEqual(Path(win.sources[0].path), Path(self.inputs[1]))
        self.assertEqual(win.result_path, merged)
        self.assertTrue(win.open_folder.isVisible())
        row = win.files.itemWidget(win.files.item(1))
        remove = next(
            btn for btn in row.findChildren(QPushButton) if btn.accessibleName() == "移除"
        )
        remove.click()
        self.assertIsNone(win.result_path)
        self.assertFalse(win.open_folder.isVisible())
        self.assertFalse(win.action.isEnabled())

    def test_destination_is_local_to_tool_and_invalidates_result(self) -> None:
        win = self.window
        output = self.root / "独立保存位置"
        output.mkdir()
        win.select(Tool.TEXT)
        with patch.object(QFileDialog, "getExistingDirectory", return_value=str(output)):
            win.browse.click()
        win.inspect(self.inputs[:1])
        self.successful()
        win.select(Tool.MERGE)
        self.assertFalse(win.reset.isVisible())
        self.assertEqual(win.location.text(), "")
        win.select(Tool.TEXT)
        self.assertTrue(win.reset.isVisible())
        self.assertEqual(win.location.text(), str(output))
        win.action.click()
        self.successful()
        result = win.result_path
        assert result is not None
        self.assertEqual(result.parent, output)
        win.reset.click()
        self.assertIsNone(win.result_path)
        self.assertFalse(win.open_folder.isVisible())
        self.assertEqual(win.location.text(), str(self.root))
        self.assertTrue(result.is_dir())

    def test_request_is_stable_and_rejects_wrong_tool_or_revision(self) -> None:
        win = self.window
        win.select(Tool.UNSTAMP)
        state = win.workspace
        paths = self.inputs[:1]
        inspection = state.inspect(paths)
        paths.clear()
        self.assertEqual(inspection.payload()["paths"], self.inputs[:1])
        win.inspect(self.inputs[:1])
        self.successful()
        request = state.snapshot()
        payload = request.payload()
        self.assertEqual(set(payload), {"tool", "paths", "digests", "destination", "options"})
        self.assertEqual(payload["tool"], "去水印")
        self.assertEqual(payload["options"], {"pages": ""})
        self.assertEqual(Job.parse(payload).destination, self.root)
        event: dict[str, object] = {
            "type": "done",
            "directory": str(self.root / "旧任务"),
            "count": 1,
            "note": "",
        }
        win.select(Tool.TEXT)
        with self.assertRaises(UserError):
            win.workspace.present_result(request, event, win.limits)
        self.assertIsNone(win.result_path)
        win.select(Tool.UNSTAMP)
        win.settings.ranges.setText("1")
        with self.assertRaises(UserError):
            state.present_result(request, event, win.limits)
        self.assertIsNone(state.last_result)
        self.assertEqual(request.payload(), payload)
        self.assertEqual(state.snapshot().payload()["options"], {"pages": "1"})

    def test_invalid_preflight_is_atomic(self) -> None:
        win = self.window
        win.inspect(self.inputs[:1])
        self.successful()
        state = win.workspace
        previous = state.sources
        revision = state.revision
        for paths in (self.inputs[:1], self.inputs[1:] * 2, [], [str(self.root / "a.bmp")]):
            with self.subTest(paths=paths), self.assertRaises(UserError):
                state.inspect(paths)
        request = state.inspect(self.inputs[1:])
        event: dict[str, object] = {"type": "inspected", "sources": [source_dict(previous[0])]}
        with self.assertRaises(ValueError):
            state.present_result(request, event, win.limits)
        event["sources"] = [source_dict(replace(previous[0], path=self.inputs[1]))]
        with self.assertRaises(UserError):
            state.present_result(request, event, replace(win.limits, pages=1))
        self.assertIs(state.sources, previous)
        self.assertEqual(state.revision, revision)

    def test_invalid_result_does_not_publish_directory_or_comparison(self) -> None:
        win = self.window
        win.select(Tool.UNSTAMP)
        win.inspect(self.inputs[:1])
        self.successful()
        request = win.workspace.snapshot()
        event: dict[str, object] = {
            "type": "done",
            "directory": str(self.root / "结果"),
            "count": 1,
            "note": "",
        }
        for changes in (
            {"directory": str(self.root.parent / "越界")},
            {"count": True},
            {
                "comparison": {
                    "page": 2,
                    "before": win.sources[0].thumbnail,
                    "after": win.sources[0].thumbnail,
                }
            },
            {"comparison": {"page": 1, "before": False, "after": win.sources[0].thumbnail}},
        ):
            with self.subTest(field=next(iter(changes))), self.assertRaises(ValueError):
                win.workspace.present_result(request, {**event, **changes}, win.limits)
            self.assertIsNone(win.result_path)
            self.assertFalse(win.compare.isVisible())

    def test_other_five_tools(self) -> None:
        win = self.window
        image = self.root / "图像.png"
        with Image.new("RGB", (40, 20), "blue") as rgb:
            rgb.save(image)
        for tool, ext in [
            (Tool.SPLIT, "pdf"),
            (Tool.STAMP, "pdf"),
            (Tool.TEXT, "txt"),
            (Tool.RENDER, "png"),
            (Tool.COMPOSE, "pdf"),
        ]:
            with self.subTest(tool=tool):
                win.nav[tool].click()
                APP.processEvents()
                self.assertEqual(win.tool, tool)
                win.inspect([str(image)] if tool == Tool.COMPOSE else self.inputs[:1])
                self.successful()
                self.assertTrue(win.action.isEnabled())
                win.action.click()
                self.successful()
                self.assertTrue(win.open_folder.isVisible())
                assert win.result_path is not None
                self.assertEqual(len(list(win.result_path.glob("*." + ext))), 1)

    def test_unstamp_with_comparison(self) -> None:
        win = self.window
        win.nav[Tool.STAMP].click()
        win.inspect(self.inputs[:1])
        self.successful()
        win.action.click()
        self.successful()
        assert win.result_path is not None
        marked = next(win.result_path.glob("*.pdf"))
        win.nav[Tool.UNSTAMP].click()
        win.inspect([str(marked)])
        self.successful()
        self.assertFalse(win.settings.target.isVisible())
        self.assertFalse(win.compare.isVisible())
        win.action.click()
        win.select(Tool.TEXT)
        self.wait()
        self.assertFalse(win.compare.isVisible())
        self.assertIsNone(win.result_path)
        win.select(Tool.UNSTAMP)
        self.successful()
        self.assertTrue(win.compare.isVisible())
        self.assertIn("去水印后", win.preview.caption)
        cleaned = win.preview.image.toImage()
        win.compare.click()
        self.assertIn("原件", win.preview.caption)
        self.assertNotEqual(win.preview.image.toImage(), cleaned)
        original = win.preview.image.toImage()
        win.select(Tool.TEXT)
        self.assertFalse(win.compare.isVisible())
        self.assertTrue(win.preview.image.isNull())
        self.assertIsNone(win.result_path)
        win.select(Tool.UNSTAMP)
        self.assertTrue(win.compare.isVisible())
        self.assertTrue(win.compare.isChecked())
        self.assertEqual(win.preview.image.toImage(), original)
        win.compare.click()
        self.assertEqual(win.preview.image.toImage(), cleaned)
        assert win.result_path is not None
        with PdfReader(next(win.result_path.glob("*.pdf"))) as doc:
            self.assertEqual(doc.pages[0].extract_text().strip(), "first")
        win.action.click()
        win.settings.ranges.setText("1")
        self.wait()
        late = win.queue.snapshot()[-1].result
        assert late is not None
        self.assertIsNotNone(late.comparison)
        self.assertFalse(win.compare.isVisible())
        self.assertFalse(win.open_folder.isVisible())
        self.assertIsNone(win.result_path)
        self.assertEqual(win.preview.caption, "原件首页")

    def test_manual_watermark_target(self) -> None:
        win = self.window
        win.select(Tool.UNSTAMP)
        win.inspect(self.inputs[:1])
        self.successful()
        win.settings.removal.setCurrentIndex(1)
        self.assertTrue(win.settings.target.isVisible())
        win.action.click()
        self.assertEqual(win.status.objectName(), "error")
        self.assertFalse(win.queue.active)
        win.settings.target.setText("first")
        win.action.click()
        self.successful()
        self.assertTrue(win.open_folder.isVisible())
        self.assertIn("移除 1 处", win.status.text())

    def test_bad_file_keeps_previous_selection(self) -> None:
        win = self.window
        win.select(Tool.TEXT)
        win.inspect(self.inputs[:1])
        self.successful()
        win.inspect([str(self.root / "missing.pdf")])
        self.wait()
        self.assertEqual(win.status.objectName(), "error")
        self.assertTrue(win.action.isEnabled())
        self.assertEqual(Path(win.sources[0].path), Path(self.inputs[0]))

    def test_cancel_and_timeout_restore_controls(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        win.cancel_current.click()
        self.wait()
        self.assertIn("取消", win.status.text())
        self.assertTrue(win.rail.isEnabled())
        self.assertFalse(win.sources)
        self.clock.step = 30
        win.inspect(self.inputs)
        self.wait()
        self.assertIn("超时", win.status.text())
        self.assertIs(self.events[-1].phase, Phase.TIMED_OUT)
        self.assertTrue(win.rail.isEnabled())
        self.assertFalse(win.sources)
        self.clock.step = 0
        win.inspect(self.inputs)
        self.successful()
        self.assertTrue(win.action.isEnabled())

    def test_immediate_cancel_does_not_publish(self) -> None:
        win = self.window
        win.inspect(self.inputs)
        self.successful()
        win.action.click()
        win.cancel_current.click()
        self.wait()
        self.assertIn("取消", win.status.text())
        self.assertFalse(any(child.is_dir() for child in self.root.iterdir()))
        self.assertTrue(win.action.isEnabled())

    def test_custom_ranges_and_input_validation(self) -> None:
        win = self.window
        win.select(Tool.SPLIT)
        win.inspect(self.inputs[:1])
        self.successful()
        win.settings.mode.setCurrentIndex(1)
        self.assertTrue(win.settings.ranges.isVisible())
        win.settings.ranges.setText("2-9")
        win.action.click()
        self.assertFalse(win.queue.active)
        self.assertEqual(win.status.objectName(), "error")
        win.settings.ranges.setText("1")
        win.action.click()
        self.successful()
        self.assertIsNotNone(win.result_path)
