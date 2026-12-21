"""共享页面几何、受限渲染、字体和输出核验。"""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen.canvas import Canvas

from .documents import FONT, _register_font, open_pdf
from .images import _render_document
from .model import Limits, Tool, UserError
from .page_editor import PageId, PageState, PageView
from .page_export import _OutputFile, _page
from .redaction import raster
from .sources import InputSnapshot


def font() -> str:
    if FONT not in pdfmetrics.getRegisteredFontNames():
        _register_font("中文Aa09")
    return FONT


@contextmanager
def document(src: InputSnapshot, limits: Limits) -> Iterator[tuple[PdfReader, pdfium.PdfDocument]]:
    with open_pdf(src, Tool.SPLIT, limits.pages) as reader, _render_document(src) as pdf:
        if len(pdf) != len(reader.pages):
            raise UserError("无法核对文档页数。")
        yield reader, pdf


@contextmanager
def picture(
    src: InputSnapshot,
    reader: PdfReader,
    pdf: pdfium.PdfDocument,
    index: int,
    limits: Limits,
    dpi: int = 180,
) -> Iterator[tuple[PageState, Image.Image]]:
    if not 0 <= index < len(pdf):
        raise UserError("页码超出范围。")
    state = _page(reader.pages[index], PageId(src.digest, index))
    w, h = PageView(state).size
    if not 1 <= min(w, h) <= max(w, h) <= 14400:
        raise UserError("不支持该页面的物理尺寸。")
    with closing(pdf[index]) as page:
        width, height, data = raster(page, state, dpi / 72 * state.user_unit, limits)
    with Image.frombytes("RGB", (width, height), data) as im:
        del data
        yield state, im


@contextmanager
def canvas(target: Path, limits: Limits) -> Iterator[Canvas]:
    with _OutputFile(target, limits.output_bytes, lambda p, m: None) as out:
        result = Canvas(out, pageCompression=1)
        yield result
        result.save()


def verify_pdf(target: Path, count: int, limits: Limits) -> None:
    if not 0 < target.stat().st_size <= limits.output_bytes:
        raise UserError("生成的 PDF 为空或超出大小限制。")
    with _render_document(str(target)) as doc:
        if not 1 <= len(doc) == count <= limits.pages:
            raise UserError("生成的 PDF 页数不符合预期。")
