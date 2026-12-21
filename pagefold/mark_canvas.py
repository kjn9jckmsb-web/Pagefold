"""只在界面中保留当前页的预览。历史记录只存原始 PDF 坐标。"""

from collections.abc import Sequence

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QImage,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPolygonF,
    QResizeEvent,
)
from PySide6.QtWidgets import QScrollArea, QWidget

from .marks import Mark
from .model import UserError
from .offline import EDITORS, REDACT, SIGNATURE, Sheet
from .page_editor import Box, PageView, Point


class MarkCanvas(QWidget):
    added = Signal(object)
    failed = Signal(str)

    def __init__(self, tool: str) -> None:
        super().__init__()
        self.tool = tool
        self.sheet: Sheet | None = None
        self.image = QImage()
        self.marks: Sequence[Mark] = ()
        self.points: list[Point] = []
        if tool in EDITORS:
            self.setCursor(Qt.CursorShape.CrossCursor)

    def load(self, sheet: Sheet | None) -> None:
        self.points.clear()
        self.sheet = sheet
        self.image = (
            QImage()
            if sheet is None
            else QImage(
                sheet.rgb, sheet.width, sheet.height, sheet.width * 3, QImage.Format.Format_RGB888
            ).copy()
        )
        self.update()

    def _pdf(self, event: QMouseEvent) -> Point:
        assert self.sheet
        view = PageView(self.sheet.state)
        w, h = view.size
        return view.to_pdf(
            max(0, min(w, event.position().x() / self.width() * w)),
            max(0, min(h, event.position().y() / self.height() * h)),
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.sheet and self.tool in EDITORS and event.button() == Qt.MouseButton.LeftButton:
            self.points = [self._pdf(event)]
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.points and self.sheet:
            point = self._pdf(event)
            if self.tool != SIGNATURE:
                self.points[1:] = [point]
            elif point != self.points[-1]:
                if len(self.points) >= 3000:
                    self.points.clear()
                    self.failed.emit("单笔过长，请分笔书写。")
                else:
                    self.points.append(point)
            self.update()

    def _mark(self) -> Mark:
        assert self.sheet
        state = self.sheet.state
        xs, ys = zip(*self.points, strict=True)
        pad = 1.2 / state.user_unit if self.tool == SIGNATURE else 0
        box = Box(min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad).intersect(
            state.visible
        )
        return Mark(state.page_id.source_index, box, ink=tuple(self.points) if pad else ())

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if not self.points or not self.sheet or event.button() != Qt.MouseButton.LeftButton:
            return
        self.mouseMoveEvent(event)
        try:
            if len(self.points) > 1:
                mark = self._mark()
                self.points.clear()
                self.added.emit(mark)
        except UserError:
            self.failed.emit("请拖出有效的矩形区域。")
        finally:
            self.points.clear()
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        if not self.sheet:
            return
        state = self.sheet.state
        view = PageView(state)
        width, height = view.size
        pending = list(self.marks)
        if len(self.points) > 1:
            try:
                pending.append(self._mark())
            except UserError:
                # 拖拽开始时，矩形可能还没有宽度或高度。
                pending = list(self.marks)
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(self.rect(), self.image)
            painter.scale(self.width() / width, self.height() / height)
            for m in pending:
                if m.page != state.page_id.source_index:
                    continue
                if m.ink:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    pen = QPen(QColor("#142b5c"), 1.7)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                    painter.setPen(pen)
                    painter.drawPolyline(
                        QPolygonF([QPointF(*view.to_screen(x, y)) for x, y in m.ink])
                    )
                else:
                    b = m.bounds(state)
                    painter.fillRect(
                        QRectF(b.left, b.bottom, b.width, b.height),
                        QColor("black") if self.tool == REDACT else QColor(255, 204, 0, 108),
                    )


class SheetView(QScrollArea):
    def __init__(self, tool: str) -> None:
        super().__init__()
        self.canvas = MarkCanvas(tool)
        self.setWidget(self.canvas)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setMinimumHeight(85)
        self.zoom = 100
        self.setStyleSheet(
            "QScrollArea {background:#f4f3f1;border:1px solid #eee8e3;border-radius:9px;}"
        )

    def fit(self, zoom: int | None = None) -> None:
        if zoom is not None:
            self.zoom = zoom
        if self.canvas.sheet:
            w, h = PageView(self.canvas.sheet.state).size
            area = self.maximumViewportSize()
            scale = (
                min(max(1, area.width() - 24) / w, max(1, area.height() - 24) / h) * self.zoom / 100
            )
            self.canvas.setFixedSize(max(1, round(w * scale)), max(1, round(h * scale)))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self.fit()
