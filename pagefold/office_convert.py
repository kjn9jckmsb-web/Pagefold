"""本地内容重排。只解释受限的 OOXML 文本和表格，不运行 Office 或外部资源。"""

import re
from collections.abc import Iterator, Sequence
from contextlib import closing
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from docx import Document
from docx.table import Table
from openpyxl import load_workbook
from pptx import Presentation
from pptx.util import Inches, Pt
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas
from xlsxwriter import Workbook

from .documents import open_pdf
from .model import Limits, Report, Tool, UserError
from .page_export import _OutputFile
from .paper import font, verify_pdf
from .sources import InputSnapshot

MAX_TEXT = 2_000_000


def _screen(data: bytes, limits: Limits) -> None:
    with ZipFile(BytesIO(data)) as package:
        entries = package.infolist()
        if not 1 <= len(entries) <= 4096 or sum(e.file_size for e in entries) > min(
            256 * 1024**2, limits.max_bytes * 6
        ):
            raise UserError("Office 压缩包的文件数或展开体积超限。")
        seen: set[str] = set()
        for e in entries:
            name = e.filename.casefold()
            if (
                name in seen
                or name.startswith("/")
                or "\\" in name
                or ".." in name.split("/")
                or e.flag_bits & 1
                or any(
                    s in name
                    for s in (
                        "vbaproject",
                        "activex/",
                        "embeddings/",
                        "externallinks/",
                        "connections.xml",
                    )
                )
            ):
                raise UserError("不支持带宏、嵌入对象、外部链接或异常路径的文档。")
            seen.add(name)
            if name.endswith((".xml", ".rels")):
                if e.file_size > 32 * 1024**2:
                    raise UserError("单个 Office 数据表过大。")
                tree = fromstring(package.read(e), forbid_dtd=True)
                if name.endswith(".rels"):
                    for rel in tree:
                        value = rel.get("Target", "").strip()
                        if (
                            rel.get("TargetMode", "").lower() == "external"
                            or value.startswith(("//", "\\"))
                            or ":" in value
                        ):
                            raise UserError("文档引用外部资源，请先移除外部链接。")
                if name == "[content_types].xml" and any(
                    "macroenabled" in item.get("ContentType", "").lower() for item in tree
                ):
                    raise UserError("不能转换启用宏的文档。")


def _rows(data: bytes, ext: str, limits: Limits) -> Iterator[str]:
    if ext == "md":
        if len(data) > MAX_TEXT * 4:
            raise UserError("Markdown 文件超出转换上限。")
        yield from data.decode("utf-8-sig").splitlines()
        return
    _screen(data, limits)
    stream = BytesIO(data)
    if ext == "docx":
        for item in Document(stream).iter_inner_content():
            if isinstance(item, Table):
                for row in item.rows:
                    yield "\t".join(cell.text for cell in row.cells)
            else:
                yield item.text
    elif ext == "xlsx":
        with closing(
            load_workbook(stream, read_only=True, keep_links=False, data_only=False)
        ) as book:
            for sheet in book.worksheets:
                if sheet.sheet_state != "visible":
                    continue
                if (sheet.max_row or 0) > 100000 or (sheet.max_column or 0) > 512:
                    raise UserError("工作表尺寸过大。")
                yield "# " + sheet.title
                for row in sheet.iter_rows(values_only=True):
                    yield "\t".join("" if value is None else str(value) for value in row).rstrip(
                        "\t"
                    )
    elif ext == "pptx":
        for n, slide in enumerate(Presentation(stream).slides, 1):
            yield f"# 幻灯片 {n}"
            for shape in slide.shapes:
                if shape.has_text_frame:
                    yield shape.text
                elif shape.has_table:
                    for row in shape.table.rows:
                        yield "\t".join(cell.text for cell in row.cells)
    else:
        raise UserError("请选择 DOCX、XLSX、PPTX 或 Markdown。")


def extract_rows(src: InputSnapshot, limits: Limits, report: Report) -> list[str]:
    ext = src.path.suffix.lower()[1:]
    lines: list[str] = []
    chars = 0

    def collect(row: str) -> None:
        nonlocal chars
        chars += len(row) + 1
        if chars > MAX_TEXT or len(lines) >= 100000:
            raise UserError("文本重排限制为 200 万字符、10 万行。")
        lines.append(re.sub(r"[\x00-\x08\x0b-\x1f]", " ", row))

    try:
        if ext == "pdf":
            with open_pdf(src, Tool.SPLIT, limits.pages) as doc:
                for n, page in enumerate(doc.pages, 1):
                    report(22 + 30 * n // len(doc.pages), "正在读取 PDF 文字层")
                    for line in page.extract_text().splitlines():
                        collect(line)
                    collect("")
        else:
            report(22, "正在核对本地办公文档")
            with src.open() as file:
                for i, line in enumerate(_rows(file.read(limits.max_bytes + 1), ext, limits)):
                    if i % 250 == 0:
                        report(25 + min(26, i // 4000), "正在提取段落和表格")
                    for part in line.split("\n"):
                        collect(part)
    except (
        BadZipFile,
        ParseError,
        DefusedXmlException,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        RuntimeError,
    ) as exc:
        raise UserError("无法解析办公文档，请确认格式正确，Markdown 使用 UTF-8。") from exc
    if not any(s.strip() for s in lines):
        raise UserError("未找到可转换文字，扫描文档请先执行 OCR。")
    return lines


def wrap(row: str, width: float, size: float) -> Iterator[str]:
    width_used = 0.0
    start = 0
    face = font()
    for i, ch in enumerate(row):
        delta = pdfmetrics.stringWidth(ch, face, size)
        if width_used + delta > width:
            yield row[start:i]
            start = i
            width_used = 0
        width_used += delta
    yield row[start:]


def pdf_text(lines: Sequence[str], limits: Limits, report: Report) -> tuple[bytes, int]:
    with BytesIO() as stream:
        c = Canvas(stream, pagesize=A4, pageCompression=1)
        count = 1
        y = A4[1] - 58
        for i, line in enumerate(lines):
            if i % 200 == 0:
                report(56 + 25 * i // len(lines), "正在重排文字")
            heading = re.match(r"^#{1,6}\s+", line)
            size = 16 if heading else 11
            text = line[heading.end() :] if heading else line
            for part in wrap(text.expandtabs(6), A4[0] - 96, size):
                if y < 52:
                    count += 1
                    if count > limits.pages:
                        raise UserError("重排后超过页数上限。")
                    c.showPage()
                    y = A4[1] - 58
                c.setFont(font(), size)
                c.drawString(48, y, part)
                y -= size + 6
        c.showPage()
        c.save()
        return stream.getvalue(), count


def _editable(lines: Sequence[str], ext: str, limits: Limits, report: Report) -> bytes:
    with BytesIO() as out:
        if ext == "md":
            return ("\n".join(lines) + "\n").encode("utf-8")
        if ext == "docx":
            doc = Document()
            for i, line in enumerate(lines):
                if i % 100 == 0:
                    report(56 + 25 * i // len(lines), "正在建立可编辑段落")
                if line.startswith("# "):
                    doc.add_heading(line[2:], level=1)
                else:
                    doc.add_paragraph(line)
            doc.save(out)
        elif ext == "xlsx":
            # 不自动识别公式或 URL，避免将不可信文本变为可执行表格内容。
            with Workbook(
                out, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
            ) as wb:
                sheet = wb.add_worksheet("正文")
                sheet.set_column(0, 0, 65)
                for i, line in enumerate(lines):
                    if i % 250 == 0:
                        report(56 + 25 * i // len(lines), "正在填入表格")
                    for col, value in enumerate(line.split("\t")):
                        if sheet.write_string(i, col, value) != 0:
                            raise UserError("表格单元格超出 Excel 的大小限制。")
        elif ext == "pptx":
            deck = Presentation()
            position = 14
            for i, line in enumerate(lines):
                if i % 100 == 0:
                    report(56 + 25 * i // len(lines), "正在生成可编辑幻灯片")
                for part in wrap(line.expandtabs(4), 510, 18):
                    if not len(deck.slides) or position >= 14:
                        if len(deck.slides) >= limits.pages:
                            raise UserError("幻灯片数量超限。")
                        slide = deck.slides.add_slide(deck.slide_layouts[6])
                        position = 0
                    frame = slide.shapes.add_textbox(
                        Inches(0.65), Inches(0.5 + position * 0.46), Inches(8.7), Inches(0.45)
                    ).text_frame
                    frame.text = part
                    frame.paragraphs[0].font.size = Pt(18)
                    position += 1
            deck.save(out)
        else:
            raise UserError("不支持所选目标格式。")
        return out.getvalue()


def convert(src: InputSnapshot, limits: Limits, target: Path, report: Report) -> str:
    lines = extract_rows(src, limits, report)
    ext = target.suffix.lower()[1:]
    count = 0
    if ext == "pdf":
        content, count = pdf_text(lines, limits, report)
    else:
        content = _editable(lines, ext, limits, report)
    report(85, "正在保存转换结果")
    with _OutputFile(target, limits.output_bytes, report) as stream:
        stream.write(content)
    if count:
        verify_pdf(target, count, limits)
    elif ext != "md":
        with ZipFile(target) as archive:
            if archive.testzip() is not None:
                raise UserError("办公文档未通过完整性检查。")
    return f"已重排 {len(lines)} 行文本。请核对表格、字体和分页。"
