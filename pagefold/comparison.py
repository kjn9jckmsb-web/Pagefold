"""先用文本或扫描页指纹对齐，再分别比较文字与可见版面。"""

import hashlib
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import zip_longest
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageDraw
from pypdf import PdfReader
from reportlab.lib.utils import ImageReader

from .model import Limits, Report, UserError
from .office_convert import wrap
from .paper import canvas, document, font, verify_pdf
from .sources import InputSnapshot

type Pair = tuple[int | None, int | None]


@dataclass(frozen=True, slots=True)
class PageKey:
    text: str
    visual: bytes

    @property
    def anchor(self) -> bytes:
        return hashlib.sha256(self.text.encode()).digest() if self.text else self.visual


def _tile(pdf: pdfium.PdfDocument, index: int, edge: int) -> Image.Image:
    with closing(pdf[index]) as page:
        w, h = page.get_size()
        if not 1 <= min(w, h) <= max(w, h) <= 14400:
            raise UserError("无法核对比对页尺寸。")
        with (
            closing(page.render(scale=(edge - 1) / max(w, h), draw_annots=True)) as bitmap,
            bitmap.to_pil() as src,
        ):
            result: Image.Image = src.convert("RGB")
            return result


def _keys(reader: PdfReader, pdf: pdfium.PdfDocument, base: int, report: Report) -> list[PageKey]:
    keys = []
    size = 0
    for i, page in enumerate(reader.pages):
        report(base + 13 * i // len(pdf), "正在定位相同页和插入页")
        text = " ".join(page.extract_text().split())
        size += len(text)
        if size > 8_000_000:
            raise UserError("比对文字过多，请分段处理。")
        with _tile(pdf, i, 192) as image, closing(pdf[i]) as rendered:
            digest = hashlib.sha256(str(rendered.get_size()).encode() + image.tobytes()).digest()
        keys.append(PageKey(text, digest))
    return keys


def align(left: Sequence[PageKey], right: Sequence[PageKey]) -> list[Pair]:
    matcher = SequenceMatcher(
        None, [k.anchor for k in left], [k.anchor for k in right], autojunk=False
    )
    pairs: list[Pair] = []
    for _, a, b, c, d in matcher.get_opcodes():
        pairs.extend(zip_longest(range(a, b), range(c, d)))
    return pairs


def _boxes(a: Image.Image, b: Image.Image) -> list[tuple[int, int, int, int]]:
    with (
        ImageChops.difference(a, b) as delta,
        delta.convert("L") as gray,
        gray.point([0 if i < 18 else 255 for i in range(256)]) as mask,
    ):
        boxes: list[tuple[int, int, int, int]] = []
        for y in range(0, a.height, 22):
            with mask.crop((0, y, a.width, min(a.height, y + 22))) as strip:
                bounds = strip.getbbox()
                if bounds:
                    x, t, r, end = bounds
                    top, bottom = t + y, end + y
                    if (
                        boxes
                        and boxes[-1][3] + 4 >= top
                        and boxes[-1][0] <= r + 8
                        and x <= boxes[-1][2] + 8
                    ):
                        left, top, right, _ = boxes.pop()
                        x, r = min(x, left), max(r, right)
                    boxes.append(
                        (
                            max(0, x - 2),
                            max(0, top - 2),
                            min(a.width - 1, r + 1),
                            min(a.height - 1, bottom + 1),
                        )
                    )
        return boxes


def _changes(a: str, b: str) -> Iterator[str]:
    # 普通页面列出所有改动。超长单页先去掉相同的首尾，再展示完整变化段以限制匹配开销。
    if max(len(a), len(b)) <= 4096:
        changes = SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    else:
        start = 0
        while start < min(len(a), len(b)) and a[start] == b[start]:
            start += 1
        end = 0
        while end < min(len(a), len(b)) - start and a[-end - 1] == b[-end - 1]:
            end += 1
        changes = [("replace", start, len(a) - end, start, len(b) - end)]
    for tag, left, right, first, last in changes:
        if tag == "equal":
            continue
        for name, text, begin, stop in (("原文", a, left, right), ("新版", b, first, last)):
            yield f"{name}  第 {begin + 1} 字    {text[max(0, begin - 8) : begin]}【{text[begin:stop] or '空'}】{text[stop : stop + 8]}"


def compare(files: Sequence[InputSnapshot], limits: Limits, target: Path, report: Report) -> str:
    changed = 0
    written = 0
    with document(files[0], limits) as (old, a), document(files[1], limits) as (new, b):
        left, right = _keys(old, a, 21, report), _keys(new, b, 34, report)
        pairs = align(left, right)
        if len(pairs) > limits.pages:
            raise UserError("对齐后的报告超过页数上限。")
        with canvas(target, limits) as c:
            for i, (x, y) in enumerate(pairs):
                report(48 + 42 * i // len(pairs), f"正在比对第 {i + 1} / {len(pairs)} 对页面")
                before = left[x].text if x is not None else ""
                after = right[y].text if y is not None else ""
                with (
                    Image.new("RGB", (680, 880), "white") as one,
                    Image.new("RGB", (680, 880), "white") as two,
                ):
                    for doc, idx, panel in ((a, x, one), (b, y, two)):
                        if idx is not None:
                            with _tile(doc, idx, 870) as im:
                                im.thumbnail((670, 870))
                                panel.paste(im, ((680 - im.width) // 2, (880 - im.height) // 2))
                    boxes = _boxes(one, two)
                    if x is None:
                        status = "插入页"
                    elif y is None:
                        status = "删除页"
                    elif before != after:
                        status = "文字内容变化"
                    elif boxes or left[x].visual != right[y].visual:
                        status = "排版或图像变化" if before else "扫描页变化"
                    else:
                        status = "未发现差异"
                    if status != "未发现差异":
                        changed += 1
                        if not boxes and (
                            x is None or y is None or left[x].visual != right[y].visual
                        ):
                            boxes = [(1, 1, 678, 878)]
                    c.setPageSize((900, 700))
                    c.setFillColorRGB(0.16, 0.18, 0.22)
                    c.setFont(font(), 16)
                    c.drawString(
                        24,
                        668,
                        f"{status}   ·   原件第 {x + 1 if x is not None else '—'} 页     新版第 {y + 1 if y is not None else '—'} 页",
                    )
                    for panel, offset in ((one, 24), (two, 464)):
                        draw = ImageDraw.Draw(panel)
                        for box in boxes:
                            draw.rectangle(box, outline="#ed5138", width=3)
                        c.drawImage(ImageReader(panel), offset, 98, 412, 534)
                        c.rect(offset, 98, 412, 534)
                    if before != after:
                        c.setFont(font(), 10)
                        cursor = 76
                        for line in _changes(before, after):
                            for part in wrap(line, 840, 10):
                                if cursor < 20:
                                    written += 1
                                    if written + len(pairs) - i > limits.pages:
                                        raise UserError("文字差异明细过长，请分段比对。")
                                    c.showPage()
                                    c.setFont(font(), 14)
                                    c.drawString(24, 668, f"第 {i + 1} 对页面 · 文字差异明细（续）")
                                    c.setFont(font(), 10)
                                    cursor = 635
                                c.drawString(24, cursor, part)
                                cursor -= 15
                    written += 1
                    c.showPage()
    verify_pdf(target, written, limits)
    return f"已对齐 {len(pairs)} 对页面，{changed} 对有变化。报告左侧为原件，右侧为新版。"
