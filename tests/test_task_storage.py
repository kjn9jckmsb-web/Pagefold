"""实测 Windows 的目录重命名、DPAPI、实例锁和旧引擎协议。"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
from reportlab.pdfgen.canvas import Canvas

from pagefold.engine import execute
from pagefold.model import Job, Limits, Options, Tool, UserError
from pagefold.preferences import LimitSnapshot
from pagefold.runner import FailureKind, Runner
from pagefold.sources import Output
from pagefold.task_queue import Phase, RecoveryReport, TaskEvent, TaskQueue, recover_tasks
from pagefold.task_storage import TASK_ENV, CommitStatus, Recovery, TaskStorage
from pagefold.workspace import ParameterDraft, WorkspaceRequest


def _report(_percent: int, _message: str) -> None:
    """本用例不取消任务。"""


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 当前用户 DPAPI")
class TaskStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.parent = self.base / "用户的保存位置"
        self.parent.mkdir()
        self.source = self.base / "输入.pdf"
        canvas = Canvas(str(self.source))
        for text in ("Page one", "Page two"):
            canvas.drawString(50, 600, text)
            canvas.showPage()
        canvas.save()
        self.job = self._job(Tool.TEXT)
        self.store = TaskStorage(root=self.base / "私有登记")
        self.enterContext(self.store.lease())

    def _job(self, tool: Tool, *paths: Path, **options: object) -> Job:
        sources = list(paths) or [self.source]
        hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in sources]
        return Job(tool, sources, hashes, self.parent, Options.parse(tool, options))

    def _reopen(self) -> TaskStorage:
        return TaskStorage(self.store.task_id, root=self.store.root)

    def _execute(self) -> dict[str, object]:
        return execute(self.job, Limits(), _report, storage=self.store)

    def _assert_rollback(self) -> None:
        self.assertFalse(self.store.work.exists())
        self.assertEqual(list(self.parent.iterdir()), [])
        for _ in range(2):
            self.assertEqual(self._reopen().cleanup(), Recovery(CommitStatus.NOT_PUBLISHED))
        self.assertTrue(self.store.record.is_file())
        self.store.cleanup(acknowledge=True)
        self.assertFalse(self.store.record.exists())

    def test_registration_precedes_creation_and_protects_paths(self) -> None:
        destination = self.store.register(self.job)
        self.assertEqual(destination.parent, self.parent)
        self.assertFalse(self.store.work.exists())
        self.assertEqual(list(self.parent.iterdir()), [])
        data = self.store.record.read_bytes()
        for path in [self.parent, self.source]:
            self.assertNotIn(str(path).encode(), data)
            self.assertNotIn(str(path).encode("utf-16-le"), data)
        self._assert_rollback()

    def test_bad_id_duplicate_registration_and_owner_lock(self) -> None:
        for key in ("", "../other", "0" * 33, "A" * 32):
            with self.subTest(key=key), self.assertRaises(UserError):
                TaskStorage(key, root=self.base)
        with self.assertRaises(UserError), self._reopen().lease():
            self.fail("不应取得其他实例的锁")
        self.store.register(self.job)
        original = self.store.record.read_bytes()
        with self.assertRaises(UserError):
            self._reopen().register(self.job)
        self.assertEqual(original, self.store.record.read_bytes())

    def test_request_bound_to_source_destination_and_options(self) -> None:
        self.store.register(self.job)
        for other in (
            replace(self.job, destination=self.base),
            replace(self.job, options=Options(pages="1")),
            replace(self.job, tool=Tool.SPLIT),
        ):
            with self.subTest(other=other), self.assertRaises(UserError):
                execute(other, Limits(), _report, storage=self._reopen())
        self._assert_rollback()

    def test_seven_tools_publish_only_verified_outputs(self) -> None:
        other = self.base / "第二份.pdf"
        other.write_bytes(self.source.read_bytes())
        photo = self.base / "图.png"
        with Image.new("RGB", (32, 48), "orange") as image:
            image.save(photo)
        marked = self.source
        for tool in Tool:
            with self.subTest(tool=tool):
                match tool:
                    case Tool.MERGE:
                        job = self._job(tool, self.source, other)
                    case Tool.SPLIT:
                        job = self._job(tool, every=1)
                    case Tool.RENDER:
                        job = self._job(tool, format="JPEG", dpi=72)
                    case Tool.STAMP:
                        job = self._job(tool, text="内部资料")
                    case Tool.UNSTAMP:
                        job = self._job(tool, marked)
                    case Tool.COMPOSE:
                        job = self._job(tool, photo)
                    case Tool.TEXT:
                        job = self.job
                store = TaskStorage(root=self.store.root)
                final = store.register(job)
                result = execute(job, Limits(), _report, storage=store)
                count = 2 if tool in (Tool.RENDER, Tool.SPLIT) else 1
                self.assertEqual(result["directory"], str(final))
                self.assertEqual(result["count"], count)
                self.assertEqual(len(list(final.iterdir())), count)
                self.assertEqual(
                    store.cleanup(acknowledge=True), Recovery(CommitStatus.PUBLISHED, final, count)
                )
                self.assertFalse(store.work.exists())
                self.assertFalse(store.record.exists())
                self.assertEqual(
                    [hashlib.sha256(p.read_bytes()).hexdigest() for p in job.paths], job.digests
                )
                if tool == Tool.STAMP:
                    marked = final / "水印文档.pdf"
                if tool == Tool.UNSTAMP:
                    self.assertIn("comparison", result)
        self.assertEqual(len(list(self.parent.iterdir())), len(Tool))

    def test_legacy_entry_preflight_and_worker_environment(self) -> None:
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.base)}):
            os.environ.pop(TASK_ENV, None)
            old = execute(self.job, Limits(), _report)
            self.assertEqual(set(old), {"type", "directory", "count", "note"})
            store = TaskStorage()
            final = store.register(self.job)
            os.environ[TASK_ENV] = store.task_id
            inspected = execute(replace(self.job, destination=None, digests=[]), Limits(), _report)
            self.assertEqual(inspected["type"], "inspected")
            new = execute(self.job, Limits(), _report)
            self.assertEqual(set(new), set(old))
            self.assertEqual(new["directory"], str(final))
            self.assertEqual(store.cleanup(acknowledge=True).status, CommitStatus.PUBLISHED)
            os.environ[TASK_ENV] = "../invalid"
            with self.assertRaises(UserError):
                execute(self.job, Limits(), _report)
            self.assertEqual(len(list(self.parent.iterdir())), 2)

    def test_cancel_during_writing_and_before_rename(self) -> None:
        for threshold in (30, 98):
            with self.subTest(threshold=threshold):
                self.store.register(self.job)

                def cancel(percent: int, _message: str, stop: int = threshold) -> None:
                    if percent >= stop:
                        raise UserError("任务已取消")

                with self.assertRaisesRegex(UserError, "已取消"):
                    execute(self.job, Limits(), cancel, storage=self.store)
                self._assert_rollback()

    def test_disk_failure_during_output(self) -> None:
        self.store.register(self.job)
        with (
            patch.object(Output, "verify", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            self._execute()
        self._assert_rollback()

    def test_disk_failure_during_registration_and_preparation(self) -> None:
        with patch("os.fsync", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.store.register(self.job)
        self.assertFalse(self.store.record.exists())
        self.assertFalse(self.store.record.with_suffix(".new").exists())
        self.assertFalse(self.store.work.exists())
        for writes in range(3):
            with self.subTest(writes=writes):
                self.store.register(self.job)
                with (
                    patch("os.fsync", side_effect=[None] * writes + [OSError("disk full")]),
                    self.assertRaises(OSError),
                ):
                    self._execute()
                self._assert_rollback()

    def test_lost_reply_after_real_rename_never_republishes(self) -> None:
        final = self.store.register(self.job)
        rename = Path.rename

        def lose_reply(source: Path, target: Path) -> Path:
            self.assertEqual(source.parent, target.parent)
            self.assertEqual(target, final)
            rename(source, target)
            raise BrokenPipeError("lost reply")

        with patch.object(Path, "rename", lose_reply), self.assertRaises(BrokenPipeError):
            self._execute()
        expected = Recovery(CommitStatus.PUBLISHED, final, 1)
        self.assertEqual(self._reopen().reconcile(), expected)
        with self.assertRaises(UserError):
            self._execute()
        self.assertEqual(self._reopen().cleanup(acknowledge=True), expected)
        self.assertEqual(list(self.parent.iterdir()), [final])
        self.assertIn("Page two", (final / "提取文字.txt").read_text(encoding="utf-8-sig"))

    def test_replaced_or_missing_result_never_counts_as_success(self) -> None:
        final = self.store.register(self.job)
        self._execute()
        saved = final.rename(self.base / "已移动")
        self.assertEqual(self._reopen().reconcile().status, CommitStatus.UNCONFIRMED)
        final.mkdir()
        foreign = final / "提取文字.txt"
        foreign.write_bytes((saved / foreign.name).read_bytes())
        self.assertEqual(self._reopen().cleanup(acknowledge=True).status, CommitStatus.UNCONFIRMED)
        self.assertTrue(foreign.is_file())
        self.assertTrue(self.store.record.is_file())

    def test_modified_file_in_original_directory_needs_review(self) -> None:
        final = self.store.register(self.job)
        self._execute()
        path = final / "提取文字.txt"
        path.write_bytes(b"updated by user")
        self.assertEqual(self.store.cleanup(acknowledge=True).status, CommitStatus.UNCONFIRMED)
        self.assertEqual(path.read_bytes(), b"updated by user")
        self.assertTrue(self.store.record.exists())

    def test_target_collision_is_preserved(self) -> None:
        final = self.store.register(self.job)
        final.mkdir()
        other = final / "已有文件"
        other.write_bytes(b"keep")
        with self.assertRaises(UserError):
            self._execute()
        self.assertEqual(self.store.cleanup().status, CommitStatus.NOT_PUBLISHED)
        self.assertEqual(other.read_bytes(), b"keep")

    def test_unknown_file_and_active_worker_block_cleanup(self) -> None:
        self.store.register(self.job)
        with (
            self.assertRaisesRegex(UserError, "身份"),
            self.store.staging(self.job) as (stage, final),
        ):
            self.assertEqual(stage.parent, final.parent)
            self.assertNotEqual(self.store.work.parent, final.parent)
            with self.assertRaisesRegex(UserError, "任务锁"):
                self._reopen().cleanup(acknowledge=True)
            foreign = stage / "其他文件.pdf"
            foreign.write_bytes(b"keep")
        self.assertEqual(foreign.read_bytes(), b"keep")
        self.assertTrue(self.store.record.exists())
        foreign.unlink()
        self.store.cleanup()
        self._assert_rollback()

    def test_hard_link_is_never_removed(self) -> None:
        self.store.register(self.job)
        with (
            ExitStack() as stack,
            self.assertRaisesRegex(UserError, "身份"),
            self.store.staging(self.job) as (stage, _),
        ):
            other = stage / "提取文字.txt"
            try:
                other.hardlink_to(self.source)
                self.assertTrue(other.samefile(self.source))
            except PermissionError:
                # 受限令牌可能禁止创建硬链接，仅替代目标文件的链接计数。
                other.write_bytes(self.source.read_bytes())
                lstat = Path.lstat

                def linked(path: Path) -> os.stat_result:
                    info = lstat(path)
                    if path != other:
                        return info
                    parts = list(info)
                    parts[3] = 2
                    return os.stat_result(parts)

                stack.enter_context(patch.object(Path, "lstat", linked))
        self.assertEqual(other.read_bytes(), self.source.read_bytes())
        other.unlink()
        self.store.cleanup()
        self._assert_rollback()

    def test_replaced_stage_directory_is_untouched(self) -> None:
        self.store.register(self.job)
        with self.assertRaisesRegex(UserError, "身份"), self.store.staging(self.job) as (stage, _):
            stage.rename(self.base / "原暂存")
            stage.mkdir()
            other = stage / "提取文字.txt"
            other.write_bytes(b"keep")
        with self.assertRaises(UserError):
            self._reopen().cleanup(acknowledge=True)
        self.assertEqual(other.read_bytes(), b"keep")
        self.assertTrue(self.store.record.exists())

    def test_damaged_or_swapped_record_fails_closed(self) -> None:
        self.store.register(self.job)
        original = self.store.record.read_bytes()
        other = TaskStorage(root=self.store.root)
        other.register(self.job)
        for data in (original[:40], other.record.read_bytes(), b"x" * 65537):
            with self.subTest(size=len(data)):
                self.store.record.write_bytes(data)
                self.assertEqual(self.store.reconcile().status, CommitStatus.UNCONFIRMED)
                with self.assertRaises(UserError):
                    self._execute()
                self.assertEqual(list(self.parent.iterdir()), [])
                self.assertTrue(self.store.record.exists())

    def test_busy_directory_retains_registration_until_retry(self) -> None:
        final = self.store.register(self.job)
        with (
            patch.object(Path, "rmdir", side_effect=PermissionError("busy")) as blocked,
            self.assertRaisesRegex(UserError, "清理失败"),
        ):
            self._execute()
        self.assertEqual(blocked.call_count, 3)
        self.assertTrue(self.store.work.exists())
        self.assertTrue(self.store.record.exists())
        self.assertEqual(
            self._reopen().cleanup(acknowledge=True), Recovery(CommitStatus.PUBLISHED, final, 1)
        )
        self.assertTrue(final.exists())
        self.assertFalse(self.store.work.exists())
        self.assertFalse(self.store.record.exists())


def _interrupt_worker(mode: str) -> None:
    """在真正的重命名两侧停住进程，让父进程精确触发强杀。"""
    from pagefold.worker import main

    rename = Path.rename

    def stop_at_commit(source: Path, target: Path) -> Path:
        if source.suffix != ".tmp":
            return rename(source, target)
        if mode == "after":
            rename(source, target)
        print(json.dumps({"type": "progress", "percent": 99, "message": "kill"}), flush=True)
        Event().wait(15)
        raise RuntimeError("未在时限内收到终止信号")

    with patch.object(Path, "rename", stop_at_commit):
        sys.exit(main())


def _abandon() -> None:
    """模拟整次会话中断，跳过 Python 清理代码并由系统释放两个锁。"""
    job = Job.parse(json.load(sys.stdin.buffer))
    storage = TaskStorage(os.environ[TASK_ENV])
    with storage.lease():
        storage.register(job)
        with storage.staging(job) as (stage, _):
            (stage / "提取文字.txt").write_bytes(b"incomplete")
            os._exit(23)


def _child(command: str) -> list[str]:
    return ["-B", "-c", f"import runpy; runpy.run_path('tests/test_task_storage.py'){command}"]


class _Probe(Runner):
    def __init__(self, keys: list[str], mode: str) -> None:
        super().__init__()
        self.keys = keys
        self.mode = mode
        self.progress.connect(self._kill_at_commit)

    def _kill_at_commit(self, percent: int, message: str) -> None:
        if percent == 99 and message == "kill":
            self.keys.append("killed")
            self.process.kill()

    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        launch = self.process.start

        def intercept(program: str, arguments: list[str]) -> None:
            self.keys.append(self.process.processEnvironment().value(TASK_ENV))
            if self.mode in ("before", "after"):
                arguments = _child(f"['_interrupt_worker']('{self.mode}')")
            elif self.mode == "missing":
                program = str(Path.cwd() / "absent-worker.exe")
            launch(program, arguments)

        with patch.object(self.process, "start", intercept):
            super().start(data, timeout, snapshot=snapshot)


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 工作进程与实例锁")
class QueueStorageTests(unittest.TestCase):
    app: QCoreApplication

    @classmethod
    def setUpClass(cls) -> None:
        existing = QCoreApplication.instance()
        cls.app = existing if existing is not None else QCoreApplication([])

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.enterContext(
            patch.dict(os.environ, {"LOCALAPPDATA": str(self.base), TASK_ENV: "stale"})
        )
        self.target = self.base / "保存"
        self.target.mkdir()
        self.source = self.base / "样本.pdf"
        canvas = Canvas(str(self.source))
        canvas.drawString(40, 500, "Original")
        canvas.save()
        self.original = self.source.read_bytes()
        self.request = WorkspaceRequest(
            "documents.text",
            1,
            Tool.TEXT,
            (str(self.source),),
            (hashlib.sha256(self.original).hexdigest(),),
            self.target,
            ParameterDraft(),
        )
        self.job = Job.parse(self.request.payload())
        self.keys: list[str] = []

    def _wait(self, condition: Callable[[], bool]) -> None:
        if condition():
            return
        loop = QEventLoop()
        poll = QTimer()
        timeout = QTimer()
        timeout.setSingleShot(True)
        poll.timeout.connect(lambda: loop.quit() if condition() else None)
        timeout.timeout.connect(loop.quit)
        poll.start(5)
        timeout.start(20000)
        loop.exec()
        poll.stop()
        timeout.stop()
        self.assertTrue(condition(), "队列未按时完成")

    def _close(self, queue: TaskQueue) -> None:
        queue.shutdown()
        self._wait(lambda: queue.is_stopped and queue.recovery is not None)
        queue.deleteLater()
        self.app.processEvents()

    def _queue(self, mode: str = "normal") -> TaskQueue:
        queue = TaskQueue(runner_factory=lambda: _Probe(self.keys, mode))
        self.addCleanup(self._close, queue)
        return queue

    def _write(self, queue: TaskQueue) -> TaskEvent:
        key = queue.submit(self.request)
        self._wait(lambda: not queue.active)
        event = queue.snapshot()[-1]
        self.assertEqual(event.task_id, key)
        self.assertTrue(event.terminal)
        self.assertEqual(self.source.read_bytes(), self.original)
        return event

    def _abandoned(self) -> TaskStorage:
        store = TaskStorage()
        result = subprocess.run(
            [sys.executable, *_child("['_abandon']()")],
            input=json.dumps(self.request.payload()).encode(),
            capture_output=True,
            timeout=20,
            env={**os.environ, TASK_ENV: store.task_id},
        )
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertTrue(store.record.exists())
        self.assertTrue(store.work.exists())
        return store

    def test_environment_is_private_and_inspection_has_no_registration(self) -> None:
        queue = self._queue()
        queue.submit(replace(self.request, destination=None, digests=()))
        first = self._write(queue)
        second = self._write(queue)
        self.assertEqual(self.keys, ["", first.task_id, second.task_id])
        self.assertEqual(os.environ[TASK_ENV], "stale")
        self.assertTrue(all(item.phase is Phase.COMPLETED for item in queue.snapshot()))
        self.assertEqual(list(TaskStorage().root.iterdir()), [])
        self.assertEqual(len(list(self.target.iterdir())), 2)

    def test_real_kill_before_rename_rolls_back(self) -> None:
        event = self._write(self._queue("before"))
        self.assertEqual(self.keys, [event.task_id, "killed"])
        self.assertIs(event.phase, Phase.FAILED)
        self.assertIs(event.error_code, FailureKind.CRASH)
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(list(TaskStorage().root.iterdir()), [])

    def test_real_kill_after_rename_restores_success_once(self) -> None:
        queue = self._queue("after")
        events: list[TaskEvent] = []
        queue.changed.connect(events.append)
        event = self._write(queue)
        self.assertEqual(self.keys, [event.task_id, "killed"])
        self.assertEqual([item for item in events if item.terminal], [event])
        self.assertIs(event.phase, Phase.COMPLETED)
        assert event.result is not None and event.result.directory is not None
        self.assertIn("核对", event.result.note)
        self.assertEqual(list(self.target.iterdir()), [event.result.directory])
        self.assertEqual(list(TaskStorage().root.iterdir()), [])

    def test_failed_start_releases_both_locks(self) -> None:
        event = self._write(self._queue("missing"))
        self.assertIs(event.error_code, FailureKind.START)
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(list(TaskStorage().root.iterdir()), [])

    def test_startup_cleans_killed_session_and_keeps_published_results(self) -> None:
        abandoned = self._abandoned()
        committed = TaskStorage()
        final = committed.register(self.job)
        execute(self.job, Limits(), _report, storage=committed)
        queue = self._queue()
        self._wait(lambda: queue.recovery is not None)
        self.assertEqual(queue.recovery, RecoveryReport(published=(final,), discarded=1))
        self.assertFalse(abandoned.record.exists())
        self.assertFalse(abandoned.work.exists())
        self.assertEqual(list(self.target.iterdir()), [final])
        self.assertEqual(recover_tasks(), RecoveryReport())
        self.assertEqual(queue.snapshot(), ())

    def test_startup_waits_for_recovery_before_starting_write(self) -> None:
        entered, release = Event(), Event()

        def delayed() -> RecoveryReport:
            entered.set()
            if not release.wait(10):
                return RecoveryReport(pending=1)
            return RecoveryReport()

        with patch("pagefold.task_queue.recover_tasks", delayed):
            queue = self._queue()
            try:
                self._wait(entered.is_set)
                key = queue.submit(self.request)
                self.assertTrue(queue.active)
                self.assertTrue(queue.cancel(key))
                self._wait(lambda: not queue.active)
                self.assertIs(queue.snapshot()[0].phase, Phase.CANCELLED)
                self.assertEqual(self.keys, [])
                second = queue.submit(self.request)
                self.assertIsNone(queue.recovery)
            finally:
                release.set()
            self._wait(lambda: not queue.active)
        self.assertEqual(self.keys, [second])
        self.assertIs(queue.snapshot()[-1].phase, Phase.COMPLETED)

    def test_live_owner_and_live_worker_each_block_recovery(self) -> None:
        store = TaskStorage()
        with store.lease():
            store.register(self.job)
            self.assertEqual(recover_tasks(), RecoveryReport(busy=1))
            self.assertTrue(store.record.exists())
        with store.staging(self.job) as (stage, _):
            self.assertEqual(recover_tasks(), RecoveryReport(busy=1))
            self.assertTrue(stage.exists())
        self.assertEqual(recover_tasks(), RecoveryReport(discarded=1))

    def test_unknown_and_damaged_files_are_preserved_while_others_recover(self) -> None:
        store = self._abandoned()
        stage = next(self.target.iterdir())
        unknown = stage / "个人笔记.txt"
        unknown.write_bytes(b"keep")
        unrelated = store.root / "other.task"
        unrelated.write_bytes(b"do not scan")
        damaged = TaskStorage()
        damaged.record.write_bytes(b"bad record")
        other = TaskStorage()
        other.register(self.job)
        self.assertEqual(recover_tasks(), RecoveryReport(discarded=1, pending=2))
        self.assertTrue(store.record.exists())
        self.assertTrue((stage / "提取文字.txt").exists())
        self.assertEqual(unknown.read_bytes(), b"keep")
        self.assertEqual(unrelated.read_bytes(), b"do not scan")
        self.assertEqual(damaged.record.read_bytes(), b"bad record")
        self.assertFalse(other.record.exists())

    def test_cleanup_failure_keeps_success_and_retries_on_next_launch(self) -> None:
        queue = self._queue("after")
        self._wait(lambda: queue.recovery is not None)
        with patch.object(Path, "rmdir", side_effect=PermissionError("busy")):
            event = self._write(queue)
        self.assertIs(event.phase, Phase.COMPLETED)
        assert event.result is not None and event.result.directory is not None
        self.assertIn("清理未完成", event.result.note)
        store = TaskStorage(event.task_id)
        self.assertTrue(store.record.exists())
        self.assertTrue(store.work.exists())
        restarted = self._queue()
        self._wait(lambda: restarted.recovery is not None)
        self.assertEqual(restarted.recovery, RecoveryReport(published=(event.result.directory,)))
        self.assertFalse(store.work.exists())
        self.assertFalse(store.record.exists())
        self.assertEqual(list(self.target.iterdir()), [event.result.directory])


if __name__ == "__main__":
    unittest.main()
