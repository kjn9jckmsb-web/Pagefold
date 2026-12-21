"""一次请求只发布一个完整结果目录。"""

import shutil
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from . import documents, images
from .model import Job, Limits, Report, Source, Tool, UserError, page_groups, source_dict
from .source_streams import CHUNK_BYTES, ByteProgress, plan_sources
from .sources import InputSnapshot, Output, load_sources, open_sources
from .task_storage import TaskStorage


def inspect_source(source: InputSnapshot, tool: Tool, limits: Limits, remaining: int) -> Source:
    is_image = tool == Tool.COMPOSE
    count = 1
    if not is_image:
        with documents.open_pdf(source, tool, remaining) as reader:
            count = len(reader.pages)
    if count > remaining:
        raise UserError("文件的总页数超过上限。")
    preview = images.thumbnail(source, limits, is_image, detailed=not tool.multiple)
    return Source(str(source.path), source.size, count, source.digest, preview)


def _byte_progress(report: Report, start: int, stop: int, action: str) -> ByteProgress:
    def update(done: int, total: int) -> None:
        # worker 在每次回调时检查取消，只向界面发送变化的百分比。
        percent = start + (stop - start) * done // total
        report(percent, f"{action}  {done / 1024**2:.1f} / {total / 1024**2:.1f} MiB")

    return update


@contextmanager
def _inputs(
    job: Job, limits: Limits, storage: TaskStorage | None, report: Report
) -> Iterator[Sequence[InputSnapshot]]:
    progress = _byte_progress(report, 5, 19, "正在核对源文件")
    with ExitStack() as stack:
        if storage is not None:
            work = storage.work
        else:
            # 保留旧入口的小文件内存路径，二次校验限额防止两次检查之间文件变大。
            entries = plan_sources(job, limits)
            if sum(entry.info.st_size for entry in entries) <= CHUNK_BYTES:
                small = replace(limits, max_bytes=min(limits.max_bytes, CHUNK_BYTES))
                yield list(load_sources(job, small, progress=progress))
                return
            # 无父进程登记的直接调用仍需独立工作区，禁止将输入放进发布目录。
            work = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix="pagefold-"))
            ).resolve(strict=True)
        with open_sources(job, limits, work=work, progress=progress) as snapshots:
            yield snapshots


@contextmanager
def _transaction(
    job: Job, limits: Limits, report: Report, storage: TaskStorage | None
) -> Iterator[tuple[Output, Path]]:
    if storage is not None:
        with storage.staging(job) as (stage, final):
            output = Output(stage, limits.output_bytes)
            yield output, final
            storage.commit(output.count, report)
        return
    parent, tool = job.destination, job.tool
    if parent is None or not parent.is_dir():
        raise UserError("输出目录不存在，请重新选择。")
    stage = Path(tempfile.mkdtemp(prefix=".pagefold-", suffix=".tmp", dir=parent))
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    final = parent / f"{tool.value}_{stamp}_{stage.stem[-8:]}"
    try:
        output = Output(stage, limits.output_bytes)
        yield output, final
        report(98, "正在保存结果")
        if not output.count or final.exists():
            raise UserError("生成的文件为空或目标目录冲突，请重试。")
        stage.rename(final)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _process(
    job: Job, sources: Sequence[InputSnapshot], limits: Limits, output: Output, report: Report
) -> str:
    opts = job.options
    if job.tool == Tool.COMPOSE:
        if len(sources) > limits.pages:
            raise UserError("图片总数超过允许页数。")
        images.compose(sources, opts, limits, output, report)
        return ""
    with ExitStack() as stack:
        remaining = limits.pages
        readers = []
        for index, source in enumerate(sources):
            report(20 + 4 * index // len(sources), "正在打开 PDF")
            reader = stack.enter_context(documents.open_pdf(source, job.tool, remaining))
            remaining -= len(reader.pages)
            readers.append(reader)
        report(24, "正在核对页数")
        if job.tool == Tool.MERGE:
            documents.merge(readers, output, report)
            return ""
        reader = readers[0]
        groups = page_groups(opts.pages, len(reader.pages), opts.every)
        pages = [page for group in groups for page in group]
        match job.tool:
            case Tool.SPLIT:
                documents.split(reader, groups, output, report)
            case Tool.TEXT:
                return documents.extract(reader, pages, output, report)
            case Tool.STAMP:
                documents.stamp(reader, pages, opts, output, report)
            case Tool.UNSTAMP:
                return documents.unstamp(reader, pages, opts, output, report)
            case Tool.RENDER:
                images.render(sources[0], pages, opts, limits, output, report)
            case _:
                raise UserError("不支持此操作。")
    return ""


def execute(
    job: Job, limits: Limits, report: Report, *, storage: TaskStorage | None = None
) -> dict[str, object]:
    if job.destination is None:
        items = []
        remaining = limits.pages
        progress = _byte_progress(report, 2, 45, "正在读取源文件")
        with open_sources(job, limits, progress=progress) as sources:
            for index, snapshot in enumerate(sources, 1):
                report(45 + 50 * (index - 1) // len(sources), "正在生成预览")
                info = inspect_source(snapshot, job.tool, limits, remaining)
                remaining -= info.pages
                items.append(source_dict(info))
                report(45 + 50 * index // len(sources), f"已检查 {index} / {len(sources)} 个文件")
        return {"type": "inspected", "sources": items}

    report(5, "正在核对源文件")
    if storage is None:
        storage = TaskStorage.from_environment()
    # 先创建已登记的工作目录。反向退出时先关源快照，提交点之前不再持有输入句柄。
    with (
        _transaction(job, limits, report, storage) as (output, final),
        _inputs(job, limits, storage, report) as snapshots,
    ):
        report(20, "正在准备文档")
        note = _process(job, snapshots, limits, output, report)
        result: dict[str, object] = {
            "type": "done",
            "directory": str(final),
            "count": output.count,
            "note": note,
        }
        if output.preview_target is not None:
            path, number = output.preview_target
            report(94, "正在核对去水印结果")
            result["comparison"] = {
                "page": number + 1,
                "before": images.pdf_preview(snapshots[0], number),
                "after": images.pdf_preview(str(path), number),
            }
        report(96, "正在核对输出")
    return result
