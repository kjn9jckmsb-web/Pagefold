"""批注、手写签名和脱敏共用原始 PDF 用户空间。"""

import math
from collections.abc import Sequence
from dataclasses import dataclass

from .model import UserError
from .page_editor import Box, PageState, PageView, Point


@dataclass(frozen=True, slots=True)
class Mark:
    page: int
    box: Box
    text: str = ""
    ink: Sequence[Point] = ()

    def __post_init__(self) -> None:
        if type(self.page) is not int or self.page < 0 or not isinstance(self.box, Box):
            raise UserError("标记位置无效。")
        if (
            type(self.text) is not str
            or len(self.text) > 500
            or any(not c.isprintable() for c in self.text)
        ):
            raise UserError("批注最多 500 个可打印字符。")
        if not isinstance(self.ink, (list, tuple)) or len(self.ink) > 3000 or len(self.ink) == 1:
            raise UserError("笔迹点数无效。")
        points: list[Point] = []
        b = self.box
        for point in self.ink:
            if (
                not isinstance(point, (tuple, list))
                or len(point) != 2
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in point)
            ):
                raise UserError("笔迹坐标无效。")
            x, y = point
            if not b.left <= x <= b.right or not b.bottom <= y <= b.top:
                raise UserError("笔迹超出选区。")
            points.append((x, y))
        object.__setattr__(self, "ink", tuple(points))

    def bounds(self, state: PageState) -> Box:
        if self.page != state.page_id.source_index or not state.visible.contains(self.box):
            raise UserError("标记超出当前页面范围。")
        view = PageView(state)
        a, b = view.to_screen(self.box.left, self.box.bottom)
        c, d = view.to_screen(self.box.right, self.box.top)
        return Box(min(a, c), min(b, d), max(a, c), max(b, d))


def validate(marks: Sequence[Mark], total: int, kind: str) -> None:
    if not 1 <= len(marks) <= 200 or sum(len(m.ink) for m in marks) > 4000:
        raise UserError("请添加标记，每次最多 200 处或 4000 个笔迹点。")
    if any(
        m.page >= total or bool(m.ink) != (kind == "ink") or (m.text and kind != "note")
        for m in marks
    ):
        raise UserError("标记类型或页码与操作不符。")
