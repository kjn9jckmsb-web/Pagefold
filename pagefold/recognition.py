"""离线 Tesseract。文字坐标同时记录在原页用户空间与显示后的页面空间中。"""

import hashlib
import json
import math
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, chdir, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas
from tesserocr import RIL, PyTessBaseAPI, iterate_level

from .model import Limits, Report, UserError
from .office_plan import LANGS, Plan
from .page_editor import Box, PageState, PageView
from .page_export import _OutputFile
from .paper import canvas, document, font, picture, verify_pdf
from .sources import InputSnapshot

DATA = Path(__file__).resolve().parent.parent / "tessdata"
_HASH = {
    "chi_sim": "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730",
    "eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
}


@contextmanager
def engine(language: str) -> Iterator[PyTessBaseAPI]:
    if language not in LANGS:
        raise UserError("不支持所选识别语言。")
    try:
        for code in language.split("+"):
            with (DATA / (code + ".traineddata")).open("rb") as model:
                if hashlib.file_digest(model, "sha256").hexdigest() != _HASH[code]:
                    raise UserError("OCR 语言包校验失败，请重新解压完整程序包。")
        # Windows 原生引擎在含中文的绝对路径下会误解码。仅初始化时切换独立 worker 的目录。
        with chdir(DATA.parent):
            api = PyTessBaseAPI(path="tessdata", lang=language)
    except (OSError, RuntimeError) as exc:
        raise UserError("缺少或无法加载本地 OCR 语言包，请重新解压完整程序包。") from exc
    with api:
        yield api


@dataclass(frozen=True, slots=True)
class Word:
    text: str
    confidence: float
    original: Box
    pixels: tuple[int, int, int, int]


def recognize(api: PyTessBaseAPI, state: PageState, image: Image.Image) -> list[Word]:
    api.SetImage(image)
    if not api.GetUTF8Text().strip():
        return []
    iterator = api.GetIterator()
    if not iterator:
        return []
    view = PageView(state)
    w, h = view.size
    words: list[Word] = []
    for item in iterate_level(iterator, RIL.WORD):
        text = (item.GetUTF8Text(RIL.WORD) or "").strip()
        rect = item.BoundingBox(RIL.WORD)
        if not text or not rect:
            continue
        left, top, right, bottom = rect
        score = float(item.Confidence(RIL.WORD))
        if not (
            0 <= left < right <= image.width
            and 0 <= top < bottom <= image.height
            and math.isfinite(score)
            and 0 <= score <= 100
            and len(words) < 20000
        ):
            raise UserError("识别框、置信度或文字量异常。")
        box = view.selection(
            (left / image.width * w, top / image.height * h),
            (right / image.width * w, bottom / image.height * h),
        )
        words.append(Word(text, round(score, 2), box, (left, top, right, bottom)))
    return words


def overlay(image: Image.Image, words: Sequence[Word]) -> None:
    draw = ImageDraw.Draw(image)
    for word in words:
        draw.rectangle(
            word.pixels, outline="#19724a" if word.confidence >= 80 else "#ea543b", width=2
        )


def _searchable(c: Canvas, state: PageState, image: Image.Image, words: Sequence[Word]) -> None:
    w, h = PageView(state).size
    c.setPageSize((w, h))
    c.drawImage(ImageReader(image), 0, 0, w, h)
    face = font()
    for word in words:
        left, top, right, bottom = word.pixels
        size = (bottom - top) * h / image.height
        width = pdfmetrics.stringWidth(word.text, face, size)
        if width <= 0:
            raise UserError("OCR 文字无法嵌入，请检查字体。")
        line = c.beginText(left * w / image.width, h - bottom * h / image.height + size * 0.12)
        line.setFont(face, size)
        line.setTextRenderMode(3)
        line.setHorizScale(100 * (right - left) * w / image.width / width)
        line.textOut(word.text)
        c.drawText(line)
    c.showPage()


def ocr(
    src: InputSnapshot,
    plan: Plan,
    limits: Limits,
    target: Path | None,
    record: Path | None,
    report: Report,
) -> str:
    total = 0
    with document(src, limits) as (reader, pdf), engine(plan.language) as api, ExitStack() as stack:
        count = len(pdf)
        c = stack.enter_context(canvas(target, limits)) if target else None
        data = (
            stack.enter_context(_OutputFile(record, limits.output_bytes, lambda p, m: None))
            if record
            else None
        )
        if data:
            data.write(b"[")
        for i in range(count):
            progress = 22 + 68 * i // count
            report(progress, f"识别第 {i + 1} / {count} 页")
            with picture(src, reader, pdf, i, limits) as (state, image):
                words = recognize(api, state, image)
                report(progress, "核对文字框")
                total += len(words)
                if c:
                    _searchable(c, state, image, words)
                if data:
                    row = {
                        "source_sha256": src.digest,
                        "page": i + 1,
                        "language": plan.language,
                        "image_size": image.size,
                        "rotation": state.rotation,
                        "user_unit": state.user_unit,
                        "visible": asdict(state.visible),
                        "words": [asdict(word) for word in words],
                    }
                    data.write(
                        (
                            ("," if i else "")
                            + json.dumps(row, ensure_ascii=False, allow_nan=False)
                        ).encode()
                    )
        if data:
            data.write(b"]\n")
        if not total:
            raise UserError("未识别到文字，请调整语言或先增强扫描件。")
    if target:
        verify_pdf(target, count, limits)
    return f"已识别 {count} 页、{total} 个文字框，请核对识别结果。"
