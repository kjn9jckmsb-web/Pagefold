"""虚拟缩略图网格与裁剪画布。只读页面计划和已有像素，不访问文件。"""

import math

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFocusEvent,
    QHideEvent,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
)
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QFrame, QWidget

from .model import UserError
from .page_editor import Box, PagePlan, PageState, PageView
from .page_preview import DETAIL, MAX_VISIBLE, THUMBNAIL, PreviewFrame, PreviewKey, PreviewSession
from .visual import ACCENT, MUTED


def _draw(painter: QPainter, target: QRectF, frame: PreviewFrame) -> None:
    # RGB 缓冲区由当前帧持有，绘制结束即释放包装对象，不再建立一份全量 QPixmap 缓存。
    image = QImage(
        frame.rgb, frame.width, frame.height, 3 * frame.width, QImage.Format.Format_RGB888
    )
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.drawImage(target, image)


def _fit(page: PageState, area: QRectF) -> PageView:
    w, h = PageView(page).size
    zoom = min(area.width() / w, area.height() / h)
    return PageView(page, zoom, area.center().x() - w * zoom / 2, area.center().y() - h * zoom / 2)


class PageGrid(QAbstractScrollArea):
    """固定列宽下限，按滚动偏移计算行号。拖动期间仅画插入线，松开才提交一次移动。"""

    selected = Signal(int)
    moved = Signal(int, int)
    viewport_changed = Signal()

    def __init__(self, session: PreviewSession) -> None:
        super().__init__()
        self._session = session
        self._plan: PagePlan | None = None
        self.current = -1
        self._press: QPoint | None = None
        self._pointer = QPoint()
        self._dragging = False
        self._scroll = QTimer(self)
        self._scroll.setInterval(35)
        self._scroll.timeout.connect(self._edge_scroll)
        self.setAccessibleName("页面缩略图")
        self.setAccessibleDescription("方向键选页，按住 Ctrl 并使用左右方向键调整页序。")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumSize(200, 108)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet("""
            QAbstractScrollArea { background: white; border: none; }
            QScrollBar:vertical {width: 7px; background:white;}
            QScrollBar::handle:vertical {background:#dce1e7; border-radius:3px; min-height:26px;}
            QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical {height:0;}
        """)
        self.verticalScrollBar().setSingleStep(42)
        self.verticalScrollBar().valueChanged.connect(self._scrolled)

    @property
    def columns(self) -> int:
        return max(1, min(8, self.viewport().width() // 112))

    @property
    def _row_height(self) -> int:
        # 超高屏也要保证任意偏移下两端的半行加起来不超出预览会话的上限。
        height = self.viewport().height()
        return max(108, min(height, 156), math.ceil(height / (MAX_VISIBLE // self.columns - 1)))

    @property
    def _count(self) -> int:
        return len(self._plan.pages) if self._plan else 0

    def visible_range(self) -> tuple[int, int]:
        y = self.verticalScrollBar().value()
        first = y // self._row_height * self.columns
        stop = math.ceil((y + self.viewport().height()) / self._row_height) * self.columns
        return min(first, self._count), min(stop, self._count)

    def cell(self, index: int) -> QRect:
        row, col = divmod(index, self.columns)
        width = self.viewport().width()
        left = col * width // self.columns
        top = row * self._row_height - self.verticalScrollBar().value()
        return QRect(left, top, (col + 1) * width // self.columns - left, self._row_height)

    def _index(self, point: QPoint) -> int:
        if not self.viewport().rect().contains(point):
            return -1
        row = (point.y() + self.verticalScrollBar().value()) // self._row_height
        column = ((point.x() + 1) * self.columns - 1) // self.viewport().width()
        return row * self.columns + column

    def _layout(self) -> None:
        height = self.viewport().height()
        rows = (self._count + self.columns - 1) // self.columns
        self.verticalScrollBar().setPageStep(height)
        self.verticalScrollBar().setRange(0, max(0, rows * self._row_height - height))
        self._scrolled()

    def _scrolled(self) -> None:
        self.viewport().update()
        self.viewport_changed.emit()

    def display(self, plan: PagePlan | None, index: int = -1) -> None:
        if plan is not None and not 0 <= index < len(plan.pages):
            raise UserError("所选页面超出范围。")
        self.cancel_drag()
        self._plan = plan
        self.current = -1
        self._layout()
        if plan is not None:
            self.select(index)

    def select(self, index: int) -> None:
        if not 0 <= index < self._count or self.current == index:
            return
        self.current = index
        area = self.cell(index)
        bar = self.verticalScrollBar()
        if area.top() < 0 or area.height() > self.viewport().height():
            bar.setValue(bar.value() + area.top())
        elif area.bottom() >= self.viewport().height():
            bar.setValue(bar.value() + area.bottom() + 1 - self.viewport().height())
        self.setAccessibleName(f"页面缩略图，已选第 {index + 1} 页，共 {self._count} 页")
        self.viewport().update()
        self.selected.emit(index)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._layout()

    def _tile(self, painter: QPainter, plan: PagePlan, index: int) -> None:
        page = plan.pages[index]
        area = QRectF(self.cell(index)).adjusted(5, 5, -5, -5)
        chosen = index == self.current
        painter.setPen(
            QPen(QColor(ACCENT), 2 if self.hasFocus() else 1.5) if chosen else Qt.PenStyle.NoPen
        )
        painter.setBrush(QColor("#fff0eb" if chosen else "#f5f6f9"))
        painter.drawRoundedRect(area, 9, 9)
        view = _fit(page, area.adjusted(10, 10, -10, -29))
        sheet = QRectF(view.left, view.top, *view.size)
        painter.fillRect(sheet.adjusted(-1, -1, 1, 2), QColor("#dfe3ea"))
        painter.fillRect(sheet, QColor("white"))
        frame = self._session.cached(PreviewKey(page, plan.revision, THUMBNAIL))
        if frame is not None:
            _draw(painter, sheet, frame)
        else:
            painter.setPen(QColor("#a5aeba"))
            painter.drawText(sheet, Qt.AlignmentFlag.AlignCenter, "—")
        caption = str(index + 1)
        if page.rotation:
            caption += f"  ·  {page.rotation}°"
        painter.setPen(QColor(ACCENT if chosen else MUTED))
        painter.drawText(
            QRectF(area.left(), area.bottom() - 26, area.width(), 24),
            Qt.AlignmentFlag.AlignCenter,
            caption,
        )

    def paintEvent(self, event: QPaintEvent) -> None:
        with QPainter(self.viewport()) as painter:
            painter.fillRect(event.rect(), QColor("white"))
            if self._plan is None:
                return
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            font = self.font()
            font.setPixelSize(12)
            painter.setFont(font)
            for index in range(*self.visible_range()):
                if self.cell(index).intersects(event.rect()):
                    self._tile(painter, self._plan, index)
            if self._dragging:
                gap = self._gap()
                if gap >= 0:
                    tile = self.cell(min(gap, self._count - 1))
                    x = tile.left() + 1 if gap < self._count else tile.right() - 1
                    painter.setPen(QPen(QColor(ACCENT), 3))
                    painter.drawLine(x, tile.top() + 6, x, tile.bottom() - 6)

    def _gap(self) -> int:
        index = self._index(self._pointer)
        if index < 0:
            return -1
        if index >= self._count:
            return self._count
        center = self.cell(index).center().x()
        after = self._pointer.x() > center or (self._pointer.x() == center and index > self.current)
        return index + int(after)

    def _edge_scroll(self) -> None:
        if self._dragging and self.viewport().rect().contains(self._pointer):
            y = self._pointer.y()
            delta = -15 if y < 22 else 15 if y >= self.viewport().height() - 22 else 0
            bar = self.verticalScrollBar()
            bar.setValue(bar.value() + delta)

    def cancel_drag(self) -> None:
        self._scroll.stop()
        self._press = None
        self._dragging = False
        self.viewport().unsetCursor()
        self.viewport().update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        index = self._index(pos)
        if event.button() == Qt.MouseButton.LeftButton and 0 <= index < self._count:
            self.select(index)
            self._press = pos
            self._pointer = pos
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
        else:
            event.ignore()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._press is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return
        self._pointer = event.position().toPoint()
        if (
            not self._dragging
            and (self._pointer - self._press).manhattanLength() >= QApplication.startDragDistance()
        ):
            self._dragging = True
            self._scroll.start()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
        self.viewport().update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._pointer = event.position().toPoint()
        gap = self._gap() if self._dragging else -1
        self.cancel_drag()
        if gap >= 0:
            destination = gap - int(gap > self.current)
            if self.current != destination:
                self.moved.emit(self.current, destination)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if self._press is not None:
            if key == Qt.Key.Key_Escape:
                self.cancel_drag()
            return
        steps: dict[int, int] = {
            Qt.Key.Key_Left: -1,
            Qt.Key.Key_Right: 1,
            Qt.Key.Key_Up: -self.columns,
            Qt.Key.Key_Down: self.columns,
            Qt.Key.Key_Home: -self.current,
            Qt.Key.Key_End: self._count - 1 - self.current,
        }
        step = steps.get(key)
        if step is None:
            super().keyPressEvent(event)
            return
        target = max(0, min(self._count - 1, self.current + step))
        if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
            if target != self.current and self._count:
                self.moved.emit(self.current, target)
        elif event.modifiers() == Qt.KeyboardModifier.NoModifier:
            self.select(target)
        else:
            event.ignore()

    def focusOutEvent(self, event: QFocusEvent) -> None:
        self.cancel_drag()
        super().focusOutEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        self.cancel_drag()
        super().hideEvent(event)


class PageCanvas(QWidget):
    """以相同的浮点页面矩形绘制与反算选区，避免旋转后按位图整数宽高反推。"""

    selection_changed = Signal()

    def __init__(self, session: PreviewSession) -> None:
        super().__init__()
        self._session = session
        self._key: PreviewKey | None = None
        self._start: QPointF | None = None
        self._end: QPointF | None = None
        self.cropping = False
        self.failed = False
        self.setMinimumSize(156, 100)
        self.setAccessibleName("选中页预览")

    def display(self, page: PageState | None, revision: int = 0) -> None:
        self._key = PreviewKey(page, revision, DETAIL) if page else None
        self.set_cropping(False)

    @property
    def ready(self) -> bool:
        return self._key is not None and self._session.cached(self._key) is not None

    def set_cropping(self, active: bool) -> None:
        self.cropping = active
        self.setCursor(Qt.CursorShape.CrossCursor if active else Qt.CursorShape.ArrowCursor)
        self._start = self._end = None
        self.selection_changed.emit()
        self.update()

    def view(self) -> PageView:
        if self._key is None:
            raise UserError("请先选择页面。")
        return _fit(self._key.page, QRectF(self.rect()).adjusted(14, 14, -14, -14))

    def _sheet(self) -> QRectF:
        view = self.view()
        return QRectF(view.left, view.top, *view.size)

    @property
    def selection(self) -> Box | None:
        if self._start is None or self._end is None:
            return None
        rect = QRectF(self._start, self._end).normalized()
        if min(rect.width(), rect.height()) < 5:
            return None
        return self.view().selection(self._start.toTuple(), self._end.toTuple())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self.cropping:
            self.set_cropping(True)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.cropping and self.ready and event.button() == Qt.MouseButton.LeftButton:
            self._start = event.position() if self._sheet().contains(event.position()) else None
            self._end = None
            self.selection_changed.emit()
            self.update()

    def _track(self, pos: QPointF) -> None:
        if self._start is None:
            return
        area = self._sheet()
        self._end = QPointF(
            max(area.left(), min(area.right(), pos.x())),
            max(area.top(), min(area.bottom(), pos.y())),
        )
        self.selection_changed.emit()
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._track(event.position())

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._track(event.position())

    def paintEvent(self, event: QPaintEvent) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#f3f5f8"))
            painter.drawRoundedRect(self.rect(), 10, 10)
            if self._key is None:
                return
            frame = self._session.cached(self._key)
            if frame is None:
                painter.setPen(QColor(MUTED))
                painter.drawText(
                    self.rect(),
                    Qt.AlignmentFlag.AlignCenter,
                    "预览不可用" if self.failed else "正在生成预览",
                )
                return
            sheet = self._sheet()
            painter.fillRect(sheet.adjusted(-1, -1, 1, 2), QColor("#dce0e7"))
            _draw(painter, sheet, frame)
            if self._start is not None and self._end is not None:
                rect = QRectF(self._start, self._end).normalized()
                mask = QPainterPath()
                mask.addRect(sheet)
                mask.addRect(rect)
                painter.fillPath(mask, QColor(25, 35, 48, 115))
                painter.setPen(QPen(QColor(ACCENT), 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(rect)
