"""叠页工具目录。只保存受信任的键，界面和工作进程各自绑定实现。"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType

from .model import IMAGE_EXTENSIONS, MAX_FILES, Tool
from .office_plan import (
    DIFF,
    OCR,
    OFFICE,
    PIPELINE,
    PRINT,
    PRO_TOOLS,
    SCAN,
)
from .office_plan import policy as office_policy


class RegistryError(ValueError):
    """启动时发现工具声明冲突或缺少实现。"""


class Availability(StrEnum):
    AVAILABLE = "available"
    PLANNED = "planned"
    DISABLED = "disabled"


class PrivacyPolicy(StrEnum):
    LOCAL_ONLY = "local_only"
    AI_OPTIONAL = "ai_optional"


@dataclass(frozen=True, slots=True)
class InputPolicy:
    """执行时的输入要求。合并预检仍可按旧协议逐份添加文件。"""

    extensions: frozenset[str]
    min_files: int
    max_files: int

    @classmethod
    def from_legacy(cls, tool: Tool) -> "InputPolicy":
        return cls(
            extensions=frozenset(tool.extensions),
            min_files=2 if tool is Tool.MERGE else 1,
            max_files=MAX_FILES if tool.multiple else 1,
        )

    @property
    def multiple(self) -> bool:
        return self.max_files > 1


@dataclass(frozen=True, slots=True)
class GroupSpec:
    id: str
    title: str
    order: int
    default_expanded: bool = False
    availability: Availability = Availability.AVAILABLE


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolSpec:
    id: str
    group_id: str
    order: int
    title: str
    description: str
    availability: Availability
    privacy_policy: PrivacyPolicy
    icon_key: str | None = None
    action_label: str | None = None
    workspace_key: str | None = None
    handler_key: str | None = None
    input_policy: InputPolicy | None = None
    legacy_tool: Tool | None = None
    supports_batch: bool = False
    accepts_encrypted: bool = False


# 稳定 ID 与处理器键分别维护。中文显示名和选中顺序都不参与分派。
_BINDINGS: Mapping[Tool, tuple[str, str]] = MappingProxyType(
    {
        Tool.MERGE: ("documents.merge", "documents.merge"),
        Tool.SPLIT: ("documents.split", "documents.split"),
        Tool.TEXT: ("documents.text", "documents.extract"),
        Tool.STAMP: ("security.stamp", "documents.stamp"),
        Tool.UNSTAMP: ("security.unstamp", "documents.unstamp"),
        Tool.RENDER: ("convert.render", "images.render"),
        Tool.COMPOSE: ("convert.compose", "images.compose"),
    }
)
_ID = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
_SINGLE_PDF = InputPolicy(frozenset({".pdf"}), 1, 1)


@dataclass(frozen=True, slots=True)
class _DesktopBinding:
    workspace: str
    handler: str
    icon: str
    action: str
    accepts_encrypted: bool = False


_DESKTOP: Mapping[str, _DesktopBinding] = MappingProxyType(
    {
        OCR: _DesktopBinding("ocr", OCR, "text", "识别并保存"),
        SCAN: _DesktopBinding("scan", SCAN, "render", "增强扫描件"),
        PRINT: _DesktopBinding("print", PRINT, "compose", "保存打印版"),
        OFFICE: _DesktopBinding("office", OFFICE, "text", "转换并保存"),
        DIFF: _DesktopBinding("diff", DIFF, "merge", "生成比对报告"),
        PIPELINE: _DesktopBinding("pipeline", PIPELINE, "compose", "核对并执行"),
        "security.identity": _DesktopBinding(
            "identity", "security.identity", "compose", "生成 A4 副本"
        ),
        "convert.compress": _DesktopBinding("compress", "convert.compress", "render", "压缩副本"),
        "security.redact": _DesktopBinding("redact", "security.redact", "safe", "确认脱敏"),
        "edit.reader": _DesktopBinding("reader", "edit.reader", "text", "保存批注"),
        "edit.signature": _DesktopBinding("signature", "edit.signature", "stamp", "保存签名"),
        "edit.pages": _DesktopBinding("pages", "editor.pages", "compose", "导出副本"),
        "security.password": _DesktopBinding(
            "password", "security.password", "safe", "保存副本", accepts_encrypted=True
        ),
    }
)


DESKTOP_TOOLS = tuple(_DESKTOP)


def _policy(key: str) -> InputPolicy:
    if key in PRO_TOOLS:
        return InputPolicy(*office_policy(key))
    return (
        InputPolicy(frozenset(IMAGE_EXTENSIONS), 1, 2)
        if key == "security.identity"
        else _SINGLE_PDF
    )


def _validate_common(spec: GroupSpec | ToolSpec) -> None:
    if not isinstance(spec.id, str) or not _ID.fullmatch(spec.id):
        raise RegistryError(f"无效 ID {spec.id!r}")
    if type(spec.order) is not int or spec.order < 0:
        raise RegistryError(f"{spec.id} 的 order 必须是非负整数")
    if not isinstance(spec.title, str) or not spec.title.strip():
        raise RegistryError(f"{spec.id} 缺少标题")
    if not isinstance(spec.availability, Availability):
        raise RegistryError(f"{spec.id} 的 availability 无效")
    if isinstance(spec, GroupSpec) and type(spec.default_expanded) is not bool:
        raise RegistryError(f"{spec.id} 的 default_expanded 必须是布尔值")


def _validate_tool(spec: ToolSpec) -> None:
    if not isinstance(spec.description, str) or not spec.description.strip():
        raise RegistryError(f"{spec.id} 缺少说明")
    if not isinstance(spec.privacy_policy, PrivacyPolicy):
        raise RegistryError(f"{spec.id} 的 privacy_policy 无效")
    if type(spec.supports_batch) is not bool or type(spec.accepts_encrypted) is not bool:
        raise RegistryError(f"{spec.id} 的能力标记必须是布尔值")

    if spec.availability is not Availability.AVAILABLE:
        bindings = (
            spec.handler_key,
            spec.workspace_key,
            spec.icon_key,
            spec.action_label,
            spec.input_policy,
            spec.legacy_tool,
        )
        if (
            any(value is not None for value in bindings)
            or spec.supports_batch
            or spec.accepts_encrypted
        ):
            raise RegistryError(f"{spec.id} 尚不可用，不能绑定执行入口或声明执行能力")
        return

    binding = _DESKTOP.get(spec.id)
    if binding is not None:
        policy = spec.input_policy
        if (
            spec.group_id != spec.id.partition(".")[0]
            or spec.legacy_tool is not None
            or spec.workspace_key != binding.workspace
            or spec.handler_key != binding.handler
            or spec.icon_key != binding.icon
            or not isinstance(spec.action_label, str)
            or not spec.action_label.strip()
            or spec.privacy_policy is not PrivacyPolicy.LOCAL_ONLY
            or spec.accepts_encrypted != binding.accepts_encrypted
            or spec.supports_batch != (spec.id == PIPELINE)
            or not isinstance(policy, InputPolicy)
            or not isinstance(policy.extensions, frozenset)
            or type(policy.min_files) is not int
            or type(policy.max_files) is not int
            or policy != _policy(spec.id)
        ):
            raise RegistryError(f"{spec.title}的工具绑定、输入或隐私策略无效")
        return

    # Tool 是 StrEnum，裸字符串与枚举可能比较相等，因此必须先检查类型。
    tool = spec.legacy_tool
    if not isinstance(tool, Tool) or tool not in _BINDINGS:
        raise RegistryError(f"{spec.id} 没有已登记的旧工具映射")
    expected_id, handler = _BINDINGS[tool]
    if spec.id != expected_id or spec.group_id != expected_id.partition(".")[0]:
        raise RegistryError(f"{spec.id} 与 {tool.name} 的 ID 或分组不符")
    if spec.icon_key != tool.name.lower():
        raise RegistryError(f"{spec.id} 的 icon_key 无效")
    if spec.workspace_key != "legacy":
        raise RegistryError(f"{spec.id} 的 workspace_key 无效")
    if spec.handler_key != handler:
        raise RegistryError(f"{spec.id} 的 handler_key 无效")
    if not isinstance(spec.action_label, str) or not spec.action_label.strip():
        raise RegistryError(f"{spec.id} 缺少操作按钮文案")
    if spec.accepts_encrypted or spec.privacy_policy is not PrivacyPolicy.LOCAL_ONLY:
        raise RegistryError(f"{spec.id} 不符合旧工具的加密与隐私策略")
    policy = spec.input_policy
    if (
        not isinstance(policy, InputPolicy)
        or not isinstance(policy.extensions, frozenset)
        or type(policy.min_files) is not int
        or type(policy.max_files) is not int
        or policy != InputPolicy.from_legacy(tool)
    ):
        raise RegistryError(f"{spec.id} 的 input_policy 与旧协议不符")


class ToolRegistry:
    """先注册再一次性发布。冻结失败时不可查询半成品，成功后仅读。"""

    def __init__(self, specs: Iterable[GroupSpec | ToolSpec] = ()) -> None:
        self._pending: list[GroupSpec | ToolSpec] = []
        self._groups: Mapping[str, GroupSpec] = MappingProxyType({})
        self._tools: Mapping[str, ToolSpec] | None = None
        for spec in specs:
            self.register(spec)

    def register(self, spec: GroupSpec | ToolSpec) -> None:
        if self._tools is not None:
            raise RuntimeError("注册表已冻结")
        if not isinstance(spec, (GroupSpec, ToolSpec)):
            raise TypeError("只能注册 GroupSpec 或 ToolSpec")
        self._pending.append(spec)

    def freeze(self) -> "ToolRegistry":
        if self._tools is not None:
            return self

        groups: dict[str, GroupSpec] = {}
        tools: dict[str, ToolSpec] = {}
        orders: set[tuple[str, int]] = set()
        for spec in self._pending:
            _validate_common(spec)
            if spec.id in groups or spec.id in tools:
                raise RegistryError(f"重复 ID {spec.id}")
            if isinstance(spec, GroupSpec):
                groups[spec.id] = spec
                scope = ""
            else:
                if not isinstance(spec.group_id, str) or not spec.group_id:
                    raise RegistryError(f"{spec.id} 缺少 group_id")
                tools[spec.id] = spec
                scope = spec.group_id
            if (scope, spec.order) in orders:
                raise RegistryError(f"{spec.id} 的 order 与同级条目冲突")
            orders.add((scope, spec.order))

        legacy: set[Tool] = set()
        active_groups: set[str] = set()
        for tool in tools.values():
            if tool.group_id not in groups:
                raise RegistryError(f"{tool.id} 引用了不存在的分组 {tool.group_id}")
            if isinstance(tool.legacy_tool, Tool) and tool.legacy_tool in legacy:
                raise RegistryError(f"重复旧工具映射 {tool.legacy_tool.name}")
            _validate_tool(tool)
            if tool.legacy_tool is not None:
                legacy.add(tool.legacy_tool)
            if tool.availability is Availability.AVAILABLE:
                active_groups.add(tool.group_id)

        missing = [tool.name for tool in Tool if tool not in legacy]
        if missing:
            raise RegistryError("缺少旧工具映射 " + ", ".join(missing))
        for group in groups.values():
            if (group.id in active_groups) != (group.availability is Availability.AVAILABLE):
                raise RegistryError(f"{group.id} 的分组状态与可用工具不符")

        self._groups = MappingProxyType(
            dict(sorted(groups.items(), key=lambda pair: pair[1].order))
        )
        self._tools = MappingProxyType(dict(sorted(tools.items(), key=lambda pair: pair[1].order)))
        self._pending.clear()
        return self

    def _published(self) -> Mapping[str, ToolSpec]:
        if self._tools is None:
            raise RuntimeError("请先冻结注册表")
        return self._tools

    def groups(self) -> Sequence[GroupSpec]:
        self._published()
        return tuple(self._groups.values())

    def tools_for(self, group_id: str, *, include_unavailable: bool = False) -> Sequence[ToolSpec]:
        tools = self._published()
        if group_id not in self._groups:
            raise KeyError(group_id)
        return tuple(
            spec
            for spec in tools.values()
            if spec.group_id == group_id
            and (include_unavailable or spec.availability is Availability.AVAILABLE)
        )

    def resolve(self, tool_id: str) -> ToolSpec:
        """按稳定 ID 查找可执行工具。未交付条目只允许通过目录查询展示。"""
        spec = self._published()[tool_id]
        if spec.availability is not Availability.AVAILABLE:
            raise RegistryError(f"{tool_id} 当前不可用")
        return spec

    def for_desktop(self, worker_tools: Sequence[str]) -> "ToolRegistry":
        """按当前进程能力生成冻结的桌面目录，基础目录仍用于旧协议和设置校验。"""
        tools = self._published()
        if (
            not isinstance(worker_tools, Sequence)
            or isinstance(worker_tools, (str, bytes))
            or any(not isinstance(key, str) or not _ID.fullmatch(key) for key in worker_tools)
            or len(set(worker_tools)) != len(worker_tools)
        ):
            raise RegistryError("工作进程能力清单无效")
        enabled: dict[str, ToolSpec] = {}
        for key, binding in _DESKTOP.items():
            spec = tools.get(key)
            if spec is None:
                continue
            if spec.availability is Availability.AVAILABLE:
                if key not in worker_tools:
                    raise RegistryError(f"工作进程未声明{spec.title}能力")
                continue
            if (
                key not in worker_tools
                or spec.group_id != key.partition(".")[0]
                or self._groups[spec.group_id].availability is Availability.DISABLED
                or spec.availability is not Availability.PLANNED
                or spec.privacy_policy is not PrivacyPolicy.LOCAL_ONLY
            ):
                continue
            enabled[key] = replace(
                spec,
                availability=Availability.AVAILABLE,
                workspace_key=binding.workspace,
                handler_key=binding.handler,
                icon_key=binding.icon,
                action_label=binding.action,
                input_policy=_policy(key),
                supports_batch=key == PIPELINE,
                accepts_encrypted=binding.accepts_encrypted,
            )
        if not enabled:
            return self
        groups = {spec.group_id for spec in enabled.values()}
        result = ToolRegistry(
            replace(item, availability=Availability.AVAILABLE) if item.id in groups else item
            for item in self._groups.values()
        )
        for spec in tools.values():
            result.register(enabled.get(spec.id, spec))
        return result.freeze()


def _legacy(tool: Tool, order: int, description: str, action: str) -> ToolSpec:
    tool_id, handler = _BINDINGS[tool]
    return ToolSpec(
        id=tool_id,
        group_id=tool_id.partition(".")[0],
        order=order,
        title=tool.value,
        description=description,
        action_label=action,
        availability=Availability.AVAILABLE,
        privacy_policy=PrivacyPolicy.LOCAL_ONLY,
        icon_key=tool.name.lower(),
        workspace_key="legacy",
        handler_key=handler,
        input_policy=InputPolicy.from_legacy(tool),
        legacy_tool=tool,
    )


def build_default_registry() -> ToolRegistry:
    registry = ToolRegistry(
        [
            GroupSpec("edit", "阅读与编辑", 10, availability=Availability.PLANNED),
            GroupSpec("convert", "转换与优化", 20),
            GroupSpec("security", "安全与证件", 30),
            GroupSpec("documents", "文档与批处理", 40, default_expanded=True),
            GroupSpec("ai", "AI 智能助手", 50, availability=Availability.DISABLED),
            _legacy(Tool.RENDER, 10, "将每个选中页面分别导出为 PNG 或 JPG 图片。", "导出图片"),
            _legacy(Tool.COMPOSE, 20, "每张图片占一页，按列表顺序生成一份 PDF。", "生成 PDF"),
            _legacy(Tool.STAMP, 10, "在页面中央添加半透明文字，保留原有正文。", "添加水印"),
            _legacy(
                Tool.UNSTAMP,
                20,
                "移除叠页水印、带标记的水印和水印批注。扫描图片中的水印无法分离。",
                "去除水印",
            ),
            _legacy(Tool.MERGE, 10, "按列表顺序，将多份 PDF 合并为一个文档。", "开始合并"),
            _legacy(
                Tool.SPLIT, 20, "按固定页数或自定义页码，将一份 PDF 拆成多个文档。", "开始拆分"
            ),
            _legacy(Tool.TEXT, 30, "将可选文字按页保存为 TXT。扫描件需要先做 OCR。", "提取文字"),
        ]
    )
    for group_id, order, key, title, description in (
        ("edit", 10, "reader", "阅读与批注", "阅读文档、标注重点并保存批注。"),
        ("edit", 20, "pages", "页面管理", "重排、旋转和裁剪页面。"),
        ("edit", 30, "signature", "电子签名", "在页面上放置可见签名。"),
        ("convert", 30, "office", "Office / Markdown 互转", "在 PDF 和办公文档之间转换。"),
        ("convert", 40, "ocr", "扫描件 OCR", "识别扫描页中的文字。"),
        ("convert", 50, "scan", "扫描件增强", "去阴影、纠偏和拆分双页。"),
        ("convert", 60, "compress", "体积压缩", "减小 PDF 文件体积。"),
        ("convert", 70, "print", "打印拼版", "将多个页面排在同一张纸上。"),
        ("security", 30, "password", "加密 / 解密", "设置密码或凭密码解密文档。"),
        ("security", 40, "redact", "真脱敏", "清除选定区域内容及隐藏信息。"),
        ("security", 50, "identity", "证件 A4 拼版", "将证件正反面按实际尺寸排版。"),
        ("documents", 40, "diff", "双层文档比对", "比较文字与页面视觉差异。"),
        ("documents", 50, "pipeline", "批处理流水线", "按指定顺序执行一组文档操作。"),
        ("ai", 10, "qa", "问答与摘要", "根据原文回答并高亮出处。"),
        ("ai", 20, "translate", "双语对照翻译", "按原版面生成双语对照页。"),
        ("ai", 30, "extract", "结构化信息抽取", "提取字段并导出 Excel 或 CSV。"),
        ("ai", 40, "plan", "自然语言指令", "生成操作计划，等待用户确认。"),
    ):
        ai = group_id == "ai"
        registry.register(
            ToolSpec(
                id=f"{group_id}.{key}",
                group_id=group_id,
                order=order,
                title=title,
                description=description,
                availability=Availability.DISABLED if ai else Availability.PLANNED,
                privacy_policy=PrivacyPolicy.AI_OPTIONAL if ai else PrivacyPolicy.LOCAL_ONLY,
            )
        )
    return registry.freeze()


DEFAULT_REGISTRY = build_default_registry()
