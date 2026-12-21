"""证件预览与 A4 输出使用同一套毫米坐标，输入只在本机工作进程中解码。"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .model import Limits, Report, UserError

if TYPE_CHECKING:
    from .sources import InputSnapshot

MM = 72 / 25.4


@dataclass(frozen=True, slots=True)
class Layout:
    # 用十分之一毫米传输，避免边界值发生二进制浮点漂移。
    width: int = 856
    height: int = 540
    margin: int = 400
    gap: int = 200

    def __post_init__(self) -> None:
        if any(
            type(v) is not int for v in (self.width, self.height, self.margin, self.gap)
        ) or not (
            200 <= self.width <= 1900
            and 200 <= self.height <= 1300
            and 50 <= self.margin <= 1500
            and 0 <= self.gap <= 1000
        ):
            raise UserError("证件尺寸或间距超出允许范围。")

    def slots(self, count: int) -> list[tuple[float, float, float, float]]:
        if count not in (1, 2) or self.margin + count * self.height + (count - 1) * self.gap > 2920:
            raise UserError("排版超出 A4 纸张，请减小尺寸、上边距或间隔。")
        return [
            (
                (2100 - self.width) / 20,
                (self.margin + i * (self.height + self.gap)) / 10,
                self.width / 10,
                self.height / 10,
            )
            for i in range(count)
        ]


def compose(
    sources: Sequence["InputSnapshot"], layout: Layout, limits: Limits, report: Report
) -> bytes:
    from io import BytesIO

    from PIL import Image
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas

    from .images import _image

    slots = layout.slots(len(sources))
    with BytesIO() as stream:
        canvas = Canvas(stream, pagesize=A4, pageCompression=1)
        for i, (x, y, w, h) in enumerate(slots):
            report(25 + i * 22, "正在排版证件正面" if i == 0 else "正在排版证件反面")
            with _image(sources[i], limits) as image:
                # 仅适配方向，等比缩放且不裁掉证件边缘。
                turn = (image.width > image.height) != (w > h)
                with image.transpose(Image.Transpose.ROTATE_270) if turn else image.copy() as card:
                    card.thumbnail(
                        (round(w * 400 / 25.4), round(h * 400 / 25.4)), Image.Resampling.LANCZOS
                    )
                    factor = min(w / card.width, h / card.height)
                    iw, ih = card.width * factor, card.height * factor
                    canvas.drawImage(
                        ImageReader(card),
                        (x + (w - iw) / 2) * MM,
                        (297 - y - (h + ih) / 2) * MM,
                        iw * MM,
                        ih * MM,
                    )
        report(72, "正在生成 A4 打印版")
        canvas.showPage()
        canvas.save()
        return stream.getvalue()


def impose(
    sources: Sequence["InputSnapshot"], layout: Layout, limits: Limits, target: Path, report: Report
) -> str:
    from pypdf import PdfReader

    from .page_export import _OutputFile

    content = compose(sources, layout, limits, report)
    with _OutputFile(target, limits.output_bytes, report) as stream:
        stream.write(content)
    report(91, "正在核对 A4 纸张尺寸")
    with PdfReader(target) as reader:
        sheet = reader.pages[0].mediabox
        if (
            len(reader.pages) != 1
            or abs(float(sheet.width) / MM - 210) > 0.01
            or abs(float(sheet.height) / MM - 297) > 0.01
        ):
            raise UserError("A4 打印尺寸校验失败。")
    return "已生成 A4 副本。打印时选择实际大小（100%），关闭适应纸张。"
