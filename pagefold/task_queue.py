"""单槽桌面任务队列。门面只在创建线程使用，调度和工作进程控制在独立的 Qt 线程。"""

import base64
import math
import os
import re
import stat
import sys
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from enum import StrEnum, auto
from pathlib import Path
from threading import Event
from time import monotonic
from types import MappingProxyType
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QThread, QThreadPool, QTimer, Signal, Slot

from .model import MAX_FILES, Limits, Source, Tool, UserError, local_path, source_dict
from .offline import OFFLINE, OfflineRequest, Sheet
from .page_editor import Box, PageId, PagePlan, PageState
from .page_preview import PreviewBatch, PreviewFrame, PreviewKey, PreviewSession, PreviewTicket
from .preferences import (
    LimitSnapshot,
    LimitSource,
    Preferences,
    default_preferences_path,
    resolve_limits,
)
from .registry import DEFAULT_REGISTRY, PrivacyPolicy, ToolRegistry
from .requests_v2 import (
    PAGE_TOOL,
    PASSWORD_TOOL,
    VERSION,
    V2Router,
    export_payload,
    password_payload,
    preview_payload,
)
from .runner import FailureKind, Runner, Settlement, encode_request, storage_busy
from .task_storage import CommitStatus, TaskStorage
from .workspace import Comparison, ParameterDraft, WorkspaceRequest, WorkspaceResult


def startup_snapshot(limits: Limits) -> LimitSnapshot:
    """锁定窗口实际使用的启动参数。未开放的配置项不能悄悄改变子进程限额。"""
    startup = resolve_limits(Preferences())
    if startup.limits == limits:
        return startup
    values = {
        "max_mb": limits.max_bytes // 1024**2,
        "max_pages": limits.pages,
        "max_mp": limits.pixels // 1_000_000,
        "timeout": limits.timeout,
        "output_mb": limits.output_bytes // 1024**2,
    }
    sources = {
        key: startup.sources[key] if value == startup.values[key] else LimitSource.DEPLOYMENT
        for key, value in values.items()
    }
    snapshot = LimitSnapshot(values, sources)
    if snapshot.limits != limits:
        raise UserError("启动限额无法按旧版工作进程的单位精确表示。")
    return snapshot


class TaskKind(StrEnum):
    INSPECT = auto()
    PREVIEW = auto()
    EXECUTE = auto()


class Phase(StrEnum):
    QUEUED = auto()
    INSPECTING = auto()
    PROCESSING = auto()
    VERIFYING = auto()
    COMMITTING = auto()
    CANCELLING = auto()
    COMPLETED = auto()
    CANCELLED = auto()
    TIMED_OUT = auto()
    FAILED = auto()
    UNCONFIRMED = auto()


_TERMINAL = frozenset(
    {Phase.COMPLETED, Phase.CANCELLED, Phase.TIMED_OUT, Phase.FAILED, Phase.UNCONFIRMED}
)


@dataclass(frozen=True, slots=True)
class TaskRequest:
    task_id: str
    workspace: WorkspaceRequest
    limits: LimitSnapshot
    privacy: PrivacyPolicy

    @property
    def kind(self) -> TaskKind:
        return TaskKind.INSPECT if self.workspace.destination is None else TaskKind.EXECUTE

    @classmethod
    def capture(
        cls, request: WorkspaceRequest, limits: LimitSnapshot, registry: ToolRegistry
    ) -> "TaskRequest":
        if (
            not isinstance(request, WorkspaceRequest)
            or not isinstance(request.tool_id, str)
            or not isinstance(request.tool, Tool)
            or type(request.revision) is not int
            or request.revision < 0
            or not isinstance(request.draft, ParameterDraft)
            or any(
                type(getattr(request.draft, item.name)) is not type(item.default)
                for item in fields(ParameterDraft)
            )
            or not isinstance(limits, LimitSnapshot)
            or (request.destination is not None and not isinstance(request.destination, Path))
        ):
            raise UserError("任务快照无效。")
        try:
            spec = registry.resolve(request.tool_id)
        except (ValueError, KeyError) as exc:
            raise UserError("工具未启用。") from exc
        if (
            spec.legacy_tool is not request.tool
            or spec.privacy_policy is not PrivacyPolicy.LOCAL_ONLY
        ):
            raise UserError("工具与本机处理策略不符。")
        for items in (request.paths, request.digests):
            if (
                not isinstance(items, Sequence)
                or isinstance(items, (str, bytes))
                or len(items) > MAX_FILES
                or not all(isinstance(item, str) for item in items)
            ):
                raise UserError("文件清单无效。")
        frozen = replace(request, paths=tuple(request.paths), digests=tuple(request.digests))
        encode_request(frozen.payload())
        return cls(uuid4().hex, frozen, limits, spec.privacy_policy)


@dataclass(frozen=True, slots=True)
class _PageTask:
    """调度线程从不可变计划生成协议参数，视图线程无需编码整份文档。"""

    path: Path
    revision: int
    limits: LimitSnapshot
    plan: PagePlan | None = None
    destination: Path | None = None
    batch: PreviewBatch | None = None
    task_id: str = field(default_factory=lambda: uuid4().hex, init=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.path, Path)
            or local_path(str(self.path)).suffix.lower() != ".pdf"
            or type(self.revision) is not int
            or not 0 <= self.revision < 2**63
            or not isinstance(self.limits, LimitSnapshot)
        ):
            raise UserError("页面任务快照无效。")
        if self.plan is not None or self.destination is not None:
            if (
                not isinstance(self.destination, Path)
                or not isinstance(self.plan, PagePlan)
                or self.plan.revision != self.revision
                or self.batch is not None
                or len(self.plan.pages) > self.limits.limits.pages
            ):
                raise UserError("导出计划、页数或保存位置无效。")
            local_path(str(self.destination))
        if self.batch is not None and (
            self.batch.page_count > self.limits.limits.pages
            or self.batch.keys[0].revision != self.revision
        ):
            raise UserError("预览页数或版本无效。")

    @property
    def kind(self) -> TaskKind:
        if self.batch is not None:
            return TaskKind.PREVIEW
        return TaskKind.INSPECT if self.plan is None else TaskKind.EXECUTE

    def payload(self) -> dict[str, object]:
        if self.batch is not None:
            payload = preview_payload(self.path, self.batch)
        elif self.plan is not None and self.destination is not None:
            payload = export_payload(self.path, self.destination, self.plan)
        else:
            payload = {"action": "inspect", "path": str(self.path)}
        return {
            "version": VERSION,
            "operation": "execute",
            "tool_id": PAGE_TOOL,
            "limits": dict(self.limits.values),
            "payload": payload,
        }


class PasswordAction(StrEnum):
    INSPECT = "inspect"
    ENCRYPT = "encrypt"
    DECRYPT = "decrypt"


@dataclass(frozen=True, slots=True)
class PasswordInspection:
    """仅交给当前工作区的预检结果。加密文件在验证密码前没有页数。"""

    path: Path = field(repr=False)
    revision: int
    digest: str = field(repr=False)
    size: int
    encrypted: bool
    pages: int | None

    def validate(self, limits: Limits) -> None:
        if (
            not isinstance(self.path, Path)
            or local_path(str(self.path)).suffix.lower() != ".pdf"
            or type(self.revision) is not int
            or not 0 <= self.revision < 2**63
            or not isinstance(self.digest, str)
            or not re.fullmatch("[0-9a-f]{64}", self.digest)
            or type(self.size) is not int
            or not 1 <= self.size <= limits.max_bytes
            or type(self.encrypted) is not bool
            or (self.encrypted and self.pages is not None)
            or (
                not self.encrypted
                and (type(self.pages) is not int or not 1 <= self.pages <= limits.pages)
            )
        ):
            raise UserError("PDF 保护状态或文件限额无效，请重新预检。")


@dataclass(frozen=True, slots=True)
class _PasswordTask:
    task_id: str
    action: PasswordAction
    revision: int
    limits: LimitSnapshot
    body: Mapping[str, object] = field(repr=False)

    def __post_init__(self) -> None:
        # 构造时复制协议标量，调用方保留的字典无法改动已排队的凭据和操作。
        object.__setattr__(self, "body", MappingProxyType(dict(self.body)))

    @property
    def kind(self) -> TaskKind:
        return TaskKind.INSPECT if self.action is PasswordAction.INSPECT else TaskKind.EXECUTE

    def payload(self) -> dict[str, object]:
        return {
            "version": VERSION,
            "operation": "execute",
            "tool_id": PASSWORD_TOOL,
            "limits": dict(self.limits.values),
            "payload": dict(self.body),
        }

    def inspection(self, raw: dict[str, object]) -> PasswordInspection:
        if raw.keys() != {"action", "digest", "size", "encrypted", "pages"}:
            raise ValueError("密码预检回执字段无效")
        digest, size = raw["digest"], raw["size"]
        encrypted, pages = raw["encrypted"], raw["pages"]
        if (
            not isinstance(digest, str)
            or type(size) is not int
            or type(encrypted) is not bool
            or (pages is not None and type(pages) is not int)
        ):
            raise ValueError("密码预检回执类型无效")
        source = PasswordInspection(
            local_path(self.body["path"]), self.revision, digest, size, encrypted, pages
        )
        source.validate(self.limits.limits)
        return source


@dataclass(frozen=True, slots=True)
class _OfflineTask:
    task_id: str
    request: OfflineRequest = field(repr=False)
    limits: LimitSnapshot

    @property
    def kind(self) -> TaskKind:
        return TaskKind.INSPECT if self.request.destination is None else TaskKind.EXECUTE

    def payload(self) -> dict[str, object]:
        return {
            "version": VERSION,
            "operation": "execute",
            "tool_id": self.request.tool_id,
            "limits": dict(self.limits.values),
            "payload": self.request.body(),
        }


type _QueuedRequest = TaskRequest | _PageTask | _PasswordTask | _OfflineTask


def _page_plan(raw: dict[str, object], task: _PageTask) -> PagePlan:
    digest, rows = raw.get("digest"), raw.get("pages")
    if (
        raw.keys() != {"action", "digest", "pages"}
        or not isinstance(digest, str)
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= task.limits.limits.pages
    ):
        raise ValueError("页面清单无效")
    pages = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.keys() != {"box", "rotation", "user_unit"}:
            raise ValueError("页面信息无效")
        box, angle = row["box"], row["rotation"]
        if (
            not isinstance(box, dict)
            or box.keys() != {"left", "bottom", "right", "top"}
            or type(angle) is not int
            or angle not in (0, 90, 180, 270)
        ):
            raise ValueError("页面边界或方向无效")
        pages.append(PageState(PageId(digest, index), Box(**box), angle, row["user_unit"]))
    return PagePlan(pages, task.revision)


def _preview_frame(key: PreviewKey, row: object, limits: Limits) -> PreviewFrame:
    if not isinstance(row, dict) or row.keys() != {"index", "width", "height", "rgb"}:
        raise ValueError("预览回执无效")
    index, width, height, rgb = row["index"], row["width"], row["height"], row["rgb"]
    if (
        type(index) is not int
        or index != key.page.page_id.source_index
        or type(width) is not int
        or not 1 <= width <= key.size.width
        or type(height) is not int
        or not 1 <= height <= key.size.height
        or width * height > limits.pixels
        or not isinstance(rgb, str)
        or len(rgb) != 4 * width * height
    ):
        raise ValueError("预览顺序、尺寸或像素长度错误")
    box = key.page.visible
    w, h = box.width, box.height
    if key.page.rotation in (90, 270):
        w, h = h, w
    scale = key.scale(w, h)
    # PDFium 使用单精度坐标，向上取整后的尺寸最多容许一个像素的差异。
    if abs(width - math.ceil(w * scale)) > 1 or abs(height - math.ceil(h * scale)) > 1:
        raise ValueError("预览宽高与页面比例不符")
    return PreviewFrame(key, width, height, base64.b64decode(rgb, validate=True))


@dataclass(frozen=True, slots=True)
class TaskResult:
    sources: Sequence[Source] = field(default=(), repr=False)
    directory: Path | None = None
    count: int = 0
    note: str = ""
    comparison: Comparison | None = field(default=None, repr=False)
    plan: PagePlan | None = field(default=None, repr=False)
    frames: Sequence[PreviewFrame] = field(default=(), repr=False)
    password_inspection: PasswordInspection | None = field(default=None, repr=False)
    sheet: Sheet | None = field(default=None, repr=False)

    @classmethod
    def _versioned(
        cls, task: _PageTask | _PasswordTask | _OfflineTask, data: dict[str, object]
    ) -> "TaskResult":
        tool = (
            task.request.tool_id
            if isinstance(task, _OfflineTask)
            else (PAGE_TOOL if isinstance(task, _PageTask) else PASSWORD_TOOL)
        )
        raw = data.get("result")
        if (
            data.keys() != {"version", "tool_id", "type", "result"}
            or type(data["version"]) is not int
            or data["version"] != VERSION
            or data["tool_id"] != tool
            or data["type"] != "done"
            or not isinstance(raw, dict)
        ):
            raise ValueError("新版任务回执无效")
        if isinstance(task, _OfflineTask):
            req = task.request
            if type(raw.get("revision")) is not int or raw["revision"] != req.revision:
                raise ValueError("离线任务版本不匹配")
            if req.destination is None:
                return cls(sheet=Sheet.parse(req, raw, task.limits.limits))
            directory = local_path(raw.get("directory"))
            count = req.plan.outputs(req.tool_id, len(req.paths)) if req.plan else 1
            if (
                raw.keys() != {"revision", "directory", "count", "note"}
                or type(raw["count"]) is not int
                or raw["count"] != count
                or directory.parent != req.destination
                or directory == req.destination
                or not isinstance(raw["note"], str)
                or len(raw["note"]) > 400
            ):
                raise ValueError("离线任务的输出无效")
            return cls(directory=directory, count=count, note=raw["note"])
        if isinstance(task, _PasswordTask):
            if raw.get("action") != task.action.value:
                raise ValueError("密码操作不匹配")
            if task.kind is TaskKind.INSPECT:
                return cls(password_inspection=task.inspection(raw))
            directory = local_path(raw.get("directory"))
            destination = local_path(task.body["destination"])
            if (
                raw.keys() != {"action", "revision", "directory", "count"}
                or type(raw["revision"]) is not int
                or raw["revision"] != task.revision
                or type(raw["count"]) is not int
                or raw["count"] != 1
                or directory.parent != destination
                or directory == destination
            ):
                raise ValueError("密码任务的版本或输出不匹配")
            return cls(directory=directory, count=1)
        if task.kind is TaskKind.INSPECT and raw.get("action") == "inspect":
            return cls(plan=_page_plan(raw, task))
        if type(raw.get("revision")) is not int or raw["revision"] != task.revision:
            raise ValueError("编辑版本不匹配")
        if task.batch is not None:
            rows = raw.get("frames")
            keys = task.batch.keys
            if (
                raw.keys() != {"action", "revision", "digest", "frames"}
                or raw["action"] != "preview"
                or raw["digest"] != keys[0].page.page_id.digest
                or not isinstance(rows, list)
                or len(rows) != len(keys)
            ):
                raise ValueError("预览来源或数量不匹配")
            return cls(
                frames=tuple(
                    _preview_frame(key, row, task.limits.limits)
                    for key, row in zip(keys, rows, strict=True)
                )
            )
        directory = local_path(raw.get("directory"))
        if (
            task.destination is None
            or raw.keys() != {"action", "revision", "directory", "count", "note"}
            or raw["action"] != "export"
            or type(raw["count"]) is not int
            or raw["count"] != 1
            or not isinstance(raw["note"], str)
            or directory.parent != task.destination
            or directory == task.destination
        ):
            raise ValueError("页面导出回执无效")
        return cls(directory=directory, count=1, note=raw["note"])

    @classmethod
    def parse(cls, task: _QueuedRequest, data: dict[str, object]) -> "TaskResult":
        if not isinstance(task, TaskRequest):
            return cls._versioned(task, data)
        request = task.workspace
        limits = task.limits.limits
        if task.kind is TaskKind.EXECUTE:
            result = WorkspaceResult.parse(request, data, limits.pages)
            count, note = data["count"], data["note"]
            if type(count) is not int or not isinstance(note, str):
                raise ValueError("写入回执无效")
            return cls(
                directory=result.directory, count=count, note=note, comparison=result.comparison
            )
        rows = data.get("sources")
        if (
            data.get("type") != "inspected"
            or not isinstance(rows, list)
            or len(rows) != len(request.paths)
        ):
            raise ValueError("预检回执无效")
        sources = tuple(Source.parse(row) for row in rows)
        if any(
            Path(source.path) != Path(path)
            for source, path in zip(sources, request.paths, strict=True)
        ):
            raise ValueError("预检文件与任务快照不符")
        if (
            sum(s.size for s in sources) > limits.max_bytes
            or sum(s.pages for s in sources) > limits.pages
        ):
            raise ValueError("预检结果超出任务限额")
        return cls(sources=sources)

    def payload(self) -> dict[str, object]:
        """为现有工作区生成独立的旧协议结果，调用方修改副本不会污染队列。"""
        if self.password_inspection is not None:
            raise UserError("密码预检不能转换为旧版回执。")
        if self.plan is not None or self.frames:
            raise UserError("页面信息和预览不能转换为旧版预检回执。")
        if self.directory is None:
            return {
                "type": "inspected",
                "sources": [source_dict(source) for source in self.sources],
            }
        data: dict[str, object] = {
            "type": "done",
            "directory": str(self.directory),
            "count": self.count,
            "note": self.note,
        }
        if self.comparison is not None:
            page, before, after = self.comparison
            data["comparison"] = {"page": page, "before": before, "after": after}
        return data


@dataclass(frozen=True, slots=True)
class TaskEvent:
    task_id: str
    tool_id: str
    revision: int
    kind: TaskKind
    phase: Phase
    message: str
    completed: int = 0
    total: int | None = None
    result: TaskResult | None = None
    error_code: FailureKind | None = None
    password_action: PasswordAction | None = None

    @property
    def terminal(self) -> bool:
        return self.phase in _TERMINAL

    @property
    def percent(self) -> int | None:
        if self.phase is Phase.COMPLETED:
            return 100
        if self.total is None or self.total <= 0:
            return None
        return max(0, min(99, 100 * self.completed // self.total))


@dataclass(frozen=True, slots=True)
class _Ticket:
    request: _QueuedRequest
    initial: TaskEvent
    # 取消信号可能排在启动事件之后，出队前再看一次线程安全的取消标记。
    cancelled: Event = field(default_factory=Event)


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """仅记录上次会话的核对结果，不恢复执行请求或预览内容。"""

    published: Sequence[Path] = ()
    discarded: int = 0
    busy: int = 0
    pending: int = 0

    @property
    def notice(self) -> str:
        parts = []
        if self.published:
            parts.append(f"上次已发布 {len(self.published)} 项，请检查保存位置，避免重复提交。")
        if self.pending:
            parts.append("上次有任务待核对或清理，已保留登记。")
        return "".join(parts)


def recover_tasks() -> RecoveryReport:
    """仅枚举当前用户私有目录的精确登记名。每个任务独立加锁，单项异常不阻断其他回收。"""
    if sys.platform != "win32":
        return RecoveryReport()
    published: list[Path] = []
    discarded = busy = pending = 0
    try:
        root = default_preferences_path().parent / "tasks"
        for part in (*reversed(root.parents), root):
            try:
                info = part.lstat()
            except FileNotFoundError:
                return RecoveryReport()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                return RecoveryReport(pending=1)
        with os.scandir(root) as entries:
            for entry in entries:
                match = re.fullmatch(r"([a-f0-9]{32})\.task", entry.name)
                if match is None:
                    continue
                storage = TaskStorage(match[1], root=root)
                try:
                    with storage.lease():
                        # 另一实例可能已在枚举和加锁之间确认并撤销登记。
                        storage.record.lstat()
                        result = storage.cleanup(acknowledge=True)
                except FileNotFoundError:
                    continue
                except UserError as exc:
                    if storage_busy(storage, exc):
                        busy += 1
                    else:
                        pending += 1
                    continue
                except OSError:
                    pending += 1
                    continue
                if result.status is CommitStatus.PUBLISHED and result.directory is not None:
                    published.append(result.directory)
                elif result.status is CommitStatus.NOT_PUBLISHED:
                    discarded += 1
                else:
                    pending += 1
    except (OSError, UserError):
        pending += 1
    return RecoveryReport(tuple(published), discarded, busy, pending)


class _Startup(QObject):
    """短时线程池任务。空闲窗口无需常驻调度线程，也不在 UI 线程等待磁盘。"""

    finished = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.ready = Event()
        self.report = RecoveryReport()

    def run(self) -> None:
        self.report = recover_tasks()
        self.ready.set()
        self.finished.emit()


def _verified_event(event: TaskEvent, settlement: Settlement, notice: str) -> TaskEvent:
    """以本机登记判断是否发布，只有匹配的工作进程回执可以提供预览。"""
    recovered, result = settlement.recovery, event.result
    if recovered.status is CommitStatus.PUBLISHED:
        message = event.message
        if result is None or (result.directory, result.count) != (
            recovered.directory,
            recovered.count,
        ):
            message = "已通过本机登记核对发布结果。"
            result = TaskResult(directory=recovered.directory, count=recovered.count, note=message)
        event = replace(
            event, phase=Phase.COMPLETED, error_code=None, result=result, message=message
        )
    elif recovered.status is CommitStatus.UNCONFIRMED or result is not None:
        event = replace(
            event,
            phase=Phase.UNCONFIRMED,
            result=None,
            error_code=event.error_code or FailureKind.PROTOCOL,
            message="结果待核对，请检查保存位置，避免重复提交。",
        )
    if settlement.cleanup_pending:
        notice = "临时文件清理未完成，已保留登记供下次启动重试。" + notice
    if notice:
        result = event.result
        if result is not None:
            result = replace(result, note=result.note + notice)
        event = replace(event, result=result, message=event.message + notice)
    return event


def _password_failure(kind: FailureKind, message: str) -> str:
    # 进程消息可能含文件名、异常细节甚至误回显的凭据。只有固定提示可进入会话历史。
    if kind is FailureKind.WORKER:
        if message in {
            "PDF 密码不正确。",
            "此密码只能受限访问文档，请使用所有者密码。",
            "源文件已加密，请先解密后再设置新密码。",
            "此文件未加密，无需解密。",
            "为保护签名及表单，无法重写此文档。",
            "文档包含交互控件、签名或无效批注，请使用普通静态 PDF。",
            "密码包含会被自动转换的字符，请使用普通字符后重试。",
            "密码包含 PDF 不支持的字符，请更换密码。",
            "此旧版 PDF 的密码不能超过 32 字节。",
            "PDF 为空或页数超过上限。",
            "不支持此 PDF 的加密版本。",
            "只支持使用标准 PDF 密码保护的文件。",
            "没有读写权限或文件正被占用，请检查文件和输出目录。",
            "未找到文件或目录，请重新选择。",
        }:
            return message
        if message.endswith(
            ("读取期间发生变化，请重新添加。", "添加后发生变化，请移除并重新添加。")
        ):
            return "源文件已变化，请重新预检。"
    return {
        FailureKind.CANCELLED: "任务已取消。",
        FailureKind.TIMED_OUT: "PDF 密码任务超时，请检查文件大小和超时设置。",
        FailureKind.START: "无法启动 PDF 密码任务，请检查保存位置及运行环境。",
        FailureKind.PROTOCOL: "工作进程的结果与任务快照不符。",
        FailureKind.CRASH: "PDF 密码任务的工作进程意外退出。",
        FailureKind.RESOURCE: "PDF 密码任务的资源保护异常，请检查运行环境。",
    }.get(kind, "无法处理 PDF，请检查文件、密码、资源限额和保存位置。")


class _Dispatcher(QObject):
    changed = Signal(object)

    def __init__(
        self,
        factory: Callable[[], Runner],
        stop_requested: Event,
        clock: Callable[[], float],
        startup: _Startup,
    ) -> None:
        super().__init__()
        self._factory = factory
        self._startup = startup
        self._startup_notified = False
        self._clock = clock
        self._stop_requested = stop_requested
        self._pending: dict[str, _Ticket] = {}
        self._running: _Ticket | None = None
        self._runner: Runner | None = None
        self._closing = False
        self._progress = 0
        self._phase = Phase.QUEUED
        self._last_update: float | None = None

    @Slot(object)
    def enqueue(self, ticket: _Ticket) -> None:
        self._pending[ticket.request.task_id] = ticket
        if self._running is None and len(self._pending) == 1:
            QTimer.singleShot(0, self, self._pump)

    @Slot()
    def _pump(self) -> None:
        if self._running is not None or self._stop_requested.is_set():
            return
        while self._pending:
            task_id = next(iter(self._pending))
            if (
                not self._startup.ready.is_set()
                and self._pending[task_id].request.kind is TaskKind.EXECUTE
            ):
                return
            ticket = self._pending.pop(task_id)
            if ticket.cancelled.is_set():
                self._cancel_pending(ticket)
                continue
            self._running = ticket
            self._progress = 0
            self._last_update = None
            task = ticket.request
            inspecting = task.kind is not TaskKind.EXECUTE
            self._phase = Phase.INSPECTING if inspecting else Phase.PROCESSING
            self.changed.emit(
                replace(
                    ticket.initial,
                    phase=self._phase,
                    message="正在预检" if inspecting else "正在处理",
                )
            )
            try:
                # 每次分配独立 Runner，上一进程的迟到信号不会获得下一任务的身份。
                # 预算从出队开始计算，排队时间不计入，创建控制器的耗时计入。
                deadline = self._clock() + task.limits.limits.timeout
                runner = self._factory()
                if runner.thread() != self.thread() or runner.active:
                    raise RuntimeError("无效的调度线程")
                runner.setParent(self)
                self._runner = runner
                runner.bind_task(task.task_id)
                runner.progress.connect(self._on_progress)
                runner.completed.connect(self._on_completed)
                runner.failed.connect(self._on_failed)
                if self._stop_requested.is_set() or ticket.cancelled.is_set():
                    self._finish(Phase.CANCELLED, "任务已取消。", FailureKind.CANCELLED)
                    return
                payload = (
                    task.workspace.payload() if isinstance(task, TaskRequest) else task.payload()
                )
                runner.start(payload, task.limits.limits.timeout, snapshot=task.limits)
                if runner.deadline.isActive():
                    remaining = max(0, int((deadline - self._clock()) * 1000))
                    if remaining < runner.deadline.remainingTime():
                        runner.deadline.start(remaining)
            except (UserError, OSError, RuntimeError, ValueError) as exc:
                if self._running is ticket:
                    message = str(exc) if isinstance(exc, UserError) else "无法启动工作进程。"
                    self._finish(Phase.FAILED, message, FailureKind.START)
            return

    @Slot(int, str)
    def _on_progress(self, percent: int, message: str) -> None:
        ticket = self._running
        if ticket is None or self.sender() is not self._runner or percent < self._progress:
            return
        self._progress = min(99, percent)
        previous = self._phase
        if ticket.request.kind is TaskKind.EXECUTE:
            if percent >= 98:
                self._phase = Phase.COMMITTING
            elif isinstance(ticket.request, (_PasswordTask, _OfflineTask)):
                if percent >= 90:
                    self._phase = Phase.VERIFYING
            elif percent >= 94 and (
                isinstance(ticket.request, _PageTask)
                or ticket.request.workspace.tool is Tool.UNSTAMP
            ):
                self._phase = Phase.VERIFYING
        if isinstance(ticket.request, _PasswordTask):
            message = {
                Phase.INSPECTING: "正在检查 PDF 保护状态",
                Phase.PROCESSING: "正在处理 PDF 副本",
                Phase.VERIFYING: "正在验证 PDF 副本",
                Phase.COMMITTING: "正在保存 PDF 副本",
            }[self._phase]
        now = self._clock()
        if ticket.cancelled.is_set() or (
            previous is self._phase
            and self._last_update is not None
            and now - self._last_update < 0.1
        ):
            return
        self._last_update = now
        self.changed.emit(
            replace(
                ticket.initial,
                phase=self._phase,
                message=message,
                completed=self._progress,
                total=100,
            )
        )

    @Slot(dict)
    def _on_completed(self, data: dict[str, object]) -> None:
        ticket = self._running
        if ticket is None or self.sender() is not self._runner:
            return
        if ticket.request.kind is not TaskKind.EXECUTE and ticket.cancelled.is_set():
            self._finish(Phase.CANCELLED, "任务已取消。", FailureKind.CANCELLED)
            return
        try:
            result = TaskResult.parse(ticket.request, data)
        except (KeyError, ValueError, TypeError, UserError):
            self._failure(FailureKind.PROTOCOL, "工作进程的结果与任务快照不符。")
            return
        self._finish(Phase.COMPLETED, "任务完成。", result=result)

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        if self._runner is None or self.sender() is not self._runner:
            return
        self._failure(self._runner.failure or FailureKind.WORKER, message)

    def _failure(self, kind: FailureKind, message: str) -> None:
        if (
            self._phase is Phase.COMMITTING
            and kind is not FailureKind.WORKER
            and self._runner is not None
            and not self._runner.registered
        ):
            # v1 只在重命名前报告 98%，此后丢失回执不能断言未发布。
            self._finish(Phase.UNCONFIRMED, "结果待核对，请检查保存位置，避免重复提交。", kind)
        elif kind is FailureKind.TIMED_OUT:
            self._finish(Phase.TIMED_OUT, message, kind)
        elif kind is FailureKind.CANCELLED:
            self._finish(Phase.CANCELLED, message, kind)
        else:
            self._finish(Phase.FAILED, message, kind)

    def _finish(
        self,
        phase: Phase,
        message: str,
        kind: FailureKind | None = None,
        result: TaskResult | None = None,
    ) -> None:
        ticket, self._running = self._running, None
        if ticket is None:
            return
        password_task = isinstance(ticket.request, _PasswordTask)
        if password_task and kind is not None and phase is not Phase.UNCONFIRMED:
            message = _password_failure(kind, message)
        event = replace(
            ticket.initial, phase=phase, message=message, error_code=kind, result=result
        )
        settlement = None
        if self._runner is not None:
            settlement = self._runner.settle()
            self._runner.deleteLater()
            self._runner = None
        # 密码副本必须有本机发布凭据，不能只凭子进程声称成功就把目录交给桌面。
        if (
            (password_task or isinstance(ticket.request, _OfflineTask))
            and settlement is None
            and event.kind is TaskKind.EXECUTE
            and result is not None
        ):
            event = replace(
                event,
                phase=Phase.UNCONFIRMED,
                result=None,
                error_code=FailureKind.PROTOCOL,
                message="缺少本机发布记录，请检查保存位置，避免重复提交。",
            )
        elif settlement is not None:
            notice = "" if self._startup_notified else self._startup.report.notice
            self._startup_notified = True
            event = _verified_event(event, settlement, notice)
        progress = 100 if event.phase is Phase.COMPLETED else self._progress
        self.changed.emit(replace(event, completed=progress, total=100 if progress else None))
        if self._closing:
            self.thread().quit()
        elif self._pending:
            QTimer.singleShot(0, self, self._pump)

    def _cancel_pending(self, ticket: _Ticket) -> None:
        self.changed.emit(
            replace(
                ticket.initial,
                phase=Phase.CANCELLED,
                message="排队任务已取消。",
                error_code=FailureKind.CANCELLED,
            )
        )

    @Slot(str)
    def cancel(self, task_id: str) -> None:
        ticket = self._pending.pop(task_id, None)
        if ticket is not None:
            self._cancel_pending(ticket)
        elif (
            self._running is not None
            and self._running.request.task_id == task_id
            and self._runner is not None
        ):
            self._runner.cancel()

    @Slot()
    def shutdown(self) -> None:
        self._closing = True
        for ticket in self._pending.values():
            self._cancel_pending(ticket)
        self._pending.clear()
        if self._runner is None:
            self.thread().quit()
        else:
            self._runner.cancel()


class TaskQueue(QObject):
    """在所属线程提交、取消和查询。调用 shutdown 后保持事件循环直到收到 stopped。"""

    changed = Signal(object)
    progress = Signal(int, str)
    stopped = Signal()
    recovery_finished = Signal(object)
    _submit = Signal(object)
    _cancel = Signal(str)
    _shutdown = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        registry: ToolRegistry = DEFAULT_REGISTRY,
        runner_factory: Callable[[], Runner] = Runner,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        super().__init__(parent)
        self._registry = registry
        self._tickets: dict[str, _Ticket] = {}
        self._events: dict[str, TaskEvent] = {}
        self._preview_history: deque[str] = deque()
        # 视口及其缓存始终留在所属线程，调度器只接收不可变的批次。
        self._views: dict[str, tuple[PreviewSession, PreviewTicket]] = {}
        self._stop_requested = Event()
        self._is_stopped = False
        self._factory = runner_factory
        self._clock = clock
        self._thread = QThread(self)
        self._dispatcher: _Dispatcher | None = None
        self._startup = _Startup()
        self._startup.finished.connect(self._recovered, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(self._startup.run)

    @property
    def recovery(self) -> RecoveryReport | None:
        self._check_thread()
        return self._startup.report if self._startup.ready.is_set() else None

    @Slot()
    def _recovered(self) -> None:
        if not self._stop_requested.is_set():
            self.recovery_finished.emit(self._startup.report)

    def _start_thread(self) -> None:
        self._dispatcher = _Dispatcher(
            self._factory, self._stop_requested, self._clock, self._startup
        )
        self._dispatcher.moveToThread(self._thread)
        queued = Qt.ConnectionType.QueuedConnection
        self._startup.finished.connect(self._dispatcher._pump, queued)
        self._submit.connect(self._dispatcher.enqueue, queued)
        self._cancel.connect(self._dispatcher.cancel, queued)
        self._shutdown.connect(self._dispatcher.shutdown, queued)
        self._dispatcher.changed.connect(self._accept, queued)
        self._thread.finished.connect(self._dispatcher.deleteLater)
        self._thread.finished.connect(self._stopped, queued)
        self._thread.start()

    def _check_thread(self) -> None:
        if QThread.currentThread() != self.thread():
            raise RuntimeError("请在队列所属线程调用。")

    @property
    def active(self) -> bool:
        self._check_thread()
        return bool(self._tickets)

    @property
    def is_stopped(self) -> bool:
        self._check_thread()
        return self._is_stopped

    def snapshot(self) -> Sequence[TaskEvent]:
        """按提交顺序返回会话记录。页面计划和像素仅通过 changed 交付，目录持续可查。"""
        self._check_thread()
        return tuple(self._events.values())

    def submit(self, request: WorkspaceRequest, limits: LimitSnapshot | None = None) -> str:
        self._check_thread()
        if self._stop_requested.is_set():
            raise UserError("任务队列正在关闭。")
        task = TaskRequest.capture(
            request, resolve_limits(Preferences()) if limits is None else limits, self._registry
        )
        work = task.workspace
        if task.kind is TaskKind.INSPECT:
            for ticket in self._tickets.values():
                other = ticket.request
                if (
                    not ticket.cancelled.is_set()
                    and isinstance(other, TaskRequest)
                    and other.kind is TaskKind.INSPECT
                    and other.workspace.tool_id == work.tool_id
                    and other.workspace.revision == work.revision
                    and other.workspace.paths == work.paths
                    and other.limits.limits == task.limits.limits
                ):
                    return other.task_id
        return self._enqueue(task, work.tool_id, work.revision)

    def _worker_limits(self, tool_id: str, limits: LimitSnapshot | None) -> LimitSnapshot:
        self._check_thread()
        if self._stop_requested.is_set():
            raise UserError("任务队列正在关闭。")
        if limits is not None and not isinstance(limits, LimitSnapshot):
            raise UserError("任务限额快照无效。")
        try:
            # 自定义工具目录也必须通过与内置工作进程相同的本机能力检查。
            V2Router(
                self._registry,
                {},
                page_worker=tool_id == PAGE_TOOL,
                password_worker=tool_id == PASSWORD_TOOL,
                offline_tools=(tool_id,) if tool_id in OFFLINE else (),
            )
        except (KeyError, ValueError) as exc:
            if tool_id in OFFLINE:
                raise UserError("工具目录不允许此离线任务。") from exc
            if tool_id == PASSWORD_TOOL:
                raise UserError("当前工具目录不允许 PDF 加密或解密。") from exc
            raise UserError("当前工具目录不允许页面管理。") from exc
        return resolve_limits(Preferences()) if limits is None else limits

    def submit_offline(self, request: OfflineRequest, limits: LimitSnapshot | None = None) -> str:
        if not isinstance(request, OfflineRequest) or request.tool_id not in OFFLINE:
            raise UserError("未知的离线任务。")
        snapshot = self._worker_limits(request.tool_id, limits)
        task = _OfflineTask(uuid4().hex, request, snapshot)
        encode_request(task.payload(), snapshot=snapshot)
        return self._enqueue(task, request.tool_id, request.revision)

    def inspect_password(
        self, path: Path, *, revision: int = 0, limits: LimitSnapshot | None = None
    ) -> str:
        snapshot = self._worker_limits(PASSWORD_TOOL, limits)
        if (
            not isinstance(path, Path)
            or local_path(str(path)).suffix.lower() != ".pdf"
            or type(revision) is not int
            or not 0 <= revision < 2**63
        ):
            raise UserError("PDF 密码预检的路径或版本无效。")
        task = _PasswordTask(
            uuid4().hex,
            PasswordAction.INSPECT,
            revision,
            snapshot,
            {"action": "inspect", "path": str(path)},
        )
        return self._enqueue(task, PASSWORD_TOOL, revision)

    def submit_password(
        self,
        source: PasswordInspection,
        destination: Path,
        *,
        action: PasswordAction,
        password: str,
        limits: LimitSnapshot | None = None,
    ) -> str:
        snapshot = self._worker_limits(PASSWORD_TOOL, limits)
        if not isinstance(source, PasswordInspection):
            raise UserError("请先检查 PDF 保护状态。")
        source.validate(snapshot.limits)
        expected = PasswordAction.DECRYPT if source.encrypted else PasswordAction.ENCRYPT
        if action is not expected:
            raise UserError("所选操作与 PDF 保护状态不符，请重新预检。")
        task_id = uuid4().hex
        # 在跨线程投递前完成保护。不可变快照只含标量，历史和进度信号不持有请求体。
        body = password_payload(
            source.path,
            destination,
            action=action.value,
            digest=source.digest,
            revision=source.revision,
            limits=snapshot.limits,
            task_id=task_id,
            password=password,
        )
        task = _PasswordTask(task_id, action, source.revision, snapshot, body)
        return self._enqueue(task, PASSWORD_TOOL, source.revision)

    def inspect_pages(
        self, path: Path, *, revision: int = 0, limits: LimitSnapshot | None = None
    ) -> str:
        task = _PageTask(path, revision, self._worker_limits(PAGE_TOOL, limits))
        return self._enqueue(task, PAGE_TOOL, revision)

    def export_pages(
        self, path: Path, plan: PagePlan, destination: Path, *, limits: LimitSnapshot | None = None
    ) -> str:
        snapshot = self._worker_limits(PAGE_TOOL, limits)
        if not isinstance(plan, PagePlan):
            raise UserError("页面编辑计划无效。")
        task = _PageTask(path, plan.revision, snapshot, plan=plan, destination=destination)
        return self._enqueue(task, PAGE_TOOL, plan.revision)

    def preview_pages(
        self, path: Path, session: PreviewSession, *, limits: LimitSnapshot | None = None
    ) -> str | None:
        """每次视口更新后调用。取消过期批次，优先显示选中页，再逐批填充缩略图。"""
        snapshot = self._worker_limits(PAGE_TOOL, limits)
        if not isinstance(session, PreviewSession):
            raise UserError("预览会话无效。")
        for task_id, (owner, previous) in tuple(self._views.items()):
            current = self._tickets.get(task_id)
            if owner is session and current is not None and not current.cancelled.is_set():
                if not previous.cancelled:
                    request = current.request
                    if (
                        not isinstance(request, _PageTask)
                        or request.path != path
                        or request.limits != snapshot
                    ):
                        raise UserError("文件或资源限额已变更，请先重置预览会话。")
                    return task_id
                self.cancel(task_id)
        if self._stop_requested.is_set():
            return None
        preview = session.take()
        if preview is None:
            return None
        return self._enqueue_preview(path, session, preview, snapshot)

    def _enqueue_preview(
        self, path: Path, session: PreviewSession, preview: PreviewTicket, snapshot: LimitSnapshot
    ) -> str:
        try:
            batch = preview.batch
            task = _PageTask(path, batch.keys[0].revision, snapshot, batch=batch)
        except UserError:
            session.fail(preview)
            raise
        self._views[task.task_id] = session, preview
        return self._enqueue(task, PAGE_TOOL, task.revision)

    def _enqueue(self, task: _QueuedRequest, tool_id: str, revision: int) -> str:
        initial = TaskEvent(
            task.task_id,
            tool_id,
            revision,
            task.kind,
            Phase.QUEUED,
            "正在排队",
            password_action=task.action if isinstance(task, _PasswordTask) else None,
        )
        ticket = _Ticket(task, initial)
        if self._dispatcher is None:
            self._start_thread()
        self._tickets[task.task_id] = ticket
        self._events[task.task_id] = initial
        self._submit.emit(ticket)
        self.changed.emit(initial)
        return task.task_id

    def cancel(self, task_id: str) -> bool:
        self._check_thread()
        ticket = self._tickets.get(task_id)
        if ticket is None or ticket.cancelled.is_set():
            return False
        ticket.cancelled.set()
        if task_id in self._views:
            session, preview = self._views[task_id]
            session.fail(preview)
        self._cancel.emit(task_id)
        self._publish(
            replace(self._events[task_id], phase=Phase.CANCELLING, message="正在取消任务")
        )
        return True

    def shutdown(self) -> None:
        self._check_thread()
        if self._stop_requested.is_set():
            return
        # 先关掉整个调度入口。逐个取消会让快速退出的首任务提前放行下一项。
        self._stop_requested.set()
        if self._dispatcher is None:
            self._stopped()
            return
        for task_id, ticket in tuple(self._tickets.items()):
            if task_id in self._tickets and not ticket.cancelled.is_set():
                ticket.cancelled.set()
                self._publish(
                    replace(self._events[task_id], phase=Phase.CANCELLING, message="正在取消任务")
                )
        self._shutdown.emit()

    @Slot(object)
    def _accept(self, event: TaskEvent) -> None:
        ticket = self._tickets.get(event.task_id)
        if ticket is None:
            return
        view = self._views.get(event.task_id)
        if ticket.cancelled.is_set() or (view is not None and view[1].cancelled):
            if not event.terminal:
                return
            if event.kind is TaskKind.PREVIEW or (
                event.phase is Phase.COMPLETED and event.kind is TaskKind.INSPECT
            ):
                event = replace(
                    self._events[event.task_id],
                    phase=Phase.CANCELLED,
                    message="任务已取消。",
                    error_code=FailureKind.CANCELLED,
                )
        if view is not None and event.terminal:
            del self._views[event.task_id]
            session, preview = view
            if event.phase is not Phase.COMPLETED or event.result is None:
                session.fail(preview)
            elif not session.accept(preview, event.result.frames):
                event = replace(
                    event,
                    phase=Phase.CANCELLED,
                    result=None,
                    message="预览已过期。",
                    error_code=FailureKind.CANCELLED,
                )
            # changed 的订阅者可能同步打开其他文件。先取走本次视口的下一批，
            # 新视口会取消这张票，旧路径就不会被用于读取新文档。
            following = session.take() if event.phase is Phase.COMPLETED else None
            self._publish(event)
            if following is not None and not following.cancelled:
                if self._stop_requested.is_set():
                    session.fail(following)
                    return
                task = ticket.request
                assert isinstance(task, _PageTask)
                self._enqueue_preview(task.path, session, following, task.limits)
            return
        self._publish(event)

    def _publish(self, event: TaskEvent) -> None:
        self._events[event.task_id] = event
        if event.terminal:
            del self._tickets[event.task_id]
            if event.kind is TaskKind.PREVIEW:
                # 视口自行按字节管理缓存。滚动产生的临时任务不占用历史记录。
                del self._events[event.task_id]
            elif event.result and (
                event.result.plan is not None
                or event.result.password_inspection is not None
                or event.result.sheet is not None
            ):
                self._events[event.task_id] = replace(event, result=None)
            if event.result and (event.result.sources or event.result.comparison):
                self._preview_history.append(event.task_id)
                # 单份回执最多 8 MiB。保留已发布的目录和状态，释放较早的图像数据。
                if len(self._preview_history) > 8:
                    old_id = self._preview_history.popleft()
                    old = self._events[old_id]
                    result = old.result
                    summary = (
                        replace(result, comparison=None) if result and result.directory else None
                    )
                    self._events[old_id] = replace(old, result=summary)
        self.changed.emit(event)
        # 单槽执行时兼容旧的百分比订阅。若订阅者已取消任务，不能再覆盖取消文案。
        percent = event.percent
        if (
            not event.terminal
            and event.tool_id not in (PAGE_TOOL, PASSWORD_TOOL)
            and event.tool_id not in OFFLINE
            and event.phase is not Phase.CANCELLING
            and percent is not None
            and self._events.get(event.task_id) is event
        ):
            self.progress.emit(percent, event.message)

    @Slot()
    def _stopped(self) -> None:
        self._is_stopped = True
        self.stopped.emit()
