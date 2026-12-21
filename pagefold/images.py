"""图像解码、PDFium 渲染与图片排版。"""

from __future__ import annotations

import base64
import ctypes
import math
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager
from io import BytesIO

import pypdfium2 as pdfium
from PIL import Image, ImageOps, UnidentifiedImageError
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from .model import Limits, Options, Report, UserError
from .source_streams import FileSnapshot
from .sources import InputSnapshot, Output, Snapshot


def _dimensions(width: float, height: float, maximum: int) -> None:
    if (
        not math.isfinite(width + height)
        or min(width, height) <= 0
        or max(width, height) > 65_000
        or math.ceil(width) * math.ceil(height) > maximum
    ):
        raise UserError("图像尺寸过大或无效，请降低 DPI 或选择较小的图片。")


@contextmanager
def _image(source: InputSnapshot, limits: Limits, preview: bool = False) -> Iterator[Image.Image]:
    with ExitStack() as stack:
        stream = source.open()
        stack.enter_context(stream)
        try:
            image = stack.enter_context(Image.open(stream, formats=["JPEG", "PNG", "WEBP", "BMP"]))
        except UnidentifiedImageError as exc:
            raise UserError(f"无法识别 {source.path.name}，请检查图片格式。") from exc
        except Image.DecompressionBombError as exc:
            raise UserError("图片尺寸过大，请降低图片分辨率。") from exc
        _dimensions(image.width, image.height, limits.pixels)
        if getattr(image, "n_frames", 1) != 1:
            raise UserError("暂不支持多帧图片，请先导出单帧。")
        if preview:
            image.thumbnail((112, 144))
        with ImageOps.exif_transpose(image) as oriented:
            if oriented.has_transparency_data:
                with (
                    oriented.convert("RGBA") as rgba,
                    Image.new("RGB", oriented.size, "white") as rgb,
                ):
                    rgb.paste(rgba, mask=rgba)
                    yield rgb
            else:
                with oriented.convert("RGB") as rgb:
                    yield rgb


def _thumbnail(image: Image.Image, bounds: tuple[int, int]) -> str:
    image.thumbnail(bounds)
    with BytesIO() as buffer:
        image.save(buffer, "PNG")
        return base64.b64encode(buffer.getvalue()).decode("ascii")


def thumbnail(source: InputSnapshot, limits: Limits, is_image: bool, detailed: bool) -> str:
    bounds = (640, 720) if detailed else (112, 144)
    if is_image:
        with _image(source, limits, True) as image:
            return _thumbnail(image, bounds)
    return pdf_preview(source, 0, bounds)


@contextmanager
def _snapshot_pdf(source: FileSnapshot) -> Iterator[pdfium.PdfDocument]:
    """按 PDFium 请求的偏移读取独占快照，避免重新打开原件或临时路径。"""
    # Windows 的 FPDF_FILEACCESS.m_FileLen 是 32 位无符号长度，避免静默截断。
    if not 0 < source.size <= 0xFFFFFFFF:
        raise UserError("PDF 快照大小超出渲染器支持的范围。")
    with source.open() as stream:
        failure: Exception | None = None

        def read_block(
            _param: int | None, position: int, target: ctypes._Pointer[ctypes.c_ubyte], size: int
        ) -> int:
            nonlocal failure
            if failure is not None:
                return 0
            try:
                if not size:
                    return 1
                if not target or position + size > source.size:
                    raise OSError("读取范围超过快照边界。")
                stream.seek(position)
                buffer = (ctypes.c_ubyte * size).from_address(ctypes.addressof(target.contents))
                if stream.readinto(buffer) != size:
                    raise OSError("源文件快照读取不完整。")
                return 1
            except Exception as exc:
                # Python 异常不能越过 C 回调边界。返回失败码，在退出渲染前再次核对。
                failure = exc
                return 0

        access = pdfium.raw.FPDF_FILEACCESS()
        access.m_FileLen = source.size
        access.m_GetBlock = type(access.m_GetBlock)(read_block)
        handle = pdfium.raw.FPDF_LoadCustomDocument(access, None)
        if not handle:
            raise UserError("无法读取 PDF 快照，请检查文件是否损坏。") from failure
        # access、回调和流的生命周期都必须覆盖文档及其所有页面。
        with pdfium.PdfDocument(handle) as doc:
            if not len(doc):
                raise UserError("PDF 快照没有可渲染的页面。")
            yield doc
        if failure is not None:
            raise UserError("读取 PDF 快照失败，已停止生成结果。") from failure


@contextmanager
def _render_document(data: InputSnapshot | bytes | str) -> Iterator[pdfium.PdfDocument]:
    try:
        if isinstance(data, FileSnapshot):
            with _snapshot_pdf(data) as doc:
                yield doc
        else:
            # 小文件保留 PDFium 的内存入口，结果对比继续接受已生成文件的路径。
            with pdfium.PdfDocument(data.data if isinstance(data, Snapshot) else data) as doc:
                yield doc
    except pdfium.PdfiumError as exc:
        raise UserError("无法渲染 PDF，请检查文件是否损坏。") from exc


def pdf_preview(
    data: InputSnapshot | bytes | str, number: int, bounds: tuple[int, int] = (640, 720)
) -> str:
    with _render_document(data) as doc, closing(doc[number]) as page:
        width, height = page.get_size()
        if not math.isfinite(width + height) or min(width, height) <= 0:
            raise UserError(f"第 {number + 1} 页尺寸无效。")
        scale = min(bounds[0] / width, bounds[1] / height, 2.0)
        with (
            closing(page.render(scale=scale, draw_annots=True)) as bitmap,
            bitmap.to_pil() as preview,
        ):
            return _thumbnail(preview, bounds)


def render(
    source: InputSnapshot,
    pages: list[int],
    options: Options,
    limits: Limits,
    output: Output,
    report: Report,
) -> None:
    scale = options.dpi / 72
    suffix = "jpg" if options.format == "JPEG" else "png"
    with _render_document(source) as doc:
        for index, number in enumerate(pages, 1):
            path = output.folder / f"{index:04d}_第{number + 1}页.{suffix}"
            with closing(doc[number]) as page:
                width, height = page.get_size()
                _dimensions(width * scale, height * scale, limits.pixels)
                with (
                    closing(page.render(scale=scale, draw_annots=True)) as bitmap,
                    bitmap.to_pil() as image,
                ):
                    image.save(path, options.format, quality=92, dpi=(options.dpi, options.dpi))
            output.verify(path)
            report(25 + 70 * index // len(pages), f"已导出 {index} / {len(pages)} 张图片")


def compose(
    sources: Sequence[InputSnapshot],
    options: Options,
    limits: Limits,
    output: Output,
    report: Report,
) -> None:
    target = output.folder / "图片合集.pdf"
    with target.open("xb") as stream:
        canvas = Canvas(stream, pageCompression=1)
        for index, source in enumerate(sources, 1):
            with _image(source, limits) as image:
                w, h = image.size
                if options.paper == "A4":
                    width, height = A4 if w <= h else (A4[1], A4[0])
                    scale = min((width - 48) / w, (height - 48) / h)
                else:
                    # 144 DPI，限制极端长宽比造成的过长页面。
                    scale = min(0.5, 14400 / max(w, h))
                    width, height = max(1.0, w * scale), max(1.0, h * scale)
                canvas.setPageSize((width, height))
                canvas.drawImage(
                    ImageReader(image),
                    (width - w * scale) / 2,
                    (height - h * scale) / 2,
                    w * scale,
                    h * scale,
                )
                canvas.showPage()
            report(25 + 65 * index // len(sources), f"已排版 {index} / {len(sources)} 张图片")
        canvas.save()
    output.verify(target, len(sources))
