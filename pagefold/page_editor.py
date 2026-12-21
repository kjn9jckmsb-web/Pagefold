"""单文档页面编辑计划与坐标变换。页面索引从零开始，不依赖 GUI 或 PDF 库。"""

import math
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace

from .model import LIMIT_RULES, UserError

type Point = tuple[float, float]


def _number(value: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError as exc:
            raise UserError("页面坐标超出范围。") from exc
    raise UserError("页面坐标或缩放比例无效。")


def _angle(degrees: int) -> int:
    if type(degrees) is not int or degrees % 90:
        raise UserError("旋转角度必须是 90 度的整数倍。")
    return degrees % 360


@dataclass(frozen=True, slots=True)
class Box:
    """PDF 原始用户空间的矩形，原点可为负数。"""

    left: float
    bottom: float
    right: float
    top: float

    def __post_init__(self) -> None:
        for key in ("left", "bottom", "right", "top"):
            object.__setattr__(self, key, _number(getattr(self, key)))
        if not (0 < self.width <= 100_000 and 0 < self.height <= 100_000):
            raise UserError("页面矩形为空、方向错误或尺寸过大。")

    @property
    def width(self) -> float:
        return self.right - self.left

    @property
    def height(self) -> float:
        return self.top - self.bottom

    def contains(self, other: "Box") -> bool:
        return (
            self.left <= other.left
            and other.right <= self.right
            and self.bottom <= other.bottom
            and other.top <= self.top
        )

    def intersect(self, other: "Box") -> "Box":
        return Box(
            max(self.left, other.left),
            max(self.bottom, other.bottom),
            min(self.right, other.right),
            min(self.top, other.top),
        )


@dataclass(frozen=True, slots=True)
class PageId:
    digest: str
    source_index: int

    def __post_init__(self) -> None:
        if not isinstance(self.digest, str) or not re.fullmatch("[a-f0-9]{64}", self.digest):
            raise UserError("页面来源摘要无效。")
        if (
            type(self.source_index) is not int
            or not 0 <= self.source_index < LIMIT_RULES["max_pages"].maximum
        ):
            raise UserError("原始页号无效。")


@dataclass(frozen=True, slots=True)
class PageState:
    page_id: PageId
    original_box: Box
    rotation: int = 0
    user_unit: float = 1.0
    crop: Box | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.page_id, PageId) or not isinstance(self.original_box, Box):
            raise UserError("页面来源或原始边界无效。")
        unit = _number(self.user_unit)
        if not 0 < unit <= 75_000:
            raise UserError("PDF 页面单位无效。")
        object.__setattr__(self, "user_unit", unit)
        object.__setattr__(self, "rotation", _angle(self.rotation))
        if self.crop is not None:
            if not isinstance(self.crop, Box) or not self.original_box.contains(self.crop):
                raise UserError("裁剪区域超出原页面可视范围。")
            if self.crop == self.original_box:
                object.__setattr__(self, "crop", None)

    @property
    def visible(self) -> Box:
        return self.crop or self.original_box


def _offset(value: float, origin: float, length: float, scale: float) -> float:
    # 在屏幕坐标中先判断边界。缩略图偏移量远大于宽高时，先做减法会放大舍入误差。
    end = origin + length * scale
    if not origin <= _number(value) <= end:
        raise UserError("坐标超出当前页面范围。")
    return length if value == end else (value - origin) / scale


@dataclass(frozen=True, slots=True)
class PageView:
    """zoom 是每个 PDF 点的显示像素数，left、top 是页面在视口内的左上角。"""

    page: PageState
    zoom: float = 1.0
    left: float = 0.0
    top: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.page, PageState):
            raise UserError("页面状态无效。")
        for key in ("zoom", "left", "top"):
            object.__setattr__(self, key, _number(getattr(self, key)))
        if self.zoom <= 0:
            raise UserError("缩放比例必须为正数。")
        w, h = self.size
        if not (self.left < self.left + w < math.inf and self.top < self.top + h < math.inf):
            raise UserError("缩放后的页面尺寸无效。")

    @property
    def scale(self) -> float:
        return self.zoom * self.page.user_unit

    @property
    def _dimensions(self) -> Point:
        box = self.page.visible
        if self.page.rotation in (90, 270):
            return box.height, box.width
        return box.width, box.height

    @property
    def size(self) -> Point:
        w, h = self._dimensions
        return w * self.scale, h * self.scale

    def to_screen(self, x: float, y: float) -> Point:
        box = self.page.visible
        if not (box.left <= _number(x) <= box.right and box.bottom <= _number(y) <= box.top):
            raise UserError("坐标超出当前页面范围。")
        u, v = x - box.left, y - box.bottom
        # PDF 的 Y 轴向上，视口的 Y 轴向下。/Rotate 表示顺时针显示旋转。
        match self.page.rotation:
            case 0:
                a, b = u, box.height - v
            case 90:
                a, b = v, u
            case 180:
                a, b = box.width - u, v
            case _:
                a, b = box.height - v, box.width - u
        return self.left + a * self.scale, self.top + b * self.scale

    def to_pdf(self, x: float, y: float) -> Point:
        box = self.page.visible
        w, h = self._dimensions
        a = _offset(x, self.left, w, self.scale)
        b = _offset(y, self.top, h, self.scale)
        match self.page.rotation:
            case 0:
                u, v = a, box.height - b
            case 90:
                u, v = b, a
            case 180:
                u, v = box.width - a, b
            case _:
                u, v = box.width - b, box.height - a
        return (
            box.right if u >= box.width else max(box.left, box.left + u),
            box.top if v >= box.height else max(box.bottom, box.bottom + v),
        )

    def selection(self, start: Point, end: Point) -> Box:
        x1, y1 = self.to_pdf(*start)
        x2, y2 = self.to_pdf(*end)
        return Box(min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


@dataclass(frozen=True, slots=True)
class PagePlan:
    """单份源文档的完整排列。当前版本禁止通过省略、重复页面来隐式删页或复制。"""

    pages: Sequence[PageState]
    revision: int = 0

    def __post_init__(self) -> None:
        if type(self.revision) is not int or self.revision < 0:
            raise UserError("页面编辑版本无效。")
        if (
            not isinstance(self.pages, Sequence)
            or not 1 <= len(self.pages) <= LIMIT_RULES["max_pages"].maximum
        ):
            raise UserError("页面数量无效。")
        pages = tuple(self.pages)
        if not all(isinstance(page, PageState) for page in pages):
            raise UserError("编辑计划包含无效页面。")
        if len({page.page_id.digest for page in pages}) != 1 or {
            page.page_id.source_index for page in pages
        } != set(range(len(pages))):
            raise UserError("页面必须来自同一文档，且不得缺失或重复。")
        object.__setattr__(self, "pages", pages)

    @property
    def digest(self) -> str:
        return self.pages[0].page_id.digest


class PageEditor:
    """只记录编辑状态，历史之间共享未改变的页面，不保存 PDF 数据或缩略图。"""

    def __init__(self, plan: PagePlan, *, history_limit: int = 100) -> None:
        if not isinstance(plan, PagePlan):
            raise UserError("页面计划无效。")
        if type(history_limit) is not int or not 1 <= history_limit <= 1000:
            raise UserError("撤销历史长度必须在 1 至 1000 之间。")
        self._plan = plan
        self._undo: deque[PagePlan] = deque(maxlen=history_limit)
        self._redo: deque[PagePlan] = deque(maxlen=history_limit)

    @property
    def plan(self) -> PagePlan:
        return self._plan

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def _index(self, page_id: PageId) -> int:
        for index, page in enumerate(self._plan.pages):
            if page.page_id == page_id:
                return index
        raise UserError("找不到对应的原始页面。")

    def _commit(self, pages: Sequence[PageState]) -> None:
        updated = PagePlan(pages, self._plan.revision + 1)
        if updated.pages != self._plan.pages:
            self._undo.append(self._plan)
            self._redo.clear()
            self._plan = updated

    def move(self, page_id: PageId, destination: int) -> None:
        """destination 是移动完成后的零基索引。"""
        pages = list(self._plan.pages)
        if type(destination) is not int or not 0 <= destination < len(pages):
            raise UserError("移动目标超出页面范围。")
        pages.insert(destination, pages.pop(self._index(page_id)))
        self._commit(pages)

    def reorder(self, order: Sequence[PageId]) -> None:
        by_id = {page.page_id: page for page in self._plan.pages}
        if len(order) != len(by_id) or any(
            not isinstance(key, PageId) or key not in by_id for key in order
        ):
            raise UserError("新页序必须完整且属于当前文档。")
        self._commit([by_id[key] for key in order])

    def rotate(self, page_id: PageId, degrees: int) -> None:
        pages = list(self._plan.pages)
        index = self._index(page_id)
        page = pages[index]
        pages[index] = replace(page, rotation=page.rotation + _angle(degrees))
        self._commit(pages)

    def crop(self, page_id: PageId, box: Box | None) -> None:
        """传入原页坐标，None 恢复原可视范围。裁剪不会移除框外内容。"""
        pages = list(self._plan.pages)
        index = self._index(page_id)
        pages[index] = replace(pages[index], crop=box)
        self._commit(pages)

    def _restore(self, source: deque[PagePlan], target: deque[PagePlan]) -> bool:
        if not source:
            return False
        # 即使返回到相同布局也生成新版本，防止迟到的预览写回已撤销的编辑。
        updated = replace(source[-1], revision=self._plan.revision + 1)
        target.append(self._plan)
        source.pop()
        self._plan = updated
        return True

    def undo(self) -> bool:
        return self._restore(self._undo, self._redo)

    def redo(self) -> bool:
        return self._restore(self._redo, self._undo)
