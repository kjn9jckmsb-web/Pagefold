"""工作进程内串行渲染页面预览。禁止从 GUI 线程调用或并行调用 PDFium。"""

import math
from collections.abc import Sequence
from contextlib import closing

import pypdfium2 as pdfium

from .images import _dimensions, _render_document
from .model import Limits, Report, UserError
from .page_editor import Box
from .page_preview import PreviewBatch, PreviewFrame, PreviewKey
from .source_streams import FileSnapshot
from .sources import InputSnapshot, Snapshot


def _verify_box(page: pdfium.PdfPage, expected: Box) -> None:
    # PDFium 用单精度返回边界，pypdf 的页面模型保留双精度。
    bounds = (expected.left, expected.bottom, expected.right, expected.top)
    if not all(
        math.isclose(actual, target, abs_tol=1e-5, rel_tol=1e-7)
        for actual, target in zip(page.get_bbox(), bounds, strict=True)
    ):
        raise UserError("页面可视范围与预览请求不符，请重新打开文档。")


def _render(
    page: pdfium.PdfPage, key: PreviewKey, limits: Limits, report: Report, progress: int
) -> PreviewFrame:
    state = key.page
    _verify_box(page, state.original_box)
    # 只改变本批私有文档的页面字典，与导出时设置绝对 /Rotate 和 /CropBox 一致。
    if state.crop is not None:
        box = state.crop
        page.set_cropbox(box.left, box.bottom, box.right, box.top)
    page.set_rotation(state.rotation)
    _verify_box(page, state.visible)
    width, height = page.get_size()
    scale = key.scale(width, height)
    w, h = math.ceil(width * scale), math.ceil(height * scale)
    _dimensions(w, h, limits.pixels)
    if w > key.size.width or h > key.size.height:
        raise UserError("渲染尺寸超出预览范围。")
    message = f"正在渲染原始第 {state.page_id.source_index + 1} 页"
    report(progress, message)
    with closing(page.render(scale=scale, draw_annots=True, rev_byteorder=True)) as bitmap:
        report(progress, message)
        if (bitmap.mode, bitmap.width, bitmap.height, bitmap.stride) != ("RGB", w, h, 3 * w):
            raise UserError("渲染器返回的像素布局无效。")
        # 复制后立即释放原生位图。视图不会持有 PDFium 的句柄或缓冲区。
        return PreviewFrame(key, w, h, bytes(bitmap.buffer))


def render_previews(
    source: InputSnapshot, batch: PreviewBatch, limits: Limits, report: Report
) -> Sequence[PreviewFrame]:
    """只接受已校验的源快照。文件流关闭且没有读错误后才返回完整批次。"""
    if not isinstance(batch, PreviewBatch) or not isinstance(source, (Snapshot, FileSnapshot)):
        raise UserError("缺少有效的预览请求或文件快照。")
    if not 0 < source.size <= limits.max_bytes or batch.page_count > limits.pages:
        raise UserError("预览文件大小或页数超出上限。")
    if batch.keys[0].page.page_id.digest != source.digest:
        raise UserError("文件摘要与预览请求不一致。")
    report(20, "正在读取预览文档")
    frames: list[PreviewFrame] = []
    total = len(batch.keys)
    with _render_document(source) as document:
        if len(document) != batch.page_count:
            raise UserError("预览文件页数已变化，请重新打开文档。")
        for index, key in enumerate(batch.keys):
            start = 25 + 70 * index // total
            report(start, f"正在读取预览页面 {index + 1} / {total}")
            with closing(document[key.page.page_id.source_index]) as page:
                frames.append(_render(page, key, limits, report, start + 1))
            report(25 + 70 * (index + 1) // total, f"已生成预览 {index + 1} / {total}")
    report(96, "预览已就绪")
    return tuple(frames)
