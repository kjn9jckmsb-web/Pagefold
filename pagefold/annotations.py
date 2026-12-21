"""导出带独立外观流的标准高亮和手写批注。手写笔迹不提供证书认证。"""

from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from .documents import open_pdf
from .marks import Mark, validate
from .model import Limits, Report, Tool, UserError
from .page_editor import PageId
from .page_export import _OutputFile, _page
from .sources import InputSnapshot


def _numbers(*values: float) -> ArrayObject:
    return ArrayObject(FloatObject(v) for v in values)


def _annotation(writer: PdfWriter, mark: Mark, pen: float) -> DictionaryObject:
    box = mark.box
    w, h = box.width, box.height
    a = DictionaryObject()
    a[NameObject("/Type")] = NameObject("/Annot")
    a[NameObject("/Subtype")] = NameObject("/Ink" if mark.ink else "/Highlight")
    a[NameObject("/Rect")] = _numbers(box.left, box.bottom, box.right, box.top)
    a[NameObject("/F")] = NumberObject(4)
    a[NameObject("/Contents")] = TextStringObject(mark.text)
    form = DecodedStreamObject()
    form[NameObject("/Type")] = NameObject("/XObject")
    form[NameObject("/Subtype")] = NameObject("/Form")
    form[NameObject("/BBox")] = _numbers(0, 0, w, h)
    resources = DictionaryObject()
    form[NameObject("/Resources")] = resources
    if mark.ink:
        a[NameObject("/InkList")] = ArrayObject(
            [_numbers(*(v for point in mark.ink for v in point))]
        )
        a[NameObject("/C")] = _numbers(0.08, 0.17, 0.36)
        a[NameObject("/BS")] = DictionaryObject({NameObject("/W"): FloatObject(pen)})
        path = " ".join(
            f"{x - box.left:.6f} {y - box.bottom:.6f} {'l' if i else 'm'}"
            for i, (x, y) in enumerate(mark.ink)
        )
        command = f"q 0.08 0.17 0.36 RG {pen:.6f} w 1 J 1 j {path} S Q"
    else:
        a[NameObject("/QuadPoints")] = _numbers(
            box.left, box.top, box.right, box.top, box.left, box.bottom, box.right, box.bottom
        )
        a[NameObject("/C")] = _numbers(1, 0.8, 0)
        a[NameObject("/CA")] = FloatObject(0.42)
        gs = DictionaryObject(
            {NameObject("/ca"): FloatObject(0.42), NameObject("/BM"): NameObject("/Multiply")}
        )
        resources[NameObject("/ExtGState")] = DictionaryObject({NameObject("/G"): gs})
        command = f"q /G gs 1 0.8 0 rg 0 0 {w:.6f} {h:.6f} re f Q"
    form.set_data(command.encode("ascii"))
    a[NameObject("/AP")] = DictionaryObject({NameObject("/N"): writer._add_object(form)})
    return a


def annotate(
    source: InputSnapshot,
    marks: Sequence[Mark],
    signature: bool,
    limits: Limits,
    target: Path,
    report: Report,
) -> str:
    with open_pdf(source, Tool.SPLIT, limits.pages) as reader:
        count = len(reader.pages)
        validate(marks, count, "ink" if signature else "note")
        report(23, "正在复制原稿")
        positions: list[int] = []
        with closing(PdfWriter(clone_from=reader)) as writer:
            for i, m in enumerate(marks):
                report(25 + 58 * i // len(marks), f"正在写入第 {m.page + 1} 页标记")
                page = writer.pages[m.page]
                state = _page(page, PageId(source.digest, m.page))
                m.bounds(state)
                entries = ArrayObject(page.annotations or [])
                positions.append(len(entries))
                entries.append(writer._add_object(_annotation(writer, m, 1.7 / state.user_unit)))
                page.annotations = entries
            report(85, "正在保存批注副本")
            with _OutputFile(target, limits.output_bytes, report) as out:
                writer.write(out)
    with target.open("rb") as stream, PdfReader(stream) as doc:
        if len(doc.pages) != count:
            raise UserError("批注副本页数不符。")
        for i, m in enumerate(marks):
            report(87 + 8 * i // len(marks), "正在重新打开并核对批注")
            reopened = doc.pages[m.page].annotations
            if not reopened or positions[i] >= len(reopened):
                raise UserError("无法重新打开批注。")
            entry = reopened[positions[i]].get_object()
            b = m.box
            if (
                entry.get("/Subtype") != ("/Ink" if signature else "/Highlight")
                or entry.get("/Contents") != m.text
                or "/AP" not in entry
                # 写入器按 PDF 数值精度序列化，逐项和同样精度的预期坐标核对。
                or entry["/Rect"]
                != [float(FloatObject(v).myrepr()) for v in (b.left, b.bottom, b.right, b.top)]
                or (
                    signature
                    and entry.get("/InkList")
                    != [[float(FloatObject(v).myrepr()) for point in m.ink for v in point]]
                )
            ):
                raise UserError("批注内容或位置发生变化。")
    return (
        "已保存可见手写签名，不含数字证书。" if signature else f"已保存 {len(marks)} 处高亮与批注。"
    )
