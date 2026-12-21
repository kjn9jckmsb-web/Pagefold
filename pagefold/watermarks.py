"""移除页面上独立绘制的水印。只改副本中的目标页，不以颜色覆盖原件。"""

from typing import Any

from pypdf import PageObject, PdfWriter
from pypdf.generic import ArrayObject, ContentStream, DictionaryObject, NameObject
from pypdf.generic._font import Font

from .model import UserError

# pypdf 的操作数通常为列表，内联图片则以字典表示。
type Operations = list[tuple[Any, bytes]]
_LEGACY_START = b"q cm re W n cm BT Tf TL ET cm rg".split()
_LEGACY_END = b"BT Tm Tf TL Tj T* ET Q".split()
_DRAW = set(b"Tj TJ ' \" Do S s f F f* B B* b b* sh".split()) | {b"INLINE IMAGE"}


def _dictionary(item: object) -> DictionaryObject:
    if isinstance(item, DictionaryObject):
        return item
    return DictionaryObject()


def _legacy_end(ops: Operations, start: int) -> int | None:
    """v1.0 没有显式水印标签。只接受完整的裁剪、变换、着色和单行绘制序列。"""
    middle = start + len(_LEGACY_START)
    if len(ops) < middle + len(_LEGACY_END):
        return None
    if [op for _, op in ops[start:middle]] != _LEGACY_START:
        return None
    if ops[middle - 1][0] != [0.68, 0.13, 0.09]:
        return None
    if ops[middle][1] == b"gs":
        middle += 1
    end = middle + len(_LEGACY_END)
    if [op for _, op in ops[middle:end]] != _LEGACY_END:
        return None
    rect, matrix = ops[start + 2][0], ops[start + 10][0]
    if len(rect) != 4 or len(matrix) != 6 or rect[:2] != [0, 0]:
        return None
    if any(abs(float(matrix[i + 4]) * 2 - float(rect[i + 2])) > 0.02 for i in range(2)):
        return None
    font, position = ops[middle + 2][0], ops[middle + 1][0]
    if len(font) != 2 or len(position) != 6 or position[:4] != [1, 0, 0, 1]:
        return None
    if abs(float(position[5]) + 0.34 * float(font[1])) > 0.01:
        return None
    return end


def _is_watermark(args: list[object], properties: DictionaryObject) -> bool:
    if len(args) != 2:
        return False
    tag, props = args
    if isinstance(props, NameObject) and props in properties:
        props = properties[props]
    if not isinstance(props, DictionaryObject):
        return False
    if tag == "/Artifact":
        return props.get("/Subtype") == "/Watermark"
    if tag == "/OC" and props.get("/Type") == "/OCG":
        return str(props.get("/Name", "")).strip().casefold() in {"watermark", "水印"}
    return False


def _marked_end(ops: Operations, start: int) -> int:
    # 不跨越未配对的图形状态或文字对象，否则后面的正文也可能移位。
    depth, graphics, text = 1, 0, 0
    for index in range(start + 1, len(ops)):
        op = ops[index][1]
        if op in (b"BMC", b"BDC"):
            depth += 1
        elif op == b"EMC":
            depth -= 1
            if depth == 0:
                if graphics == text == 0:
                    return index + 1
                break
        elif op in (b"q", b"Q"):
            graphics += 1 if op == b"q" else -1
        elif op in (b"BT", b"ET"):
            text += 1 if op == b"BT" else -1
        if min(graphics, text) < 0:
            break
    raise UserError("水印边界不完整，已停止处理以保护正文。")


def _automatic(ops: Operations, resources: DictionaryObject) -> tuple[Operations, int]:
    properties = _dictionary(resources.get("/Properties", DictionaryObject()).get_object())
    result: Operations = []
    index = count = 0
    while index < len(ops):
        args, op = ops[index]
        end = None
        if op == b"BDC" and _is_watermark(args, properties):
            end = _marked_end(ops, index)
            if not any(ops[i][1] in _DRAW for i in range(index + 1, end)):
                result.extend(ops[index:end])
                index = end
                continue
        elif op == b"q":
            end = _legacy_end(ops, index)
        if end is None:
            result.append(ops[index])
            index += 1
        else:
            index = end
            count += 1
    return result, count


def _decode(value: object, font: Font) -> str | None:
    """从原始字节按当前字体解码，不能把中文子集字形编号当成 Unicode。"""
    if not isinstance(value, bytes) or not font.interpretable:
        return None
    encoding = font.encoding
    if isinstance(encoding, str):
        try:
            raw = value.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            return None
    else:
        raw = "".join(encoding.get(byte, chr(byte)) for byte in value)
    return "".join(font.character_map.get(char, char) for char in raw)


def _exact(ops: Operations, resources: DictionaryObject, target: str) -> tuple[Operations, int]:
    fonts = _dictionary(resources.get("/Font", DictionaryObject()).get_object())
    cache: dict[str, Font] = {}
    current = ""
    stack: list[str] = []
    remove: set[int] = set()
    shown: list[int] = []
    parts: list[str] = []
    active = False
    count = 0
    for index, (args, op) in enumerate(ops):
        if op == b"q":
            stack.append(current)
        elif op == b"Q":
            current = stack.pop() if stack else ""
        elif op == b"Tf" and args:
            current = str(args[0])
        elif op == b"BT":
            shown, parts, active = [], [], True
        elif op == b"ET":
            if active and shown and "".join(parts).strip() == target:
                remove.update(shown)
                count += 1
            active = False
        elif active and op in (b"'", b'"'):
            # 这两类指令还会移动光标或更改间距，保持原对象不变。
            active = False
        elif active and op in (b"Tj", b"TJ"):
            if not args or current not in fonts:
                active = False
                continue
            if current not in cache:
                cache[current] = Font.from_font_resource(_dictionary(fonts[current]))
            values = args[0] if op == b"TJ" else args
            for value in values:
                if isinstance(value, (int, float)):
                    continue
                part = _decode(value, cache[current])
                if part is None:
                    active = False
                    break
                parts.append(part)
            shown.append(index)
    # 只去掉绘制指令，保留 Tf 等设置，后续文字块可能仍依赖这些设置。
    return [op for i, op in enumerate(ops) if i not in remove], count


def _remove_annotations(page: PageObject) -> int:
    annotations = page.annotations
    if not annotations:
        return 0
    keep = ArrayObject(
        ref for ref in annotations if ref.get_object().get("/Subtype") != "/Watermark"
    )
    removed = len(annotations) - len(keep)
    if removed:
        page[NameObject("/Annots")] = keep
    return removed


def remove_watermarks(page: PageObject, writer: PdfWriter, target: str) -> int:
    count = 0 if target else _remove_annotations(page)
    if "/Contents" not in page:
        return count
    resources = _dictionary(page.get("/Resources", DictionaryObject()).get_object())
    stream = ContentStream(page["/Contents"], writer, forced_encoding="bytes")
    if target:
        operations, removed = _exact(stream.operations, resources, target)
    else:
        operations, removed = _automatic(stream.operations, resources)
    if removed:
        stream.operations = operations
        # pypdf 延迟序列化操作列表，必须先物化内容再压缩，避免输出空白页。
        if not stream.get_data() and operations:
            raise UserError("重建页面内容失败，未生成文件。")
        # 直接替换可能会清空其他页引用的同一内容流。先解除当前页的引用。
        del page[NameObject("/Contents")]
        page.replace_contents(stream.flate_encode())
    return count + removed
