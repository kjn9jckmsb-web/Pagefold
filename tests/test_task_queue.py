"""使用 Qt 事件循环、可控进程信号与真实工作进程核对队列契约。"""

import hashlib
import os
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEventLoop, QThread, QTimer
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Tool, UserError
from pagefold.preferences import LimitSnapshot, Preferences, resolve_limits
from pagefold.registry import DEFAULT_REGISTRY, PrivacyPolicy
from pagefold.runner import FailureKind, Runner
from pagefold.task_queue import Phase, TaskEvent, TaskKind, TaskQueue, TaskRequest
from pagefold.workspace import ParameterDraft, WorkspaceFactory, WorkspaceRequest


def _until(predicate: Callable[[], bool], timeout: int = 20000) -> None:
    if predicate():
        return
    loop = QEventLoop()
    poll = QTimer()
    deadline = QTimer()
    deadline.setSingleShot(True)

    def check() -> None:
        if predicate():
            loop.quit()

    poll.timeout.connect(check)
    deadline.timeout.connect(loop.quit)
    poll.start(5)
    deadline.start(timeout)
    loop.exec()
    poll.stop()
    deadline.stop()
    if not predicate():
        raise AssertionError("等待队列事件超时")


class _Controlled(Runner):
    """记录调度线程中的操作，模拟进度突发、重复回执和取消竞争。"""

    def __init__(self, behavior: str, starts: list[str]) -> None:
        super().__init__()
        self.behavior = behavior
        self.starts = starts
        self.output: dict[str, object] = {}

    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        paths = data["paths"]
        assert isinstance(paths, list)
        self.starts.append(paths[0])
        self.active = True
        if self.behavior == "start_error":
            self.active = False
            raise UserError("测试启动失败")
        if data["destination"] is None:
            self.output = {
                "type": "inspected",
                "sources": [
                    {
                        "path": path,
                        "size": 100,
                        "pages": 1,
                        "digest": "1" * 64,
                        "thumbnail": "iVBOR",
                    }
                    for path in paths
                ],
            }
        else:
            directory = Path(str(data["destination"])) / "结果"
            self.output = {"type": "done", "directory": str(directory), "count": 1, "note": ""}
            if self.behavior == "bad_directory":
                self.output["directory"] = str(directory.parent.parent / "其他")
        if self.behavior == "bad_sources":
            self.output["sources"] = []
        if self.behavior in ("hold", "published"):
            self.progress.emit(10, "等待取消")
        else:
            QTimer.singleShot(0, self, self._reply)

    def _reply(self) -> None:
        if self.behavior == "progress":
            for value in (*range(1, 94), 5, 94, 98, 100):
                self.progress.emit(value, "工作中")
        self.active = False
        if self.behavior == "lost":
            self.progress.emit(98, "正在保存结果")
            self.failure = FailureKind.CRASH
            self.failed.emit("回执丢失")
            return
        self.completed.emit(self.output)
        if self.behavior == "double":
            self.failed.emit("迟到的失败")
            self.completed.emit(self.output)

    def cancel(self) -> None:
        if not self.active:
            return
        self.active = False
        if self.behavior == "published":
            self.completed.emit(self.output)
        else:
            self.failure = FailureKind.CANCELLED
            self.failed.emit("任务已取消。")


class _ShortDeadline(Runner):
    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        super().start(data, timeout, snapshot=snapshot)
        self.deadline.start(1)


class QueueTests(unittest.TestCase):
    app: QCoreApplication

    @classmethod
    def setUpClass(cls) -> None:
        existing = QCoreApplication.instance()
        cls.app = existing if existing is not None else QCoreApplication([])

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = WorkspaceFactory(DEFAULT_REGISTRY).build("documents.text")
        self.request = self.workspace.inspect([str(self.root / "文档.pdf")])
        self.limits = resolve_limits(Preferences(limits={"timeout": 15}), environment={})
        self.events: list[TaskEvent] = []
        self.starts: list[str] = []
        self.stops: list[bool] = []
        self.threads: list[int] = []
        self.owner = threading.get_ident()
        self.callback_threads: list[int] = []

    def _start(self, factory: Callable[[], Runner] = Runner) -> TaskQueue:
        def construct() -> Runner:
            runner = factory()
            if not (
                runner.thread()
                == runner.process.thread()
                == runner.deadline.thread()
                == runner.grace.thread()
                == QThread.currentThread()
            ):
                raise RuntimeError("进程或定时器的线程归属错误")
            self.threads.append(threading.get_ident())
            return runner

        self.queue = TaskQueue(runner_factory=construct)
        self.queue.changed.connect(self._observe)
        self.queue.stopped.connect(lambda: self.stops.append(not self.queue.active))
        self.addCleanup(self._close)
        return self.queue

    def _simulate(self, *behaviors: str) -> TaskQueue:
        scripts = iter(behaviors)
        return self._start(lambda: _Controlled(next(scripts, "done"), self.starts))

    def _observe(self, event: TaskEvent) -> None:
        self.events.append(event)
        self.callback_threads.append(threading.get_ident())

    def _close(self) -> None:
        self.queue.shutdown()
        _until(lambda: bool(self.stops))
        self.assertEqual(self.stops, [True])
        self.queue.deleteLater()
        self.app.processEvents()

    def _terminal(self, task_id: str) -> TaskEvent:
        matches = [event for event in self.events if event.task_id == task_id and event.terminal]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def _execute(self) -> WorkspaceRequest:
        return replace(self.request, destination=self.root, digests=("1" * 64,))

    def _wait_started(self) -> None:
        _until(lambda: any(event.completed == 10 for event in self.events))

    def _executable(self) -> Path | None:
        path = os.environ.get("PAGEFOLD_TEST_EXE")
        return Path(path).resolve(strict=True) if path else None

    def _worker(self) -> Runner:
        return Runner(executable=self._executable())

    def _pdf(self) -> None:
        canvas = Canvas(self.request.paths[0], pagesize=(300, 240))
        for text in ("first", "second"):
            canvas.drawString(12, 110, text)
            canvas.showPage()
        canvas.save()

    def test_frozen_snapshot_and_exact_wire_fields(self) -> None:
        paths = list(self.request.paths)
        hashes = ["1" * 64]
        req = replace(self._execute(), paths=paths, digests=hashes, revision=12)
        task = TaskRequest.capture(req, self.limits, DEFAULT_REGISTRY)
        paths.clear()
        hashes.clear()
        self.assertEqual(task.workspace.paths, self.request.paths)
        self.assertEqual(task.workspace.digests, ("1" * 64,))
        self.assertEqual(task.workspace.revision, 12)
        self.assertIs(task.privacy, PrivacyPolicy.LOCAL_ONLY)
        payload = task.workspace.payload()
        self.assertEqual(set(payload), {"tool", "paths", "digests", "options", "destination"})
        self.assertEqual(payload["tool"], "提取文字")
        self.assertRaises(FrozenInstanceError, setattr, task, "task_id", "other")

    def test_invalid_requests_rejected_before_dispatch(self) -> None:
        queue = self._simulate()
        for req in (
            replace(self.request, tool_id="ai.plan"),
            replace(self.request, tool_id="documents.merge"),
            replace(self.request, tool_id="unknown"),
            replace(self.request, revision=True),
            replace(self.request, revision=-1),
            replace(self.request, paths=("relative.pdf",)),
            replace(self._execute(), digests=("bad",)),
            replace(
                self.request,
                tool_id="security.stamp",
                tool=Tool.STAMP,
                destination=self.root,
                digests=("1" * 64,),
                draft=ParameterDraft(watermark=""),
            ),
        ):
            with self.subTest(key=req.tool_id), self.assertRaises(UserError):
                queue.submit(req, self.limits)
        self.assertFalse(queue.snapshot())
        self.assertFalse(self.threads)

    def test_fifo_single_slot_and_thread_affinity(self) -> None:
        queue = self._simulate("hold")
        first = queue.submit(self.request, self.limits)
        ids = [
            queue.submit(replace(self.request, paths=(str(self.root / f"{n}.pdf"),)), self.limits)
            for n in range(3)
        ]
        self._wait_started()
        self.assertEqual(self.starts, list(self.request.paths))
        self.assertEqual([e.task_id for e in queue.snapshot()], [first, *ids])
        self.assertTrue(queue.cancel(first))
        _until(lambda: not queue.active)
        self.assertEqual([e.task_id for e in self.events if e.terminal], [first, *ids])
        self.assertEqual(self.starts[1:], [str(self.root / f"{n}.pdf") for n in range(3)])
        self.assertEqual(len(set(self.threads)), 1)
        self.assertNotIn(self.owner, self.threads)
        self.assertEqual(set(self.callback_threads), {self.owner})
        for task_id in ids:
            event = self._terminal(task_id)
            self.assertIs(event.phase, Phase.COMPLETED)
            self.assertIs(event.kind, TaskKind.INSPECT)

    def test_inspection_dedup_requires_matching_revision_order_and_limits(self) -> None:
        queue = self._simulate("hold")
        first = queue.submit(self.request, self.limits)
        self._wait_started()
        self.assertEqual(queue.submit(self.request, self.limits), first)
        later = replace(self.request, revision=1)
        second = queue.submit(later, self.limits)
        self.assertEqual(queue.submit(later, self.limits), second)
        other = resolve_limits(Preferences(limits={"max_pages": 20}), environment={})
        third = queue.submit(later, other)
        paths = (self.request.paths[0], str(self.root / "another.pdf"))
        merge = replace(self.request, tool_id="documents.merge", tool=Tool.MERGE, paths=paths)
        fourth = queue.submit(merge, self.limits)
        fifth = queue.submit(replace(merge, paths=paths[::-1]), self.limits)
        self.assertEqual(len({first, second, third, fourth, fifth}), 5)
        queue.cancel(first)
        retry = queue.submit(self.request, self.limits)
        self.assertNotEqual(first, retry)
        _until(lambda: not queue.active)
        self.assertEqual(len(self.starts), 6)
        self.assertEqual(self._terminal(second).revision, 1)
        self.assertIs(self._terminal(first).phase, Phase.CANCELLED)

    def test_pending_cancel_does_not_launch_or_cancel_active_task(self) -> None:
        queue = self._simulate("hold")
        running = queue.submit(self.request, self.limits)
        pending = queue.submit(self._execute(), self.limits)
        self._wait_started()
        self.assertTrue(queue.cancel(pending))
        self.assertFalse(queue.cancel(pending))
        self.assertIs(self.events[-1].phase, Phase.CANCELLING)
        _until(lambda: any(e.terminal for e in self.events))
        self.assertIs(self._terminal(pending).phase, Phase.CANCELLED)
        self.assertTrue(queue.active)
        self.assertEqual(len(self.starts), 1)
        self.assertTrue(queue.cancel(running))
        _until(lambda: not queue.active)
        self.assertFalse(queue.cancel(running))
        self.assertFalse(queue.cancel("unknown"))
        self.assertIs(self._terminal(running).error_code, FailureKind.CANCELLED)

    def test_immediate_cancel_and_shutdown_are_idempotent(self) -> None:
        queue = self._simulate("hold")
        task_id = queue.submit(self.request, self.limits)
        self.assertTrue(queue.cancel(task_id))
        queue.shutdown()
        queue.shutdown()
        with self.assertRaises(UserError):
            queue.submit(self.request, self.limits)
        _until(lambda: bool(self.stops))
        self.assertIs(self._terminal(task_id).phase, Phase.CANCELLED)
        self.assertFalse(queue.active)

    def test_shutdown_cancels_running_and_queued_before_stopped(self) -> None:
        queue = self._simulate("hold")
        ids = [queue.submit(self._execute(), self.limits) for _ in range(4)]
        self._wait_started()
        queue.shutdown()
        _until(lambda: bool(self.stops))
        self.assertEqual(len(self.starts), 1)
        for task_id in ids:
            self.assertIs(self._terminal(task_id).phase, Phase.CANCELLED)

    def test_progress_is_monotone_and_terminal_is_unique(self) -> None:
        queue = self._simulate("progress", "double", "start_error", "done")
        write = replace(self._execute(), tool_id="security.unstamp", tool=Tool.UNSTAMP)
        ids = [queue.submit(write, self.limits) for _ in range(4)]
        self.assertEqual(len(set(ids)), 4)
        _until(lambda: not queue.active)
        events = [e for e in self.events if e.task_id == ids[0]]
        self.assertIn(Phase.VERIFYING, {e.phase for e in events})
        self.assertIn(Phase.COMMITTING, {e.phase for e in events})
        values = [e.completed for e in events]
        self.assertEqual(values, sorted(values))
        self.assertEqual(values[-1], 100)
        self.assertNotIn(100, values[:-1])
        self.assertLess(len(events), 12)
        for index in (0, 1, 3):
            self.assertIs(self._terminal(ids[index]).phase, Phase.COMPLETED)
        self.assertIs(self._terminal(ids[2]).error_code, FailureKind.START)

    def test_malformed_receipts_and_commit_without_reply(self) -> None:
        queue = self._simulate("bad_sources", "bad_directory", "lost")
        first = queue.submit(self.request, self.limits)
        second = queue.submit(self._execute(), self.limits)
        third = queue.submit(self._execute(), self.limits)
        _until(lambda: not queue.active)
        for task_id in (first, second):
            event = self._terminal(task_id)
            self.assertIs(event.error_code, FailureKind.PROTOCOL)
            self.assertIsNone(event.result)
        unknown = self._terminal(third)
        self.assertIs(unknown.phase, Phase.UNCONFIRMED)
        self.assertIn("待核对", unknown.message)
        self.assertEqual(len(self.starts), 3)

    def test_published_write_wins_over_late_cancel(self) -> None:
        queue = self._simulate("published")
        task_id = queue.submit(self._execute(), self.limits)
        self._wait_started()
        self.assertTrue(queue.cancel(task_id))
        _until(lambda: not queue.active)
        event = self._terminal(task_id)
        self.assertIs(event.phase, Phase.COMPLETED)
        assert event.result is not None
        self.assertEqual(event.result.directory, self.root / "结果")

    def test_shutdown_during_runner_creation_never_launches(self) -> None:
        entered = threading.Event()
        resume = threading.Event()

        def factory() -> Runner:
            entered.set()
            if not resume.wait(5):
                raise RuntimeError("测试未及时恢复调度线程")
            return _Controlled("done", self.starts)

        queue = self._start(factory)
        ids = [queue.submit(self._execute(), self.limits) for _ in range(3)]
        try:
            _until(entered.is_set)
            queue.shutdown()
        finally:
            resume.set()
        _until(lambda: bool(self.stops))
        self.assertFalse(self.starts)
        for task_id in ids:
            self.assertIs(self._terminal(task_id).phase, Phase.CANCELLED)

    def test_snapshot_releases_old_previews_but_preserves_published_directories(self) -> None:
        queue = self._simulate()
        write = queue.submit(self._execute(), self.limits)
        ids = [queue.submit(replace(self.request, revision=i), self.limits) for i in range(12)]
        _until(lambda: not queue.active)
        records = {event.task_id: event for event in queue.snapshot()}
        self.assertEqual(list(records), [write, *ids])
        output = records[write].result
        assert output is not None
        self.assertEqual(output.directory, self.root / "结果")
        self.assertIsNone(records[ids[0]].result)
        self.assertIsNotNone(self._terminal(ids[0]).result)
        self.assertEqual(sum(records[key].result is not None for key in ids), 8)

    def test_real_cancel_write_does_not_publish_and_next_task_runs(self) -> None:
        self._pdf()
        queue = self._start(self._worker)
        path = Path(self.request.paths[0])
        digest = hashlib.sha256(path.read_bytes()).hexdigest()

        def cancel_write(event: TaskEvent) -> None:
            if event.phase is Phase.PROCESSING:
                queue.cancel(event.task_id)

        queue.changed.connect(cancel_write)
        write = queue.submit(replace(self._execute(), digests=(digest,)), self.limits)
        check = queue.submit(self.request, self.limits)
        _until(lambda: not queue.active)
        self.assertIs(self._terminal(write).phase, Phase.CANCELLED)
        self.assertIs(self._terminal(check).phase, Phase.COMPLETED)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_real_worker_limit_isolation_and_two_separate_writes(self) -> None:
        self._pdf()
        queue = self._start(self._worker)
        strict = resolve_limits(Preferences(limits={"max_pages": 1, "timeout": 15}), environment={})
        with patch.dict(os.environ, {"PAGEFOLD_MAX_PAGES": "7"}):
            low = queue.submit(self.request, strict)
            ok = queue.submit(self.request, self.limits)
            _until(lambda: not queue.active)
            self.assertIn("页", self._terminal(low).message)
            self.assertIs(self._terminal(low).phase, Phase.FAILED)
            inspected = self._terminal(ok).result
            assert inspected is not None
            self.assertEqual(inspected.sources[0].pages, 2)
            self.workspace.present_result(self.request, inspected.payload(), self.limits.limits)
            write = self.workspace.snapshot()
            ids = [queue.submit(write, self.limits) for _ in range(2)]
            _until(lambda: not queue.active)
            self.assertEqual(os.environ["PAGEFOLD_MAX_PAGES"], "7")
        directories = set()
        for task_id in ids:
            event = self._terminal(task_id)
            self.assertIs(event.phase, Phase.COMPLETED)
            assert event.result is not None and event.result.directory is not None
            self.workspace.present_result(write, event.result.payload(), self.limits.limits)
            directories.add(event.result.directory)
            text = next(event.result.directory.glob("*.txt")).read_text(encoding="utf-8-sig")
            self.assertIn("second", text)
        self.assertEqual(len(directories), 2)

    def test_real_start_failure_crash_timeout_and_recovery(self) -> None:
        self._pdf()
        scripts = iter(("missing", "crash", "timeout", "normal"))

        def factory() -> Runner:
            match next(scripts):
                case "missing":
                    return Runner(executable=self.root / "不存在.exe")
                case "crash":
                    runner = self._worker()
                    runner.process.started.connect(runner.process.kill)
                    return runner
                case "timeout":
                    return _ShortDeadline(executable=self._executable())
                case _:
                    return self._worker()

        queue = self._start(factory)
        ids = [queue.submit(replace(self.request, revision=i), self.limits) for i in range(4)]
        _until(lambda: not queue.active)
        self.assertIs(self._terminal(ids[0]).error_code, FailureKind.START)
        self.assertIs(self._terminal(ids[1]).error_code, FailureKind.CRASH)
        self.assertIs(self._terminal(ids[2]).phase, Phase.TIMED_OUT)
        self.assertIs(self._terminal(ids[3]).phase, Phase.COMPLETED)
