"""扫描增强和对照预览共享变换，扩边保留倾斜页面四角。"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageMath
from reportlab.lib.utils import ImageReader

from .model import Limits, Report, UserError
from .office_plan import Plan
from .page_editor import PageView
from .paper import canvas, document, picture, verify_pdf
from .sources import InputSnapshot


def angle(im: Image.Image) -> float:
    gray = im.convert("L")
    gray.thumbnail((900, 900))
    with gray, gray.point([255 if i < 145 else 0 for i in range(256)]) as mask:

        def score(degrees: float) -> int:
            with (
                mask.rotate(degrees, expand=True) as rotated,
                rotated.resize((1, rotated.height), Image.Resampling.BOX) as profile,
            ):
                values = profile.tobytes()
                return sum((b - a) ** 2 for a, b in zip(values, values[1:], strict=False))

        initial = score(0)
        best = max(range(-7, 8), key=score)
        fine = max((best + i / 5 for i in range(-4, 5)), key=score)
        return fine if score(fine) > 1.10 * initial else 0


def _clean(im: Image.Image) -> Image.Image:
    # 在低分辨率估计纸张亮度，避免按每个像素做大核卷积。
    with im.convert("L") as small:
        small.thumbnail((180, 180))
        with (
            small.filter(ImageFilter.MaxFilter(9)) as white,
            white.filter(ImageFilter.GaussianBlur(4)) as smooth,
            smooth.resize(im.size, Image.Resampling.BILINEAR) as background,
        ):
            lut = [max(105, x) for x in range(256)]
            with background.point(lut) as light:
                channels = []
                try:
                    for band in im.split():
                        with band:
                            channels.append(
                                ImageMath.lambda_eval(
                                    lambda a: a["convert"](a["b"] * 252 / a["l"], "L"),
                                    b=band,
                                    l=light,
                                )
                            )
                    return Image.merge("RGB", channels)
                finally:
                    for channel in channels:
                        channel.close()


def enhance(image: Image.Image, plan: Plan, limits: Limits) -> Image.Image:
    result = _clean(image) if plan.shadows else image.copy()
    try:
        turn = angle(result) if plan.straighten else 0
        if turn:
            with result:
                rotated = result.rotate(
                    turn, Image.Resampling.BICUBIC, expand=True, fillcolor="white"
                )
            result = rotated
        if result.width * result.height > limits.pixels:
            raise UserError("纠偏扩边后超过像素上限。")
        return result
    except (OSError, ValueError, UserError, MemoryError):
        result.close()
        raise


def preview(im: Image.Image, plan: Plan, limits: Limits) -> Image.Image:
    with enhance(im, plan, limits) as after:
        if plan.split:
            x = round(after.width * plan.split / 100)
            ImageDraw.Draw(after).line((x, 0, x, after.height), fill="#ef573d", width=4)
        pair = Image.new(
            "RGB", (im.width + after.width + 12, max(im.height, after.height)), "#ebebeb"
        )
        pair.paste(im, (0, 0))
        pair.paste(after, (im.width + 12, 0))
        return pair


def scan(src: InputSnapshot, plan: Plan, limits: Limits, target: Path, report: Report) -> str:
    with document(src, limits) as (reader, pdf):
        count = len(pdf) * (2 if plan.split else 1)
        if count > limits.pages:
            raise UserError("拆分后的页数超过上限。")
        with canvas(target, limits) as c:
            for i in range(len(pdf)):
                report(22 + 68 * i // len(pdf), f"正在增强第 {i + 1} / {len(pdf)} 页")
                with (
                    picture(src, reader, pdf, i, limits) as (state, image),
                    enhance(image, plan, limits) as clean,
                ):
                    x = round(clean.width * plan.split / 100)
                    edges = [0, x, clean.width] if plan.split else [0, clean.width]
                    w, h = PageView(state).size
                    for left, right in zip(edges, edges[1:], strict=False):
                        if right <= left:
                            raise UserError("分割后页面为空。")
                        with clean.crop((left, 0, right, clean.height)) as part:
                            pw, ph = w * part.width / image.width, h * part.height / image.height
                            c.setPageSize((pw, ph))
                            c.drawImage(ImageReader(part), 0, 0, pw, ph)
                            c.showPage()
    verify_pdf(target, count, limits)
    return f"已生成 {count} 页静态扫描副本，可继续做 OCR。"
