"""将原 PDF 页面映射到 A4 上，保留矢量和文字。"""

from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from PIL import Image
from pypdf import PdfWriter, Transformation
from reportlab.lib.pagesizes import A4

from .documents import open_pdf
from .imposition import MM
from .model import Limits, Report, Tool, UserError
from .office_plan import Plan
from .page_export import _OutputFile
from .paper import document, picture, verify_pdf
from .sources import InputSnapshot


def sheets(count: int, plan: Plan) -> list[Sequence[int | None]]:
    per = plan.nup
    unit = per * (1 if plan.mode == "single" else 2)
    pages: list[int | None] = list(range(count))
    pages.extend([None] * (-count % unit))
    if plan.mode == "booklet":
        result: list[Sequence[int | None]] = []
        for i in range(0, len(pages) // 2, 2):
            result.extend(((pages[-1 - i], pages[i]), (pages[i + 1], pages[-2 - i])))
        return result
    return [pages[i : i + per] for i in range(0, len(pages), per)]


def _layout(plan: Plan) -> tuple[int, float, float, float, float, float, float]:
    cols, rows = {2: (2, 1), 4: (2, 2), 6: (3, 2)}[plan.nup]
    width, height = A4 if rows == cols else (A4[1], A4[0])
    margin = plan.margin * MM
    gap = 4 * MM
    cell_w = (width - 2 * margin - gap * (cols - 1)) / cols
    cell_h = (height - 2 * margin - gap * (rows - 1)) / rows
    return cols, width, height, margin, gap, cell_w, cell_h


def preview_sheet(
    src: InputSnapshot, plan: Plan, index: int, limits: Limits
) -> tuple[int, Image.Image]:
    cols, width, height, margin, gap, cw, ch = _layout(plan)
    with document(src, limits) as (reader, pdf):
        order = sheets(len(pdf), plan)
        if not 0 <= index < len(order):
            raise UserError("打印预览超出范围。")
        scale = min(1.4, (limits.pixels / (width * height)) ** 0.5)
        output = Image.new("RGB", (int(width * scale), int(height * scale)), "white")
        for pos, n in enumerate(order[index]):
            if n is not None:
                with picture(src, reader, pdf, n, limits, 72) as (_, page):
                    page.thumbnail((int(cw * scale), int(ch * scale)))
                    x = (margin + (pos % cols) * (cw + gap) + cw / 2) * scale
                    y = (margin + (pos // cols) * (ch + gap) + ch / 2) * scale
                    output.paste(page, (round(x - page.width / 2), round(y - page.height / 2)))
        return len(order), output


def impose_pages(
    src: InputSnapshot, plan: Plan, limits: Limits, target: Path, report: Report
) -> str:
    cols, width, height, margin, gap, cell_w, cell_h = _layout(plan)
    with open_pdf(src, Tool.SPLIT, limits.pages) as pdf, closing(PdfWriter()) as out:
        order = sheets(len(pdf.pages), plan)
        if len(order) > limits.pages:
            raise UserError("补白后超过页数上限。")
        for i, side in enumerate(order):
            report(22 + 60 * i // len(order), f"正在排版第 {i + 1} / {len(order)} 面")
            sheet = out.add_blank_page(width, height)
            for pos, index in enumerate(side):
                if index is None:
                    continue
                page = pdf.pages[index]
                if page.rotation:
                    page.transfer_rotation_to_content()
                box = page.cropbox
                w, h = float(box.width), float(box.height)
                if not (0 < w <= 100000 and 0 < h <= 100000):
                    raise UserError("原页尺寸无效。")
                scale = min(cell_w / w, cell_h / h)
                x = margin + (pos % cols) * (cell_w + gap) + (cell_w - w * scale) / 2
                y = height - margin - (pos // cols) * (cell_h + gap) - (cell_h + h * scale) / 2
                transform = (
                    Transformation()
                    .translate(-float(box.left), -float(box.bottom))
                    .scale(scale)
                    .translate(x, y)
                )
                sheet.merge_transformed_page(page, transform)
        report(85, "正在保存打印版")
        with _OutputFile(target, limits.output_bytes, report) as stream:
            out.write(stream)
    verify_pdf(target, len(order), limits)
    return f"已生成 A4 打印版，共 {len(order)} 面。请选择实际大小打印。"
