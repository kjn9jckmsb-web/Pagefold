"""传输仅由内存事件模拟。验证授权范围、结果保留、窗口联动和离线边界。"""

import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import patch

from PySide6.QtCore import Qt, QTimer
from PySide6.QtNetwork import QNetworkAccessManager
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit, QPushButton, QWidget

from pagefold.model import Limits, Tool
from pagefold.preferences import Preferences, PreferencesStore
from pagefold.privacy import (
    PrivacyError,
    PrivacyState,
    Stage,
    StopReason,
    TextChunk,
    TextRequest,
)
from pagefold.ui import Window
from pagefold.visual import configure


def request(task_id: str = "job1") -> TextRequest:
    return TextRequest(
        task_id,
        "api.example.org",
        "test-model",
        "a" * 64,
        (TextChunk(2, "第一段"), TextChunk(3, "第二段"), TextChunk(4, "第三段")),
    )


class PrivacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = PrivacyState()
        self.req = request()

    def _start(self) -> None:
        self.state.enable_remote()
        self.state.prepare(self.req)
        self.state.confirm(self.req)
        self.state.start_chunk(self.req, 1)

    def test_state_machine_is_independent_of_gui_and_network(self) -> None:
        script = (
            "import sys\n"
            "sys.path.insert(0,sys.argv[1])\n"
            "from pagefold.privacy import PrivacyState\n"
            "PrivacyState().enable_remote()\n"
            "assert not {'PySide6','socket','http.client','pagefold.ui'} & sys.modules.keys()"
        )
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-I",
                "-S",
                "-c",
                script,
                str(Path(__file__).resolve().parents[1]),
            ],
            timeout=10,
            check=True,
        )

    def test_offline_and_verified_local_model(self) -> None:
        state = self.state
        self.assertIs(state.view.stage, Stage.OFFLINE)
        self.assertEqual(state.view.badge, "仅在本机处理")
        with self.assertRaises(PrivacyError):
            state.prepare(self.req)
        state.select_local(trusted_loopback=True, cloud_disabled=True, local_model=True)
        state.local_processing(2, 4)
        self.assertEqual(state.view.badge, "仅在本机处理")
        self.assertEqual(state.view.message, "本机模型处理第 2–4 页，未向远程服务发送文档。")
        state.local_unavailable()
        self.assertIn("已停止", state.view.message)
        with self.assertRaises(PrivacyError):
            state.prepare(self.req)

    def test_loopback_is_not_enough(self) -> None:
        for trusted, disabled, local in (
            (False, True, True),
            (True, False, True),
            (True, True, False),
        ):
            with self.subTest(trusted=trusted, disabled=disabled, local=local):
                self.state.select_local(
                    trusted_loopback=trusted, cloud_disabled=disabled, local_model=local
                )
                self.assertEqual(self.state.view.badge, "AI 处理位置未确认")
                with self.assertRaises(PrivacyError):
                    self.state.local_processing(1, 2)
                with self.assertRaises(PrivacyError):
                    self.state.prepare(self.req)

    def test_connection_test_needs_separate_consent(self) -> None:
        state = self.state
        state.enable_remote()
        self.assertEqual(state.view.badge, "联网 AI · 未发送")
        state.prepare(self.req)
        state.confirm(self.req)
        with self.assertRaises(PrivacyError):
            state.start_connection_test("test", self.req.domain, confirmed=False)
        state.start_connection_test("test", self.req.domain, confirmed=True)
        self.assertEqual(state.view.badge, "正在测试连接")
        self.assertIn("认证请求，不携带文档", state.view.message)
        self.assertIn(self.req.domain, state.view.message)
        with self.assertRaises(PrivacyError):
            state.confirm(request("test"))
        with self.assertRaises(PrivacyError):
            state.end_connection_test("wrong")
        state.disable_ai()
        self.assertIs(state.view.stage, Stage.TESTING)
        state.end_connection_test("test")
        self.assertIs(state.view.stage, Stage.NOT_SENT)

    def test_approval_is_bound_to_exact_scope(self) -> None:
        state, req = self.state, self.req
        state.enable_remote()
        state.prepare(req)
        self.assertEqual(state.view.badge, "AI 文本待确认")
        self.assertIn("第 2–4 页 · 9 个字符，共 3 段", state.view.message)
        self.assertEqual(state.preview("job1"), req)
        self.assertNotIn("第一段", repr(req))
        with self.assertRaises(PrivacyError):
            state.start_chunk(req, 1)
        changed = (
            replace(req, task_id="other"),
            replace(req, domain="other.example.org"),
            replace(req, model="other"),
            replace(req, source_digest="b" * 64),
            replace(req, chunks=(TextChunk(2, "其他文字"), *req.chunks[1:])),
            replace(req, chunks=(TextChunk(1, "第一段"), *req.chunks[1:])),
            replace(req, chunks=tuple(reversed(req.chunks))),
            replace(req, chunks=(TextChunk(2, "第"), TextChunk(2, "一段"), *req.chunks[1:])),
        )
        for invalid in changed:
            with self.subTest(scope=invalid.fingerprint), self.assertRaises(PrivacyError):
                state.confirm(invalid)
        state.confirm(req)
        self.assertIs(state.view.stage, Stage.APPROVED)
        for invalid in changed:
            with self.subTest(scope=invalid.fingerprint), self.assertRaises(PrivacyError):
                state.start_chunk(invalid, 1)
        with self.assertRaises(PrivacyError):
            state.preview("job1")
        with self.assertRaises(PrivacyError):
            state.confirm(req)
        state.start_chunk(req, 1)
        self.assertIs(state.view.stage, Stage.SENDING)

    def test_invalid_metadata_and_mutable_lists(self) -> None:
        parts = [TextChunk(1, "示例")]
        frozen = replace(self.req, chunks=parts)
        parts.clear()
        self.assertEqual(len(frozen.chunks), 1)
        for domain in (
            "localhost",
            "https://api.example.org",
            "name:token@host.org",
            "a.b/x",
            "a.b?token=one",
            "a..b",
            " a.b",
            "a.b\n",
            "a" * 64 + ".org",
        ):
            with self.subTest(domain=domain), self.assertRaises(PrivacyError):
                replace(self.req, domain=domain)
        with self.assertRaises(PrivacyError):
            replace(self.req, source_digest="not-a-digest")
        with self.assertRaises(PrivacyError):
            replace(self.req, chunks=())
        with self.assertRaises(PrivacyError):
            replace(self.req, model="contains\nnewline")
        with self.assertRaises(PrivacyError):
            TextChunk(True, "示例")
        with self.assertRaises(PrivacyError):
            TextChunk(1, " ")

    def test_complete_and_dismiss_preserves_task_history(self) -> None:
        self._start()
        state = self.state
        for number in (1, 2, 3):
            if number > 1:
                self.assertIs(state.view.stage, Stage.BETWEEN)
                state.start_chunk(self.req, number)
            self.assertEqual(state.view.badge, "AI 正在发送文本")
            state.sent("job1", number)
            self.assertEqual(state.view.badge, "AI 等待响应")
            self.assertIn(f"第 {number}/3 段", state.view.message)
            self.assertIn("原文件保持不变", state.view.message)
            state.received("job1", number)
        self.assertEqual(state.view.badge, "本次已发送文本")
        self.assertIn("第 2–4 页", state.view.message)
        result = state.view
        state.dismiss("job1")
        self.assertIs(state.view.stage, Stage.REMOTE)
        state.disable_ai()
        self.assertIs(state.view.stage, Stage.OFFLINE)
        self.assertEqual(state.detail("job1"), result)
        self.assertNotIn("第一段", result.message)
        state.enable_remote()
        with self.assertRaises(PrivacyError):
            state.prepare(self.req)

    def test_preflight_cancel_or_rejection(self) -> None:
        for action in ("cancel", "reject"):
            with self.subTest(action=action):
                state = PrivacyState()
                state.enable_remote()
                state.prepare(self.req)
                if action == "cancel":
                    state.cancel("job1")
                else:
                    state.confirm(self.req)
                    state.reject("job1")
                self.assertEqual(state.view.badge, "本次未发送")
                with self.assertRaises(PrivacyError):
                    state.start_chunk(self.req, 1)
                state.disable_ai()
                self.assertIs(state.view.stage, Stage.NOT_SENT)
                state.dismiss("job1")
                self.assertIs(state.view.stage, Stage.OFFLINE)

    def test_unknown_delivery_is_sticky_and_never_retries(self) -> None:
        for reason in (StopReason.CANCELLED, StopReason.DISCONNECTED, StopReason.TIMEOUT):
            with self.subTest(reason=reason):
                state = PrivacyState()
                state.enable_remote()
                state.prepare(self.req)
                state.confirm(self.req)
                state.start_chunk(self.req, 1)
                state.interrupted("job1", 1, reason)
                state.disable_ai()
                self.assertEqual(state.view.badge, "可能已发送")
                self.assertIn("不会自动重试", state.view.message)
                self.assertNotIn("未发送", state.view.message)
                with self.assertRaises(PrivacyError):
                    state.dismiss("job1")
                with self.assertRaises(PrivacyError):
                    state.start_chunk(self.req, 1)
                with self.assertRaises(PrivacyError):
                    state.resolve_delivery("job1", sent=cast(bool, None))
                state.resolve_delivery("job1", sent=False)
                self.assertIs(state.view.stage, Stage.NOT_SENT)

    def test_partial_send_cannot_be_erased_by_negative_receipt(self) -> None:
        self._start()
        state = self.state
        state.sent("job1", 1)
        state.received("job1", 1)
        state.start_chunk(self.req, 2)
        state.interrupted("job1", 2, StopReason.DISCONNECTED)
        self.assertIn("第 2 段（第 3 页）可能已发送", state.view.message)
        state.resolve_delivery("job1", sent=False)
        self.assertIs(state.view.stage, Stage.SENT)
        self.assertIn("第 2 页", state.view.message)
        self.assertIn("剩余 2 段未执行", state.view.message)

    def test_cancel_does_not_retract_sent_text(self) -> None:
        self._start()
        state = self.state
        state.sent("job1", 1)
        state.cancel("job1")
        self.assertTrue(state.view.stopping)
        self.assertEqual(state.view.badge, "AI 等待响应")
        state.received("job1", 1)
        self.assertIn("无法撤回", state.view.message)
        self.assertIs(state.view.stage, Stage.SENT)
        with self.assertRaises(PrivacyError):
            state.start_chunk(self.req, 2)

    def test_out_of_order_events_never_replace_active_state(self) -> None:
        self._start()
        state = self.state
        sending = state.view
        with self.assertRaises(PrivacyError):
            state.sent("job1", 2)
        with self.assertRaises(PrivacyError):
            state.received("job1", 1)
        self.assertEqual(state.view, sending)
        state.sent("job1", 1)
        state.received("job1", 1)
        state.start_chunk(self.req, 2)
        with self.assertRaises(PrivacyError):
            state.interrupted("job1", 1, StopReason.FAILED)
        self.assertIs(state.view.stage, Stage.SENDING)
        state.sent("job1", 2)
        state.interrupted("job1", 2, StopReason.TIMEOUT)
        self.assertIs(state.view.stage, Stage.SENT)
        with self.assertRaises(PrivacyError):
            state.received("job1", 2)

    def test_multiple_tasks_and_mode_switch_never_flash_green(self) -> None:
        events: list[Stage] = []
        state = PrivacyState(lambda view: events.append(view.stage))
        state.enable_remote()
        state.prepare(self.req)
        state.confirm(self.req)
        state.start_chunk(self.req, 1)
        state.prepare(request("job2"))
        self.assertEqual(state.view.task_id, "job1")
        state.disable_ai()
        self.assertTrue(state.view.stopping)
        self.assertIs(state.view.stage, Stage.SENDING)
        state.interrupted("job1", 1, StopReason.CANCELLED)
        state.resolve_delivery("job1", sent=True)
        self.assertIs(state.view.stage, Stage.SENT)
        state.dismiss("job1")
        self.assertEqual(state.view.task_id, "job2")
        self.assertIs(state.view.stage, Stage.NOT_SENT)
        self.assertNotIn(Stage.OFFLINE, events)
        state.dismiss("job2")
        self.assertIs(state.view.stage, Stage.OFFLINE)


class PrivacyWindowTests(unittest.TestCase):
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
            raise RuntimeError("窗口测试需要 QApplication")

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.store = PreferencesStore(Path(temporary.name) / "preferences.json")
        self.store.save(Preferences(ai_provider="byok"), previous=self.store.load())
        for target in ("socket.getaddrinfo", "socket.create_connection", "socket.socket.connect"):
            blocker = self.enterContext(
                patch(target, side_effect=AssertionError("禁止发起网络请求"))
            )
            self.addCleanup(blocker.assert_not_called)
        qt = self.enterContext(
            patch.object(
                QNetworkAccessManager,
                "createRequest",
                side_effect=AssertionError("禁止 Qt 网络请求"),
            )
        )
        self.addCleanup(qt.assert_not_called)
        self.win = Window(Limits(), store=self.store)
        self.addCleanup(self._close)
        self.state = self.win.privacy
        self.req = request()
        self.win.show()
        self.app.processEvents()

    def _close(self) -> None:
        self.win.close()
        self.win.deleteLater()
        self.app.processEvents()

    def _check(self, stage: Stage) -> None:
        self.app.processEvents()
        view = self.state.view
        win = self.win
        self.assertIs(view.stage, stage)
        self.assertEqual(win.privacy_badge.caption.text(), view.badge)
        self.assertEqual(win.privacy_badge.accessibleName(), view.badge)
        self.assertFalse(win.privacy_badge.symbol.pixmap().isNull())
        self.assertEqual(win.privacy_bar.message.toPlainText(), view.message)
        self.assertEqual(win.privacy_bar.isVisible(), stage is not Stage.OFFLINE)
        self.assertGreaterEqual(
            win.privacy_badge.caption.width(), win.privacy_badge.caption.sizeHint().width()
        )

    def test_saved_provider_and_navigation_remain_offline(self) -> None:
        win = self.win
        self._check(Stage.OFFLINE)
        self.assertIn("原文件保持不变", win.status.text())
        self.assertIn("同步盘", win.privacy_badge.toolTip())
        win.rail.settings_button.click()
        win.preferences_page.tabs.setCurrentIndex(3)
        win.preferences_page.byok.click()
        win.preferences_page.ollama.click()
        win.save_preferences.click()
        win.rail.group_button("ai").click()
        self._check(Stage.OFFLINE)
        self.assertFalse(win.runner.active)

    def test_verified_unverified_and_connection_test(self) -> None:
        state = self.state
        state.select_local(trusted_loopback=True, cloud_disabled=False, local_model=True)
        self._check(Stage.UNVERIFIED)
        self.assertEqual(self.win.privacy_bar.action.text(), "关闭 AI")
        self.win.privacy_bar.action.click()
        self._check(Stage.OFFLINE)
        state.select_local(trusted_loopback=True, cloud_disabled=True, local_model=True)
        state.local_processing(2, 4)
        self._check(Stage.LOCAL)
        state.enable_remote()
        self._check(Stage.REMOTE)
        state.start_connection_test("check", self.req.domain, confirmed=True)
        self._check(Stage.TESTING)
        self.assertFalse(self.win.privacy_bar.action.isVisible())
        state.end_connection_test("check")
        self._check(Stage.REMOTE)

    def test_progress_settings_and_switches_cannot_clear_transfer(self) -> None:
        win, state = self.win, self.state
        state.enable_remote()
        state.prepare(self.req)
        self._check(Stage.PENDING)
        state.confirm(self.req)
        self._check(Stage.APPROVED)
        state.start_chunk(self.req, 1)
        self._check(Stage.SENDING)
        win.select(Tool.SPLIT)
        win.rail.group_button("ai").click()
        win.rail.settings_button.click()
        win.save_preferences.click()
        win.runner.progress.emit(25, "正在预检")
        self.assertIn("25%", win.status.text())
        self._check(Stage.SENDING)
        state.sent("job1", 1)
        self._check(Stage.WAITING)
        state.received("job1", 1)
        self._check(Stage.BETWEEN)
        state.start_chunk(self.req, 2)
        win.privacy_bar.action.click()
        self.assertFalse(win.privacy_bar.action.isEnabled())
        state.disable_ai()
        self._check(Stage.SENDING)
        state.interrupted("job1", 2, StopReason.TIMEOUT)
        self._check(Stage.POSSIBLE)
        self.assertFalse(win.privacy_bar.action.isVisible())
        state.resolve_delivery("job1", sent=True)
        self._check(Stage.SENT)
        win.privacy_bar.action.click()
        self._check(Stage.OFFLINE)
        self.assertIn("25%", win.status.text())

    def test_preview_is_plain_text_and_confirm_does_not_send(self) -> None:
        text = '<img src="https://example.org/file"> 确认发送'
        req = replace(self.req, chunks=(TextChunk(1, text),))
        self.state.enable_remote()
        self.state.prepare(req)
        seen: list[str] = []

        def confirm() -> None:
            dialog = QApplication.activeModalWidget()
            if not isinstance(dialog, QDialog):
                return
            seen.extend(editor.toPlainText() for editor in dialog.findChildren(QPlainTextEdit))
            for control in dialog.findChildren(QPushButton):
                if control.text() == "确认发送":
                    QTest.mouseClick(control, Qt.MouseButton.LeftButton)
                    return
            dialog.reject()

        QTimer.singleShot(0, confirm)
        self.win.privacy_bar.review.click()
        self.assertEqual(len(seen), 1)
        self.assertIn(req.summary, seen[0])
        self.assertIn(text, seen[0])
        self._check(Stage.APPROVED)
        self.assertFalse(self.win.runner.active)
        self.win.privacy_bar.action.click()
        self._check(Stage.NOT_SENT)
        self.assertNotIn(text, self.store.path.read_text(encoding="utf-8"))

    def test_confirmation_cannot_transfer_to_a_different_request(self) -> None:
        self.state.enable_remote()
        self.state.prepare(self.req)
        other = request("job2")
        with patch("pagefold.ui._review_text") as review:

            def change_task(parent: QWidget, req: TextRequest) -> bool:
                self.state.cancel(req.task_id)
                self.state.prepare(other)
                return True

            review.side_effect = change_task
            self.win.privacy_bar.review.click()
        self._check(Stage.PENDING)
        self.assertEqual(self.state.preview("job2"), other)
        with self.assertRaises(PrivacyError):
            self.state.start_chunk(other, 1)

    def test_mouse_release_cannot_cancel_a_new_task(self) -> None:
        self.state.enable_remote()
        self.state.prepare(self.req)
        self._check(Stage.PENDING)
        action = self.win.privacy_bar.action
        QTest.mousePress(action, Qt.MouseButton.LeftButton)
        self.state.reject("job1")
        self.state.prepare(request("job2"))
        QTest.mouseRelease(action, Qt.MouseButton.LeftButton)
        self._check(Stage.PENDING)
        self.assertEqual(self.state.view.task_id, "job2")
        action.click()
        self.assertIs(self.state.detail("job2").stage, Stage.NOT_SENT)

    def test_long_disclosures_scroll_without_hiding_actions(self) -> None:
        win = self.win
        win.select(Tool.UNSTAMP)
        self.state.enable_remote()
        self.state.prepare(
            replace(
                self.req,
                domain=".".join(["a" * 60] * 4),
                chunks=tuple(TextChunk(i, "正文") for i in range(1, 900, 2)),
            )
        )
        for size in ((930, 540), (1060, 708)):
            with self.subTest(size=size):
                win.resize(*size)
                self._check(Stage.PENDING)
                self.assertEqual((win.width(), win.height()), size)
                self.assertGreater(win.privacy_bar.message.verticalScrollBar().maximum(), 0)
                for control in (
                    win.privacy_bar.review,
                    win.privacy_bar.action,
                    win.action,
                    win.status,
                    win.drop.pick,
                ):
                    self.assertTrue(control.isVisible())
                    area = control.rect().translated(control.mapTo(win, control.rect().topLeft()))
                    self.assertTrue(win.rect().contains(area))
                self.assertLess(win.output_box.geometry().bottom(), win.privacy_bar.y())
        self.win.privacy_bar.action.click()
        self._check(Stage.NOT_SENT)
        self.win.privacy_bar.action.click()
        self._check(Stage.REMOTE)
