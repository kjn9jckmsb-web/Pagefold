"""验证 Windows 进程预算、快照生命周期和各工具在两种输入载体下的结果。"""

import ctypes
import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from collections.abc import Buffer, Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader, PdfWriter
from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
from reportlab.pdfgen.canvas import Canvas

from pagefold import documents, images
from pagefold.engine import execute
from pagefold.model import Job, Limits, Options, Tool, UserError, page_groups
from pagefold.preferences import LimitSource, Preferences, PreferencesStore, resolve_limits
from pagefold.process_limits import MEMORY_VARIABLE, ProcessBudget, ProcessJob
from pagefold.runner import FailureKind, Runner
from pagefold.source_streams import CHUNK_BYTES, DiskBudget, FileSnapshot
from pagefold.sources import Output, load_sources, open_sources
from pagefold.task_queue import Phase, TaskQueue, recover_tasks
from pagefold.task_storage import TASK_ENV, CommitStatus, TaskStorage
from pagefold.ui import Window
from pagefold.visual import configure
from pagefold.workspace import ParameterDraft, WorkspaceRequest

_MIB = 1024**2
_WINDOWS = sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8


class ProcessBudgetTests(unittest.TestCase):
    def test_bounds_and_immutable_default(self) -> None:
        budget = ProcessBudget.parse(None)
        self.assertEqual(budget.memory_bytes, 1024 * _MIB)
        self.assertEqual(ProcessBudget.parse("128").memory_bytes, 128 * _MIB)
        self.assertEqual(ProcessBudget.parse("8192").memory_bytes, 8192 * _MIB)
        field_name = "memory_mb"
        with self.assertRaises(FrozenInstanceError):
            setattr(budget, field_name, 512)
        for raw in ("", " 128", "+128", "１２８", "-1", "127", "8193", "10000", "128.5"):
            with self.subTest(value=raw), self.assertRaises(UserError):
                ProcessBudget.parse(raw)
        with self.assertRaises(UserError):
            ProcessBudget(True)


# 子进程先等待父进程绑定 Job，随后保留 64 MiB，再由自己的子进程申请 80 MiB。
_ALLOCATE = """
try:
    block = bytearray(80 * 1024**2)
except MemoryError:
    print("denied")
else:
    print("allowed")
"""
_PARENT = """
import subprocess, sys
if sys.stdin.buffer.read(1) != b'x':
    sys.exit(2)
block = bytearray(64 * 1024**2)
child = subprocess.run([sys.executable, '-B', '-c', sys.argv[1]], capture_output=True, timeout=8)
sys.stdout.buffer.write(child.stdout)
sys.exit(child.returncode)
"""


@unittest.skipUnless(_WINDOWS, "需要 Windows x64 Job Objects")
class ProcessJobTests(unittest.TestCase):
    def test_shared_commit_limit_rejects_only_over_budget_allocation(self) -> None:
        for limit, expected in ((128, b"denied"), (256, b"allowed")):
            with self.subTest(limit=limit):
                job = ProcessJob(ProcessBudget(limit))
                try:
                    with subprocess.Popen(
                        [sys.executable, "-B", "-c", _PARENT, _ALLOCATE],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    ) as process:
                        try:
                            job.assign(process.pid)
                            with self.assertRaises(UserError):
                                job.assign(process.pid)
                            output, errors = process.communicate(b"x", timeout=12)
                            self.assertEqual(process.returncode, 0, errors)
                            self.assertEqual(output.strip(), expected)
                            self.assertGreaterEqual(job.peak_bytes, 64 * _MIB)
                        finally:
                            if process.poll() is None:
                                process.kill()
                                process.wait(timeout=5)
                finally:
                    job.close()

    def test_closing_last_handle_kills_worker_and_close_is_idempotent(self) -> None:
        job = ProcessJob(ProcessBudget())
        with subprocess.Popen(
            [sys.executable, "-B", "-c", "from time import sleep; sleep(20)"]
        ) as process:
            try:
                for pid in (0, -1, True, 2**32):
                    with self.assertRaises(UserError):
                        job.assign(pid)
                job.assign(process.pid)
                self.assertGreaterEqual(job.active_processes, 1)
                job.close()
                job.close()
                # KILL_ON_JOB_CLOSE 可以返回 0，以等待成功和进程已退出为准。
                process.wait(timeout=5)
                self.assertIsNotNone(process.poll())
                with self.assertRaises(RuntimeError):
                    job.terminate()
            finally:
                job.close()
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


def _wait(condition: Callable[[], bool], milliseconds: int = 15000) -> None:
    if condition():
        return
    loop = QEventLoop()
    check = QTimer()
    deadline = QTimer()
    deadline.setSingleShot(True)
    check.timeout.connect(lambda: loop.quit() if condition() else None)
    deadline.timeout.connect(loop.quit)
    check.start(5)
    deadline.start(milliseconds)
    loop.exec()
    check.stop()
    deadline.stop()
    if not condition():
        raise AssertionError("未在时限内收到工作进程事件")


# 根进程与后代之间没有继承工作协议的管道，避免靠关闭标准流间接结束测试进程。
_GRANDCHILD = """
import os, time
print(os.getpid(), flush=True)
time.sleep(25)
"""
_CHILD = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1]], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
print(os.getpid(), int(child.stdout.readline()), flush=True)
time.sleep(25)
"""
_WORKER = """
import json, subprocess, sys, time
request = json.loads(sys.stdin.buffer.readline())
child = subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1], sys.argv[2]],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
pids = child.stdout.readline().decode().strip()
print(json.dumps(dict(type='progress', percent=20, message=pids)), flush=True)
if sys.argv[3] == 'normal':
    sys.stdin.buffer.read(1)
    print(json.dumps(dict(type='inspected', sources=[])), flush=True)
elif sys.argv[3] == 'protocol':
    sys.stdin.buffer.read(1)
    print('bad-json', flush=True)
    time.sleep(25)
else:
    time.sleep(25)
"""


def _observe_process(pid: int) -> int:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return int(handle)


def _exited(handle: int) -> bool:
    wait = ctypes.WinDLL("kernel32", use_last_error=True).WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    state = int(wait(handle, 0))
    if state not in (0, 258):
        raise ctypes.WinError(ctypes.get_last_error())
    return state == 0


def _close_handle(handle: int) -> None:
    if not ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(wintypes.HANDLE(handle)):
        raise ctypes.WinError(ctypes.get_last_error())


@unittest.skipUnless(_WINDOWS, "需要 Windows x64 Job Objects")
class RunnerLimitTests(unittest.TestCase):
    app: QCoreApplication

    @classmethod
    def setUpClass(cls) -> None:
        app = QCoreApplication.instance()
        cls.app = app if app is not None else QCoreApplication([])

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(root)}))
        source = root / "样本.pdf"
        canvas = Canvas(str(source))
        canvas.drawString(50, 400, "PageFold")
        canvas.save()
        self.request = WorkspaceRequest(
            "documents.text", 1, Tool.TEXT, (str(source),), (), None, ParameterDraft()
        )

    def _runner(self) -> Runner:
        runner = Runner()
        self.addCleanup(self._dispose, runner)
        return runner

    def _dispose(self, runner: Runner) -> None:
        if runner.active:
            runner.cancel()
            _wait(lambda: not runner.active)
        runner.settle()
        runner.deleteLater()
        self.app.processEvents()

    def test_binding_failure_sends_no_request_and_removes_registration(self) -> None:
        runner = self._runner()
        key = "c" * 32
        runner.bind_task(key)
        root = Path(self.request.paths[0]).parent
        write = replace(self.request, destination=root, digests=("a" * 64,))
        failures: list[str] = []
        runner.failed.connect(failures.append)
        with (
            patch.object(ProcessJob, "assign", side_effect=PermissionError("denied")),
            patch.object(runner.process, "write", wraps=runner.process.write) as send,
        ):
            runner.start(write.payload(), 10)
            _wait(lambda: not runner.active)
            send.assert_not_called()
        self.assertIs(runner.failure, FailureKind.RESOURCE)
        self.assertEqual(len(failures), 1)
        self.assertIn("未发送", failures[0])
        settlement = runner.settle()
        assert settlement is not None
        self.assertFalse(settlement.cleanup_pending)
        self.assertEqual(list((root / "PageFold" / "tasks").iterdir()), [])

    def test_job_creation_failure_and_invalid_snapshot_do_not_launch(self) -> None:
        runner = self._runner()
        snapshot = resolve_limits(Preferences(), environment={})
        with patch.object(runner.process, "start") as launch:
            with self.assertRaisesRegex(UserError, "快照"):
                runner.start(self.request.payload(), 1, snapshot=snapshot)
            with (
                patch("pagefold.runner.ProcessJob", side_effect=OSError("unavailable")),
                self.assertRaisesRegex(UserError, "未发送"),
            ):
                runner.start(self.request.payload(), 10)
            launch.assert_not_called()
        self.assertFalse(runner.active)
        self.assertFalse(runner.deadline.isActive())

    def test_unconfirmed_exit_retains_registration_for_next_recovery(self) -> None:
        source = Path(self.request.paths[0])
        write = replace(
            self.request,
            destination=source.parent,
            digests=(hashlib.sha256(source.read_bytes()).hexdigest(),),
        )
        queue = TaskQueue()
        try:
            with patch.object(
                ProcessJob, "drained", new_callable=PropertyMock, side_effect=OSError("query")
            ):
                key = queue.submit(write)
                _wait(lambda: not queue.active)
            event = queue.snapshot()[-1]
            self.assertIs(event.phase, Phase.UNCONFIRMED)
            self.assertIs(event.error_code, FailureKind.RESOURCE)
            self.assertTrue(TaskStorage(key).record.is_file())
            self.assertIn("核对", event.message)
            recovered = recover_tasks()
            self.assertEqual(len(recovered.published), 1)
            self.assertTrue((recovered.published[0] / "提取文字.txt").is_file())
            self.assertFalse(TaskStorage(key).record.exists())
        finally:
            queue.shutdown()
            _wait(lambda: queue.is_stopped)
            queue.deleteLater()

    def _tree(self, mode: str, expected: FailureKind | None) -> None:
        runner = self._runner()
        launch = runner.process.start
        pids: list[int] = []
        handles: list[int] = []
        terminals: list[list[bool]] = []

        def capture(_percent: int, message: str) -> None:
            pids.extend(int(value) for value in message.split())

        def finished(_result: object) -> None:
            terminals.append([_exited(handle) for handle in handles])

        def start(program: str, _arguments: list[str]) -> None:
            launch(program, ["-B", "-c", _WORKER, _CHILD, _GRANDCHILD, mode])

        runner.progress.connect(capture)
        runner.completed.connect(finished)
        runner.failed.connect(finished)
        with patch.object(runner.process, "start", start):
            runner.start(self.request.payload(), 15)
        _wait(lambda: bool(pids) or not runner.active)
        self.assertEqual(len(pids), 2, runner.diagnostic)
        for pid in pids:
            handle = _observe_process(pid)
            self.addCleanup(_close_handle, handle)
            self.assertFalse(_exited(handle))
            handles.append(handle)
        if mode == "cancel":
            runner.cancel()
        elif mode == "timeout":
            runner.deadline.start(1)
        else:
            self.assertEqual(runner.process.write(b"!"), 1)
        _wait(lambda: not runner.active)
        self.assertEqual(terminals, [[True, True]])
        self.assertIs(runner.failure, expected)
        self.assertGreater(runner.peak_job_bytes, 0)
        self.assertFalse(runner.grace.isActive())
        self.assertFalse(runner.deadline.isActive())

    def test_unresponsive_tree_is_killed_on_cancel(self) -> None:
        self._tree("cancel", FailureKind.CANCELLED)

    def test_unresponsive_tree_is_killed_on_timeout(self) -> None:
        self._tree("timeout", FailureKind.TIMED_OUT)

    def test_normal_root_exit_leaves_no_descendants(self) -> None:
        self._tree("normal", None)

    def test_protocol_error_leaves_no_descendants(self) -> None:
        self._tree("protocol", FailureKind.PROTOCOL)

    def test_queued_snapshots_and_startup_memory_survive_environment_changes(self) -> None:
        entered, release = Event(), Event()
        observed: list[dict[str, str]] = []
        budgets: list[int] = []
        first = resolve_limits(
            Preferences(limits={"max_mb": 64, "max_mp": 12}),
            environment={"PAGEFOLD_MAX_PAGES": "3"},
            hard_limits={"max_mb": 48},
        )
        second = resolve_limits(
            Preferences(limits={"timeout": 30, "output_mb": 50}), environment={}
        )
        keys = [*first.worker_env(), MEMORY_VARIABLE]
        assign = ProcessJob.assign

        def bind(job: ProcessJob, pid: int) -> None:
            budgets.append(job.budget.memory_mb)
            assign(job, pid)

        def factory() -> Runner:
            entered.set()
            if not release.wait(8):
                raise UserError("测试未放行工作进程")
            runner = Runner()

            def capture() -> None:
                env = runner.process.processEnvironment()
                observed.append({key: env.value(key) for key in keys})

            runner.process.started.connect(capture)
            return runner

        with (
            patch("pagefold.runner._STARTUP_MEMORY", "768"),
            patch.object(ProcessJob, "assign", bind),
        ):
            queue = TaskQueue(runner_factory=factory)
            try:
                queue.submit(self.request, first)
                _wait(entered.is_set)
                queue.submit(replace(self.request, revision=2), second)
                changes = {key: "1" for key in keys}
                changes[MEMORY_VARIABLE] = "2048"
                with patch.dict(os.environ, changes):
                    release.set()
                    _wait(lambda: not queue.active)
                    self.assertTrue(all(os.environ[key] == value for key, value in changes.items()))
                self.assertEqual([item.phase for item in queue.snapshot()], [Phase.COMPLETED] * 2)
            finally:
                release.set()
                queue.shutdown()
                _wait(lambda: queue.is_stopped)
                queue.deleteLater()
        self.assertEqual(budgets, [768, 768])
        self.assertEqual(
            observed,
            [
                {**first.worker_env(), MEMORY_VARIABLE: "768"},
                {**second.worker_env(), MEMORY_VARIABLE: "768"},
            ],
        )


def _progress(_copied: int, _total: int) -> None:
    """当前用例无需中途取消。"""


class SourceStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.work = self.base / "私有工作区"
        self.work.mkdir()
        self.destination = self.base / "输出"
        self.destination.mkdir()
        self.path = self.base / "原件.pdf"
        self.path.write_bytes(b"first source")
        self.other = self.base / "第二份.pdf"
        self.other.write_bytes(b"second source")
        self.job = self._job(self.path)

    def _job(self, *paths: Path) -> Job:
        digests = []
        for path in paths:
            with path.open("rb") as stream:
                digests.append(hashlib.file_digest(stream, "sha256").hexdigest())
        tool = Tool.TEXT if len(paths) == 1 else Tool.MERGE
        return Job(tool, list(paths), digests, self.destination, Options())

    def _resize(self, size: int) -> None:
        with self.path.open("r+b") as stream:
            stream.truncate(size)
        self.job = self._job(self.path)

    def _empty_work(self) -> None:
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_memory_and_disk_snapshots_match_order_size_digest_and_progress(self) -> None:
        self._resize(CHUNK_BYTES + 17)
        job = self._job(self.other, self.path)
        previous = list(load_sources(job, Limits()))
        events: list[tuple[int, int]] = []
        total_size = sum(item.size for item in previous)
        with open_sources(
            job,
            Limits(),
            work=self.work,
            progress=lambda copied, total: events.append((copied, total)),
        ) as snapshots:
            self.assertEqual([s.path for s in snapshots], job.paths)
            self.assertEqual([s.digest for s in snapshots], job.digests)
            for item, old in zip(snapshots, previous, strict=True):
                self.assertEqual((item.size, item.digest), (old.size, old.digest))
                with item.open() as new_stream, old.open() as old_stream:
                    self.assertEqual(new_stream.read(), old_stream.read())
        positions = [done for done, _ in events]
        self.assertTrue(all(total == total_size for _, total in events))
        self.assertEqual(positions, sorted(positions))
        self.assertEqual((positions[0], positions[-1]), (0, total_size))
        self.assertIn(previous[0].size + CHUNK_BYTES, positions)
        self._empty_work()

    def test_snapshot_is_read_only_and_independent_of_later_edits(self) -> None:
        with open_sources(self.job, Limits(), work=self.work, progress=_progress) as items:
            snapshot = items[0]
            self.path.write_bytes(b"changed by user")
            first = snapshot.open()
            second = snapshot.open()
            self.assertTrue(first.seekable())
            self.assertFalse(first.writable())
            with self.assertRaises(io.UnsupportedOperation):
                first.write(b"bad")
            self.assertEqual(first.read(5), b"first")
            self.assertEqual(second.read(), b"first source")
            self.assertEqual(first.read(), b" source")
            second.seek(-6, os.SEEK_END)
            self.assertEqual(second.read(), b"source")
            first.close()
            self.assertFalse(second.closed)
            if _WINDOWS:
                files = list(self.work.iterdir())
                self.assertEqual(len(files), 1)
                self.assertNotIn(self.path.stem, files[0].name)
                with self.assertRaises(PermissionError):
                    files[0].write_bytes(b"replace")
        self.assertTrue(second.closed)
        with self.assertRaises(ValueError):
            snapshot.open()
        self.assertEqual(self.path.read_bytes(), b"changed by user")
        self._empty_work()

    def test_preflight_reads_and_rechecks_the_same_open_file_without_disk_copy(self) -> None:
        job = replace(self.job, destination=None, digests=[])
        with patch("pagefold.source_streams._temporary") as temporary:
            with open_sources(job, Limits(), progress=_progress) as items:
                self.assertEqual(items[0].digest, self.job.digests[0])
                with items[0].open() as stream:
                    self.assertEqual(stream.read(), self.path.read_bytes())
            with (
                self.assertRaisesRegex(UserError, "变化"),
                open_sources(job, Limits(), progress=_progress),
            ):
                self.path.write_bytes(b"another version")
            temporary.assert_not_called()

    def test_aggregate_input_and_disk_caps_apply_before_first_copy(self) -> None:
        job = self._job(self.path, self.other)
        total = sum(path.stat().st_size for path in job.paths)
        with patch("pagefold.source_streams._temporary") as temporary:
            with (
                self.assertRaisesRegex(UserError, "输入总大小"),
                open_sources(job, Limits(max_bytes=total - 1), work=self.work, progress=_progress),
            ):
                self.fail("输入超限不应进入处理阶段")
            with (
                self.assertRaisesRegex(UserError, "临时磁盘预算"),
                open_sources(
                    job, Limits(), work=self.work, progress=_progress, disk=DiskBudget(total - 1)
                ),
            ):
                self.fail("磁盘超限不应进入处理阶段")
            temporary.assert_not_called()
        with open_sources(
            job, Limits(max_bytes=total), work=self.work, progress=_progress, disk=DiskBudget(total)
        ) as items:
            self.assertEqual(sum(item.size for item in items), total)
        self._empty_work()

    def test_free_space_reserve_rechecked_while_writing(self) -> None:
        self._resize(CHUNK_BYTES + 20)
        total = self.path.stat().st_size
        free = SimpleNamespace(free=total + 4096)

        def consume(copied: int, _total: int) -> None:
            if copied:
                free.free = 4096 + 19

        with (
            patch("pagefold.source_streams.shutil.disk_usage", return_value=free),
            self.assertRaisesRegex(UserError, "可用空间不足"),
            open_sources(
                self.job, Limits(), work=self.work, progress=consume, disk=DiskBudget(total, 4096)
            ),
        ):
            self.fail("预留空间不足时不得继续写入")
        self._empty_work()

    def test_invalid_budget_directory_and_disk_errors_fail_closed(self) -> None:
        for cap, reserve in ((0, 1), (True, 0), (2, -1)):
            with self.assertRaises(UserError):
                DiskBudget(cap, reserve)
        for folder in (None, self.destination, self.path):
            with (
                self.assertRaises(UserError),
                open_sources(self.job, Limits(), work=folder, progress=_progress),
            ):
                self.fail("无效工作目录")
        for target, message in (("shutil.disk_usage", "无法核对"), ("_temporary", "磁盘已满")):
            with (
                patch(
                    f"pagefold.source_streams.{target}", side_effect=OSError(errno.ENOSPC, "full")
                ),
                self.assertRaisesRegex(UserError, message),
                open_sources(self.job, Limits(), work=self.work, progress=_progress),
            ):
                self.fail("磁盘异常时不应交付快照")
        self._empty_work()

    def test_abort_mid_second_file_reclaims_both_snapshots(self) -> None:
        self._resize(2 * CHUNK_BYTES + 1)
        job = self._job(self.other, self.path)
        boundary = self.other.stat().st_size + CHUNK_BYTES
        seen: list[int] = []

        def cancel(done: int, _total: int) -> None:
            seen.append(done)
            if done >= boundary:
                raise UserError("已取消")

        with (
            self.assertRaisesRegex(UserError, "已取消"),
            open_sources(job, Limits(), work=self.work, progress=cancel),
        ):
            self.fail("已取消的任务不应交付部分输入")
        self.assertEqual(max(seen), boundary)
        self.assertEqual(self._job(*job.paths).digests, job.digests)
        self._empty_work()

    def test_cancel_before_read_and_after_last_block_on_both_paths(self) -> None:
        for stop in (0, self.path.stat().st_size):

            def cancel(done: int, _total: int, limit: int = stop) -> None:
                if done >= limit:
                    raise UserError("已取消")

            with self.assertRaisesRegex(UserError, "已取消"):
                list(load_sources(self.job, Limits(), progress=cancel))
            with (
                self.assertRaisesRegex(UserError, "已取消"),
                open_sources(self.job, Limits(), work=self.work, progress=cancel),
            ):
                self.fail("已取消的任务不应交付快照")
            self._empty_work()

    def test_digest_mismatch_empty_and_non_regular_sources_are_rejected(self) -> None:
        self.path.write_bytes(b"other source")
        with (
            self.assertRaisesRegex(UserError, "变化"),
            open_sources(self.job, Limits(), work=self.work, progress=_progress),
        ):
            self.fail("原文件摘要不符")
        self.path.write_bytes(b"")
        for path in (self.path, self.work):
            with self.assertRaises(UserError):
                list(load_sources(replace(self.job, paths=[path]), Limits()))
        self._empty_work()

    def test_growth_and_truncation_during_capture_roll_back(self) -> None:
        for size in (CHUNK_BYTES, CHUNK_BYTES + 2):
            self._resize(CHUNK_BYTES + 1)

            def change(done: int, _total: int, length: int = size) -> None:
                if done == CHUNK_BYTES:
                    with self.path.open("r+b") as stream:
                        stream.truncate(length)

            with (
                self.assertRaisesRegex(UserError, "变化"),
                open_sources(self.job, Limits(), work=self.work, progress=change),
            ):
                self.fail("读取期间文件大小已变化")
            self._empty_work()

    def test_parser_failure_closes_all_handles_and_preserves_exception(self) -> None:
        with (
            self.assertRaisesRegex(OSError, "output full"),
            open_sources(self.job, Limits(), work=self.work, progress=_progress) as items,
        ):
            stream = items[0].open()
            raise OSError(errno.ENOSPC, "output full")
        self.assertTrue(stream.closed)
        self._empty_work()

    def test_short_write_aborts_before_snapshot_is_visible(self) -> None:
        class ShortWriter(io.BytesIO):
            def write(self, data: Buffer) -> int:
                return super().write(memoryview(data)[:-1])

        target = ShortWriter()
        with (
            patch("pagefold.source_streams._temporary", return_value=target),
            self.assertRaisesRegex(UserError, "不完整"),
            open_sources(self.job, Limits(), work=self.work, progress=_progress),
        ):
            self.fail("部分写入不得交给解析器")
        self.assertTrue(target.closed)
        self._empty_work()

    def test_two_pdf_readers_share_verified_bytes_with_separate_cursors(self) -> None:
        canvas = Canvas(str(self.path))
        canvas.drawString(10, 50, "Verified")
        canvas.showPage()
        canvas.save()
        with open_sources(
            self._job(self.path), Limits(), work=self.work, progress=_progress
        ) as items:
            self.path.write_bytes(b"user edits")
            with (
                items[0].open() as first,
                PdfReader(first) as reader,
                items[0].open() as second,
                pdfium.PdfDocument(second) as renderer,
            ):
                self.assertEqual(len(renderer), 1)
                self.assertEqual(reader.pages[0].extract_text().strip(), "Verified")
        self.assertEqual(self.path.read_bytes(), b"user edits")
        self._empty_work()

    def test_32_mib_snapshot_has_bounded_python_allocations(self) -> None:
        self._resize(32 * _MIB)
        tracing = tracemalloc.is_tracing()
        if not tracing:
            tracemalloc.start()
        try:
            with open_sources(self.job, Limits(), work=self.work, progress=_progress) as items:
                self.assertEqual(items[0].size, 32 * _MIB)
                self.assertEqual(items[0].digest, self.job.digests[0])
                self.assertFalse(hasattr(items[0], "data"))
                with items[0].open() as stream:
                    self.assertEqual(stream.seek(-1, os.SEEK_END), 32 * _MIB - 1)
                    self.assertEqual(stream.read(1), b"\0")
            if not tracing:
                self.assertLess(tracemalloc.get_traced_memory()[1], 2 * CHUNK_BYTES)
        finally:
            if not tracing:
                tracemalloc.stop()
        self._empty_work()

    @unittest.skipUnless(_WINDOWS, "验证 Windows 强杀与临时句柄回收")
    def test_killed_worker_releases_partial_snapshot_before_parent_cleanup(self) -> None:
        self._resize(CHUNK_BYTES + 1)
        store = TaskStorage(root=self.base / "登记")
        script = """
import json, sys, time
from pathlib import Path
from pagefold.model import Job, Limits
from pagefold.sources import open_sources
from pagefold.task_storage import TaskStorage
store = TaskStorage(sys.argv[1], root=Path(sys.argv[2]))
job = Job.parse(json.loads(sys.argv[3]))
def pause(done, total):
    if 0 < done < total:
        (store.root / "ready").touch()
        time.sleep(25)
with store.staging(job):
    with open_sources(job, Limits(), work=store.work, progress=pause):
        sys.exit(2)
"""
        payload = json.dumps(
            {
                "tool": self.job.tool.value,
                "paths": [str(self.path)],
                "digests": self.job.digests,
                "destination": str(self.destination),
                "options": {},
            }
        )
        with store.lease():
            store.register(self.job)
            with subprocess.Popen(
                [sys.executable, "-B", "-c", script, store.task_id, str(store.root), payload],
                stdin=subprocess.DEVNULL,
            ) as process:
                try:
                    deadline = time.monotonic() + 12
                    while not (store.root / "ready").exists() and time.monotonic() < deadline:
                        self.assertIsNone(process.poll())
                        time.sleep(0.01)
                    self.assertTrue((store.root / "ready").exists())
                    self.assertEqual(len(list(store.work.iterdir())), 1)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
            deadline = time.monotonic() + 2
            while any(store.work.iterdir()) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(list(store.work.iterdir()), [])
            store.cleanup(acknowledge=True)
            self.assertFalse(store.work.exists())
            self.assertFalse(store.record.exists())
        self._empty_work()


def _report(_percent: int, _message: str) -> None:
    """正常处理路径无需取消。"""


class SnapshotAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.work = self.base / "快照"
        self.work.mkdir()
        self.destination = self.base / "旧版结果"
        self.destination.mkdir()
        self.limits = Limits()
        self.pdf = self._pdf("测试", ["One", "", "Three"])

    def _pdf(self, name: str, lines: list[str]) -> Path:
        path = self.base / f"{name}.pdf"
        canvas = Canvas(str(path), pagesize=(180, 240))
        for text in lines:
            if text:
                canvas.drawString(20, 160, text)
            canvas.showPage()
        canvas.save()
        return path

    def _job(self, tool: Tool, *files: Path, **options: object) -> Job:
        paths = list(files) or [self.pdf]
        digests = []
        for path in paths:
            with path.open("rb") as stream:
                digests.append(hashlib.file_digest(stream, "sha256").hexdigest())
        return Job(tool, paths, digests, self.destination, Options.parse(tool, options))

    def _same_pdf(self, expected: Path, actual: Path) -> None:
        # ReportLab 的时间戳及文档 ID 会变化，逐页对照可见区域、文本和实际渲染。
        with PdfReader(expected) as left, PdfReader(actual) as right:
            self.assertEqual(len(left.pages), len(right.pages))
            for index, (a, b) in enumerate(zip(left.pages, right.pages, strict=True)):
                self.assertEqual(a.mediabox, b.mediabox)
                self.assertEqual(a.cropbox, b.cropbox)
                self.assertEqual(a.rotation, b.rotation)
                self.assertEqual(a.extract_text(), b.extract_text())
                self.assertEqual(
                    images.pdf_preview(str(expected), index), images.pdf_preview(str(actual), index)
                )

    @contextmanager
    def _pair(self, job: Job) -> Iterator[tuple[list[FileSnapshot], Output, dict[str, object]]]:
        receipt = execute(job, self.limits, _report)
        expected = Path(str(receipt["directory"]))
        with tempfile.TemporaryDirectory(dir=self.base) as temp:
            output = Output(Path(temp), self.limits.output_bytes)
            with open_sources(job, self.limits, work=self.work, progress=_progress) as sources:
                yield sources, output, receipt
            self.assertEqual(list(self.work.iterdir()), [])
            self.assertEqual(receipt["count"], output.count)
            self.assertEqual(
                sorted(p.name for p in expected.iterdir()),
                sorted(p.name for p in output.folder.iterdir()),
            )
            for path in expected.iterdir():
                actual = output.folder / path.name
                if path.suffix == ".pdf":
                    self._same_pdf(path, actual)
                else:
                    self.assertEqual(path.read_bytes(), actual.read_bytes())

    def test_merge_retains_all_input_streams_until_save(self) -> None:
        first = self._pdf("首份", ["Before"])
        job = self._job(Tool.MERGE, first, self.pdf)
        with self._pair(job) as (sources, output, _):
            with ExitStack() as stack:
                readers = [
                    stack.enter_context(documents.open_pdf(item, job.tool, self.limits.pages))
                    for item in sources
                ]
                streams = [reader.stream for reader in readers]
                self.assertTrue(all(not s.closed for s in streams))
                documents.merge(readers, output, _report)
            self.assertTrue(all(s.closed for s in streams))
            with PdfReader(output.folder / "合并文档.pdf") as merged:
                self.assertEqual(
                    [p.extract_text().strip() for p in merged.pages], ["Before", "One", "", "Three"]
                )

    def test_split_preserves_range_order_and_count(self) -> None:
        job = self._job(Tool.SPLIT, pages="3,1-2")
        with (
            self._pair(job) as (sources, output, _),
            documents.open_pdf(sources[0], job.tool, self.limits.pages) as reader,
        ):
            groups = page_groups(job.options.pages, len(reader.pages))
            documents.split(reader, groups, output, _report)
            self.assertEqual(output.count, 2)

    def test_text_including_empty_page_matches_exactly(self) -> None:
        job = self._job(Tool.TEXT, pages="2-3")
        with (
            self._pair(job) as (sources, output, receipt),
            documents.open_pdf(sources[0], job.tool, self.limits.pages) as reader,
        ):
            note = documents.extract(reader, [1, 2], output, _report)
            self.assertEqual(receipt["note"], note)
            text = (output.folder / "提取文字.txt").read_text(encoding="utf-8-sig")
            self.assertIn("未检测到", text)
            self.assertIn("Three", text)
            self.assertNotIn("One", text)

    def test_selective_watermark_and_removal_match_before_and_after_previews(self) -> None:
        job = self._job(Tool.STAMP, pages="1,3", text="内部资料")
        marked = self.base / "带水印.pdf"
        with (
            self._pair(job) as (sources, output, _),
            documents.open_pdf(sources[0], job.tool, self.limits.pages) as reader,
        ):
            documents.stamp(reader, [0, 2], job.options, output, _report)
            marked.write_bytes((output.folder / "水印文档.pdf").read_bytes())
        remove = self._job(Tool.UNSTAMP, marked, pages="3")
        with (
            self._pair(remove) as (sources, output, receipt),
            documents.open_pdf(sources[0], remove.tool, self.limits.pages) as reader,
        ):
            note = documents.unstamp(reader, [2], remove.options, output, _report)
            self.assertEqual(receipt["note"], note)
            assert output.preview_target is not None
            path, page = output.preview_target
            self.assertEqual(page, 2)
            before = images.pdf_preview(sources[0], page)
            after = images.pdf_preview(str(path), page)
            self.assertNotEqual(before, after)
            self.assertEqual(after, images.pdf_preview(str(self.pdf), page))
            self.assertEqual(receipt["comparison"], {"page": 3, "before": before, "after": after})

    def test_png_and_jpeg_exports_use_verified_source_after_original_changes(self) -> None:
        original = self.pdf.read_bytes()
        for fmt in ("PNG", "JPEG"):
            self.pdf.write_bytes(original)
            job = self._job(Tool.RENDER, pages="3,1", format=fmt, dpi=72)
            with self.subTest(fmt=fmt), self._pair(job) as (sources, output, _):
                self.pdf.write_bytes(b"new content")
                images.render(sources[0], [2, 0], job.options, self.limits, output, _report)
                self.assertEqual(output.count, 2)
                self.assertEqual(images.pdf_preview(sources[0], 2), images.pdf_preview(original, 2))
                with Image.open(sorted(output.folder.iterdir())[0]) as image:
                    self.assertEqual(image.size, (180, 240))
                    self.assertEqual(image.format, fmt)

    def test_image_preview_and_composition_preserve_transparency_and_orientation(self) -> None:
        paths = [self.base / name for name in ("透明.png", "旋转.jpg", "图.bmp", "图.webp")]
        with Image.new("RGBA", (32, 48), (30, 40, 50, 0)) as transparent:
            transparent.putpixel((1, 1), (255, 0, 0, 255))
            transparent.save(paths[0])
        exif = Image.Exif()
        exif[274] = 6
        with Image.new("RGB", (48, 32), "blue") as image:
            image.save(paths[1], exif=exif)
            image.save(paths[2])
            image.save(paths[3], lossless=True)
        for paper in ("natural", "A4"):
            job = self._job(Tool.COMPOSE, *paths, paper=paper)
            memory = list(load_sources(job, self.limits))
            with self.subTest(paper=paper), self._pair(job) as (sources, output, _):
                for current, old in zip(sources, memory, strict=True):
                    self.assertEqual(
                        images.thumbnail(current, self.limits, True, False),
                        images.thumbnail(old, self.limits, True, False),
                    )
                images.compose(sources, job.options, self.limits, output, _report)
                with PdfReader(output.folder / "图片合集.pdf") as reader:
                    self.assertEqual(len(reader.pages), 4)
                    self.assertEqual(reader.pages[0].mediabox, reader.pages[1].mediabox)

    def test_image_validation_closes_cursors_on_decode_or_limit_failure(self) -> None:
        path = self.base / "输入.png"
        for reason in ("无法识别", "尺寸", "多帧"):
            if reason == "无法识别":
                path.write_bytes(b"not a PNG")
            else:
                with (
                    Image.new("RGB", (32, 32), "red") as first,
                    Image.new("RGB", (32, 32), "blue") as second,
                ):
                    if reason == "多帧":
                        first.save(path, save_all=True, append_images=[second])
                    else:
                        first.save(path)
            limits = Limits(pixels=100) if reason == "尺寸" else self.limits
            job = self._job(Tool.COMPOSE, path)
            with (
                self.subTest(reason=reason),
                open_sources(job, limits, work=self.work, progress=_progress) as sources,
            ):
                stream = sources[0].open()
                with (
                    patch.object(FileSnapshot, "open", return_value=stream),
                    self.assertRaisesRegex(UserError, reason),
                ):
                    images.thumbnail(sources[0], limits, True, False)
                self.assertTrue(stream.closed)

    def test_preflight_uses_independent_pdf_cursors(self) -> None:
        job = Job(Tool.TEXT, [self.pdf], [], None, Options())
        old = next(load_sources(job, self.limits))
        with (
            open_sources(job, self.limits, progress=_progress) as sources,
            documents.open_pdf(sources[0], job.tool, self.limits.pages) as reader,
        ):
            self.assertEqual(len(reader.pages), 3)
            location = reader.stream.tell()
            for detailed in (True, False):
                self.assertEqual(
                    images.thumbnail(sources[0], self.limits, False, detailed),
                    images.thumbnail(old, self.limits, False, detailed),
                )
            self.assertEqual(reader.stream.tell(), location)
            self.assertEqual(reader.pages[2].extract_text().strip(), "Three")
        self.assertEqual(list(self.work.iterdir()), [])

    def test_stream_validation_rejects_invalid_encrypted_and_interactive_pdfs(self) -> None:
        invalid = self.base / "无效.pdf"
        invalid.write_bytes(b"invalid")
        encrypted = self.base / "加密.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("fixture")
        writer.write(encrypted)
        form = self.base / "表单.pdf"
        canvas = Canvas(str(form))
        canvas.acroForm.textfield(name="field", x=20, y=40)
        canvas.showPage()
        canvas.save()
        for path, message in (
            (invalid, "文件头"),
            (encrypted, "加密"),
            (form, "表单"),
            (self.pdf, "总页数"),
        ):
            job = self._job(Tool.STAMP, path, text="test")
            with (
                self.subTest(path=path),
                open_sources(job, self.limits, work=self.work, progress=_progress) as sources,
            ):
                stream = sources[0].open()
                with (
                    patch.object(FileSnapshot, "open", return_value=stream),
                    self.assertRaisesRegex(UserError, message),
                    documents.open_pdf(sources[0], job.tool, 2),
                ):
                    self.fail("无效输入不应进入 PDF 处理阶段")
                self.assertTrue(stream.closed)

    def test_pdfium_read_error_and_short_read_fail_in_python(self) -> None:
        job = self._job(Tool.RENDER)
        with open_sources(job, self.limits, work=self.work, progress=_progress) as sources:
            for failure in (OSError("read failed"), 0):
                stream = sources[0].open()
                with (
                    self.subTest(failure=failure),
                    patch.object(FileSnapshot, "open", return_value=stream),
                    patch.object(stream, "readinto", side_effect=[failure]),
                    self.assertRaisesRegex(UserError, "快照") as error,
                ):
                    images.pdf_preview(sources[0], 0)
                self.assertIsInstance(error.exception.__cause__, OSError)
                self.assertTrue(stream.closed)
            self.assertEqual(
                images.pdf_preview(sources[0], 0), images.pdf_preview(str(self.pdf), 0)
            )

    def test_render_cancel_and_pixel_limit_close_cursors_before_snapshot_cleanup(self) -> None:
        def cancel(_percent: int, _message: str) -> None:
            raise UserError("已取消")

        job = self._job(Tool.RENDER, dpi=72)
        with open_sources(job, self.limits, work=self.work, progress=_progress) as sources:
            for limits, reason, count in (
                (Limits(pixels=100), "尺寸", 0),
                (self.limits, "已取消", 1),
            ):
                output = Output(self.destination, limits.output_bytes)
                stream = sources[0].open()
                with (
                    self.subTest(reason=reason),
                    patch.object(FileSnapshot, "open", return_value=stream),
                    self.assertRaisesRegex(UserError, reason),
                ):
                    images.render(sources[0], [0, 1], job.options, limits, output, cancel)
                self.assertTrue(stream.closed)
                self.assertEqual(output.count, count)

    def test_large_unused_attachment_is_not_copied_into_python_memory(self) -> None:
        path = self.base / "附件.pdf"
        with PdfWriter() as writer:
            writer.add_blank_page(width=160, height=200)
            writer.add_attachment("payload.bin", bytes(16 * _MIB))
            writer.write(path)
        self.assertGreater(path.stat().st_size, 16 * _MIB)
        job = self._job(Tool.TEXT, path)
        with open_sources(job, self.limits, work=self.work, progress=_progress) as sources:
            tracing = tracemalloc.is_tracing()
            if not tracing:
                tracemalloc.start()
            try:
                with documents.open_pdf(sources[0], job.tool, 1) as reader:
                    self.assertEqual(len(reader.pages), 1)
                    self.assertNotIsInstance(reader.stream, io.BytesIO)
                    self.assertTrue(images.pdf_preview(sources[0], 0).startswith("iVBOR"))
                if not tracing:
                    self.assertLess(tracemalloc.get_traced_memory()[1], 8 * _MIB)
            finally:
                if not tracing:
                    tracemalloc.stop()


def _attachment_pdf(root: Path, parts: int, part_mb: int) -> Path:
    source = root / "可搜索.pdf"
    canvas = Canvas(str(source))
    canvas.drawString(45, 700, "Original text")
    canvas.save()
    path = root / "附件文档.pdf"
    payload = bytes(part_mb * _MIB)
    with PdfReader(source) as reader, PdfWriter() as writer:
        writer.append(reader)
        for index in range(parts):
            writer.add_attachment(f"part-{index}.dat", payload)
        writer.write(path)
    return path


class EngineStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}))
        os.environ.pop(TASK_ENV, None)
        self.output = self.root / "保存"
        self.output.mkdir()
        self.source = _attachment_pdf(self.root, 3, 4)
        with self.source.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        self.write = Job(Tool.TEXT, [self.source], [digest], self.output, Options())
        self.inspect = replace(self.write, destination=None, digests=[])

    def test_large_legacy_call_and_preflight_do_not_materialize_bytes(self) -> None:
        events: list[int] = []
        for job in (self.inspect, self.write):
            events.clear()
            with self.subTest(job=job.tool), patch("pagefold.engine.load_sources") as old:
                result = execute(job, Limits(), lambda p, _: events.append(p))
                old.assert_not_called()
                self.assertEqual(events, sorted(events))
                self.assertLess(events[-1], 100)
                if job.destination is None:
                    rows = result["sources"]
                    assert isinstance(rows, list)
                    self.assertEqual(rows[0]["digest"], self.write.digests[0])
                    self.assertEqual(rows[0]["size"], self.source.stat().st_size)
                    self.assertEqual(rows[0]["pages"], 1)
                    self.assertFalse(list(self.output.iterdir()))
                else:
                    text = Path(str(result["directory"])) / "提取文字.txt"
                    self.assertIn("Original text", text.read_text(encoding="utf-8-sig"))

    def test_small_direct_call_keeps_legacy_bytes_path(self) -> None:
        path = self.root / "可搜索.pdf"
        job = replace(
            self.write, paths=[path], digests=[hashlib.sha256(path.read_bytes()).hexdigest()]
        )
        with patch("pagefold.engine.load_sources", wraps=load_sources) as legacy:
            self.assertEqual(execute(job, Limits(), _report)["count"], 1)
            legacy.assert_called_once()

    def test_cancel_preflight_between_blocks_prevents_parsing(self) -> None:
        def cancel(percent: int, _message: str) -> None:
            if 2 < percent < 45:
                raise UserError("已取消")

        with patch("pagefold.engine.inspect_source") as inspect:
            with self.assertRaisesRegex(UserError, "已取消"):
                execute(self.inspect, Limits(), cancel)
            inspect.assert_not_called()
        self.assertFalse(list(self.output.iterdir()))

    @unittest.skipUnless(_WINDOWS, "需要 Windows 任务登记")
    def test_cancel_during_snapshot_reclaims_before_parser_and_commit(self) -> None:
        storage = TaskStorage()

        def cancel(percent: int, _message: str) -> None:
            if 5 < percent < 19:
                self.assertEqual(len(list(storage.work.iterdir())), 1)
                raise UserError("已取消")

        with storage.lease(), patch("pagefold.engine._process") as process:
            storage.register(self.write)
            with self.assertRaisesRegex(UserError, "已取消"):
                execute(self.write, Limits(), cancel, storage=storage)
            process.assert_not_called()
            self.assertFalse(storage.work.exists())
            self.assertFalse(list(self.output.iterdir()))
            self.assertIs(storage.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED)

    @unittest.skipUnless(_WINDOWS, "需要 Windows 任务登记")
    def test_verified_source_survives_original_edit_and_closes_before_publish(self) -> None:
        storage = TaskStorage()
        checks: list[int] = []

        def observe(percent: int, _message: str) -> None:
            if percent == 20 and not checks:
                self.source.write_bytes(b"user edits")
                checks.append(percent)
            if percent == 98:
                self.assertFalse(list(storage.work.iterdir()))
                checks.append(percent)

        with storage.lease(), patch("pagefold.engine.load_sources") as old:
            final = storage.register(self.write)
            result = execute(self.write, Limits(), observe, storage=storage)
            old.assert_not_called()
            self.assertEqual(checks, [20, 98])
            self.assertEqual(result["directory"], str(final))
            self.assertEqual(self.source.read_bytes(), b"user edits")
            self.assertIn("Original text", (final / "提取文字.txt").read_text(encoding="utf-8-sig"))
            self.assertIs(storage.cleanup(acknowledge=True).status, CommitStatus.PUBLISHED)

    @unittest.skipUnless(_WINDOWS, "需要 Windows 任务登记")
    def test_disk_pressure_rolls_back_registered_write(self) -> None:
        storage = TaskStorage()
        with storage.lease():
            storage.register(self.write)
            with (
                patch(
                    "pagefold.source_streams.shutil.disk_usage",
                    return_value=SimpleNamespace(free=1),
                ),
                self.assertRaisesRegex(UserError, "空间不足"),
            ):
                execute(self.write, Limits(), _report, storage=storage)
            self.assertIs(storage.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED)
        self.assertFalse(storage.work.exists())
        self.assertFalse(list(self.output.iterdir()))


@unittest.skipUnless(_WINDOWS, "需要 Windows 桌面进程")
class InputLimitWindowTests(unittest.TestCase):
    app: QApplication

    @classmethod
    def setUpClass(cls) -> None:
        instance = QCoreApplication.instance()
        if instance is None:
            instance = QApplication([])
            configure(instance)
        assert isinstance(instance, QApplication)
        cls.app = instance

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}))
        os.environ.pop("PAGEFOLD_MAX_MB", None)
        self.enterContext(patch("pagefold.preferences_page._STARTUP_MEMORY", "1024"))
        self.store = PreferencesStore(self.root / "preferences.json")

    def _open(self, limits: Limits | None = None) -> Window:
        win = Window(limits or Limits(timeout=30), store=self.store)
        self.addCleanup(self._close, win)
        win.show()
        self.app.processEvents()
        return win

    def _close(self, win: Window) -> None:
        win.queue.shutdown()
        _wait(lambda: win.queue.is_stopped)
        win.close()
        win.deleteLater()
        self.app.processEvents()

    def _choose(self, win: Window, value: int) -> None:
        win.rail.settings_button.click()
        win.preferences_page.tabs.setCurrentIndex(2)
        control = win.preferences_page.input_limit
        index = control.findData(value)
        self.assertGreaterEqual(index, 0)
        control.setCurrentIndex(index)

    def test_save_then_new_window_processes_input_above_default_with_real_worker(self) -> None:
        old = self._open()
        self._choose(old, 192)
        old.save_preferences.click()
        self.assertFalse(old.editing_preferences)
        self.assertEqual(old.limits.max_bytes, 128 * _MIB)
        self.assertEqual(self.store.load().preferences.limits["max_mb"], 192)
        win = self._open()
        self.assertEqual(win.limits.max_bytes, 192 * _MIB)
        self.assertEqual(win._limits.sources["max_mb"], LimitSource.USER)
        self.assertEqual(win.limits.timeout, 30)
        self.assertIn("192 MB", win.drop.tip.text())
        source = _attachment_pdf(self.root, 9, 16)
        self.assertGreater(source.stat().st_size, 128 * _MIB)
        old.select(Tool.TEXT)
        old.inspect([str(source)])
        _wait(lambda: not old.queue.active, 30000)
        self.assertIs(old.queue.snapshot()[-1].phase, Phase.FAILED)
        self.assertIn("128", old.status.text())
        win.select(Tool.TEXT)
        win.inspect([str(source)])
        _wait(lambda: not win.queue.active, 30000)
        self.assertIs(win.queue.snapshot()[-1].phase, Phase.COMPLETED)
        win.action.click()
        _wait(lambda: not win.queue.active, 30000)
        self.assertIs(win.queue.snapshot()[-1].phase, Phase.COMPLETED)
        assert win.result_path is not None
        self.assertIn(
            "Original text", (win.result_path / "提取文字.txt").read_text(encoding="utf-8-sig")
        )

    def test_cancel_or_failed_save_keeps_previous_value_and_draft(self) -> None:
        win = self._open()
        self._choose(win, 192)
        win.cancel_preferences.click()
        self.assertFalse(self.store.path.exists())
        self._choose(win, 64)
        with patch.object(self.store, "save", side_effect=UserError("保存失败")):
            win.save_preferences.click()
        self.assertTrue(win.editing_preferences)
        self.assertEqual(win.preferences_page.input_limit.currentData(), 64)
        self.assertEqual(win.limits.max_bytes, 128 * _MIB)
        self.assertFalse(self.store.path.exists())

    def test_environment_and_explicit_startup_values_override_preferences(self) -> None:
        self.store.save(
            Preferences(limits={"max_mb": 192, "max_pages": 25}), previous=self.store.load()
        )
        with patch.dict(os.environ, {"PAGEFOLD_MAX_MB": "96"}):
            env = self._open(Limits.from_env())
        explicit = self._open(Limits(max_bytes=65 * _MIB))
        for win, mb in ((env, 96), (explicit, 65)):
            win.rail.settings_button.click()
            self.assertFalse(win.preferences_page.input_limit.isEnabled())
            self.assertEqual(win.limits.max_bytes, mb * _MIB)
            self.assertEqual(win.limits.pages, 1000)
            win.cancel_preferences.click()
        self.assertEqual(self.store.load().preferences.limits["max_mb"], 192)

    def test_memory_tiers_clamp_saved_settings_without_overwriting_them(self) -> None:
        self.store.save(Preferences(limits={"max_mb": 256}), previous=self.store.load())
        for memory, expected in ((512, 128), (1024, 192), (1536, 256)):
            with (
                self.subTest(memory=memory),
                patch("pagefold.preferences_page._STARTUP_MEMORY", str(memory)),
            ):
                win = self._open()
                self.assertEqual(win.limits.max_bytes, expected * _MIB)
                win.rail.settings_button.click()
                win.save_preferences.click()
                self.assertEqual(self.store.load().preferences.limits["max_mb"], 256)
                self.assertEqual(win._limits.worker_env()["PAGEFOLD_MAX_MB"], str(expected))


if __name__ == "__main__":
    unittest.main()
