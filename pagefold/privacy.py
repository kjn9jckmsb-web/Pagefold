"""只归并隐私事件和生成展示数据。所有事件由主线程串行提交，本模块不连接服务。"""

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum, IntEnum

BADGE_SCOPE = "仅说明叠页及已核验的模型处理路径，不涵盖同步盘或其他应用。"


class PrivacyError(ValueError):
    """拒绝不符合当前授权范围或传输顺序的事件。"""


class Stage(IntEnum):
    """数值仅表示并发时的展示优先级，不能用作流程顺序。"""

    OFFLINE = 0
    LOCAL = 1
    REMOTE = 2
    UNVERIFIED = 3
    NOT_SENT = 4
    PENDING = 5
    APPROVED = 6
    TESTING = 7
    SENT = 8
    BETWEEN = 9
    POSSIBLE = 10
    WAITING = 11
    SENDING = 12


_BADGES = {
    Stage.OFFLINE: "仅在本机处理",
    Stage.LOCAL: "仅在本机处理",
    Stage.UNVERIFIED: "AI 处理位置未确认",
    Stage.REMOTE: "联网 AI · 未发送",
    Stage.TESTING: "正在测试连接",
    Stage.PENDING: "AI 文本待确认",
    Stage.APPROVED: "联网 AI · 未发送",
    Stage.SENDING: "AI 正在发送文本",
    Stage.WAITING: "AI 等待响应",
    Stage.BETWEEN: "本次已发送文本",
    Stage.SENT: "本次已发送文本",
    Stage.POSSIBLE: "可能已发送",
    Stage.NOT_SENT: "本次未发送",
}


class StopReason(Enum):
    CANCELLED = "已取消"
    POLICY = "策略拒绝"
    TIMEOUT = "请求超时"
    DISCONNECTED = "连接中断"
    FAILED = "处理失败"


@dataclass(frozen=True, slots=True)
class PrivacyView:
    stage: Stage
    message: str
    task_id: str | None = None
    stopping: bool = False

    @property
    def badge(self) -> str:
        return _BADGES[self.stage]


def _identity(task_id: str, domain: str) -> None:
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", task_id):
        raise PrivacyError("任务标识无效。")
    if (
        not isinstance(domain, str)
        or len(domain) > 253
        or "." not in domain
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
            for part in domain.split(".")
        )
    ):
        raise PrivacyError("请提供已规范化的服务域名。")


def _pages(numbers: Sequence[int]) -> str:
    groups: list[str] = []
    ordered = sorted(set(numbers))
    first = last = ordered[0]
    for page in ordered[1:]:
        if page != last + 1:
            groups.append(str(first) if first == last else f"{first}–{last}")
            first = page
        last = page
    groups.append(str(first) if first == last else f"{first}–{last}")
    return "第 " + "、".join(groups) + " 页"


@dataclass(frozen=True, slots=True)
class TextChunk:
    page: int
    text: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.page) is not int or not 1 <= self.page <= 5000:
            raise PrivacyError("分片页码无效。")
        if not isinstance(self.text, str) or not self.text.strip() or "\0" in self.text:
            raise PrivacyError("待确认文本无效。")
        try:
            self.text.encode("utf-8")
        except UnicodeError as exc:
            raise PrivacyError("待确认文本编码无效。") from exc


@dataclass(frozen=True, slots=True)
class TextRequest:
    task_id: str
    domain: str
    model: str
    source_digest: str = field(repr=False)
    chunks: Sequence[TextChunk] = field(repr=False)
    fingerprint: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _identity(self.task_id, self.domain)
        if not isinstance(self.model, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,127}", self.model
        ):
            raise PrivacyError("模型标识无效。")
        if not isinstance(self.source_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", self.source_digest
        ):
            raise PrivacyError("源文件摘要无效。")
        if not isinstance(self.chunks, Sequence) or not self.chunks:
            raise PrivacyError("请指定要发送的文本分片。")
        parts = tuple(self.chunks)
        # 固定宽度的页码与分片摘要同时绑定顺序、文本和分片边界。
        digest = hashlib.sha256(
            "\0".join((self.task_id, self.domain, self.model, self.source_digest)).encode("ascii")
        )
        for part in parts:
            if not isinstance(part, TextChunk):
                raise PrivacyError("分片无效。")
            digest.update(part.page.to_bytes(4))
            digest.update(hashlib.sha256(part.text.encode("utf-8")).digest())
        object.__setattr__(self, "chunks", parts)
        object.__setattr__(self, "fingerprint", digest.hexdigest())

    @property
    def summary(self) -> str:
        pages = _pages([part.page for part in self.chunks])
        count = sum(len(part.text) for part in self.chunks)
        return (
            f"{self.domain} · {self.model} · {pages} · {count} 个字符，共 {len(self.chunks)} 段。"
        )


@dataclass(frozen=True, slots=True)
class _Transfer:
    stage: Stage
    domain: str
    fingerprint: str = field(repr=False)
    pages: Sequence[int]
    preview: TextRequest | None = field(default=None, repr=False)
    sent: int = 0
    stopping: bool = False
    reason: StopReason | None = None

    def message(self) -> str:
        total = len(self.pages)
        if self.preview is not None:
            return self.preview.summary
        if self.stage is Stage.APPROVED:
            return f"已确认向 {self.domain} 发送 {total} 段文本，尚未开始传输。"
        if self.stage is Stage.NOT_SENT:
            return f"{self.reason.value if self.reason else '已停止'}，已确认没有向 {self.domain} 发送文档内容。"
        if self.stage is Stage.SENDING:
            prefix = f"第 {self.sent + 1}/{total} 段，正在向 {self.domain} 发送第 {self.pages[self.sent]} 页文本。"
        elif self.stage is Stage.WAITING:
            prefix = f"第 {self.sent}/{total} 段，已向 {self.domain} 发送第 {self.pages[self.sent - 1]} 页文本。"
        else:
            prefix = f"{self.domain} · {self.reason.value if self.reason else '已发送'}。"
        if self.stopping:
            prefix += "正在取消后续处理。"
        if self.sent and (self.stage is not Stage.WAITING or self.sent > 1):
            prefix += f"已发送范围为{_pages(self.pages[: self.sent])}，共 {self.sent} 段。"
        if self.stage is Stage.POSSIBLE:
            prefix += (
                f"第 {self.sent + 1} 段（第 {self.pages[self.sent]} 页）可能已发送，不会自动重试。"
            )
        remaining = total - self.sent - int(self.stage is Stage.POSSIBLE)
        if self.reason and remaining:
            prefix += f"剩余 {remaining} 段未执行。"
        if self.stage in (Stage.SENT, Stage.POSSIBLE):
            prefix += "已发送内容无法撤回。"
        return prefix + "原文件保持不变。"


class PrivacyState:
    """按任务保留传输证据。只有待确认阶段持有原文，终态详情仅在会话内保留。"""

    def __init__(self, on_change: Callable[[PrivacyView], None] | None = None) -> None:
        self._on_change = on_change
        self._mode = PrivacyView(Stage.OFFLINE, "")
        self._testing: PrivacyView | None = None
        self._active: dict[str, _Transfer] = {}
        self._history: dict[str, PrivacyView] = {}
        self._used: set[str] = set()

    @property
    def view(self) -> PrivacyView:
        top = self._testing or self._mode
        if self._active:
            key = max(self._active, key=lambda k: self._active[k].stage)
            task = self._active[key]
            if task.stage > top.stage:
                top = PrivacyView(task.stage, task.message(), key, task.stopping)
        return top

    def _notify(self) -> None:
        if self._on_change is not None:
            self._on_change(self.view)

    def _get(self, task_id: str, *allowed: Stage) -> _Transfer:
        task = self._active.get(task_id)
        if task is None or task.stage not in allowed:
            raise PrivacyError("任务不存在或事件顺序无效。")
        return task

    def _put(self, task_id: str, task: _Transfer, *, notify: bool = True) -> None:
        self._active[task_id] = task
        if task.stage in (Stage.SENT, Stage.NOT_SENT, Stage.POSSIBLE):
            self._history[task_id] = PrivacyView(task.stage, task.message(), task_id)
        if notify:
            self._notify()

    def _set_mode(self, view: PrivacyView) -> None:
        self._mode = view
        # 离开远程模式即撤销尚未执行的授权，在途分片仍须等待传输层回执。
        if view.stage is not Stage.REMOTE:
            for key, task in self._active.items():
                if task.stage in (Stage.PENDING, Stage.APPROVED, Stage.BETWEEN):
                    self._finish(key, task, StopReason.CANCELLED, notify=False)
                elif task.stage in (Stage.SENDING, Stage.WAITING):
                    self._active[key] = replace(task, stopping=True)
        self._notify()

    def disable_ai(self) -> None:
        self._set_mode(PrivacyView(Stage.OFFLINE, ""))

    def enable_remote(self) -> None:
        self._set_mode(PrivacyView(Stage.REMOTE, "已启用远程模型，当前操作尚未发送内容。"))

    def select_local(
        self, *, trusted_loopback: bool, cloud_disabled: bool, local_model: bool
    ) -> None:
        if all(flag is True for flag in (trusted_loopback, cloud_disabled, local_model)):
            self._set_mode(PrivacyView(Stage.LOCAL, "已核验本机模型，未向远程服务发送文档。"))
        else:
            self._set_mode(PrivacyView(Stage.UNVERIFIED, "模型处理位置未确认，已阻止发送文档。"))

    def local_processing(self, first: int, last: int) -> None:
        if self._mode.stage is not Stage.LOCAL:
            raise PrivacyError("本机模型尚未核验。")
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= 5000:
            raise PrivacyError("本机处理页码无效。")
        pages = str(first) if first == last else f"{first}–{last}"
        self._set_mode(
            PrivacyView(Stage.LOCAL, f"本机模型处理第 {pages} 页，未向远程服务发送文档。")
        )

    def local_unavailable(self) -> None:
        self._set_mode(PrivacyView(Stage.UNVERIFIED, "本机模型不可用，已停止处理。请检查配置。"))

    def _new_remote(self, task_id: str) -> None:
        if self._mode.stage is not Stage.REMOTE or task_id in self._used:
            raise PrivacyError("远程模式未启用或任务号已使用。")
        self._used.add(task_id)

    def start_connection_test(self, task_id: str, domain: str, *, confirmed: bool) -> None:
        _identity(task_id, domain)
        if confirmed is not True or self._testing is not None:
            raise PrivacyError("连接测试需独立确认，且不能重复启动。")
        self._new_remote(task_id)
        self._testing = PrivacyView(
            Stage.TESTING, f"正在向 {domain} 发送认证请求，不携带文档内容。", task_id
        )
        self._notify()

    def end_connection_test(self, task_id: str) -> None:
        if self._testing is None or self._testing.task_id != task_id:
            raise PrivacyError("连接测试任务不匹配。")
        self._testing = None
        self._notify()

    def prepare(self, request: TextRequest) -> None:
        self._new_remote(request.task_id)
        self._put(
            request.task_id,
            _Transfer(
                Stage.PENDING,
                request.domain,
                request.fingerprint,
                tuple(part.page for part in request.chunks),
                request,
            ),
        )

    def preview(self, task_id: str) -> TextRequest:
        request = self._get(task_id, Stage.PENDING).preview
        if request is None:
            raise PrivacyError("未找到待确认文本。")
        return request

    def confirm(self, request: TextRequest) -> None:
        task = self._get(request.task_id, Stage.PENDING)
        if self._mode.stage is not Stage.REMOTE or request.fingerprint != task.fingerprint:
            raise PrivacyError("发送范围已改变，请重新预览并确认。")
        self._put(request.task_id, replace(task, stage=Stage.APPROVED, preview=None))

    def start_chunk(self, request: TextRequest, number: int) -> None:
        task = self._get(request.task_id, Stage.APPROVED, Stage.BETWEEN)
        if (
            self._mode.stage is not Stage.REMOTE
            or request.fingerprint != task.fingerprint
            or type(number) is not int
            or number != task.sent + 1
        ):
            raise PrivacyError("分片与本次授权不符。")
        self._put(request.task_id, replace(task, stage=Stage.SENDING))

    def sent(self, task_id: str, number: int) -> None:
        task = self._get(task_id, Stage.SENDING)
        if type(number) is not int or number != task.sent + 1:
            raise PrivacyError("发送回执与分片不符。")
        self._put(task_id, replace(task, stage=Stage.WAITING, sent=number))

    def received(self, task_id: str, number: int) -> None:
        task = self._get(task_id, Stage.WAITING)
        if type(number) is not int or number != task.sent:
            raise PrivacyError("响应与分片不符。")
        if task.stopping or task.sent == len(task.pages):
            self._finish(task_id, task, StopReason.CANCELLED if task.stopping else None)
        else:
            self._put(task_id, replace(task, stage=Stage.BETWEEN))

    def cancel(self, task_id: str) -> None:
        task = self._get(
            task_id, Stage.PENDING, Stage.APPROVED, Stage.BETWEEN, Stage.SENDING, Stage.WAITING
        )
        if task.stage in (Stage.SENDING, Stage.WAITING):
            self._put(task_id, replace(task, stopping=True))
        else:
            self._finish(task_id, task, StopReason.CANCELLED)

    def interrupted(self, task_id: str, number: int, reason: StopReason) -> None:
        task = self._get(task_id, Stage.SENDING, Stage.WAITING)
        expected = task.sent + int(task.stage is Stage.SENDING)
        if type(number) is not int or number != expected or not isinstance(reason, StopReason):
            raise PrivacyError("中断回执与当前分片不符。")
        if task.stage is Stage.SENDING:
            self._put(task_id, replace(task, stage=Stage.POSSIBLE, reason=reason, stopping=False))
        else:
            self._finish(task_id, task, reason)

    def resolve_delivery(self, task_id: str, *, sent: bool) -> None:
        """只接收传输层明确核实的结果。用户关闭提示不属于传输证据。"""
        task = self._get(task_id, Stage.POSSIBLE)
        if type(sent) is not bool:
            raise PrivacyError("需明确的传输回执。")
        self._finish(task_id, replace(task, sent=task.sent + int(sent)), task.reason)

    def reject(self, task_id: str) -> None:
        task = self._get(task_id, Stage.PENDING, Stage.APPROVED, Stage.BETWEEN)
        self._finish(task_id, task, StopReason.POLICY)

    def _finish(
        self, task_id: str, task: _Transfer, reason: StopReason | None, *, notify: bool = True
    ) -> None:
        stage = Stage.SENT if task.sent else Stage.NOT_SENT
        self._put(
            task_id,
            replace(task, stage=stage, preview=None, reason=reason, stopping=False),
            notify=notify,
        )

    def detail(self, task_id: str) -> PrivacyView:
        if task_id not in self._history:
            raise PrivacyError("任务尚无传输结果。")
        return self._history[task_id]

    def dismiss(self, task_id: str) -> None:
        self._get(task_id, Stage.NOT_SENT, Stage.SENT)
        del self._active[task_id]
        self._notify()
