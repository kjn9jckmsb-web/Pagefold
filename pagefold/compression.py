"""整理 PDF 内容流与资源。只有更小且通过文字和视觉复核的副本才可发布。"""

from contextlib import closing
from pathlib import Path

from PIL import Image, ImageChops, ImageStat
from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import DictionaryObject

from .documents import open_pdf
from .images import _render_document
from .model import Limits, Report, Tool, UserError
from .page_export import _OutputFile
from .sources import InputSnapshot


def _shrink(page: PageObject, seen: set[int], limits: Limits) -> None:
    for item in page.images:
        ref = item.indirect_reference
        image = item.image
        if ref is None or image is None or ref.idnum in seen:
            continue
        seen.add(ref.idnum)
        obj = ref.get_object()
        if not isinstance(obj, DictionaryObject):
            raise UserError("图片对象无效，已停止降采样。")
        if image.width * image.height > limits.pixels:
            raise UserError("嵌入图片超过像素上限，请使用无损整理。")
        if (
            image.mode not in {"RGB", "L"}
            or max(image.size) <= 1600
            or any(k in obj for k in ("/SMask", "/Mask", "/Decode", "/ImageMask"))
        ):
            continue
        with image.copy() as scaled:
            scaled.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            item.replace(scaled, quality=84, optimize=True)


def _compare(source: InputSnapshot, target: Path, downsample: bool, report: Report) -> None:
    with _render_document(source) as before, _render_document(str(target)) as after:
        if len(before) != len(after):
            raise UserError("压缩后页数发生变化。")
        for i in range(len(before)):
            report(91 + 5 * i // len(before), "正在复核页面渲染")
            with closing(before[i]) as a, closing(after[i]) as b:
                if a.get_size() != b.get_size() or a.get_rotation() != b.get_rotation():
                    raise UserError("压缩后页面尺寸或方向变化。")
                scale = 800 / max(a.get_size())
                with (
                    closing(a.render(scale=scale, draw_annots=True)) as ba,
                    closing(b.render(scale=scale, draw_annots=True)) as bb,
                    ba.to_pil() as ia,
                    bb.to_pil() as ib,
                    ImageChops.difference(ia, ib) as diff,
                ):
                    if (not downsample and diff.getbbox() is not None) or max(
                        ImageStat.Stat(diff).rms
                    ) > 18:
                        raise UserError(f"第 {i + 1} 页渲染差异过大，已停止压缩。")


def compress(
    source: InputSnapshot, downsample: bool, limits: Limits, target: Path, report: Report
) -> str:
    if type(downsample) is not bool:
        raise UserError("请明确选择压缩策略。")
    with open_pdf(source, Tool.SPLIT, limits.pages) as original:
        total = len(original.pages)
        report(24, "正在复制文档结构")
        with closing(PdfWriter(clone_from=original)) as writer:
            seen: set[int] = set()
            for i, page in enumerate(writer.pages):
                report(25 + 46 * i // total, f"正在整理第 {i + 1} / {total} 页")
                if downsample:
                    _shrink(page, seen, limits)
                if "/Contents" in page:
                    page.compress_content_streams(level=9)
            report(73, "正在合并重复资源")
            writer.compress_identical_objects()
            report(85, "正在写入压缩副本")
            with _OutputFile(target, limits.output_bytes, report) as stream:
                writer.write(stream)
        size = target.stat().st_size
        if size >= source.size:
            raise UserError("当前方案未减小体积，未保存副本。")
        with PdfReader(target) as result:
            if len(result.pages) != total:
                raise UserError("压缩后页面数量不符。")
            for i, page in enumerate(original.pages):
                report(86 + 5 * i // total, "正在逐页核对文字")
                if page.extract_text() != result.pages[i].extract_text():
                    raise UserError(f"第 {i + 1} 页文字发生变化，已停止压缩。")
    _compare(source, target, downsample, report)
    return f"已压缩 {source.size:,} → {size:,} 字节，节省 {(1 - size / source.size):.1%}。"
