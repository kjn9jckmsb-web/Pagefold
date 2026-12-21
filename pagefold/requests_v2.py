"""本机工作进程的 v2 请求协议。解析和能力查询不加载 Qt 或 PDF 引擎。

能力查询只包含 version 和 operation="capabilities"。
执行请求使用 version=2、operation="execute"、tool_id、limits 和 payload。
工具参数由对应的受信任解析器检查，协议中不接受处理器名或模块路径。
"""

import base64
import binascii
import hashlib
import json
import re
import struct
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from .model import LIMIT_RULES, Job, Limits, Options, Report, Tool, UserError, local_path
from .offline import OFFLINE, OfflineOperation
from .offline import prepare as prepare_offline
from .page_editor import Box, PageId, PagePlan, PageState
from .page_preview import MAX_BATCH, MAX_PIXELS, PreviewBatch, PreviewKey, PreviewSize
from .registry import (
    DEFAULT_REGISTRY,
    Availability,
    PrivacyPolicy,
    RegistryError,
    ToolRegistry,
)
from .source_streams import FileSnapshot
from .task_storage import (
    OfflineRegistration,
    OutputKind,
    PageExportRegistration,
    PasswordRegistration,
    TaskStorage,
    protect_password,
)

if TYPE_CHECKING:
    from .sources import Output

VERSION = 2
PAGE_TOOL = "edit.pages"
PASSWORD_TOOL = "security.password"

# prepare 只校验参数并生成任务，文件访问必须等工作进程开始监听取消后再执行。
type Run = Callable[[Report], dict[str, object]]
type Prepare = Callable[[Mapping[str, object], Limits], Run]


@dataclass(frozen=True, slots=True)
class Binding:
    tool_id: str
    prepare: Prepare


@dataclass(frozen=True, slots=True)
class Capabilities:
    tool_ids: Sequence[str]

    def response(self) -> dict[str, object]:
        return {"type": "capabilities", "tool_ids": list(self.tool_ids)}


@dataclass(frozen=True, slots=True)
class RequestV2:
    """只保留解析后的操作和有效限额，不在回执中回传原始参数。"""

    tool_id: str
    limits: Limits
    run: Run = field(repr=False)

    @property
    def registration(
        self,
    ) -> PageExportRegistration | PasswordRegistration | OfflineRegistration | None:
        """调度端须在启动写任务前登记，登记路径和编号不由 JSON 指定。"""
        return (
            self.run.registration
            if isinstance(self.run, (_PageOperation, _PasswordOperation, OfflineOperation))
            else None
        )

    def execute(self, report: Report) -> dict[str, object]:
        result = self.run(report)
        if not isinstance(result, dict):
            raise UserError("工具返回的结果格式无效。")
        return {"type": "done", "tool_id": self.tool_id, "result": result}


def _limits(raw: object, inherited: Limits) -> Limits:
    if not isinstance(raw, dict) or raw.keys() != LIMIT_RULES.keys():
        raise UserError("新版任务必须包含完整的资源限额。")
    limits = Limits.from_values(raw)
    # 超时由父进程计时。即使请求声称使用更短的超时，worker 也不能单方面保证它。
    if limits != inherited:
        raise UserError("新版任务的资源限额与工作进程启动快照不符。")
    return limits


class V2Router:
    """校验正式工具绑定，允许独立验收明确列出的内置本机处理器。"""

    def __init__(
        self,
        registry: ToolRegistry,
        handlers: Mapping[str, Binding],
        *,
        page_worker: bool = False,
        password_worker: bool = False,
        offline_tools: Sequence[str] = (),
    ) -> None:
        parsers: dict[str, Prepare] = {}
        for key, binding in handlers.items():
            try:
                spec = registry.resolve(binding.tool_id)
            except KeyError as exc:
                raise RegistryError("新版处理器绑定了未知工具。") from exc
            if (
                not key
                or spec.id != binding.tool_id
                or spec.handler_key != key
                or spec.legacy_tool is not None
                or spec.availability is not Availability.AVAILABLE
                or spec.privacy_policy is not PrivacyPolicy.LOCAL_ONLY
                or spec.id in parsers
                or not callable(binding.prepare)
            ):
                raise RegistryError(f"{binding.tool_id} 的新版处理器绑定无效。")
            parsers[spec.id] = binding.prepare

        # 工作进程可以先于桌面工作区交付。外部 Binding 无权启用计划条目。
        def builtin(tool_id: str, prepare: Prepare) -> None:
            group = tool_id.partition(".")[0]
            item = next(
                (
                    spec
                    for spec in registry.tools_for(group, include_unavailable=True)
                    if spec.id == tool_id
                ),
                None,
            )
            if (
                item is None
                or item.group_id != group
                or item.availability is not Availability.PLANNED
                or item.legacy_tool is not None
                or item.handler_key is not None
                or item.privacy_policy is not PrivacyPolicy.LOCAL_ONLY
                or tool_id in parsers
            ):
                raise RegistryError(f"{tool_id} 工作进程与工具目录不匹配。")
            parsers[tool_id] = prepare

        if page_worker:
            builtin(PAGE_TOOL, _prepare_pages)
        if password_worker:
            builtin(PASSWORD_TOOL, _prepare_password)
        for tool in offline_tools:
            if tool not in OFFLINE:
                raise RegistryError("未登记的本机工具。")
            builtin(tool, partial(prepare_offline, tool))
        self._parsers: Mapping[str, Prepare] = MappingProxyType(parsers)

    def parse(self, raw: Mapping[str, object], inherited: Limits) -> RequestV2 | Capabilities:
        version = raw.get("version")
        if type(version) is not int or version != VERSION:
            raise UserError("不支持该任务协议版本。")

        operation = raw.get("operation")
        if operation == "capabilities":
            if raw.keys() != {"version", "operation"}:
                raise UserError("能力查询不能携带任务参数。")
            return Capabilities(tuple(sorted(self._parsers)))

        if operation != "execute":
            raise UserError("不支持该新版任务操作。")
        if raw.keys() != {"version", "operation", "tool_id", "payload", "limits"}:
            raise UserError("新版任务字段不完整或存在多余字段。")
        tool_id = raw["tool_id"]
        if not isinstance(tool_id, str) or tool_id not in self._parsers:
            raise UserError("新版工具未登记或尚未启用。")
        payload = raw["payload"]
        if not isinstance(payload, dict):
            raise UserError("新版工具参数必须为对象。")
        limits = _limits(raw["limits"], inherited)
        run = self._parsers[tool_id](MappingProxyType(payload), limits)
        if not callable(run):
            raise UserError("新版工具没有可执行的处理器。")
        return RequestV2(tool_id, limits, run)


# 按输出顺序存放原始页号、顺时针四分之一圈数、裁剪标志和四个双精度坐标。
# 单页 36 字节，5000 页全部裁剪时 Base64 仍只有 240000 字节，无需放宽请求上限。
_EDIT = struct.Struct("!HBB4d")


def _encode_edit(page: PageState) -> bytes:
    box = page.crop
    bounds = (box.left, box.bottom, box.right, box.top) if box else (0, 0, 0, 0)
    return _EDIT.pack(page.page_id.source_index, page.rotation // 90, int(box is not None), *bounds)


def export_payload(path: Path, destination: Path, plan: PagePlan) -> dict[str, object]:
    """从不可变编辑计划生成导出参数。原始几何信息始终由工作进程从快照恢复。"""
    edits = b"".join(_encode_edit(page) for page in plan.pages)
    return {
        "action": "export",
        "path": str(path),
        "destination": str(destination),
        "digest": plan.digest,
        "revision": plan.revision,
        "page_count": len(plan.pages),
        "edits": base64.b64encode(edits).decode("ascii"),
    }


def preview_payload(path: Path, batch: PreviewBatch) -> dict[str, object]:
    """预览只发送本批编辑和像素限制，保留请求顺序以便校验回执。"""
    edits = b"".join(_encode_edit(key.page) for key in batch.keys)
    return {
        "action": "preview",
        "path": str(path),
        "digest": batch.keys[0].page.page_id.digest,
        "revision": batch.keys[0].revision,
        "page_count": batch.page_count,
        "edits": base64.b64encode(edits).decode("ascii"),
        "sizes": [[key.size.width, key.size.height, key.size.zoom] for key in batch.keys],
    }


@dataclass(frozen=True, slots=True)
class _Edit:
    page_id: PageId
    rotation: int
    crop: Box | None

    def apply(self, page: PageState) -> PageState:
        if page.page_id != self.page_id:
            raise UserError("页面来源与编辑记录不匹配。")
        return replace(page, rotation=self.rotation, crop=self.crop)


def _decode_edits(value: object, count: int, total: int, digest: str) -> Sequence[_Edit]:
    if not isinstance(value, str) or len(value) != _EDIT.size * count // 3 * 4:
        raise UserError("编辑记录长度与页数不一致。")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise UserError("编辑记录编码无效。") from exc
    if len(data) != count * _EDIT.size:
        raise UserError("编辑记录不完整。")
    edits: list[_Edit] = []
    seen: set[int] = set()
    for index, turns, cropped, left, bottom, right, top in _EDIT.iter_unpack(data):
        if index >= total or index in seen or turns > 3 or cropped > 1:
            raise UserError("编辑记录包含重复页、越界页或无效的旋转与裁剪标记。")
        seen.add(index)
        if not cropped and any((left, bottom, right, top)):
            raise UserError("未裁剪页面不能附加裁剪坐标。")
        crop = Box(left, bottom, right, top) if cropped else None
        edits.append(_Edit(PageId(digest, index), turns * 90, crop))
    return tuple(edits)


def _sizes(raw: object) -> Sequence[PreviewSize]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BATCH:
        raise UserError("预览批次大小无效。")
    sizes: list[PreviewSize] = []
    for item in raw:
        if not isinstance(item, list) or len(item) != 3:
            raise UserError("预览尺寸格式无效。")
        sizes.append(PreviewSize(*item))
    if sum(size.pixels for size in sizes) > MAX_PIXELS:
        raise UserError("预览批次像素总量过大。")
    return tuple(sizes)


def _prepare_pages(payload: Mapping[str, object], limits: Limits) -> Run:
    action = payload.get("action")
    fields = {"action", "path"}
    if action in ("preview", "export"):
        fields.update({"digest", "revision", "page_count", "edits"})
        fields.add("sizes" if action == "preview" else "destination")
    elif action != "inspect":
        raise UserError("页面管理操作无效。")
    if payload.keys() != fields:
        raise UserError("页面管理参数不完整或含多余字段。")
    path = local_path(payload["path"])
    if path.suffix.lower() != ".pdf":
        raise UserError("页面管理只接受 PDF 文件。")
    if action == "inspect":
        return _PageOperation(path, limits)

    digest, total, revision = payload["digest"], payload["page_count"], payload["revision"]
    if (
        not isinstance(digest, str)
        or type(total) is not int
        or not 1 <= total <= limits.pages
        or type(revision) is not int
        or not 0 <= revision < 2**63
    ):
        raise UserError("页面来源、页数或版本无效。")
    sizes = _sizes(payload["sizes"]) if action == "preview" else ()
    edits = _decode_edits(payload["edits"], len(sizes) or total, total, digest)
    registration = None
    if action == "export":
        destination = local_path(payload["destination"])
        # 父子进程独立计算。登记的任务无法被替换成同一文件的不同编辑版本。
        canonical = json.dumps([dict(payload), asdict(limits)], sort_keys=True, ensure_ascii=False)
        registration = PageExportRegistration(
            destination, hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        )
    return _PageOperation(path, limits, digest, total, revision, edits, sizes, registration)


@dataclass(frozen=True, slots=True)
class _PageOperation:
    path: Path
    limits: Limits
    digest: str = ""
    total: int = 0
    revision: int = 0
    edits: Sequence[_Edit] = ()
    sizes: Sequence[PreviewSize] = ()
    registration: PageExportRegistration | None = None

    def __call__(self, report: Report) -> dict[str, object]:
        from .source_streams import open_sources

        def progress(done: int, total: int) -> None:
            report(3 + 16 * done // total, "正在核对 PDF 源文件")

        report(2, "正在准备页面任务")
        # 只为已有的单 PDF 快照接口提供输入清单，不向旧协议发送页面编辑参数。
        if self.registration is None:
            read = Job(Tool.SPLIT, [self.path], [], None, Options())
            with open_sources(read, self.limits, progress=progress) as sources:
                source = sources[0]
                if self.sizes:
                    if self.digest != source.digest:
                        raise UserError("文件摘要已变化，请重新打开文档。")
                    result = self._preview(source, report)
                else:
                    result = self._inspect(source, report)
            report(99, "页面信息已就绪")
            return result

        storage = TaskStorage.from_environment()
        if storage is None:
            raise UserError("页面导出需要先登记任务。")
        from .page_export import export_pages, inspect_pages
        from .sources import Output

        write = Job(
            Tool.SPLIT, [self.path], [self.digest], self.registration.destination, Options()
        )
        with storage.staging(self.registration) as (stage, final):
            output = Output(stage, self.limits.output_bytes)
            with open_sources(write, self.limits, work=storage.work, progress=progress) as sources:
                source = sources[0]
                original = inspect_pages(
                    source, self.limits, lambda p, msg: report(20 + (p - 20) // 5, msg)
                )
                if len(original.pages) != self.total:
                    raise UserError("文件页数与编辑计划不符。")
                pages = [
                    edit.apply(original.pages[edit.page_id.source_index]) for edit in self.edits
                ]
                note = export_pages(
                    source,
                    PagePlan(pages, self.revision),
                    self.limits,
                    output,
                    lambda p, msg: report(35 + (p - 20) * 4 // 5, msg),
                )
            storage.commit(output.count, report)
        return {
            "action": "export",
            "revision": self.revision,
            "directory": str(final),
            "count": output.count,
            "note": note,
        }

    def _inspect(self, source: FileSnapshot, report: Report) -> dict[str, object]:
        from .page_export import inspect_pages

        plan = inspect_pages(source, self.limits, report)
        return {
            "action": "inspect",
            "digest": plan.digest,
            "pages": [
                {
                    "box": asdict(page.original_box),
                    "rotation": page.rotation,
                    "user_unit": page.user_unit,
                }
                for page in plan.pages
            ],
        }

    def _preview(self, source: FileSnapshot, report: Report) -> dict[str, object]:
        from .documents import open_pdf
        from .page_export import _page
        from .preview_renderer import render_previews

        report(20, "正在检查预览页面")
        keys = []
        with open_pdf(source, Tool.SPLIT, self.limits.pages) as reader:
            if len(reader.pages) != self.total:
                raise UserError("文件页数与预览请求不符。")
            for edit, size in zip(self.edits, self.sizes, strict=True):
                report(20, "正在核对预览边界")
                original = _page(reader.pages[edit.page_id.source_index], edit.page_id)
                keys.append(PreviewKey(edit.apply(original), self.revision, size))
        frames = render_previews(source, PreviewBatch(self.total, keys), self.limits, report)
        rows = []
        for frame in frames:
            report(97, "正在编码预览")
            rows.append(
                {
                    "index": frame.key.page.page_id.source_index,
                    "width": frame.width,
                    "height": frame.height,
                    "rgb": base64.b64encode(frame.rgb).decode("ascii"),
                }
            )
        return {
            "action": "preview",
            "digest": self.digest,
            "revision": self.revision,
            "frames": rows,
        }


_PASSWORD_ACTIONS = {"encrypt": OutputKind.ENCRYPT, "decrypt": OutputKind.DECRYPT}
_PASSWORD_FIELDS = frozenset({"action", "path", "digest", "revision", "destination"})


def _password_binding(fields: Mapping[str, object], limits: Limits) -> bytes:
    # 只允许固定公开字段进入上下文。加密与解密、不同来源或目标均不能交换凭据。
    if fields.keys() != _PASSWORD_FIELDS:
        raise UserError("密码任务字段无效。")
    canonical = json.dumps(
        [VERSION, PASSWORD_TOOL, dict(fields), asdict(limits)],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).digest()


def password_payload(
    path: Path,
    destination: Path,
    *,
    action: str,
    digest: str,
    revision: int,
    limits: Limits,
    task_id: str,
    password: str,
) -> dict[str, object]:
    """在持有本次任务编号时构建写请求。只向标准输入管道传递受保护的凭据。"""
    if (
        not isinstance(path, Path)
        or not isinstance(destination, Path)
        or not isinstance(limits, Limits)
    ):
        raise UserError("密码任务的路径或限额无效。")
    fields: dict[str, object] = {
        "action": action,
        "path": str(path),
        "destination": str(destination),
        "digest": digest,
        "revision": revision,
    }
    _validate_password_write(fields)
    binding = _password_binding(fields, limits)
    sealed = protect_password(password, task_id=task_id, binding=binding)
    return {**fields, "credential": base64.b64encode(sealed).decode("ascii")}


def _pdf_path(value: object) -> Path:
    path = local_path(value)
    if path.suffix.lower() != ".pdf":
        raise UserError("加密与解密只接受本机 PDF 文件。")
    return path


def _validate_password_write(fields: Mapping[str, object]) -> tuple[Path, Path, str, str, int]:
    if fields.keys() != _PASSWORD_FIELDS:
        raise UserError("密码任务字段不完整或包含额外参数。")
    action, digest, revision = fields["action"], fields["digest"], fields["revision"]
    if (
        not isinstance(action, str)
        or action not in _PASSWORD_ACTIONS
        or not isinstance(digest, str)
        or not re.fullmatch("[a-f0-9]{64}", digest)
        or type(revision) is not int
        or not 0 <= revision < 2**63
    ):
        raise UserError("密码操作、源文件摘要或版本无效。")
    path = _pdf_path(fields["path"])
    destination = local_path(fields["destination"])
    if path == destination:
        raise UserError("保存位置必须是目录。")
    return path, destination, action, digest, revision


def _prepare_password(payload: Mapping[str, object], limits: Limits) -> Run:
    if payload.get("action") == "inspect":
        if payload.keys() != {"action", "path"}:
            raise UserError("密码预检只接受源文件路径。")
        return _PasswordOperation(_pdf_path(payload["path"]), limits)

    fields = dict(payload)
    encoded = fields.pop("credential", None)
    path, destination, action, digest, revision = _validate_password_write(fields)
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 4096:
        raise UserError("缺少有效的受保护密码。")
    try:
        sealed = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise UserError("密码凭据编码无效。") from None
    if len(sealed) < 32 or base64.b64encode(sealed).decode("ascii") != encoded:
        raise UserError("密码凭据格式无效。")
    binding = _password_binding(fields, limits)
    # 登记只保存指纹，避免用密码或其确定性摘要做核对依据。
    fingerprint = hashlib.sha256(binding + sealed).hexdigest()
    registration = PasswordRegistration(destination, _PASSWORD_ACTIONS[action], fingerprint)
    return _PasswordOperation(path, limits, action, digest, revision, registration, binding, sealed)


@dataclass(frozen=True, slots=True)
class _PasswordOperation:
    path: Path = field(repr=False)
    limits: Limits
    action: str = "inspect"
    digest: str = ""
    revision: int = 0
    registration: PasswordRegistration | None = field(default=None, repr=False)
    binding: bytes = field(default=b"", repr=False)
    sealed: bytes = field(default=b"", repr=False)

    def __call__(self, report: Report) -> dict[str, object]:
        from .security import inspect_security
        from .sources import Output, open_sources

        def progress(done: int, total: int) -> None:
            report(3 + 16 * done // total, "正在核对 PDF 源文件")

        report(2, "正在准备 PDF 密码任务")
        if self.registration is None:
            # Job 只复用单个 PDF 的快照校验规则，不承载密码、密文或用户操作参数。
            read = Job(Tool.SPLIT, [self.path], [], None, Options())
            with open_sources(read, self.limits, progress=progress) as sources:
                source = sources[0]
                info = inspect_security(source, self.limits, report)
            report(99, "已核对保护状态")
            return {
                "action": "inspect",
                "digest": source.digest,
                "size": source.size,
                "encrypted": info.encrypted,
                "pages": info.pages,
            }

        storage = TaskStorage.from_environment()
        if storage is None:
            raise UserError("密码任务需要先登记输出目录。")
        write = Job(
            Tool.SPLIT, [self.path], [self.digest], self.registration.destination, Options()
        )
        with storage.staging(self.registration) as (stage, final):
            output = Output(stage, self.limits.output_bytes)
            with open_sources(write, self.limits, work=storage.work, progress=progress) as sources:
                self._write(storage, sources[0], output, report)
            # 先关闭输入快照并离开密码使用范围，再进入可恢复的发布流程。
            storage.commit(output.count, report)
        return {
            "action": self.action,
            "revision": self.revision,
            "directory": str(final),
            "count": output.count,
        }

    def _write(
        self, storage: TaskStorage, source: FileSnapshot, output: "Output", report: Report
    ) -> None:
        from .security import decrypt_pdf, encrypt_pdf

        report(19, "正在验证任务凭据")
        operation = encrypt_pdf if self.action == "encrypt" else decrypt_pdf
        operation(
            source,
            self.limits,
            output,
            report,
            password=storage.open_password(self.sealed, binding=self.binding),
        )


# 旧七项工具仍只接受原协议。能力查询不加载 PDF 引擎，也不读取文件或密码。
DEFAULT_ROUTER = V2Router(
    DEFAULT_REGISTRY, {}, page_worker=True, password_worker=True, offline_tools=tuple(OFFLINE)
)
