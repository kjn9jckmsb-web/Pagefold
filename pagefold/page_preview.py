"""页面预览的视口调度与 RGB 缓存。只有任务票据的取消信号跨线程共享。"""

import math
from collections import OrderedDict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from threading import Event

from .model import LIMIT_RULES, Report, UserError
from .page_editor import PagePlan, PageState

MAX_VISIBLE = 64
MAX_BATCH = 8
# RGB24 每像素 3 字节。即使按 Base64 编码，单批图像也最多占 6 MiB。
MAX_PIXELS = 1536 * 1024
MAX_CACHE_BYTES = 64 * 1024**2
MAX_ENTRIES = 256


def _integer(value: int, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


@dataclass(frozen=True, slots=True)
class PreviewSize:
    """像素边界及可选的每 PDF 点像素数上限。未指定缩放时适应边界。"""

    width: int
    height: int
    zoom: float | None = None

    def __post_init__(self) -> None:
        if not (
            _integer(self.width, 1, 4096)
            and _integer(self.height, 1, 4096)
            and self.pixels <= MAX_PIXELS
        ):
            raise UserError("预览尺寸无效或超出像素上限。")
        if self.zoom is not None and not (type(self.zoom) in (float, int) and 0 < self.zoom <= 64):
            raise UserError("预览缩放比例无效。")

    @property
    def pixels(self) -> int:
        return self.width * self.height


THUMBNAIL = PreviewSize(144, 192)
DETAIL = PreviewSize(1024, 1280)


@dataclass(frozen=True, slots=True)
class PreviewKey:
    # PageState 同时涵盖原件摘要、原始页号、页面单位、绝对旋转角和裁剪区域。
    page: PageState
    revision: int
    size: PreviewSize

    def __post_init__(self) -> None:
        if (
            not isinstance(self.page, PageState)
            or not isinstance(self.size, PreviewSize)
            or type(self.revision) is not int
            or self.revision < 0
        ):
            raise UserError("预览页面或编辑版本无效。")

    def scale(self, width: float, height: float) -> float:
        """按渲染器实际的旋转后尺寸计算，避免单精度边界导致多分配一行。"""
        if not (0 < width <= 100_000 and 0 < height <= 100_000):
            raise UserError("渲染页面的尺寸无效。")
        scale = min(self.size.width / width, self.size.height / height)
        if self.size.zoom is not None:
            scale = min(scale, self.size.zoom * self.page.user_unit)
        if not math.isfinite(scale) or min(width, height) * scale <= 0:
            raise UserError("页面缩放超出渲染范围。")
        if width * scale > self.size.width or height * scale > self.size.height:
            scale = math.nextafter(scale, 0.0)
        return scale


@dataclass(frozen=True, slots=True)
class PreviewFrame:
    key: PreviewKey
    width: int
    height: int
    rgb: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not (
            isinstance(self.key, PreviewKey)
            and _integer(self.width, 1, self.key.size.width)
            and _integer(self.height, 1, self.key.size.height)
            and type(self.rgb) is bytes
            and len(self.rgb) == 3 * self.width * self.height
        ):
            raise UserError("预览像素数据与尺寸不符。")


@dataclass(frozen=True, slots=True)
class PreviewBatch:
    """工作进程只需要本批页面，不接收完整编辑历史或视口对象。"""

    page_count: int
    keys: Sequence[PreviewKey]

    def __post_init__(self) -> None:
        if (
            not _integer(self.page_count, 1, LIMIT_RULES["max_pages"].maximum)
            or not isinstance(self.keys, Sequence)
            or not 1 <= len(self.keys) <= MAX_BATCH
        ):
            raise UserError("预览批次大小或页数无效。")
        keys = tuple(self.keys)
        if not all(isinstance(key, PreviewKey) for key in keys):
            raise UserError("无效的预览项。")
        if (
            len({key.page.page_id.digest for key in keys}) != 1
            or len({key.revision for key in keys}) != 1
            or len({key.page.page_id for key in keys}) != len(keys)
            or any(key.page.page_id.source_index >= self.page_count for key in keys)
            or sum(key.size.pixels for key in keys) > MAX_PIXELS
        ):
            raise UserError("预览批次的来源、版本、页号或像素总量无效。")
        object.__setattr__(self, "keys", keys)


@dataclass(frozen=True, slots=True, eq=False)
class PreviewTicket:
    """每次派发都有独立身份。即使从 A 切到 B 再回到 A，旧回调也不能提交。"""

    batch: PreviewBatch
    _stop: Event = field(default_factory=Event, init=False, repr=False)

    @property
    def cancelled(self) -> bool:
        return self._stop.is_set()

    def cancel(self) -> None:
        self._stop.set()

    def guarded(self, report: Report) -> Report:
        def checkpoint(percent: int, message: str) -> None:
            if self.cancelled:
                raise UserError("页面预览已取消。")
            report(percent, message)
            if self.cancelled:
                raise UserError("页面预览已取消。")

        return checkpoint


class PreviewSession:
    """由视图所属线程串行调用。任务队列在工作进程空闲时取下一批。"""

    def __init__(self, cache_bytes: int = 16 * 1024**2) -> None:
        if not _integer(cache_bytes, 0, MAX_CACHE_BYTES):
            raise UserError("预览缓存上限无效。")
        self._budget = cache_bytes
        self._cache: OrderedDict[PreviewKey, PreviewFrame] = OrderedDict()
        self._used = 0
        self._count = 0
        self._pending: deque[PreviewBatch] = deque()
        self._active: PreviewTicket | None = None
        self._wanted: Sequence[PreviewKey] = ()

    @property
    def cached_bytes(self) -> int:
        return self._used

    def cached(self, key: PreviewKey) -> PreviewFrame | None:
        frame = self._cache.get(key)
        if frame is not None:
            self._cache.move_to_end(key)
        return frame

    def cancel(self) -> None:
        if self._active is not None:
            self._active.cancel()
            self._active = None
        self._pending.clear()
        self._wanted = ()

    def clear(self) -> None:
        """隐藏工作区或关闭文档时释放全部像素和待办请求。"""
        self.cancel()
        self._cache.clear()
        self._used = 0
        self._count = 0

    def update(
        self,
        plan: PagePlan,
        first: int,
        stop: int,
        *,
        selected: int | None = None,
        thumbnail: PreviewSize = THUMBNAIL,
        detail: PreviewSize = DETAIL,
        prefetch: int = 1,
    ) -> Sequence[PreviewKey]:
        """按显示索引请求 [first, stop)，选中页大图单独优先返回。"""
        if not isinstance(plan, PagePlan):
            raise UserError("页面计划无效。")
        count = len(plan.pages)
        if not (
            _integer(first, 0, count)
            and _integer(stop, first, min(count, first + MAX_VISIBLE))
            and (selected is None or _integer(selected, 0, count - 1))
            and _integer(prefetch, 0, 2)
            and isinstance(thumbnail, PreviewSize)
            and isinstance(detail, PreviewSize)
        ):
            raise UserError("预览视口或选中页无效。")

        def key(index: int, size: PreviewSize) -> PreviewKey:
            return PreviewKey(plan.pages[index], plan.revision, size)

        large = key(selected, detail) if selected is not None else None
        indices = list(range(first, stop))
        if first < stop:
            for offset in range(1, prefetch + 1):
                indices.extend(i for i in (first - offset, stop - 1 + offset) if 0 <= i < count)
        small = [key(i, thumbnail) for i in indices]
        wanted = tuple(dict.fromkeys(([large] if large else []) + small))
        if self._cache:
            previous = next(iter(self._cache))
            if (previous.page.page_id.digest, previous.revision) != (plan.digest, plan.revision):
                self.clear()
        if count == self._count and wanted == self._wanted and (self._active or self._pending):
            return wanted

        self.cancel()
        self._count = count
        self._wanted = wanted
        # 每次视口变更只排一次缺失项。缓存小于视口或被禁用时也能正常结束。
        group: list[PreviewKey] = []
        pixels = 0
        for item in wanted:
            if self.cached(item) is not None:
                continue
            if item == large:
                self._pending.append(PreviewBatch(count, [item]))
                continue
            if len(group) == MAX_BATCH or pixels + item.size.pixels > MAX_PIXELS:
                self._pending.append(PreviewBatch(count, group))
                group = []
                pixels = 0
            group.append(item)
            pixels += item.size.pixels
        if group:
            self._pending.append(PreviewBatch(count, group))
        return wanted

    def take(self) -> PreviewTicket | None:
        if self._active is not None or not self._pending:
            return None
        self._active = PreviewTicket(self._pending.popleft())
        return self._active

    def fail(self, ticket: PreviewTicket) -> None:
        if ticket is self._active:
            self.cancel()

    def accept(self, ticket: PreviewTicket, frames: Sequence[PreviewFrame]) -> bool:
        """仅完整且属于当前任务的结果可交给视图。超预算帧可以显示但不缓存。"""
        if ticket is not self._active:
            return False
        self._active = None
        if ticket.cancelled:
            return False
        if (
            not isinstance(frames, Sequence)
            or len(frames) != len(ticket.batch.keys)
            or not all(isinstance(frame, PreviewFrame) for frame in frames)
            or tuple(frame.key for frame in frames) != ticket.batch.keys
        ):
            self.cancel()
            raise UserError("预览结果与当前请求不匹配。")
        for frame in frames:
            cost = len(frame.rgb)
            if cost > self._budget:
                continue
            while self._used + cost > self._budget or len(self._cache) >= MAX_ENTRIES:
                _, old = self._cache.popitem(last=False)
                self._used -= len(old.rgb)
            self._cache[frame.key] = frame
            self._used += cost
        return True
