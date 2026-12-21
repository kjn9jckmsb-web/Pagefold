"""PDF 页面操作。水印以透明矢量图层叠加，保持原有文本可选。"""

import math
import os
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from io import BytesIO
from pathlib import Path

from pypdf import PageObject, PdfReader, PdfWriter, Transformation
from pypdf.errors import PdfReadError
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from .model import Options, Report, Tool, UserError
from .sources import InputSnapshot, Output
from .watermarks import remove_watermarks

FONT = "PageFoldCJK"


@contextmanager
def open_pdf(source: InputSnapshot, tool: Tool, max_pages: int) -> Iterator[PdfReader]:
    name = source.path.name
    try:
        # pypdf 会延迟解析页面对象，直到写出结束都必须保留同一个可定位流。
        with ExitStack() as stack:
            stream = source.open()
            stack.enter_context(stream)
            if b"%PDF-" not in stream.read(1024):
                raise UserError(f"{name} 缺少 PDF 文件头。")
            stream.seek(0)
            reader = stack.enter_context(PdfReader(stream))
            if reader.is_encrypted:
                raise UserError(f"{name} 已加密，请先提供有权处理的未加密副本。")
            if not 1 <= len(reader.pages) <= max_pages:
                raise UserError("PDF 为空或总页数超过限制。")
            if tool in (Tool.MERGE, Tool.SPLIT, Tool.STAMP, Tool.UNSTAMP):
                root = reader.root_object
                form = root.get("/AcroForm")
                if (
                    form
                    and (form.get_object().get("/Fields") or "/XFA" in form.get_object())
                    or "/Perms" in root
                ):
                    raise UserError("为防止表单或签名失效，无法重写此文档。")
                for page in reader.pages:
                    if any(
                        a.get_object().get("/Subtype") == "/Widget" for a in page.annotations or []
                    ):
                        raise UserError("检测到交互控件，请使用普通静态 PDF。")
            yield reader
    except PdfReadError as exc:
        raise UserError(f"无法读取 {name}，请检查文件是否损坏或加密。") from exc


def _save(writer: PdfWriter, output: Output, filename: str) -> None:
    target = output.folder / filename
    with target.open("xb") as stream:
        writer.write(stream)
    output.verify(target, len(writer.pages))


def merge(readers: Sequence[PdfReader], output: Output, report: Report) -> None:
    writer = PdfWriter()
    for index, reader in enumerate(readers, 1):
        writer.append(reader, import_outline=False)
        report(25 + 60 * index // len(readers), f"已合并 {index} / {len(readers)} 份文档")
    _save(writer, output, "合并文档.pdf")


def split(reader: PdfReader, groups: list[range], output: Output, report: Report) -> None:
    for index, group in enumerate(groups, 1):
        writer = PdfWriter()
        writer.append(reader, pages=list(group), import_outline=False)
        span = f"{group.start + 1}" if len(group) == 1 else f"{group.start + 1}-{group.stop}"
        _save(writer, output, f"{index:04d}_第{span}页.pdf")
        report(25 + 70 * index // len(groups), f"已拆分 {index} / {len(groups)} 份")


def extract(reader: PdfReader, pages: list[int], output: Output, report: Report) -> str:
    target = output.folder / "提取文字.txt"
    empty = 0
    with target.open("x", encoding="utf-8-sig") as stream:
        for index, page in enumerate(pages, 1):
            text = reader.pages[page].extract_text().strip()
            if not text:
                empty += 1
            stream.write(f"—— 第 {page + 1} 页 ——\n{text or '〔未检测到可提取的文字〕'}\n\n")
            if stream.tell() > output.budget:
                raise UserError("提取文字超出输出大小限制。")
            report(25 + 70 * index // len(pages), f"正在提取第 {page + 1} 页")
    if empty == len(pages):
        raise UserError("未提取到文字。扫描件或轮廓文字需要先做 OCR。")
    output.verify(target)
    return f"其中 {empty} 页未检测到文字，已在文中标记。" if empty else ""


def _register_font(text: str) -> None:
    configured = os.environ.get("PAGEFOLD_FONT")
    folder = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "Fonts"
    candidates = (
        [Path(configured)]
        if configured
        else [folder / name for name in ("Deng.ttf", "msyh.ttc", "simhei.ttf", "arial.ttf")]
    )
    for path in candidates:
        if (
            not path.is_absolute()
            or not path.is_file()
            or path.suffix.lower() not in {".ttf", ".ttc"}
        ):
            continue
        face = TTFont(FONT, str(path))
        if all(face.face.charToGlyph.get(ord(char)) for char in text):
            pdfmetrics.registerFont(face)
            return
    raise UserError("未找到覆盖全部水印字符的字体。可设置 PAGEFOLD_FONT 指定本机中文 TTF 文件。")


def _overlay(page: PageObject, options: Options) -> None:
    if page.rotation:
        page.transfer_rotation_to_content()
    box = page.cropbox
    width, height = float(box.width), float(box.height)
    if not all(math.isfinite(n) and 1 <= n <= 100_000 for n in (width, height)):
        raise UserError("文档中的可视页面尺寸异常。")
    radians = math.radians(options.angle)
    cos, sin = abs(math.cos(radians)), abs(math.sin(radians))
    line = pdfmetrics.stringWidth(options.text, FONT, 1)
    size = min(88, 0.76 * width / (line * cos + sin), 0.76 * height / (line * sin + cos))
    buffer = BytesIO()
    canvas = Canvas(buffer, pagesize=(width, height))
    # 用标准标记明确水印边界，移除时不依赖字体、颜色或水印文字。
    canvas.addLiteral("/Artifact << /Type /Pagination /Subtype /Watermark >> BDC")
    canvas.saveState()
    canvas.translate(width / 2, height / 2)
    canvas.rotate(options.angle)
    canvas.setFont(FONT, size)
    canvas.setFillColorRGB(0.68, 0.13, 0.09)
    canvas.setFillAlpha(options.opacity / 100)
    canvas.drawCentredString(0, -size * 0.34, options.text)
    canvas.restoreState()
    canvas.addLiteral("EMC")
    canvas.save()
    buffer.seek(0)
    with PdfReader(buffer) as layer:
        offset = Transformation().translate(float(box.left), float(box.bottom))
        page.merge_transformed_page(layer.pages[0], offset, over=True)


def stamp(
    reader: PdfReader, pages: list[int], options: Options, output: Output, report: Report
) -> None:
    _register_font(options.text)
    writer = PdfWriter()
    # PDF 1.4 才支持透明图层，输入文件的版本可能更早。
    writer.pdf_header = "%PDF-1.4"
    writer.append(reader, import_outline=False)
    for index, number in enumerate(pages, 1):
        _overlay(writer.pages[number], options)
        report(25 + 65 * index // len(pages), f"正在给第 {number + 1} 页加水印")
    _save(writer, output, "水印文档.pdf")


def unstamp(
    reader: PdfReader, pages: list[int], options: Options, output: Output, report: Report
) -> str:
    writer = PdfWriter(clone_from=reader)
    filename = "去水印文档.pdf"
    changed = removed = 0
    for index, number in enumerate(pages, 1):
        count = remove_watermarks(writer.pages[number], writer, options.text)
        if count and output.preview_target is None:
            output.preview_target = (output.folder / filename, number)
        changed += int(count > 0)
        removed += count
        report(25 + 65 * index // len(pages), f"正在检查第 {number + 1} 页，已移除 {removed} 处")
    if not changed:
        if options.text:
            raise UserError("未找到完全匹配的独立文字块。请检查页码和文字，或改用自动识别。")
        raise UserError("未识别到独立水印。可尝试指定文字，扫描图片中的水印无法分离。")
    writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
    _save(writer, output, filename)
    return f"已从 {changed} 页移除 {removed} 处，其他页面未改动。"
