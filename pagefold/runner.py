"""异步协议控制器。进程回执与父进程持有的本机提交记录分开核对。"""

import json
import os
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from time import monotonic, sleep

from PySide6.QtCore import QByteArray, QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .model import MAX_REQUEST, Job, UserError
from .preferences import LimitSnapshot
from .process_limits import MEMORY_VARIABLE, ProcessBudget, ProcessJob
from .requests_v2 import DEFAULT_ROUTER, VERSION, RequestV2
from .task_storage import TASK_ENV, CommitStatus, Recovery, TaskStorage
from .worker import _decode

# 部署内存预算在应用启动时固定。排队期间环境变化不影响已有任务。
_STARTUP_MEMORY = os.environ.get(MEMORY_VARIABLE)


class FailureKind(StrEnum):
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    START = "start"
    TRANSPORT = "transport"
    PROTOCOL = "protocol"
    CRASH = "crash"
    WORKER = "worker"
    RESOURCE = "resource"


def _prepare_request(
    data: dict[str, object], snapshot: LimitSnapshot | None
) -> tuple[bytes, Job | RequestV2]:
    task: Job | RequestV2
    if "version" in data:
        if snapshot is None:
            raise UserError("新版任务缺少资源限额快照。")
        parsed = DEFAULT_ROUTER.parse(data, snapshot.limits)
        if not isinstance(parsed, RequestV2):
            raise UserError("队列只接受可执行任务。")
        task = parsed
    else:
        task = Job.parse(data)
    try:
        request = (json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise UserError("任务信息无法编码，请检查输入。") from exc
    if len(request) > MAX_REQUEST:
        raise UserError("任务信息过长，请减少文件数量。")
    return request, task


def encode_request(data: dict[str, object], *, snapshot: LimitSnapshot | None = None) -> bytes:
    return _prepare_request(data, snapshot)[0]


@dataclass(frozen=True, slots=True)
class Settlement:
    recovery: Recovery
    cleanup_pending: bool = False


def storage_busy(storage: TaskStorage, exc: UserError) -> bool:
    """区分实例锁冲突与普通文件被占用，后者需要保留清理告警。"""
    cause = exc.__cause__
    return isinstance(cause, FileExistsError) or (
        isinstance(cause, PermissionError)
        and cause.filename
        in (str(storage.record.with_suffix(".owner")), str(storage.record.with_suffix(".active")))
    )


def _collect(storage: TaskStorage) -> Settlement:
    # Windows 报告进程退出后，系统可能尚未移除最后一个临时锁。
    # 只在队列的调度线程短暂退避，始终重新竞争锁，不直接删除锁文件。
    for delay in (0.01, 0.04, 0.1, 0.0):
        try:
            return Settlement(storage.cleanup(acknowledge=True))
        except UserError as exc:
            if not delay or not storage_busy(storage, exc):
                break
            sleep(delay)
        except OSError:
            break
    return Settlement(storage.reconcile(), cleanup_pending=True)


class Runner(QObject):
    progress = Signal(int, str)
    completed = Signal(dict)
    failed = Signal(str)

    def __init__(self, parent: QObject | None = None, executable: Path | None = None) -> None:
        super().__init__(parent)
        self.executable = executable
        self.process = QProcess(self)
        self.process.started.connect(self._send_request)
        self.process.readyReadStandardOutput.connect(self._read)
        self.process.readyReadStandardError.connect(self._stderr)
        self.process.errorOccurred.connect(self._error)
        self.process.finished.connect(self._finish)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(self._timeout)
        self.grace = QTimer(self)
        self.grace.setSingleShot(True)
        self.grace.timeout.connect(self._kill_tree)
        self._drain = QTimer(self)
        self._drain.setSingleShot(True)
        self._drain.timeout.connect(self._confirm_exit)
        self._exit: tuple[int, QProcess.ExitStatus] | None = None
        self._drain_until = 0.0
        self._tree_drained = True
        self._job: ProcessJob | None = None
        self._request: bytes | None = None
        self.peak_job_bytes = 0
        self.active = False
        self.reason = ""
        self.failure: FailureKind | None = None
        self._expected = ""
        self._v2_tool: str | None = None
        self._read_only = False
        self._last_percent = -1
        self.buffer = bytearray()
        self.result: dict[str, object] | None = None
        self.diagnostic = ""
        self._task_id: str | None = None
        self._lease = ExitStack()
        self._storage: TaskStorage | None = None

    @property
    def registered(self) -> bool:
        return self._storage is not None

    def bind_task(self, task_id: str) -> None:
        """只为队列创建的本版进程启用登记。外部指定的旧 EXE 仅支持原协议。"""
        if self.active or self._storage is not None:
            raise UserError("工作进程仍持有上一任务。")
        self._task_id = task_id

    def _prepare_storage(self, task: Job | RequestV2, environment: QProcessEnvironment) -> None:
        # 即使父进程意外继承了旧编号，也不能交给另一个任务或预检进程。
        environment.remove(TASK_ENV)
        registration = task.registration if isinstance(task, RequestV2) else task
        if registration is None or registration.destination is None:
            return
        if self._task_id is None or self.executable is not None or sys.platform != "win32":
            if isinstance(task, RequestV2):
                raise UserError("新版导出需要本机队列登记和受保护的工作进程。")
            return
        storage = TaskStorage(self._task_id)
        with ExitStack() as lease:
            lease.enter_context(storage.lease())
            storage.register(registration)
            self._lease = lease.pop_all()
            self._storage = storage
        # 固定为登记时选定的当前用户目录，不接受来自任务 JSON 的登记路径。
        environment.insert("LOCALAPPDATA", str(storage.root.parent.parent))
        environment.insert(TASK_ENV, storage.task_id)

    def settle(self) -> Settlement | None:
        """仅在启动失败或 QProcess 已退出后回收。回执丢失时仍可核对提交点。"""
        storage, self._storage = self._storage, None
        if storage is None:
            return None
        try:
            with self._lease:
                if (
                    not self._tree_drained
                    or self.process.state() != QProcess.ProcessState.NotRunning
                ):
                    return Settlement(Recovery(CommitStatus.UNCONFIRMED), cleanup_pending=True)
                return _collect(storage)
        except OSError:
            return Settlement(storage.reconcile(), cleanup_pending=True)

    def start(
        self, data: dict[str, object], timeout: int, *, snapshot: LimitSnapshot | None = None
    ) -> None:
        if self.active or self._storage is not None:
            raise UserError("请等待当前任务结束。")
        request, task = _prepare_request(data, snapshot)
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise UserError("任务超时设置无效。")
        if isinstance(task, RequestV2):
            if self.executable is not None:
                raise UserError("外部旧版工作进程不支持新版页面任务。")
            self._v2_tool = task.tool_id
            self._read_only = task.registration is None
            self._expected = "done"
        else:
            self._v2_tool = None
            self._read_only = task.destination is None
            self._expected = "inspected" if self._read_only else "done"
        self._last_percent = -1
        # 只改子进程的环境副本，保留字体、系统路径等既有配置。
        environment = QProcessEnvironment.systemEnvironment()
        if snapshot is not None:
            if timeout != snapshot.limits.timeout:
                raise UserError("超时设置与任务快照不符。")
            for key, value in snapshot.worker_env().items():
                environment.insert(key, value)
        budget = ProcessBudget.parse(_STARTUP_MEMORY)
        environment.insert(MEMORY_VARIABLE, str(budget.memory_mb))
        self._prepare_storage(task, environment)
        self.process.setProcessEnvironment(environment)
        self.buffer.clear()
        self.result = None
        self.failure = None
        self.reason = self.diagnostic = ""
        program = str(self.executable or sys.executable)
        arguments = ["--worker"]
        if not self.executable and not getattr(sys, "frozen", False):
            arguments.insert(0, str(Path(__file__).resolve().parents[1] / "main.py"))
        self._tree_drained = True
        self.peak_job_bytes = 0
        try:
            self._job = ProcessJob(budget)
        except OSError as exc:
            raise UserError("系统无法启用进程树内存保护，任务未发送。") from exc
        self._request = request
        self.active = True
        self.deadline.start(timeout * 1000)
        try:
            self.process.start(program, arguments)
        except (OSError, RuntimeError, ValueError):
            self.deadline.stop()
            self._request = None
            self.active = False
            self._job.close()
            self._job = None
            raise

    def _send_request(self) -> None:
        # Windows 上 started 可能在 start 返回前同步触发。首条 JSON 只有这一个发送点。
        request, self._request = self._request, None
        if not self.active or self._job is None or request is None:
            return
        if self.reason:
            self.process.kill()
            return
        try:
            self._job.assign(self.process.processId())
        except (OSError, UserError):
            self.failure = FailureKind.RESOURCE
            self.reason = "工作进程无法加入受限进程树，任务未发送。"
            self.process.kill()
            return
        self._tree_drained = False
        if self.process.write(QByteArray(request)) != len(request):
            self.failure = FailureKind.TRANSPORT
            self.reason = "任务传输失败。"
            self._kill_tree()

    def _kill_tree(self) -> None:
        if self._job is not None and not self._tree_drained:
            try:
                self._job.terminate()
                return
            except OSError:
                # 根进程退出后仍须核对子进程，最后关闭 Job 句柄作为兜底。
                self.diagnostic = "进程树终止调用失败。"
        self.process.kill()

    def cancel(self) -> None:
        self._stop(FailureKind.CANCELLED, "任务已取消。")

    def _stop(self, kind: FailureKind, message: str) -> None:
        if self.active and self._exit is None and not self.reason:
            self.deadline.stop()
            self.failure = kind
            self.reason = message
            self.grace.start(2000)
            if self._request is not None:
                return
            if self.process.write(QByteArray(b"x")) != 1:
                self._kill_tree()

    def _timeout(self) -> None:
        self._stop(FailureKind.TIMED_OUT, "任务超时，请减少文件或调低图片分辨率。")

    def _stderr(self) -> None:
        self.diagnostic = (
            self.diagnostic
            + bytes(self.process.readAllStandardError().data()).decode("utf-8", errors="replace")
        )[-4096:]

    def _v2_event(self, line: bytearray) -> dict[str, object]:
        # 与 worker 共用严格 JSON 解码，拒绝重复字段和非有限数值。
        event = _decode(line)
        version = event.get("version")
        if type(version) is not int or version != VERSION:
            raise ValueError
        match event.get("type"):
            case "progress":
                percent = event.get("percent")
                if (
                    event.keys() != {"version", "type", "message", "percent"}
                    or type(percent) is not int
                    or not self._last_percent < percent < 100
                ):
                    raise ValueError
                self._last_percent = percent
            case "done":
                if (
                    event.keys() != {"version", "type", "tool_id", "result"}
                    or event["tool_id"] != self._v2_tool
                    or not isinstance(event["result"], dict)
                ):
                    raise ValueError
            case "error":
                if event.keys() != {"version", "type", "message"}:
                    raise ValueError
            case _:
                raise ValueError
        return event

    def _read(self) -> None:
        self.buffer.extend(self.process.readAllStandardOutput().data())
        try:
            if len(self.buffer) > 8 * 1024**2:
                raise ValueError
            while b"\n" in self.buffer:
                line, _, self.buffer = self.buffer.partition(b"\n")
                event = self._v2_event(line) if self._v2_tool is not None else json.loads(line)
                if not isinstance(event, dict) or self.result is not None:
                    raise ValueError
                kind = event.get("type")
                if kind == "progress":
                    percent, message = event.get("percent"), event.get("message")
                    if (
                        type(percent) is not int
                        or not 0 <= percent <= 100
                        or not isinstance(message, str)
                    ):
                        raise ValueError
                    self.progress.emit(percent, message)
                elif kind in (self._expected, "error"):
                    if kind == "error" and not isinstance(event.get("message"), str):
                        raise ValueError
                    self.result = event
                else:
                    raise ValueError
        except (ValueError, RecursionError, UserError):
            self.failure = FailureKind.PROTOCOL
            self.reason = "工作进程返回的数据无效。"
            self.buffer.clear()
            self._kill_tree()

    def _error(self, error: QProcess.ProcessError) -> None:
        if not self.active:
            return
        if error == QProcess.ProcessError.FailedToStart:
            self.failure = FailureKind.START
            self.reason = "无法启动工作进程，请确认程序文件完整。"
            self._finish(-1, QProcess.ExitStatus.CrashExit)
        elif (
            error in (QProcess.ProcessError.WriteError, QProcess.ProcessError.ReadError)
            and not self.reason
        ):
            self.failure = FailureKind.TRANSPORT
            self.reason = "工作进程通信失败。"
            self._kill_tree()

    def _finish(self, code: int, status: QProcess.ExitStatus) -> None:
        if not self.active or self._exit is not None:
            return
        self._request = None
        self._exit = code, status
        self.deadline.stop()
        self.grace.stop()
        self._read()
        self._stderr()
        self._drain_until = monotonic() + 2.0
        if not self._tree_drained:
            self._kill_tree()
        self._confirm_exit()

    def _confirm_exit(self) -> None:
        # 根进程退出后仍可能有转换器持有临时文件。异步核对，避免阻塞调度线程。
        if self._exit is None:
            return
        job = self._job
        if job is not None:
            try:
                if not self._tree_drained:
                    self._tree_drained = job.drained
                    if not self._tree_drained and monotonic() < self._drain_until:
                        self._drain.start(10)
                        return
                    self.peak_job_bytes = job.peak_bytes
            except OSError:
                self.diagnostic = "无法查询进程树状态。"
            try:
                job.close()
            except OSError:
                self.diagnostic = "无法释放进程树句柄。"
                self._tree_drained = False
            self._job = None
        if not self._tree_drained:
            self.failure = FailureKind.RESOURCE
            self.reason = "无法确认整个工作进程树已退出，请检查保存位置。"
        code, status = self._exit
        self._exit = None
        self.active = False
        if self.failure in (
            FailureKind.PROTOCOL,
            FailureKind.TRANSPORT,
            FailureKind.START,
            FailureKind.RESOURCE,
        ):
            self.failed.emit(self.reason)
        elif code or status != QProcess.ExitStatus.NormalExit or self.buffer or self.result is None:
            if self.failure is None:
                self.failure = (
                    FailureKind.CRASH
                    if code or status == QProcess.ExitStatus.CrashExit
                    else FailureKind.PROTOCOL
                )
            self.failed.emit(self.reason or "工作进程意外退出，请检查文件或减小任务规模。")
        elif self.result["type"] == "error":
            self.failure = self.failure or FailureKind.WORKER
            self.failed.emit(self.reason or str(self.result.get("message", "任务失败。")))
        elif self.reason and self._read_only:
            self.failed.emit(self.reason)
        else:
            # 正常退出且收到写入回执说明已经发布，迟到的取消不能撤回文件。
            self.failure = None
            self.reason = ""
            self.completed.emit(self.result)
