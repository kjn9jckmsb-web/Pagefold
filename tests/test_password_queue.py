"""密码任务必须经过真实队列和本机发布核对，窗口只接收经过筛选的事件。"""

import hashlib
import os
import secrets
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Limits, UserError
from pagefold.preferences import LimitSnapshot, Preferences, PreferencesStore, resolve_limits
from pagefold.registry import DEFAULT_REGISTRY, Availability, ToolRegistry
from pagefold.requests_v2 import PASSWORD_TOOL, VERSION
from pagefold.runner import FailureKind, Runner
from pagefold.task_queue import (
    PasswordAction,
    PasswordInspection,
    Phase,
    TaskEvent,
    TaskQueue,
    TaskResult,
    _PasswordTask,
)
from pagefold.task_storage import TaskStorage
from pagefold.ui import Window
from pagefold.visual import configure


def _wait(condition: Callable[[], bool]) -> None:
    deadline = monotonic() + 25
    while not condition() and monotonic() < deadline:
        QApplication.processEvents()
        sleep(0.005)
    if not condition():
        raise AssertionError("等待密码任务超时")


# 在副本核验后暂停，让取消与超时覆盖已经写出明文的真实暂存区。
_INTERRUPT = """
import os, sys, time
from pagefold import worker
from pagefold.task_storage import TaskStorage
commit = TaskStorage.commit
def interrupt(self, count, report):
    if sys.argv[1] == "published":
        commit(self, count, report)
        os._exit(24)
    report(97, "waiting")
    for step in range(1000):
        time.sleep(0.01)
        report(97, "waiting")
    raise RuntimeError("test interruption missing")
TaskStorage.commit = interrupt
raise SystemExit(worker.main())
"""


class _InterruptRunner(Runner):
    def __init__(self, mode: str) -> None:
        super().__init__()
        self.mode = mode
        self.progress.connect(self._checkpoint)

    def _checkpoint(self, percent: int, message: str) -> None:
        if self.mode == "timeout" and percent == 97:
            self.deadline.start(5)

    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        launch = self.process.start

        def intercept(program: str, arguments: list[str]) -> None:
            launch(program, ["-B", "-c", _INTERRUPT, self.mode])

        with patch.object(self.process, "start", intercept):
            super().start(data, timeout, snapshot=snapshot)


class _EchoRunner(Runner):
    """模拟错误的工作进程回显凭据或伪造成功回执。"""

    def __init__(self, mode: str) -> None:
        super().__init__()
        self.mode = mode

    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        body = data["payload"]
        assert isinstance(body, dict)
        leak = "异常回显" + str(body["credential"])
        self.progress.emit(20, leak)
        if self.mode == "start":
            raise UserError(leak)
        if self.mode == "worker":
            self.failed.emit(leak)
            return
        self.completed.emit(
            {
                "version": VERSION,
                "tool_id": PASSWORD_TOOL,
                "type": "done",
                "result": {
                    "action": "encrypt",
                    "revision": body["revision"],
                    "count": 1,
                    "directory": str(Path(body["destination"]) / "异常回显"),
                },
            }
        )


@unittest.skipUnless(sys.platform == "win32", "需要 Windows DPAPI 和受保护的工作进程")
class PasswordQueueTests(unittest.TestCase):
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
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "用户")}))
        self.output = self.root / "保存位置"
        self.output.mkdir()
        self.path = self.root / "内部资料.pdf"
        canvas = Canvas(str(self.path), pagesize=(240, 320))
        for number in (1, 2):
            canvas.drawString(20, 150, f"Private page {number}")
            canvas.showPage()
        canvas.save()
        self.original = self.path.read_bytes()
        self.secret = "测试-" + secrets.token_hex(16)
        self.source = self._source(self.path, encrypted=False)
        self.limits = resolve_limits(Preferences(limits={"timeout": 20}), environment={})
        self.store = PreferencesStore()
        self.store.save(Preferences(), previous=self.store.load())
        self.before = self.store.path.read_bytes()
        self.events: list[TaskEvent] = []

    def _source(self, path: Path, *, encrypted: bool) -> PasswordInspection:
        data = path.read_bytes()
        return PasswordInspection(
            path,
            8,
            hashlib.sha256(data).hexdigest(),
            len(data),
            encrypted,
            None if encrypted else 2,
        )

    def _protected(self) -> PasswordInspection:
        path = self.root / "机密文件.pdf"
        with closing(PdfWriter(clone_from=self.path)) as writer:
            writer.encrypt(self.secret, algorithm="AES-256")
            writer.write(path)
        return self._source(path, encrypted=True)

    def _window(self, factory: Callable[[], Runner] = Runner) -> Window:
        queue = TaskQueue(runner_factory=factory)
        window = Window(Limits(timeout=20), queue=queue, store=self.store)
        self.addCleanup(self._close, window)
        queue.changed.connect(self.events.append)
        window.show()
        self.app.processEvents()
        return window

    def _close(self, window: Window) -> None:
        window.hide()
        window.queue.shutdown()
        _wait(lambda: window.queue.is_stopped and window.queue.recovery is not None)
        window.close()
        window.deleteLater()
        self.app.sendPostedEvents(window, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def _submit(self, queue: TaskQueue, source: PasswordInspection, password: str) -> str:
        action = PasswordAction.DECRYPT if source.encrypted else PasswordAction.ENCRYPT
        return queue.submit_password(
            source, self.output, action=action, password=password, limits=self.limits
        )

    def _terminal(self, queue: TaskQueue, key: str) -> TaskEvent:
        _wait(lambda: not queue.active)
        matches = [event for event in self.events if event.task_id == key and event.terminal]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def _inspect(self, queue: TaskQueue, path: Path) -> PasswordInspection:
        key = queue.inspect_password(path, revision=8, limits=self.limits)
        done = self._terminal(queue, key)
        self.assertEqual(done.phase, Phase.COMPLETED)
        self.assertIs(done.password_action, PasswordAction.INSPECT)
        self.assertIsNone(queue.snapshot()[-1].result)
        assert done.result and done.result.password_inspection
        with self.assertRaises(UserError):
            done.result.payload()
        return done.result.password_inspection

    def _assert_private(self, window: Window, *sensitive: str) -> None:
        history = window.history
        labels: list[str] = []
        for row in range(history.listing.topLevelItemCount()):
            item = history.listing.topLevelItem(row)
            assert item is not None
            history.listing.setCurrentItem(item)
            labels.extend(item.text(i) for i in range(4))
            labels.append(str(item.data(0, Qt.ItemDataRole.UserRole + 2)))
            labels.append(history.detail.toPlainText())
        records = repr(
            (
                labels,
                history._paths,
                window.running_label.text(),
                window.running_label.toolTip(),
                [asdict(item) for item in window.queue.snapshot()],
            )
        )
        signals = repr([asdict(event) for event in self.events])
        self.assertNotIn(self.path.name, records)
        self.assertNotIn(self.source.digest, records)
        for value in (self.secret, "异常回显", *sensitive):
            self.assertFalse(value in records or value in signals, "凭据进入事件或任务记录")
        self.assertEqual(self.store.path.read_bytes(), self.before)
        self.assertFalse(window.queue._tickets)
        self.assertIsNone(window.current_task_id)
        self.assertTrue(window.task_row.isHidden())
        root = TaskStorage().root
        self.assertFalse(root.exists() and list(root.iterdir()))

    def test_round_trip_through_queue_window_and_history(self) -> None:
        window = self._window()
        queue = window.queue
        legacy: list[int] = []
        queue.progress.connect(lambda percent, message: legacy.append(percent))
        plain = self._inspect(queue, self.path)
        self.assertEqual(plain, self.source)
        first = self._submit(queue, plain, self.secret)
        self.assertEqual(window.current_task_id, first)
        self.assertIn("PDF 加密", window.running_label.text())
        request = queue._tickets[first].request
        assert isinstance(request, _PasswordTask)
        token = str(request.body["credential"])
        self.assertFalse(self.secret in repr(request.payload()) or token in repr(request))
        done = self._terminal(queue, first)
        self.assertEqual(done.phase, Phase.COMPLETED)
        assert done.result and done.result.directory
        (protected,) = done.result.directory.iterdir()
        locked = self._inspect(queue, protected)
        self.assertTrue(locked.encrypted)
        self.assertIsNone(locked.pages)
        bad = secrets.token_hex(16)
        failed = self._submit(queue, locked, bad)
        last = self._submit(queue, locked, self.secret)
        result = self._terminal(queue, last)
        failure = self._terminal(queue, failed)
        self.assertEqual(failure.phase, Phase.FAILED)
        self.assertEqual(failure.message, "PDF 密码不正确。")
        self.assertEqual(result.phase, Phase.COMPLETED)
        assert result.result and result.result.directory
        (restored,) = result.result.directory.iterdir()
        with PdfReader(restored) as reader:
            self.assertFalse(reader.is_encrypted)
            self.assertEqual(
                [page.extract_text().strip() for page in reader.pages],
                ["Private page 1", "Private page 2"],
            )
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual([e.task_id for e in self.events if e.terminal][-2:], [failed, last])
        for task_id in (first, last):
            events = [e for e in self.events if e.task_id == task_id]
            self.assertEqual(
                list(dict.fromkeys(e.phase for e in events)),
                [
                    Phase.QUEUED,
                    Phase.PROCESSING,
                    Phase.VERIFYING,
                    Phase.COMMITTING,
                    Phase.COMPLETED,
                ],
            )
            values = [e.percent for e in events if e.percent is not None]
            self.assertEqual(values, sorted(values))
            self.assertEqual(values[-1], 100)
        self.assertFalse(legacy)
        self.assertEqual(window.history.listing.topLevelItemCount(), 5)
        self.assertEqual(window.history._items[last].text(0), "PDF 解密")
        self.assertEqual(window.history._items[last].text(3), "PDF 文档")
        self.assertEqual(
            window.history._paths, {first: done.result.directory, last: result.result.directory}
        )
        self.assertEqual(len(list(self.output.iterdir())), 2)
        self._assert_private(window, token, bad)

    def test_cancel_queued_and_running_from_real_history(self) -> None:
        started: list[Runner] = []

        def make() -> Runner:
            runner = _InterruptRunner("cancel")
            started.append(runner)
            return runner

        window = self._window(make)
        queue = window.queue
        first = self._submit(queue, self._protected(), self.secret)
        second = self._submit(queue, self.source, self.secret)
        _wait(lambda: any(e.phase is Phase.VERIFYING for e in self.events))
        _wait(lambda: any(self.output.glob(".pagefold-*.tmp/*.pdf")))
        self.assertEqual(window.current_task_id, first)
        for key in (second, first):
            window.history.listing.setCurrentItem(window.history._items[key])
            self.assertTrue(window.history.cancel.isEnabled())
            window.history.cancel.click()
            self.assertFalse(queue.cancel(key))
        for key in (first, second):
            done = self._terminal(queue, key)
            self.assertEqual(done.phase, Phase.CANCELLED)
            self.assertIs(done.error_code, FailureKind.CANCELLED)
        self.assertEqual(len(started), 1)
        self.assertEqual(list(self.output.iterdir()), [])
        self._assert_private(window)

    def test_shutdown_cancels_running_and_pending_tasks_before_window_closes(self) -> None:
        window = self._window(lambda: _InterruptRunner("cancel"))
        queue = window.queue
        first = self._submit(queue, self._protected(), self.secret)
        second = self._submit(queue, self.source, self.secret)
        _wait(lambda: any(self.output.glob(".pagefold-*.tmp/*.pdf")))
        window.close()
        prompt = window._close_prompt
        assert prompt is not None
        (leave,) = [
            button
            for button in prompt.buttons()
            if prompt.buttonRole(button) == prompt.ButtonRole.DestructiveRole
        ]
        leave.click()
        _wait(lambda: queue.is_stopped and not window.isVisible())
        for key in (first, second):
            self.assertEqual(self._terminal(queue, key).phase, Phase.CANCELLED)
        self.assertFalse(
            any(e.task_id == second and e.phase is Phase.PROCESSING for e in self.events)
        )
        self.assertEqual(list(self.output.iterdir()), [])
        self._assert_private(window)

    def test_timeout_removes_plaintext_and_releases_queue(self) -> None:
        factories = iter(("timeout", "normal"))

        def make() -> Runner:
            mode = next(factories)
            return Runner() if mode == "normal" else _InterruptRunner(mode)

        window = self._window(make)
        queue = window.queue
        first = self._submit(queue, self._protected(), self.secret)
        second = queue.inspect_password(self.path, limits=self.limits)
        timed_out = self._terminal(queue, first)
        self.assertEqual(timed_out.phase, Phase.TIMED_OUT)
        self.assertIs(timed_out.error_code, FailureKind.TIMED_OUT)
        self.assertEqual(self._terminal(queue, second).phase, Phase.COMPLETED)
        self.assertEqual(list(self.output.iterdir()), [])
        self._assert_private(window)

    def test_crash_after_publication_is_reconciled_once(self) -> None:
        window = self._window(lambda: _InterruptRunner("published"))
        key = self._submit(window.queue, self._protected(), self.secret)
        done = self._terminal(window.queue, key)
        self.assertEqual(done.phase, Phase.COMPLETED)
        self.assertIn("本机登记", done.message)
        directory = window.history._paths[key]
        self.assertEqual(list(self.output.iterdir()), [directory])
        (restored,) = directory.iterdir()
        with PdfReader(restored) as reader:
            self.assertFalse(reader.is_encrypted)
            self.assertEqual(len(reader.pages), 2)
        self._assert_private(window)

    def test_changed_source_is_rejected_without_leaking_its_name(self) -> None:
        window = self._window()
        source = self._inspect(window.queue, self.path)
        self.path.write_bytes(self.original + b"\n% changed")
        key = self._submit(window.queue, source, self.secret)
        done = self._terminal(window.queue, key)
        self.assertEqual(done.phase, Phase.FAILED)
        self.assertIn("重新预检", done.message)
        self.assertEqual(list(self.output.iterdir()), [])
        self._assert_private(window)

    def test_untrusted_worker_cannot_echo_credentials_or_invent_output(self) -> None:
        modes = iter(("start", "worker", "fake"))
        window = self._window(lambda: _EchoRunner(next(modes)))
        keys = [self._submit(window.queue, self.source, self.secret) for _ in range(3)]
        done = [self._terminal(window.queue, key) for key in keys]
        self.assertEqual([e.phase for e in done], [Phase.FAILED, Phase.FAILED, Phase.UNCONFIRMED])
        self.assertFalse(window.history._paths)
        self._assert_private(window)

    def test_invalid_input_and_disabled_catalog_never_enqueue(self) -> None:
        custom = ToolRegistry(DEFAULT_REGISTRY.groups())
        for group in DEFAULT_REGISTRY.groups():
            for spec in DEFAULT_REGISTRY.tools_for(group.id, include_unavailable=True):
                if spec.id == PASSWORD_TOOL:
                    spec = replace(spec, availability=Availability.DISABLED)
                custom.register(spec)
        disabled = TaskQueue(registry=custom.freeze())
        try:
            with self.assertRaises(UserError):
                disabled.inspect_password(self.path)
            with self.assertRaises(UserError):
                self._submit(disabled, self.source, self.secret)
            self.assertFalse(disabled.active)
        finally:
            disabled.shutdown()
            _wait(lambda: disabled.is_stopped and disabled.recovery is not None)
            disabled.deleteLater()
        window = self._window()
        queue = window.queue
        for path in (Path("相对路径.pdf"), self.path.with_suffix(".txt")):
            with self.assertRaises(UserError):
                queue.inspect_password(path)
        with self.assertRaises(UserError):
            queue.submit_password(
                self.source, self.output, action=PasswordAction.DECRYPT, password=self.secret
            )
        with self.assertRaises(UserError):
            self._submit(
                queue, replace(self.source, size=self.limits.limits.max_bytes + 1), self.secret
            )
        with self.assertRaises(UserError):
            self._submit(queue, self.source, "")
        with self.assertRaises(UserError):
            self._submit(queue, replace(self.source, pages=None), self.secret)
        self.assertFalse(queue.snapshot())
        self.assertFalse(self.events)
        queue.shutdown()
        with self.assertRaises(UserError):
            self._submit(queue, self.source, self.secret)

    def test_inspection_rejects_extra_fields_inconsistent_state_and_bad_limits(self) -> None:
        task = _PasswordTask(
            "a" * 32,
            PasswordAction.INSPECT,
            1,
            self.limits,
            {"path": str(self.path), "action": "inspect"},
        )
        valid: dict[str, object] = {
            "action": "inspect",
            "encrypted": False,
            "pages": 2,
            "digest": self.source.digest,
            "size": len(self.original),
        }
        reply: dict[str, object] = {
            "tool_id": PASSWORD_TOOL,
            "type": "done",
            "version": VERSION,
            "result": valid,
        }
        self.assertIsNotNone(TaskResult.parse(task, reply).password_inspection)
        for change in (
            {"encrypted": True},
            {"pages": None},
            {"size": False},
            {"digest": "short"},
            {"encrypted": 0},
            {"pages": True},
            {"credential": "sensitive"},
            {"size": self.limits.limits.max_bytes + 1},
            {"pages": self.limits.limits.pages + 1},
            {"action": "encrypt"},
        ):
            with self.subTest(change=change), self.assertRaises((ValueError, UserError)):
                TaskResult.parse(task, {**reply, "result": {**valid, **change}})

    def test_write_receipt_must_match_snapshot_and_output_boundary(self) -> None:
        task = _PasswordTask(
            "b" * 32,
            PasswordAction.ENCRYPT,
            8,
            self.limits,
            {"destination": str(self.output), "action": "encrypt"},
        )
        valid: dict[str, object] = {
            "action": "encrypt",
            "revision": 8,
            "directory": str(self.output / "result"),
            "count": 1,
        }
        reply: dict[str, object] = {
            "tool_id": PASSWORD_TOOL,
            "type": "done",
            "version": VERSION,
            "result": valid,
        }
        self.assertEqual(TaskResult.parse(task, reply).directory, self.output / "result")
        for change in (
            {"revision": True},
            {"revision": 9},
            {"action": "decrypt"},
            {"count": True},
            {"count": 2},
            {"directory": str(self.root)},
            {"directory": str(self.output / "a" / "b")},
            {"note": self.secret},
        ):
            with self.assertRaises((ValueError, UserError)):
                TaskResult.parse(task, {**reply, "result": {**valid, **change}})
