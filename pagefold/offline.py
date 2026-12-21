"""离线工具的请求快照和工作进程入口。能力查询不加载图形界面或 PDF 引擎。"""

import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import MappingProxyType

from .imposition import Layout
from .marks import Mark, validate
from .model import IMAGE_EXTENSIONS, Job, Limits, Options, Report, Tool, UserError, local_path
from .office_plan import (
    DIFF,
    OCR,
    OFFICE,
    PIPELINE,
    PRINT,
    PRO_TOOLS,
    SCAN,
    Plan,
    parse_plan,
    policy,
)
from .page_editor import Box, PageId, PageState
from .source_streams import FileSnapshot, open_sources
from .task_storage import OfflineRegistration, OutputKind, TaskStorage

IDENTITY = "security.identity"
COMPRESS = "convert.compress"
REDACT = "security.redact"
READER = "edit.reader"
SIGNATURE = "edit.signature"
OFFLINE = MappingProxyType(
    {
        IDENTITY: OutputKind.IDENTITY,
        COMPRESS: OutputKind.COMPRESS,
        REDACT: OutputKind.REDACT,
        READER: OutputKind.READER,
        SIGNATURE: OutputKind.SIGNATURE,
        OCR: OutputKind.OCR,
        SCAN: OutputKind.SCAN,
        PRINT: OutputKind.PRINT,
        OFFICE: OutputKind.OFFICE,
        DIFF: OutputKind.DIFF,
        PIPELINE: OutputKind.PIPELINE,
    }
)
EDITORS = MappingProxyType({REDACT: "redact", READER: "note", SIGNATURE: "ink"})


@dataclass(frozen=True, slots=True, repr=False)
class OfflineRequest:
    tool_id: str
    paths: Sequence[Path]
    revision: int
    index: int = 0
    digests: Sequence[str] = ()
    destination: Path | None = None
    layout: Layout = Layout()
    downsample: bool = False
    marks: Sequence[Mark] = ()
    plan: Plan | None = None

    def __post_init__(self) -> None:
        for name in ("paths", "digests", "marks"):
            object.__setattr__(self, name, tuple(getattr(self, name)))

    def body(self) -> dict[str, object]:
        return {
            **({"plan": self.plan.body()} if self.plan else {}),
            "paths": [str(p) for p in self.paths],
            "revision": self.revision,
            "index": self.index,
            "digests": list(self.digests),
            "destination": str(self.destination) if self.destination else None,
            "layout": asdict(self.layout),
            "downsample": self.downsample,
            "marks": [asdict(m) for m in self.marks],
        }


def _digests(value: object, count: int) -> Sequence[str]:
    if (
        not isinstance(value, list)
        or len(value) != count
        or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v) for v in value)
    ):
        raise UserError("文件摘要无效，请重新打开。")
    return tuple(value)


def _mark(raw: object) -> Mark:
    if (
        not isinstance(raw, dict)
        or raw.keys() != {"box", "page", "text", "ink"}
        or not isinstance(raw["box"], dict)
    ):
        raise UserError("标记数据无效。")
    return Mark(raw["page"], Box(**raw["box"]), raw["text"], raw["ink"])


def prepare(tool: str, body: Mapping[str, object], limits: Limits) -> "OfflineOperation":
    plan = None
    extensions, minimum, maximum = policy(tool)
    if tool in PRO_TOOLS:
        payload = dict(body)
        plan = parse_plan(payload.pop("plan", None))
        body = payload
    elif tool == IDENTITY:
        extensions, maximum = frozenset(IMAGE_EXTENSIONS), 2
    if tool not in OFFLINE or body.keys() != {
        "paths",
        "revision",
        "index",
        "digests",
        "destination",
        "layout",
        "downsample",
        "marks",
    }:
        raise UserError("离线任务参数不完整。")
    raw, rev, index = body["paths"], body["revision"], body["index"]
    lossy, layout, marks = body["downsample"], body["layout"], body["marks"]
    if (
        type(rev) is not int
        or not 0 <= rev < 2**63
        or type(index) is not int
        or not 0 <= index < limits.pages
        or not isinstance(raw, list)
        or not minimum <= len(raw) <= maximum
        or type(lossy) is not bool
        or (lossy and tool != COMPRESS)
        or not isinstance(layout, dict)
        or layout.keys() != asdict(Layout()).keys()
        or not isinstance(marks, list)
        or len(marks) > 200
    ):
        raise UserError("文件数量、版本或操作选项无效。")
    paths = tuple(local_path(p) for p in raw)
    if len(set(paths)) != len(paths) or any(p.suffix.lower() not in extensions for p in paths):
        raise UserError("请选择格式正确且不重复的本机文件。")
    dest = None if body["destination"] is None else local_path(body["destination"])
    digests = _digests(body["digests"], len(paths) if dest or index or body["digests"] else 0)
    if dest in paths or (tool == IDENTITY and index) or (not dest and (marks or lossy)):
        raise UserError("预览参数或保存位置无效。")
    try:
        settings = Layout(**layout)
        edits = tuple(_mark(m) for m in marks)
    except (TypeError, OverflowError) as exc:
        raise UserError("布局或标记坐标无效。") from exc
    if tool == IDENTITY:
        settings.slots(len(paths))
    elif settings != Layout():
        raise UserError("此工具不使用证件布局。")
    if dest and tool in EDITORS:
        validate(edits, limits.pages, EDITORS[tool])
    elif edits:
        raise UserError("此操作不能带入标记。")
    if plan:
        plan.validate(tool, paths, dest is not None)
    request = OfflineRequest(tool, paths, rev, index, digests, dest, settings, lossy, edits, plan)
    registration = None
    if dest:
        encoded = json.dumps(
            [tool, request.body(), asdict(limits)], sort_keys=True, allow_nan=False
        ).encode()
        registration = OfflineRegistration(dest, OFFLINE[tool], hashlib.sha256(encoded).hexdigest())
    return OfflineOperation(request, limits, registration)


@dataclass(frozen=True, slots=True)
class Sheet:
    state: PageState
    total: int
    digests: Sequence[str]
    width: int
    height: int
    rgb: bytes = field(repr=False)
    notes: Sequence[str] = field(default=(), repr=False)

    @classmethod
    def parse(cls, req: OfflineRequest, raw: dict[str, object], limits: Limits) -> "Sheet":
        if raw.keys() != {
            "revision",
            "digests",
            "index",
            "total",
            "box",
            "rotation",
            "unit",
            "width",
            "height",
            "rgb",
            "notes",
        }:
            raise UserError("页面回执不完整。")
        hashes = _digests(raw["digests"], len(req.paths))
        notes = raw["notes"]
        if (
            not isinstance(notes, list)
            or len(notes) > 201
            or (notes and req.tool_id != READER)
            or any(not isinstance(s, str) or len(s) > 500 or not s.isprintable() for s in notes)
        ):
            raise UserError("批注预览无效。")
        n, i, w, h = raw["total"], raw["index"], raw["width"], raw["height"]
        box, rotation, unit, data = raw["box"], raw["rotation"], raw["unit"], raw["rgb"]
        if (
            type(i) is not int
            or i != req.index
            or type(n) is not int
            or not i < n <= limits.pages
            or (req.tool_id == IDENTITY and n != 1)
            or (req.digests and hashes != req.digests)
            or not isinstance(box, dict)
            or type(rotation) is not int
            or not isinstance(unit, (int, float))
            or isinstance(unit, bool)
            or type(w) is not int
            or type(h) is not int
            or not (1 <= w <= 1200 and 1 <= h <= 1500 and w * h <= limits.pixels)
            or not isinstance(data, str)
            or len(data) != 4 * w * h
        ):
            raise UserError("页面预览参数无效。")
        try:
            state = PageState(PageId(hashes[0], i), Box(**box), rotation, unit)
            rgb = base64.b64decode(data, validate=True)
        except (TypeError, ValueError, OverflowError) as exc:
            raise UserError("页面数据损坏。") from exc
        if len(rgb) != w * h * 3:
            raise UserError("预览像素数量不符。")
        return cls(state, n, hashes, w, h, rgb, tuple(notes))


@dataclass(frozen=True, slots=True)
class OfflineOperation:
    request: OfflineRequest = field(repr=False)
    limits: Limits
    registration: OfflineRegistration | None

    def __call__(self, report: Report) -> dict[str, object]:
        from .images import _render_document
        from .sources import Output

        req = self.request

        def progress(done: int, total: int) -> None:
            report(3 + 16 * done // total, "正在核对原文件")

        job = Job(
            Tool.COMPOSE if req.tool_id == IDENTITY else Tool.SPLIT,
            list(req.paths),
            list(req.digests) if req.destination else [],
            req.destination,
            Options(),
        )
        if self.registration is None:
            with open_sources(job, self.limits, progress=progress) as files:
                return self._preview(files, report)
        storage = TaskStorage.from_environment()
        if storage is None:
            raise UserError("未登记任务，无法保存。")
        with storage.staging(self.registration) as (stage, final):
            output = Output(stage, self.limits.output_bytes)
            target = stage / (self.registration.tool.value + ".pdf")
            with open_sources(job, self.limits, progress=progress, work=storage.work) as files:
                count = 1
                if req.plan is not None:
                    from .office_worker import write

                    output.count, note = write(
                        req.tool_id,
                        self.registration.tool,
                        req.plan,
                        files,
                        self.limits,
                        stage,
                        report,
                    )
                else:
                    if req.tool_id != IDENTITY:
                        with _render_document(files[0]) as doc:
                            count = len(doc)
                            if not req.index < count <= self.limits.pages:
                                raise UserError("源页码无效。")
                    note = self._write(files, target, report)
                    output.verify(target, count)
            storage.commit(output.count, report)
        return {
            "revision": req.revision,
            "directory": str(final),
            "count": output.count,
            "note": note,
        }

    def _preview(self, files: Sequence[FileSnapshot], report: Report) -> dict[str, object]:
        from .documents import open_pdf
        from .images import _render_document
        from .imposition import compose
        from .page_export import _page
        from .redaction import raster

        req = self.request
        hashes = [f.digest for f in files]
        if req.digests and tuple(hashes) != req.digests:
            raise UserError("原文件已改变，请重新打开。")
        if req.plan is not None:
            from .office_worker import preview

            return preview(
                req.tool_id, req.plan, files, req.index, req.revision, self.limits, report
            )
        src: bytes | FileSnapshot = files[0]
        key = PageId(hashes[0], req.index)
        notes: list[str] = []
        if req.tool_id == IDENTITY:
            src = compose(files, req.layout, self.limits, report)
            count = 1
        else:
            with open_pdf(files[0], Tool.SPLIT, self.limits.pages) as reader:
                count = len(reader.pages)
                if req.index >= count:
                    raise UserError("页码超出范围。")
                state = _page(reader.pages[req.index], key)
                if req.tool_id == READER:
                    for ref in reader.pages[req.index].annotations or []:
                        obj = ref.get_object()
                        if obj.get("/Subtype") not in (
                            "/Text",
                            "/Highlight",
                            "/FreeText",
                            "/Underline",
                            "/StrikeOut",
                        ):
                            continue
                        if len(notes) == 200:
                            notes.append("本页仅展示前 200 条批注。")
                            break
                        content = obj.get("/Contents")
                        if isinstance(content, str) and content:
                            notes.append(
                                "".join(c if c.isprintable() else " " for c in content[:500])
                            )
        report(76, "正在生成本机预览")
        with _render_document(src) as pdf:
            if count != len(pdf):
                raise UserError("无法核对页数。")
            with closing(pdf[req.index]) as page:
                if req.tool_id == IDENTITY:
                    state = PageState(key, Box(*page.get_bbox()))
                width, height = page.get_size()
                if min(width, height) <= 0:
                    raise UserError("无效的页面尺寸。")
                scale = min(
                    1199 / width,
                    1499 / height,
                    (self.limits.pixels * 0.95 / (width * height)) ** 0.5,
                )
                w, h, pixels = raster(page, state, scale, self.limits)
        report(97, "正在传回预览")
        return {
            "revision": req.revision,
            "digests": hashes,
            "index": req.index,
            "total": count,
            "box": asdict(state.visible),
            "rotation": state.rotation,
            "unit": state.user_unit,
            "width": w,
            "height": h,
            "rgb": base64.b64encode(pixels).decode("ascii"),
            "notes": notes,
        }

    def _write(self, files: Sequence[FileSnapshot], target: Path, report: Report) -> str:
        from .annotations import annotate
        from .compression import compress
        from .imposition import impose
        from .redaction import redact

        r = self.request
        if r.tool_id == IDENTITY:
            return impose(files, r.layout, self.limits, target, report)
        if r.tool_id == COMPRESS:
            return compress(files[0], r.downsample, self.limits, target, report)
        if r.tool_id == REDACT:
            return redact(files[0], r.marks, self.limits, target, report)
        if r.tool_id in (READER, SIGNATURE):
            return annotate(files[0], r.marks, r.tool_id == SIGNATURE, self.limits, target, report)
        raise UserError("未知的离线操作。")
