"""按工具隔离文件、参数草稿和结果。执行快照与旧版工作进程协议相互独立。"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .model import Job, Limits, Source, Tool, UserError, local_path, page_groups
from .registry import RegistryError, ToolRegistry, ToolSpec

type Comparison = tuple[int, str, str]


def _preview_data(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 3_000_000
        or not value.isascii()
        or not value.startswith("iVBOR")
    ):
        raise ValueError("对比图片无效")
    return value


@dataclass(frozen=True, slots=True)
class ParameterDraft:
    """保留暂时无效的输入和切换模式时隐藏的值，只在执行时校验。"""

    pages: str = ""
    custom_split: bool = False
    interval: int = 1
    watermark: str = "内部资料"
    angle: int = 30
    opacity: int = 25
    manual_removal: bool = False
    target: str = ""
    image_format: str = "PNG"
    dpi: int = 150
    paper: str = "A4"

    def values(self, tool: Tool) -> dict[str, object]:
        if tool is Tool.MERGE:
            return {}
        if tool is Tool.COMPOSE:
            return {"paper": self.paper}
        if tool is Tool.SPLIT and not self.custom_split:
            return {"every": self.interval}
        options: dict[str, object] = {"pages": self.pages}
        if tool is Tool.RENDER:
            options.update(format=self.image_format, dpi=self.dpi)
        elif tool is Tool.STAMP:
            options.update(text=self.watermark, angle=self.angle, opacity=self.opacity)
        elif tool is Tool.UNSTAMP and self.manual_removal:
            options["text"] = self.target
        return options


@dataclass(frozen=True, slots=True)
class WorkspaceRequest:
    tool_id: str
    revision: int
    tool: Tool
    paths: Sequence[str]
    digests: Sequence[str]
    destination: Path | None
    draft: ParameterDraft

    def payload(self) -> dict[str, object]:
        """只输出 v1 的五个字段。工具 ID 和草稿版本仅供本地路由使用。"""
        return {
            "tool": self.tool.value,
            "paths": list(self.paths),
            "digests": list(self.digests),
            "destination": str(self.destination) if self.destination is not None else None,
            "options": self.draft.values(self.tool) if self.destination is not None else {},
        }


@dataclass(frozen=True, slots=True)
class WorkspaceResult:
    directory: Path
    message: str
    comparison: Comparison | None

    @classmethod
    def parse(
        cls, request: WorkspaceRequest, event: dict[str, object], pages: int
    ) -> "WorkspaceResult":
        raw, count, note = event.get("directory"), event.get("count"), event.get("note")
        if (
            event.get("type") != "done"
            or type(count) is not int
            or count < 1
            or not isinstance(note, str)
        ):
            raise ValueError("执行结果无效")
        directory = local_path(raw)
        if directory.parent != request.destination or directory == request.destination:
            raise ValueError("结果目录与任务快照不符")
        comparison = None
        pair = event.get("comparison")
        if pair is not None:
            if request.tool is not Tool.UNSTAMP or not isinstance(pair, dict):
                raise ValueError("工具不接受对比预览")
            number, before, after = pair.get("page"), pair.get("before"), pair.get("after")
            if type(number) is not int or not 1 <= number <= pages:
                raise ValueError("对比页码无效")
            comparison = number, _preview_data(before), _preview_data(after)
        return cls(directory, f"已生成 {count} 个文件。{note}", comparison)


class WorkspaceState:
    """一个工具的会话状态。仅修改影响输出的内容时使已有结果失效。"""

    def __init__(self, spec: ToolSpec) -> None:
        if (
            spec.workspace_key != "legacy"
            or spec.legacy_tool is None
            or spec.input_policy is None
            or spec.action_label is None
        ):
            raise RegistryError(f"{spec.id} 缺少可用的文件工作区绑定")
        self.spec = spec
        self.workspace_key = spec.workspace_key
        self.tool = spec.legacy_tool
        self.policy = spec.input_policy
        self.action_label = spec.action_label
        self.revision = 0
        self.sources: Sequence[Source] = ()
        self.draft = ParameterDraft()
        self.destination: Path | None = None
        self._default_directory: Path | None = None
        self._pending: dict[str, WorkspaceRequest] = {}
        self.last_error = ""
        self.selection = -1
        self.last_result: WorkspaceResult | None = None
        self.show_original = False

    @property
    def output_parent(self) -> Path | None:
        return (
            self.destination
            or self._default_directory
            or (Path(self.sources[0].path).parent if self.sources else None)
        )

    @property
    def inspecting(self) -> bool:
        return any(request.destination is None for request in self._pending.values())

    def matches(self, request: WorkspaceRequest) -> bool:
        return (
            request.tool_id == self.spec.id
            and request.tool is self.tool
            and request.revision == self.revision
        )

    def track(self, task_id: str, request: WorkspaceRequest) -> None:
        if not self.matches(request) or task_id in self._pending or self.inspecting:
            raise UserError("任务与当前工作区不匹配。")
        self._pending[task_id] = request
        self.last_error = ""

    def request_for(self, task_id: str) -> WorkspaceRequest:
        return self._pending[task_id]

    def retire(self, task_id: str) -> None:
        del self._pending[task_id]

    def set_default_directory(self, directory: Path | None) -> None:
        # 预检不使用输出路径，等文件清单回写后再应用新默认值。
        if self.inspecting:
            return
        previous = self.output_parent
        self._default_directory = directory
        if self.output_parent != previous:
            self._invalidate()

    def _invalidate(self) -> None:
        self.revision += 1
        self.last_error = ""
        self.last_result = None
        self.show_original = False

    def set_draft(self, draft: ParameterDraft) -> None:
        if self.draft != draft:
            self.draft = draft
            self._invalidate()

    def set_destination(self, destination: Path | None) -> None:
        if self.destination != destination:
            self.destination = destination
            self._invalidate()

    def clear(self) -> None:
        self.sources = ()
        self.selection = -1
        self._invalidate()

    def change(self, index: int, step: int) -> None:
        if step not in (-1, 0, 1) or not (
            0 <= index < len(self.sources) and 0 <= index + step < len(self.sources)
        ):
            raise UserError("文件顺序已变化，请重新选择。")
        items = list(self.sources)
        source = items.pop(index)
        if step:
            items.insert(index + step, source)
        self.sources = tuple(items)
        self.selection = min(index + step, len(items) - 1)
        self._invalidate()

    def inspect(self, paths: Sequence[str]) -> WorkspaceRequest:
        retained = self.sources if self.policy.multiple else ()
        if len(retained) + len(paths) > self.policy.max_files:
            raise UserError(f"一次最多添加 {self.policy.max_files} 个文件。")
        request = WorkspaceRequest(
            self.spec.id, self.revision, self.tool, tuple(paths), (), None, self.draft
        )
        job = Job.parse(request.payload())
        if {Path(s.path) for s in retained}.intersection(job.paths):
            raise UserError("包含已添加的文件，请勿重复选择。")
        return request

    def snapshot(self) -> WorkspaceRequest:
        if len(self.sources) < self.policy.min_files:
            raise UserError(f"请至少选择 {self.policy.min_files} 个文件。")
        request = WorkspaceRequest(
            self.spec.id,
            self.revision,
            self.tool,
            tuple(s.path for s in self.sources),
            tuple(s.digest for s in self.sources),
            self.output_parent,
            self.draft,
        )
        options = Job.parse(request.payload()).options
        if options.pages:
            page_groups(options.pages, self.sources[0].pages)
        return request

    def present_result(
        self, request: WorkspaceRequest, event: dict[str, object], limits: Limits
    ) -> None:
        if not self.matches(request):
            raise UserError("任务对应的工作区已变化，已保留当前选择。")
        if request.destination is not None:
            self.last_result = WorkspaceResult.parse(request, event, self.sources[0].pages)
            self.last_error = ""
            self.show_original = False
            return
        rows = event.get("sources")
        if (
            event.get("type") != "inspected"
            or not isinstance(rows, list)
            or len(rows) != len(request.paths)
        ):
            raise ValueError("预检结果无效")
        added = tuple(Source.parse(raw) for raw in rows)
        if any(Path(s.path) != Path(p) for s, p in zip(added, request.paths, strict=True)):
            raise ValueError("预检文件与任务快照不符")
        items = (*self.sources, *added) if self.policy.multiple else added
        if (
            sum(s.size for s in items) > limits.max_bytes
            or sum(s.pages for s in items) > limits.pages
        ):
            raise UserError("文件总大小或总页数超出限制，请减少本次添加的文件。")
        # 整批校验完再提交，避免坏文件破坏上一份有效选择。
        self.sources = items
        self.selection = len(items) - 1
        self._invalidate()


class WorkspaceFactory:
    """只接受注册表中可执行的工具。文件视图共享，状态按稳定 ID 延迟创建。"""

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry
        self._default_directory: Path | None = None
        self._states: dict[str, WorkspaceState] = {}
        self._ids = {
            spec.legacy_tool: spec.id
            for group in registry.groups()
            for spec in registry.tools_for(group.id)
            if spec.legacy_tool is not None
        }

    def id_for(self, tool: Tool) -> str:
        return self._ids[tool]

    def set_default_directory(self, directory: Path | None) -> None:
        self._default_directory = directory
        for state in self._states.values():
            state.set_default_directory(directory)

    def build(self, tool_id: str) -> WorkspaceState:
        if tool_id not in self._states:
            self._states[tool_id] = WorkspaceState(self._registry.resolve(tool_id))
            self._states[tool_id].set_default_directory(self._default_directory)
        return self._states[tool_id]
