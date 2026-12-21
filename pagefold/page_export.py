"""页面管理的工作进程实现。只在调用方的暂存区写入副本，不负责发布。"""

import io
import math
import os
from collections.abc import Buffer
from contextlib import closing
from pathlib import Path

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, RectangleObject

from .documents import open_pdf
from .model import Limits, Report, Tool, UserError
from .page_editor import Box, PageId, PagePlan, PageState
from .source_streams import CHUNK_BYTES
from .sources import InputSnapshot, Output

RESULT_NAME = "页面管理.pdf"


def _box(rect: RectangleObject) -> Box:
    return Box(rect.left, rect.bottom, rect.right, rect.top)


def _page(page: PageObject, key: PageId) -> PageState:
    try:
        rotation = page.rotation
        if not isinstance(rotation, int) or isinstance(rotation, bool):
            raise UserError("PDF 页面旋转角度无效。")
        visible = _box(page.mediabox).intersect(_box(page.cropbox))
        return PageState(key, visible, int(rotation), page.user_unit)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError) as exc:
        raise UserError(f"第 {key.source_index + 1} 页的边界或方向无效。") from exc


def _check_size(source: InputSnapshot, limits: Limits) -> None:
    if not 0 < source.size <= limits.max_bytes:
        raise UserError("源文件为空或超过输入上限。")


def inspect_pages(source: InputSnapshot, limits: Limits, report: Report) -> PagePlan:
    """只读取页面几何信息。缩略图由视口按需申请，编辑历史不持有解析器。"""
    _check_size(source, limits)
    report(20, "正在读取页面信息")
    # 复用拆分工具的静态 PDF 检查，拒绝加密、表单、签名和交互控件。
    with open_pdf(source, Tool.SPLIT, limits.pages) as reader:
        total = len(reader.pages)
        pages = []
        for index, page in enumerate(reader.pages):
            report(20 + 75 * index // total, f"正在检查第 {index + 1} / {total} 页")
            pages.append(_page(page, PageId(source.digest, index)))
        report(95, "已检查全部页面")
        return PagePlan(pages)


def _validate(reader: PdfReader, plan: PagePlan, report: Report) -> None:
    total = len(reader.pages)
    if total != len(plan.pages):
        raise UserError("源文件页数与编辑计划不符。")
    for index, state in enumerate(plan.pages):
        report(20 + 18 * index // total, "正在核对原始页面")
        original = _page(reader.pages[state.page_id.source_index], state.page_id)
        if (original.original_box, original.user_unit) != (state.original_box, state.user_unit):
            raise UserError("编辑计划与原页面几何信息不符，请重新打开文档。")


def _apply(writer: PdfWriter, plan: PagePlan, report: Report) -> list[int]:
    # clone_from 会将页面树展平。只调整已有引用的顺序，保留目录、书签和内部跳转。
    tree = writer.root_object["/Pages"]
    if not isinstance(tree, DictionaryObject):
        raise UserError("无法识别 PDF 页面树。")
    children = tree["/Kids"]
    pages = list(writer.pages)
    total = len(plan.pages)
    if not isinstance(children, ArrayObject) or len(children) != total or len(pages) != total:
        raise UserError("PDF 页面树结构不支持安全重排。")
    ordered = ArrayObject()
    identifiers: list[int] = []
    for index, state in enumerate(plan.pages):
        report(40 + 40 * index // total, f"正在整理第 {index + 1} / {total} 页")
        source_index = state.page_id.source_index
        page = pages[source_index]
        ref = page.indirect_reference
        if ref is None or ref != children[source_index]:
            raise UserError("PDF 页面引用异常，无法重排。")
        page.rotation = state.rotation
        if state.crop is not None:
            box = state.crop
            page.cropbox = RectangleObject((box.left, box.bottom, box.right, box.top))
        ordered.append(ref)
        identifiers.append(ref.idnum)
    if len(set(identifiers)) != total:
        raise UserError("文档重复引用同一页面，无法独立编辑。")
    tree[NameObject("/Kids")] = ordered
    return identifiers


class _OutputFile(io.FileIO):
    """限制实际写入的字节数，在大对象落盘期间也能响应取消。"""

    def __init__(self, target: Path, budget: int, report: Report) -> None:
        super().__init__(target, "xb")
        self._remaining = budget
        self._report = report
        self._since_check = 0

    def write(self, data: Buffer, /) -> int:
        block = memoryview(data).cast("B")
        if len(block) > self._remaining:
            raise UserError("生成的 PDF 超过输出上限。")
        written = 0
        while written < len(block):
            count = super().write(block[written : written + CHUNK_BYTES])
            if not count:
                raise OSError("写入 PDF 副本不完整。")
            written += count
            self._remaining -= count
            self._since_check += count
            if self._since_check >= CHUNK_BYTES:
                self._report(85, "正在写入 PDF 副本")
                self._since_check = 0
        return written


def _verify(target: Path, plan: PagePlan, identifiers: list[int], report: Report) -> None:
    with target.open("rb") as stream, PdfReader(stream) as reader:
        if len(reader.pages) != len(plan.pages):
            raise UserError("导出页数校验失败。")
        for index, state in enumerate(plan.pages):
            report(90 + 5 * index // len(plan.pages), "正在核对页序与裁剪范围")
            page = reader.pages[index]
            actual = _page(page, state.page_id)
            a, b = actual.visible, state.visible
            if (
                page.indirect_reference is None
                or page.indirect_reference.idnum != identifiers[index]
                or actual.rotation != state.rotation
                or not math.isclose(actual.user_unit, state.user_unit, rel_tol=1e-7)
                or any(
                    not math.isclose(x, y, rel_tol=1e-7, abs_tol=1e-6)
                    for x, y in (
                        (a.left, b.left),
                        (a.bottom, b.bottom),
                        (a.right, b.right),
                        (a.top, b.top),
                    )
                )
            ):
                raise UserError(f"第 {index + 1} 页导出校验失败。")


def export_pages(
    source: InputSnapshot, plan: PagePlan, limits: Limits, output: Output, report: Report
) -> str:
    """只接受已核验摘要的快照。裁剪仅改变 CropBox，框外文字和图像仍可恢复。"""
    _check_size(source, limits)
    if plan.digest != source.digest or len(plan.pages) > limits.pages:
        raise UserError("编辑计划来源不符或页数超限。")
    target = output.folder / RESULT_NAME
    created: os.stat_result | None = None
    verified = False
    try:
        report(20, "正在核对编辑计划")
        with open_pdf(source, Tool.SPLIT, limits.pages) as reader:
            _validate(reader, plan, report)
            report(39, "正在复制文档结构")
            # pypdf 6.21 的 PdfWriter.__enter__ 会重建空文档，必须保留已克隆的对象。
            with closing(PdfWriter(clone_from=reader)) as writer:
                identifiers = _apply(writer, plan, report)
                report(85, "正在写入 PDF 副本")
                budget = min(output.budget, limits.output_bytes)
                with _OutputFile(target, budget, report) as raw:
                    created = os.fstat(raw.fileno())
                    with io.BufferedWriter(raw) as stream:
                        writer.write(stream)
        sealed = target.lstat()
        if not os.path.samestat(created, sealed) or sealed.st_nlink != 1:
            raise UserError("暂存文件已被替换，无法核对副本。")
        _verify(target, plan, identifiers, report)
        report(95, "正在检查 PDF 副本")
        current = target.lstat()
        if (
            not os.path.samestat(sealed, current)
            or current.st_nlink != 1
            or current.st_size != sealed.st_size
            or current.st_mtime_ns != sealed.st_mtime_ns
        ):
            raise UserError("核对期间副本发生变化，已停止导出。")
        output.verify(target, len(plan.pages))
        verified = True
    except PyPdfError as exc:
        raise UserError("页面编辑失败，请检查 PDF 结构是否完整。") from exc
    finally:
        # 只回收本次独占创建的文件，绝不删除同名文件或被替换的目标。
        if (
            created is not None
            and not verified
            and target.exists()
            and os.path.samestat(created, target.lstat())
        ):
            target.unlink()
    return "裁剪仅改变可视范围，框外内容仍可恢复。" if any(p.crop for p in plan.pages) else ""
