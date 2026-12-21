"""验证页面任务与旧任务共享单个调度线程、受限工作进程和提交登记。"""

import base64
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
from reportlab.pdfgen.canvas import Canvas

from pagefold.model import Tool, UserError
from pagefold.page_editor import Box, PageEditor, PageId, PagePlan, PageState
from pagefold.page_preview import PreviewBatch, PreviewSession, PreviewSize
from pagefold.preferences import LimitSnapshot, Preferences, resolve_limits
from pagefold.requests_v2 import PAGE_TOOL
from pagefold.runner import FailureKind, Runner, encode_request
from pagefold.task_queue import (
    Phase,
    TaskEvent,
    TaskKind,
    TaskQueue,
    TaskResult,
    _PageTask,
)
from pagefold.task_storage import TASK_ENV, TaskStorage
from pagefold.workspace import ParameterDraft, WorkspaceRequest


def _wait(predicate: Callable[[], bool]) -> None:
    if predicate():
        return
    loop = QEventLoop()
    poll = QTimer()
    timeout = QTimer()
    timeout.setSingleShot(True)
    poll.timeout.connect(lambda: loop.quit() if predicate() else None)
    timeout.timeout.connect(loop.quit)
    poll.start(5)
    timeout.start(20000)
    loop.exec()
    poll.stop()
    timeout.stop()
    if not predicate():
        raise AssertionError("页面任务未按时完成")


def _done(result: dict[str, object]) -> dict[str, object]:
    return {"type": "done", "version": 2, "tool_id": PAGE_TOOL, "result": result}


class _LatePreview(Runner):
    """模拟工作进程在收到取消时仍返回有效结果，且重复发出完成信号。"""

    def __init__(self, starts: list[int], result: dict[str, object]) -> None:
        super().__init__()
        self.starts = starts
        self.reply = result

    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        self.starts.append(threading.get_ident())
        self.active = True
        self.progress.emit(25, "等待视口更新")

    def cancel(self) -> None:
        self.active = False
        self.completed.emit(self.reply)
        self.completed.emit(self.reply)


# 只在测试子进程中改变提交行为，退出时故意跳过 finally，覆盖父进程接管回收。
_CRASH = """
import os, sys
from pagefold import worker
from pagefold.task_storage import TaskStorage
commit = TaskStorage.commit
def interrupt(self, count, report):
    if sys.argv[1] == 'after':
        commit(self, count, report)
    os._exit(23)
TaskStorage.commit = interrupt
raise SystemExit(worker.main())
"""


class _Interrupted(Runner):
    def __init__(self, mode: str) -> None:
        super().__init__()
        self.mode = mode

    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        launch = self.process.start

        def intercept(program: str, arguments: list[str]) -> None:
            if self.mode in ("before", "after"):
                arguments = ["-B", "-c", _CRASH, self.mode]
            launch(program, arguments)

        with patch.object(self.process, "start", intercept):
            super().start(data, timeout, snapshot=snapshot)
        if self.mode == "timeout":
            self.deadline.start(1)


class PageQueueTests(unittest.TestCase):
    app: QCoreApplication

    @classmethod
    def setUpClass(cls) -> None:
        existing = QCoreApplication.instance()
        cls.app = existing if existing is not None else QCoreApplication([])

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(
            patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), TASK_ENV: "stale"})
        )
        self.output = self.root / "保存位置"
        self.output.mkdir()
        self.path = self.root / "测试文档.pdf"
        canvas = Canvas(str(self.path), pagesize=(200, 300))
        for index in range(10):
            canvas.drawString(55, 170, f"Page {index}")
            canvas.setFillColorRGB(1, 0, 0)
            canvas.rect(50, 90, 20, 20, fill=1, stroke=0)
            canvas.showPage()
        canvas.save()
        self.original = self.path.read_bytes()
        self.digest = hashlib.sha256(self.original).hexdigest()
        self.plan = PagePlan(
            [PageState(PageId(self.digest, i), Box(0, 0, 200, 300)) for i in range(10)], revision=7
        )
        self.session = PreviewSession()
        self.events: list[TaskEvent] = []
        self.threads: list[int] = []
        self.limits = resolve_limits(Preferences(limits={"timeout": 15}), environment={})

    def _observe(self, event: TaskEvent) -> None:
        self.events.append(event)
        self.threads.append(threading.get_ident())

    def _queue(self, factory: Callable[[], Runner] = Runner) -> TaskQueue:
        queue = TaskQueue(runner_factory=factory)
        queue.changed.connect(self._observe)
        self.addCleanup(self._close, queue)
        return queue

    def _close(self, queue: TaskQueue) -> None:
        queue.shutdown()
        _wait(lambda: queue.is_stopped and queue.recovery is not None)
        queue.deleteLater()
        self.app.processEvents()

    def _terminal(self, task_id: str | None) -> TaskEvent:
        self.assertIsNotNone(task_id)
        matches = [event for event in self.events if event.task_id == task_id and event.terminal]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def _view(self, queue: TaskQueue, index: int) -> str:
        self.session.update(self.plan, index, index + 1, prefetch=0, thumbnail=PreviewSize(2, 3))
        task_id = queue.preview_pages(self.path, self.session, limits=self.limits)
        assert task_id is not None
        return task_id

    def _reply(self) -> dict[str, object]:
        return _done(
            {
                "action": "preview",
                "digest": self.digest,
                "revision": 7,
                "frames": [
                    {
                        "index": 0,
                        "width": 2,
                        "height": 3,
                        "rgb": base64.b64encode(bytes(18)).decode(),
                    }
                ],
            }
        )

    def test_inspection_real_worker_then_legacy_request_share_fifo(self) -> None:
        queue = self._queue()
        first = queue.inspect_pages(self.path, revision=7, limits=self.limits)
        legacy = WorkspaceRequest(
            "documents.text", 2, Tool.TEXT, (str(self.path),), (), None, ParameterDraft()
        )
        second = queue.submit(legacy, self.limits)
        _wait(lambda: not queue.active)
        events = [event for event in self.events if event.terminal]
        self.assertEqual([event.task_id for event in events], [first, second])
        self.assertEqual({event.phase for event in events}, {Phase.COMPLETED})
        result = self._terminal(first).result
        assert result is not None
        self.assertEqual(result.plan, self.plan)
        self.assertIsNone(queue.snapshot()[0].result)
        self.assertEqual(self._terminal(second).tool_id, "documents.text")
        self.assertEqual(set(self.threads), {threading.get_ident()})

    def test_selected_page_then_batched_thumbnails_use_session_cache_only(self) -> None:
        queue = self._queue()
        keys = self.session.update(self.plan, 0, 10, selected=9, detail=PreviewSize(200, 300))
        first = queue.preview_pages(self.path, self.session, limits=self.limits)
        self.assertEqual(queue.preview_pages(self.path, self.session, limits=self.limits), first)
        _wait(lambda: not queue.active)
        completed = [event for event in self.events if event.terminal]
        self.assertEqual(len(completed), 3, [(e.phase, e.message) for e in completed])
        self.assertEqual(completed[0].task_id, first)
        self.assertTrue(
            all(e.kind is TaskKind.PREVIEW and e.phase is Phase.COMPLETED for e in completed)
        )
        self.assertEqual([len(e.result.frames) for e in completed if e.result], [1, 8, 2])
        self.assertTrue(all(self.session.cached(key) is not None for key in keys))
        self.assertEqual(queue.snapshot(), ())
        self.session.update(self.plan, 0, 10, selected=9, detail=PreviewSize(200, 300))
        self.assertIsNone(queue.preview_pages(self.path, self.session, limits=self.limits))
        self.session.clear()
        self.assertEqual(self.session.cached_bytes, 0)

    def test_switch_document_in_completion_callback_drops_remaining_batches(self) -> None:
        queue = self._queue()
        next_path = self.root / "第二份.pdf"
        canvas = Canvas(str(next_path), pagesize=(200, 300))
        canvas.drawString(20, 40, "Next")
        canvas.save()
        digest = hashlib.sha256(next_path.read_bytes()).hexdigest()
        second = PagePlan([PageState(PageId(digest, 0), Box(0, 0, 200, 300))])
        self.session.update(self.plan, 0, 10, selected=2)

        def switch(event: TaskEvent) -> None:
            if event.terminal and event.revision == self.plan.revision:
                self.session.update(second, 0, 1)

        queue.changed.connect(switch)
        first = queue.preview_pages(self.path, self.session, limits=self.limits)
        _wait(lambda: not queue.active)
        self.assertIs(self._terminal(first).phase, Phase.COMPLETED)
        self.assertEqual(len([e for e in self.events if e.terminal]), 1)
        self.assertEqual(self.session.cached_bytes, 0)
        latest = queue.preview_pages(next_path, self.session, limits=self.limits)
        _wait(lambda: not queue.active)
        self.assertIs(self._terminal(latest).phase, Phase.COMPLETED)
        self.assertGreater(self.session.cached_bytes, 0)

    def test_maximum_preview_crosses_process_pipe_without_legacy_progress(self) -> None:
        queue = self._queue()
        legacy: list[int] = []
        queue.progress.connect(lambda percent, _message: legacy.append(percent))
        editor = PageEditor(self.plan)
        editor.crop(self.plan.pages[0].page_id, Box(0, 0, 150, 100))
        self.session.update(editor.plan, 0, 0, selected=0, detail=PreviewSize(1536, 1024))
        task_id = queue.preview_pages(self.path, self.session, limits=self.limits)
        _wait(lambda: not queue.active)
        event = self._terminal(task_id)
        self.assertIs(event.phase, Phase.COMPLETED, event.message)
        self.assertEqual(self.session.cached_bytes, 1536 * 1024 * 3)
        self.assertEqual(legacy, [])

    def test_preview_pixels_follow_edit_plan_and_screen_rotation(self) -> None:
        queue = self._queue()
        editor = PageEditor(self.plan)
        key = self.plan.pages[3].page_id
        editor.move(key, 0)
        editor.rotate(key, 90)
        editor.crop(key, Box(20, 30, 180, 220))
        keys = self.session.update(editor.plan, 0, 0, selected=0, detail=PreviewSize(300, 300, 1))
        task_id = queue.preview_pages(self.path, self.session, limits=self.limits)
        _wait(lambda: not queue.active)
        event = self._terminal(task_id)
        self.assertEqual((event.phase, event.revision), (Phase.COMPLETED, 10), event.message)
        frame = self.session.cached(keys[0])
        assert frame is not None
        self.assertEqual((frame.width, frame.height), (190, 160))
        offset = (40 * 190 + 70) * 3
        self.assertEqual(frame.rgb[offset : offset + 3], b"\xff\x00\x00")

    def test_rapid_a_b_a_rejects_old_success_and_queued_middle_task(self) -> None:
        starts: list[int] = []
        reply = self._reply()

        def factory() -> Runner:
            return _LatePreview(starts, reply) if not starts else Runner()

        queue = self._queue(factory)
        first = self._view(queue, 0)
        _wait(lambda: any(e.completed == 25 for e in self.events))
        middle = self._view(queue, 1)
        latest = self._view(queue, 0)
        _wait(lambda: not queue.active)
        self.assertNotEqual(starts, [threading.get_ident()])
        for old in (first, middle):
            self.assertIs(self._terminal(old).phase, Phase.CANCELLED)
            self.assertIsNone(self._terminal(old).result)
        self.assertIs(self._terminal(latest).phase, Phase.COMPLETED)
        self.assertEqual(self.session.cached_bytes, 18)
        self.assertEqual(queue.snapshot(), ())

    def test_empty_view_cancels_running_request_and_discards_delayed_reply(self) -> None:
        queue = self._queue(lambda: _LatePreview([], self._reply()))
        task_id = self._view(queue, 0)
        _wait(lambda: any(e.completed == 25 for e in self.events))
        self.session.update(self.plan, 0, 0)
        self.assertIsNone(queue.preview_pages(self.path, self.session, limits=self.limits))
        _wait(lambda: not queue.active)
        self.assertIs(self._terminal(task_id).phase, Phase.CANCELLED)
        self.assertEqual(self.session.cached_bytes, 0)

    def test_shutdown_cancels_running_preview_and_pending_batches(self) -> None:
        queue = self._queue(lambda: _LatePreview([], self._reply()))
        self.session.update(self.plan, 0, 10, selected=0)
        first = queue.preview_pages(self.path, self.session, limits=self.limits)
        _wait(lambda: any(e.completed == 25 for e in self.events))
        queue.shutdown()
        _wait(lambda: queue.is_stopped)
        self.assertIs(self._terminal(first).phase, Phase.CANCELLED)
        self.assertIsNone(self.session.take())
        self.assertFalse(queue.active)
        with self.assertRaises(UserError):
            queue.inspect_pages(self.path)

    def test_invalid_snapshots_rejected_without_launching(self) -> None:
        queue = self._queue()
        strict = resolve_limits(Preferences(limits={"max_pages": 2}), environment={})
        with self.assertRaises(UserError):
            queue.inspect_pages(Path("relative.pdf"))
        with self.assertRaises(UserError):
            queue.inspect_pages(self.path, revision=True)
        with self.assertRaises(UserError):
            queue.export_pages(self.path, self.plan, self.output, limits=strict)
        self.session.update(self.plan, 0, 1)
        with self.assertRaises(UserError):
            queue.preview_pages(self.path, self.session, limits=strict)
        self.assertIsNone(self.session.take())
        self.assertFalse(queue.active)
        self.assertEqual(self.events, [])

    def test_mismatched_reply_fields_and_corrupt_pixels_are_rejected(self) -> None:
        keys = self.session.update(self.plan, 0, 1, prefetch=0, thumbnail=PreviewSize(2, 3))
        task = _PageTask(self.path, 7, self.limits, batch=PreviewBatch(10, keys))
        reply = self._reply()
        result = reply["result"]
        assert isinstance(result, dict)
        frame = result["frames"][0]
        for change in (
            {"index": 1},
            {"index": False},
            {"width": True},
            {"height": 4},
            {"rgb": "!" * 24},
            {"rgb": "A" * 20},
            {"extra": 1},
        ):
            with self.subTest(change=change), self.assertRaises((ValueError, UserError)):
                TaskResult.parse(task, _done({**result, "frames": [{**frame, **change}]}))
        malformed_cases: list[dict[str, object]] = [
            {"digest": "a" * 64},
            {"revision": 6},
            {"revision": 7.0},
            {"action": "inspect"},
            {"frames": []},
            {"frames": [frame, frame]},
        ]
        for malformed in malformed_cases:
            with self.assertRaises(ValueError):
                TaskResult.parse(task, _done({**result, **malformed}))
        for envelope in (
            {"version": 1},
            {"version": 2.0},
            {"tool_id": "documents.text"},
            {"type": "inspected"},
        ):
            with self.assertRaises(ValueError):
                TaskResult.parse(task, {**reply, **envelope})

    def test_malformed_geometry_and_export_receipts_cannot_pass_as_success(self) -> None:
        inspect = _PageTask(self.path, 7, self.limits)
        page = {
            "box": {"left": 0, "bottom": 0, "right": 200, "top": 300},
            "rotation": 0,
            "user_unit": 1,
        }
        changes: list[dict[str, object]] = [
            {"rotation": 360},
            {"rotation": True},
            {"user_unit": 0},
            {"box": {}},
            {"index": 1},
        ]
        for change in changes:
            with self.assertRaises((ValueError, UserError)):
                TaskResult.parse(
                    inspect,
                    _done(
                        {"action": "inspect", "digest": self.digest, "pages": [{**page, **change}]}
                    ),
                )
        export = replace(inspect, plan=self.plan, destination=self.output)
        raw = {
            "action": "export",
            "revision": 7,
            "directory": str(self.output / "合法"),
            "count": 1,
            "note": "",
        }
        for patch_data in (
            {"count": True},
            {"count": 2},
            {"directory": str(self.root / "错误")},
            {"note": None},
            {"revision": 6},
            {"action": "preview"},
        ):
            with self.assertRaises((ValueError, UserError)):
                TaskResult.parse(export, _done({**raw, **patch_data}))

    def test_runner_validates_snapshot_before_start_and_blocks_old_executable(self) -> None:
        task = _PageTask(self.path, 7, self.limits)
        raw = task.payload()
        self.assertEqual(json.loads(encode_request(raw, snapshot=self.limits)), raw)
        with self.assertRaises(UserError):
            encode_request(raw)
        with self.assertRaises(UserError):
            encode_request(raw, snapshot=resolve_limits(Preferences(), environment={}))
        runner = Runner(executable=self.root / "旧版.exe")
        with self.assertRaisesRegex(UserError, "旧版"):
            runner.start(raw, 15, snapshot=self.limits)
        self.assertFalse(runner.active)
        self.assertFalse(runner.registered)

    def test_runner_rejects_duplicate_fields_progress_regression_and_wrong_version(self) -> None:
        runner = Runner()
        runner._v2_tool = PAGE_TOOL
        progress = {"type": "progress", "message": "检查", "version": 2, "percent": 55}
        runner._v2_event(bytearray(json.dumps(progress).encode()))
        for change in (
            {"percent": 54},
            {"percent": 100},
            {"version": True},
            {"percent": False},
            {"version": 1},
            {"percent": 56, "other": True},
        ):
            with self.assertRaises(ValueError):
                runner._v2_event(bytearray(json.dumps({**progress, **change}).encode()))
        with self.assertRaises(UserError):
            runner._v2_event(bytearray(b'{"type":"done","type":"error"}'))

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 任务登记")
    def test_registered_export_survives_edit_and_preserves_source(self) -> None:
        queue = self._queue()
        editor = PageEditor(self.plan)
        first = self.plan.pages[0].page_id
        editor.rotate(first, 90)
        editor.crop(first, Box(20, 30, 180, 220))
        editor.move(first, 9)
        task_id = queue.export_pages(self.path, editor.plan, self.output, limits=self.limits)
        editor.undo()
        editor.undo()
        _wait(lambda: not queue.active)
        final = self._terminal(task_id)
        self.assertIs(final.phase, Phase.COMPLETED, final.message)
        self.assertEqual(final.revision, 10)
        phases = [e.phase for e in self.events]
        self.assertIn(Phase.VERIFYING, phases)
        self.assertIn(Phase.COMMITTING, phases)
        result = final.result
        assert result is not None and result.directory is not None
        self.assertIn("仍可恢复", result.note)
        self.assertEqual(list(self.output.iterdir()), [result.directory])
        with PdfReader(result.directory / "页面管理.pdf") as pdf:
            self.assertEqual(pdf.pages[-1].rotation, 90)
            self.assertEqual(pdf.pages[-1].extract_text().strip(), "Page 0")
            self.assertEqual(list(pdf.pages[-1].cropbox), [20, 30, 180, 220])
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(TaskStorage().root.iterdir()), [])

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 任务登记")
    def test_timeout_crash_before_and_after_commit_and_following_task(self) -> None:
        modes = iter(("timeout", "before", "after", "normal"))
        queue = self._queue(lambda: _Interrupted(next(modes)))
        ids = [
            queue.export_pages(self.path, self.plan, self.output, limits=self.limits)
            for _ in range(3)
        ]
        next_id = queue.inspect_pages(self.path, limits=self.limits)
        _wait(lambda: not queue.active)
        self.assertIs(self._terminal(ids[0]).phase, Phase.TIMED_OUT)
        self.assertIs(self._terminal(ids[1]).error_code, FailureKind.CRASH)
        recovered = self._terminal(ids[2])
        self.assertIs(recovered.phase, Phase.COMPLETED, recovered.message)
        assert recovered.result is not None and recovered.result.directory is not None
        self.assertIn("登记", recovered.message)
        self.assertTrue((recovered.result.directory / "页面管理.pdf").is_file())
        self.assertEqual(list(self.output.iterdir()), [recovered.result.directory])
        self.assertEqual(list(TaskStorage().root.iterdir()), [])
        self.assertIs(self._terminal(next_id).phase, Phase.COMPLETED)
        self.assertEqual(self.path.read_bytes(), self.original)


if __name__ == "__main__":
    unittest.main()
