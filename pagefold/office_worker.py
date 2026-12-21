"""办公能力的本地工作进程入口，预览不创建输出文件。"""

import base64
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from PIL import Image

from .images import _render_document
from .model import Limits, Report, UserError
from .office_plan import DIFF, OCR, OFFICE, PIPELINE, PRINT, SCAN, Plan
from .page_editor import Box
from .paper import document, picture
from .sources import InputSnapshot
from .task_storage import OutputKind


def _page(src: InputSnapshot, index: int, limits: Limits) -> tuple[int, Image.Image]:
    with document(src, limits) as (reader, pdf):
        if index >= len(pdf):
            return len(pdf), Image.new("RGB", (100, 100), "#eeeeee")
        with picture(src, reader, pdf, index, limits, 90) as (_, image):
            image.thumbnail((1150, 1450))
            return len(pdf), image.copy()


def _photo(
    tool: str,
    plan: Plan,
    files: Sequence[InputSnapshot],
    index: int,
    limits: Limits,
    report: Report,
) -> tuple[int, Image.Image]:
    src = files[0]
    if tool == OFFICE and src.path.suffix.lower() != ".pdf":
        from .office_convert import extract_rows, pdf_text

        data, count = pdf_text(extract_rows(src, limits, report), limits, report)
        if index >= count or len(data) > limits.output_bytes:
            raise UserError("预览超出限制。")
        with (
            _render_document(data) as pdf,
            closing(pdf[index]) as page,
            closing(page.render(scale=1.6)) as bitmap,
            bitmap.to_pil() as rendered,
        ):
            photo: Image.Image = rendered.convert("RGB")
            return count, photo
    report(24, "正在准备本机预览")
    if tool == DIFF:
        left, a = _page(src, index, limits)
        with a:
            right, b = _page(files[1], index, limits)
            with b:
                pair = Image.new(
                    "RGB", (a.width + b.width + 15, max(a.height, b.height)), "#eeeeee"
                )
                pair.paste(a)
                pair.paste(b, (a.width + 15, 0))
                return max(left, right), pair
    if tool in (OCR, SCAN):
        with (
            document(src, limits) as (reader, pdf),
            picture(src, reader, pdf, index, limits) as (state, image),
        ):
            if tool == OCR:
                from .recognition import engine, overlay, recognize

                with engine(plan.language) as api:
                    overlay(image, recognize(api, state, image))
                return len(pdf), image.copy()
            from .scans import preview

            return len(pdf), preview(image, plan, limits)
    if tool == PRINT:
        from .printing import preview_sheet

        return preview_sheet(src, plan, index, limits)
    return _page(src, index, limits)


def preview(
    tool: str,
    plan: Plan,
    files: Sequence[InputSnapshot],
    index: int,
    revision: int,
    limits: Limits,
    report: Report,
) -> dict[str, object]:
    count, image = _photo(tool, plan, files, index, limits, report)
    with image:
        if not 0 <= index < count <= limits.pages:
            raise UserError("预览页码超限。")
        edge = min(1190, int(limits.pixels**0.5))
        image.thumbnail((edge, min(1490, limits.pixels // edge)))
        report(95, "正在传回预览")
        return {
            "revision": revision,
            "digests": [s.digest for s in files],
            "index": index,
            "total": count,
            "box": asdict(Box(0, 0, image.width, image.height)),
            "rotation": 0,
            "unit": 1.0,
            "width": image.width,
            "height": image.height,
            "notes": [],
            "rgb": base64.b64encode(image.tobytes()).decode("ascii"),
        }


def write(
    tool: str,
    kind: OutputKind,
    plan: Plan,
    files: Sequence[InputSnapshot],
    limits: Limits,
    stage: Path,
    report: Report,
) -> tuple[int, str]:
    src = files[0]
    target = stage / (kind.value + ".pdf")
    if tool == OCR:
        from .recognition import ocr

        note = ocr(
            src,
            plan,
            limits,
            target if plan.searchable else None,
            target.with_suffix(".json"),
            report,
        )
    elif tool == SCAN:
        from .scans import scan

        note = scan(src, plan, limits, target, report)
    elif tool == PRINT:
        from .printing import impose_pages

        note = impose_pages(src, plan, limits, target, report)
    elif tool == OFFICE:
        from .office_convert import convert

        note = convert(src, limits, target.with_suffix("." + plan.target), report)
    elif tool == DIFF:
        from .comparison import compare

        note = compare(files, limits, target, report)
    elif tool == PIPELINE:
        from .pipeline import run_batch

        note = run_batch(files, plan, limits, stage, report)
    else:
        raise UserError("未注册的办公操作。")
    sizes = [p.stat().st_size for p in stage.iterdir()]
    if (
        len(sizes) != plan.outputs(tool, len(files))
        or min(sizes) < 1
        or sum(sizes) > limits.output_bytes
    ):
        raise UserError("输出数量或总大小不符合限额。")
    return len(sizes), note
