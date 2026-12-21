"""只把清除后的 RGB 像素写入新文件。输出模板没有复制源 PDF 对象的入口。"""

import hashlib
import math
import zlib
from collections.abc import Buffer, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pypdfium2 as pdfium
from pypdf import PdfReader
from pypdf.generic import DictionaryObject, StreamObject

from .documents import open_pdf
from .images import _dimensions, _render_document
from .marks import Mark, validate
from .model import Limits, Report, Tool, UserError
from .page_editor import PageId, PageState, PageView
from .page_export import _OutputFile, _page
from .preview_renderer import _verify_box
from .sources import InputSnapshot

type Region = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class Proof:
    width: int
    height: int
    size: tuple[float, float]
    regions: Sequence[Region]
    digest: bytes

    def commands(self) -> bytes:
        w, h = self.size
        return f"q {w:.6f} 0 0 {h:.6f} 0 0 cm /Im Do Q".encode("ascii")


def _check(condition: bool) -> None:
    if not condition:
        raise UserError("脱敏安全复核未通过，未发布文件。")


def raster(
    page: pdfium.PdfPage, state: PageState, scale: float, limits: Limits
) -> tuple[int, int, bytearray]:
    _verify_box(page, state.visible)
    _check(page.get_rotation() == state.rotation)
    w, h = page.get_size()
    _check(
        all(
            math.isclose(a * state.user_unit, b, rel_tol=1e-5)
            for a, b in zip((w, h), PageView(state).size, strict=True)
        )
    )
    width, height = math.ceil(w * scale), math.ceil(h * scale)
    _dimensions(width, height, limits.pixels)
    with closing(page.render(scale=scale, draw_annots=True, rev_byteorder=True)) as bitmap:
        _check(
            (bitmap.mode, bitmap.width, bitmap.height, bitmap.stride)
            == ("RGB", width, height, width * 3)
        )
        return width, height, bytearray(bitmap.buffer)


def _erase(
    page: pdfium.PdfPage, state: PageState, marks: Sequence[Mark], limits: Limits
) -> tuple[Proof, bytes]:
    size = PageView(state).size
    _check(all(1 <= v <= 14400 for v in size))
    width, height, pixels = raster(page, state, 2 * state.user_unit, limits)
    sx, sy = width / size[0], height / size[1]
    regions: list[Region] = []
    for mark in marks:
        if mark.page != state.page_id.source_index:
            continue
        b = mark.bounds(state)
        x, y = math.floor(b.left * sx), math.floor(b.bottom * sy)
        r, t = math.ceil(b.right * sx), math.ceil(b.top * sy)
        _check(0 <= x < r <= width and 0 <= y < t <= height)
        regions.append((x, y, r, t))
        # 额外清除三像素，防止取整或图像插值留下边缘。
        start, end = max(0, x - 3), min(width, r + 3)
        black = bytes(3 * (end - start))
        for row in range(max(0, y - 3), min(height, t + 3)):
            offset = 3 * (row * width + start)
            pixels[offset : offset + len(black)] = black
    proof = Proof(width, height, size, regions, hashlib.sha256(pixels).digest())
    return proof, zlib.compress(pixels)


class _SealedOutput(_OutputFile):
    """流式记下发出的完整字节，连交叉引用间隙和尾部也纳入复核。"""

    def __init__(self, target: Path, budget: int, report: Report) -> None:
        super().__init__(target, budget, report)
        self.digest = hashlib.sha256()

    def write(self, data: Buffer, /) -> int:
        count = super().write(data)
        self.digest.update(data)
        return count


class _CleanPDF:
    def __init__(self, stream: _OutputFile, count: int) -> None:
        self.file = stream
        self.offsets: list[int] = []
        stream.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        self.obj("<< /Type /Catalog /Pages 2 0 R >>")
        kids = " ".join(f"{3 + 3 * i} 0 R" for i in range(count))
        self.obj(f"<< /Type /Pages /Kids [{kids}] /Count {count} >>")

    def obj(self, head: str, data: bytes | None = None) -> None:
        self.offsets.append(self.file.tell())
        self.file.write(f"{len(self.offsets)} 0 obj\n{head}".encode("ascii"))
        if data is not None:
            self.file.write(f" /Length {len(data)} >>\nstream\n".encode("ascii"))
            self.file.write(data)
            self.file.write(b"\nendstream")
        self.file.write(b"\nendobj\n")

    def append(self, p: Proof, data: bytes) -> None:
        n = len(self.offsets) + 1
        w, h = p.size
        self.obj(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w:.6f} {h:.6f}] "
            f"/Resources << /XObject << /Im {n + 2} 0 R >> >> /Contents {n + 1} 0 R >>"
        )
        self.obj("<<", p.commands())
        self.obj(
            f"<< /Type /XObject /Subtype /Image /Width {p.width} /Height {p.height} "
            "/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode",
            data,
        )

    def finish(self) -> None:
        pos = self.file.tell()
        count = len(self.offsets) + 1
        entries = "".join(f"{x:010d} 00000 n \n" for x in self.offsets)
        self.file.write(
            f"xref\n0 {count}\n0000000000 65535 f \n{entries}trailer\n<< /Size {count} /Root 1 0 R >>\nstartxref\n{pos}\n%%EOF\n".encode(
                "ascii"
            )
        )


def _verify(target: Path, proofs: Sequence[Proof], expected: bytes, report: Report) -> None:
    n = len(proofs)
    actual = hashlib.sha256()
    with target.open("rb") as saved:
        while block := saved.read(1024 * 1024):
            report(79, "正在核对完整输出")
            actual.update(block)
    _check(actual.digest() == expected)
    with (
        target.open("rb") as stream,
        PdfReader(stream, strict=True) as doc,
        _render_document(str(target)) as rendered,
    ):
        _check(len(rendered) == len(doc.pages) == n and set(doc.trailer) == {"/Root", "/Size"})
        tree = doc.root_object["/Pages"]
        _check(
            set(doc.root_object) == {"/Type", "/Pages"}
            and isinstance(tree, DictionaryObject)
            and set(tree) == {"/Type", "/Kids", "/Count"}
        )
        _check(
            set(doc.xref.get(0, {})) == set(range(1, 3 + 3 * n))
            and not doc.xref_objStm
            and set(doc.xref) <= {0, 65535}
        )
        for i, p in enumerate(proofs):
            report(80 + 16 * i // n, "正在核对对象、解压像素和独立渲染")
            page = doc.pages[i]
            _check(set(page) == {"/Type", "/Parent", "/MediaBox", "/Resources", "/Contents"})
            resources = page["/Resources"]
            if not isinstance(resources, DictionaryObject) or set(resources) != {"/XObject"}:
                raise UserError("存在额外的页面资源。")
            objects = resources["/XObject"]
            if not isinstance(objects, DictionaryObject) or set(objects) != {"/Im"}:
                raise UserError("存在额外的图像资源。")
            image = objects["/Im"]
            content = page["/Contents"]
            _check(
                page.indirect_reference is not None and page.indirect_reference.idnum == 3 + i * 3
            )
            _check(
                page.raw_get("/Contents").indirect_reference.idnum == 4 + i * 3
                and objects.raw_get("/Im").indirect_reference.idnum == 5 + i * 3
            )
            _check(
                isinstance(content, StreamObject)
                and not content
                and content.get_data() == p.commands()
                and not page.extract_text()
            )
            if not isinstance(image, StreamObject):
                raise UserError("未找到图像流。")
            _check(image.get("/Type") == "/XObject" and image.get("/Subtype") == "/Image")
            _check(
                set(image)
                == {
                    "/Type",
                    "/Subtype",
                    "/Width",
                    "/Height",
                    "/ColorSpace",
                    "/BitsPerComponent",
                    "/Filter",
                }
            )
            _check(
                (
                    image.get("/Width"),
                    image.get("/Height"),
                    image.get("/ColorSpace"),
                    image.get("/BitsPerComponent"),
                    image.get("/Filter"),
                )
                == (p.width, p.height, "/DeviceRGB", 8, "/FlateDecode")
            )
            _check(hashlib.sha256(image.get_data()).digest() == p.digest)
            with closing(rendered[i]) as other:
                _check(
                    all(
                        math.isclose(a, b, rel_tol=1e-5)
                        for a, b in zip(other.get_size(), p.size, strict=True)
                    )
                )
                with closing(other.render(scale=2, rev_byteorder=True)) as bitmap:
                    _check(bitmap.mode == "RGB" and bitmap.stride == 3 * bitmap.width)
                    pixels = memoryview(bitmap.buffer).cast("B")
                    for x, y, r, t in p.regions:
                        for row in range(y, t):
                            pos = 3 * (row * bitmap.width + x)
                            _check(pixels[pos : pos + 3 * (r - x)] == bytes(3 * (r - x)))
            # 不在解析器中累计整份文档的解压位图。
            doc.resolved_objects.pop((0, 5 + i * 3), None)


def redact(
    source: InputSnapshot, marks: Sequence[Mark], limits: Limits, target: Path, report: Report
) -> str:
    proofs: list[Proof] = []
    with open_pdf(source, Tool.SPLIT, limits.pages) as reader, _render_document(source) as pages:
        count = len(reader.pages)
        validate(marks, count, "redact")
        _check(count == len(pages))
        if any(k in reader.root_object for k in ("/OpenAction", "/AA", "/Collection")):
            raise UserError("请先移除交互动作或文件包。")
        progress = 22
        with _SealedOutput(
            target, limits.output_bytes, lambda p, m: report(progress, "正在写入脱敏副本")
        ) as out:
            writer = _CleanPDF(out, count)
            for i, obj in enumerate(reader.pages):
                progress = 23 + 56 * i // count
                report(progress, f"正在清除并重建第 {i + 1} / {count} 页")
                if "/AA" in obj or any(
                    a.get_object().get("/Subtype")
                    in ("/RichMedia", "/Movie", "/3D", "/Screen", "/Sound")
                    for a in obj.annotations or []
                ):
                    raise UserError("不支持带有动态交互内容的页面。")
                with closing(pages[i]) as page:
                    proof, data = _erase(page, _page(obj, PageId(source.digest, i)), marks, limits)
                writer.append(proof, data)
                proofs.append(proof)
            writer.finish()
    _verify(target, proofs, out.digest.digest(), report)
    return f"已清除 {len(marks)} 处区域，全部 {count} 页已重建为静态图片。"
