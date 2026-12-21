"""页面管理内容区。使用窗口的队列和限额，保存位置、任务历史与隐私提示由窗口持有。"""

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import QMimeData, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QDragEnterEvent,
    QDragLeaveEvent,
    QDropEvent,
    QHideEvent,
    QIcon,
    QKeySequence,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .model import UserError, local_path
from .page_editor import PageEditor, PageId, PagePlan
from .page_grid import PageCanvas, PageGrid
from .page_preview import PreviewKey, PreviewSession
from .preferences import LimitSnapshot
from .requests_v2 import PAGE_TOOL
from .task_queue import Phase, TaskEvent, TaskKind, TaskQueue
from .visual import ACCENT, MUTED, DropArea, button, label, svg

_ICONS = {
    "left": "M4 11a8 8 0 1 1 2 7M4 5v6h6",
    "right": "M20 11a8 8 0 1 0-2 7m2-13v6h-6",
    "crop": "M6 3v15h15M3 6h15v15M14 10l7-7",
    "undo": "M9 5 3 11l6 6M4 11h10a6 6 0 0 1 6 6v2",
    "redo": "m15 5 6 6-6 6m5-6H10a6 6 0 0 0-6 6v2",
}


def _action(symbol: str, title: str, *, compact: bool = False) -> QPushButton:
    control = button("" if compact else title, "flat")
    source = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        f'<path d="{_ICONS[symbol]}" fill="none" stroke="{MUTED}" stroke-width="1.9" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    control.setIcon(QIcon(svg(source, 18, 18)))
    control.setIconSize(QSize(18, 18))
    control.setAccessibleName(title)
    control.setToolTip(title)
    if compact:
        control.setFixedWidth(34)
    return control


def _row(parent: QWidget | None = None) -> QHBoxLayout:
    row = QHBoxLayout(parent) if parent is not None else QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(4)
    return row


class PageWorkspace(QStackedWidget):
    """每个窗口一个页面会话。只在所属线程处理视口、选择与编辑命令。"""

    state_changed = Signal()
    message = Signal(str)

    def __init__(self, queue: TaskQueue, limits: LimitSnapshot) -> None:
        super().__init__()
        self.queue = queue
        self.limits = limits
        self.session = PreviewSession()
        self._editor: PageEditor | None = None
        self._initial: PagePlan | None = None
        self._path: Path | None = None
        self._opening: tuple[str, Path] | None = None
        self._preview_id: str | None = None
        self._wanted: Sequence[PreviewKey] = ()
        self._refresh = QTimer(self)
        self._refresh.setSingleShot(True)
        self._refresh.setInterval(65)
        self._refresh.timeout.connect(self._request_view)
        self.setAcceptDrops(True)
        self.drop = DropArea()
        # 允许窗口先缩到插画的隐藏阈值以下，避免 QLabel 的图片高度锁住工作区。
        self.drop.art.setMinimumHeight(1)
        self.drop.title.setText("拖放 PDF 文件到这里")
        self._tip = (
            f"选择一份 PDF 调整页面顺序、方向和裁剪范围  ·  上限 {limits.values['max_mb']} MB"
        )
        self.drop.tip.setText(self._tip)
        self.drop.pick.setText(" 选择 PDF 文件")
        self.drop.choose.connect(self.choose)
        self.addWidget(self.drop)
        self._loading = self._loading_page()
        self.addWidget(self._loading)
        self._content = self._build_content()
        self.addWidget(self._content)
        self.queue.changed.connect(self._event)
        self.grid.viewport_changed.connect(self._schedule)
        self.grid.selected.connect(self._selected)
        self.grid.moved.connect(self._move)
        self.canvas.selection_changed.connect(self._controls)
        self.left.clicked.connect(lambda: self._rotate(-90))
        self.right.clicked.connect(lambda: self._rotate(90))
        self.undo.clicked.connect(lambda: self._history(False))
        self.redo.clicked.connect(lambda: self._history(True))
        self.crop.clicked.connect(self._begin_crop)
        self.apply_crop.clicked.connect(self._apply_crop)
        self.cancel_crop.clicked.connect(self._cancel_crop)
        self.reset_crop.clicked.connect(self._reset_crop)
        self.retry.clicked.connect(self._retry)
        self.close_file.clicked.connect(self.close_document)
        for sequence, target in (
            ("Ctrl+Z", self.undo),
            ("Ctrl+Y", self.redo),
            ("Ctrl+Shift+Z", self.redo),
        ):
            shortcut = QShortcut(QKeySequence(sequence), self._content)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(target.click)
        self._escape = QShortcut(QKeySequence("Esc"), self._content)
        self._escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._escape.activated.connect(self._cancel_crop)
        self._controls()

    def _loading_page(self) -> QWidget:
        page = QFrame()
        page.setObjectName("box")
        box = QVBoxLayout(page)
        box.setContentsMargins(48, 14, 48, 14)
        box.addStretch()
        self.progress_text = label("", "field")
        self.progress_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(self.progress_text)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        box.addWidget(self.progress)
        self.cancel_open = button("取消")
        self.cancel_open.clicked.connect(self._cancel_open)
        box.addSpacing(8)
        box.addWidget(self.cancel_open, 0, Qt.AlignmentFlag.AlignCenter)
        box.addStretch()
        return page

    def _build_content(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("box")
        box = QVBoxLayout(panel)
        box.setContentsMargins(15, 9, 15, 11)
        box.setSpacing(7)
        top = _row()
        self.name = label("", "field")
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.name, 1)
        self.toolbar = QWidget()
        actions = _row(self.toolbar)
        self.left = _action("left", "左转")
        self.right = _action("right", "右转")
        self.crop = _action("crop", "裁剪")
        self.undo = _action("undo", "撤销  Ctrl+Z", compact=True)
        self.redo = _action("redo", "重做  Ctrl+Y", compact=True)
        for control in (self.left, self.right, self.crop, self.undo, self.redo):
            actions.addWidget(control)
        top.addWidget(self.toolbar)
        self.crop_actions = QWidget()
        crop_actions = _row(self.crop_actions)
        self.reset_crop = button("恢复原范围", "flat")
        self.cancel_crop = button("取消", "flat")
        self.apply_crop = button("应用裁剪", "flat", "check", ACCENT)
        self.apply_crop.setStyleSheet("QPushButton:enabled { color:#d8422f; background:#fff0eb; }")
        for control in (self.reset_crop, self.cancel_crop, self.apply_crop):
            crop_actions.addWidget(control)
        top.addWidget(self.crop_actions)
        self.close_file = button("", "flat", "remove")
        self.close_file.setAccessibleName("关闭文档")
        self.close_file.setToolTip("关闭文档")
        top.addWidget(self.close_file)
        box.addLayout(top)
        divider = QFrame()
        divider.setObjectName("line")
        box.addWidget(divider)
        body = _row()
        body.setSpacing(14)
        listing = QVBoxLayout()
        listing.setSpacing(6)
        heading = _row()
        self.total = label("", "field")
        self.hint = label("拖动页面调整顺序", "muted")
        self.hint.setToolTip("方向键选页，Ctrl + 左右方向键移动页面")
        heading.addWidget(self.total)
        heading.addStretch()
        heading.addWidget(self.hint)
        listing.addLayout(heading)
        self.grid = PageGrid(self.session)
        listing.addWidget(self.grid, 1)
        body.addLayout(listing, 3)
        detail = QVBoxLayout()
        detail.setSpacing(6)
        self.caption = label("", "field")
        detail.addWidget(self.caption)
        self.canvas = PageCanvas(self.session)
        detail.addWidget(self.canvas, 1)
        body.addLayout(detail, 2)
        box.addLayout(body, 1)
        status = _row()
        self.notice = label("", "muted")
        self.notice.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.notice.setFixedHeight(26)
        status.addWidget(self.notice, 1)
        self.retry = button("重试预览", "flat")
        self.retry.setStyleSheet("QPushButton#flat { min-height: 24px; max-height: 24px; }")
        self.retry.hide()
        status.addWidget(self.retry)
        box.addLayout(status)
        return panel

    @property
    def plan(self) -> PagePlan | None:
        return self._editor.plan if self._editor else None

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def can_export(self) -> bool:
        return self.plan is not None and self._opening is None and not self.canvas.cropping

    @property
    def dirty(self) -> bool:
        return bool(self.plan and self._initial and self.plan.pages != self._initial.pages)

    def _confirm_discard(self) -> bool:
        if not self.dirty and not self.canvas.cropping:
            return True
        answer = QMessageBox.question(
            self,
            "关闭当前文档",
            "关闭后将丢弃当前编辑记录，已导出的副本不受影响。确定关闭吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    @Slot()
    def choose(self) -> None:
        if self._opening is None:
            name, _ = QFileDialog.getOpenFileName(self, "选择 PDF 文件", "", "PDF 文件 (*.pdf)")
            if name:
                self.open_document(Path(name))

    def open_document(self, path: Path) -> bool:
        """替换文件前保留当前计划，新文件预检失败或取消时恢复原视图。"""
        if self._opening is not None:
            return False
        try:
            if not isinstance(path, Path) or local_path(str(path)).suffix.lower() != ".pdf":
                raise UserError("请选择一份本机 PDF 文件。")
            if not self._confirm_discard():
                return False
            task_id = self.queue.inspect_pages(path, limits=self.limits)
        except UserError as exc:
            self._error(str(exc))
            return False
        self._opening = task_id, path
        self._release()
        self.progress_text.setText("正在读取页面信息")
        self.progress.setValue(0)
        self.cancel_open.setEnabled(True)
        self.setCurrentWidget(self._loading)
        self.state_changed.emit()
        return True

    @Slot()
    def _cancel_open(self) -> None:
        if self._opening:
            self.cancel_open.setEnabled(False)
            self.queue.cancel(self._opening[0])

    @Slot()
    def close_document(self) -> None:
        if self._opening is not None or not self._confirm_discard():
            return
        self._release()
        self._path = None
        self._initial = None
        self._editor = None
        self.grid.display(None)
        self.canvas.display(None)
        self.name.clear()
        self.name.setToolTip("")
        self.drop.tip.setText(self._tip)
        self.setCurrentWidget(self.drop)
        self.state_changed.emit()

    def export_to(self, destination: Path) -> str:
        """由窗口底部保存栏调用，返回供窗口跟踪进度和取消的任务编号。"""
        plan = self.plan
        if not self.can_export or plan is None or self._path is None:
            raise UserError("请打开文档并完成当前裁剪。")
        return self.queue.export_pages(self._path, plan, destination, limits=self.limits)

    def _error(self, text: str) -> None:
        if self.plan is None:
            self.drop.tip.setText(text)
        else:
            self.notice.setText(text)
            self.notice.setToolTip(text)
        self.message.emit(text)

    @Slot(object)
    def _event(self, event: TaskEvent) -> None:
        if event.tool_id != PAGE_TOOL:
            return
        if self._opening is not None and event.task_id == self._opening[0]:
            if not event.terminal:
                self.progress.setValue(event.percent or 0)
                self.progress_text.setText(event.message)
                return
            _, path = self._opening
            self._opening = None
            if event.phase is Phase.COMPLETED and event.result and event.result.plan:
                self._initial = event.result.plan
                self._editor = PageEditor(self._initial)
                self._path = path
                self.name.setToolTip(path.name)
                self._elide()
                self.setCurrentWidget(self._content)
                self.grid.display(self._initial, 0)
                self.grid.setFocus()
            else:
                self.setCurrentWidget(self._content if self.plan else self.drop)
                if self.plan:
                    self._schedule()
                if event.phase is not Phase.CANCELLED:
                    self._error(event.message)
            self.state_changed.emit()
            return
        if event.kind is not TaskKind.PREVIEW or not self._wanted or self._path is None:
            return
        if event.phase is Phase.QUEUED and self._preview_id is None:
            # 队列为同一会话自动派发后续批次。按会话核对任务号，避免接收其他视口的错误。
            try:
                self._preview_id = self.queue.preview_pages(
                    self._path, self.session, limits=self.limits
                )
            except UserError as exc:
                self._preview_error(str(exc))
            return
        if event.task_id != self._preview_id or not event.terminal:
            return
        self._preview_id = None
        if event.phase is Phase.COMPLETED:
            self.grid.viewport().update()
            self.canvas.update()
            self._controls()
            if all(self.session.cached(key) is not None for key in self._wanted):
                self._wanted = ()
        elif event.phase is not Phase.CANCELLED:
            self._preview_error(event.message)

    def _preview_error(self, text: str) -> None:
        self._refresh.stop()
        self._wanted = ()
        self._preview_id = None
        self.canvas.failed = True
        self.canvas.update()
        self.retry.show()
        self._error(text)

    @Slot()
    def _retry(self) -> None:
        self.retry.hide()
        self.canvas.failed = False
        self.canvas.update()
        self._schedule()

    def _elide(self) -> None:
        if self._path is not None:
            self.name.setText(
                self.name.fontMetrics().elidedText(
                    self._path.name, Qt.TextElideMode.ElideMiddle, self.name.width()
                )
            )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._elide()

    def _release(self) -> None:
        self._refresh.stop()
        self._wanted = ()
        self.session.clear()
        if self._preview_id is not None:
            self.queue.cancel(self._preview_id)
            self._preview_id = None

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self._release()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._schedule()

    def _schedule(self) -> None:
        if (
            self.isVisible()
            and self._opening is None
            and self.plan is not None
            and self.retry.isHidden()
        ):
            self._refresh.start()

    @Slot()
    def _request_view(self) -> None:
        plan = self.plan
        if not self.isVisible() or self._opening or plan is None or self._path is None:
            return
        self._elide()
        self._controls()
        try:
            self._wanted = tuple(
                self.session.update(plan, *self.grid.visible_range(), selected=self.grid.current)
            )
            self._preview_id = self.queue.preview_pages(
                self._path, self.session, limits=self.limits
            )
            if self._preview_id is None:
                self._wanted = ()
        except UserError as exc:
            self._preview_error(str(exc))

    def _selected(self, index: int) -> None:
        plan = self.plan
        if plan is None:
            return
        # 先作废旧票据，再合并短时间内的多次键盘或滚动事件。
        self._wanted = ()
        self.session.cancel()
        if self._preview_id is not None:
            self.queue.cancel(self._preview_id)
            self._preview_id = None
        page = plan.pages[index]
        self.retry.hide()
        self.canvas.failed = False
        self.total.setText(f"共 {len(plan.pages)} 页")
        self.caption.setText(f"第 {index + 1} 页   ·   原第 {page.page_id.source_index + 1} 页")
        self.canvas.display(page, plan.revision)
        self._schedule()

    def _controls(self) -> None:
        cropping = self.canvas.cropping
        self.toolbar.setVisible(not cropping)
        self.crop_actions.setVisible(cropping)
        self.grid.setEnabled(not cropping)
        self._escape.setEnabled(cropping)
        editor = self._editor
        if editor is None or self.grid.current < 0:
            return
        page = editor.plan.pages[self.grid.current]
        self.crop.setEnabled(self.canvas.ready)
        self.undo.setEnabled(not cropping and editor.can_undo)
        self.redo.setEnabled(not cropping and editor.can_redo)
        try:
            self.apply_crop.setEnabled(cropping and self.canvas.selection is not None)
        except UserError as exc:
            self.apply_crop.setEnabled(False)
            self._error(str(exc))
            return
        self.reset_crop.setEnabled(page.crop is not None)
        if not self.retry.isHidden():
            return
        text = "按住 Ctrl 并使用左右方向键移动选中页"
        if cropping:
            text = "在右侧拖动框选保留区域。裁剪后框外内容仍可恢复。"
        elif any(item.crop for item in editor.plan.pages):
            text = "裁剪仅改变可视范围，框外内容仍可恢复。"
        self.notice.setText(text)
        self.notice.setToolTip(text)

    def _updated(self, page_id: PageId) -> None:
        plan = self.plan
        if plan is None:
            return
        index = next(i for i, page in enumerate(plan.pages) if page.page_id == page_id)
        self.grid.display(plan, index)
        self.state_changed.emit()

    def _move(self, source: int, destination: int) -> None:
        editor = self._editor
        if editor is None or self.canvas.cropping or not 0 <= source < len(editor.plan.pages):
            return
        page_id = editor.plan.pages[source].page_id
        editor.move(page_id, destination)
        self._updated(page_id)

    def _rotate(self, angle: int) -> None:
        if self._editor and not self.canvas.cropping:
            page_id = self._editor.plan.pages[self.grid.current].page_id
            self._editor.rotate(page_id, angle)
            self._updated(page_id)

    def _history(self, redo: bool) -> None:
        if self._editor and not self.canvas.cropping:
            page_id = self._editor.plan.pages[self.grid.current].page_id
            changed = self._editor.redo() if redo else self._editor.undo()
            if changed:
                self._updated(page_id)

    @Slot()
    def _begin_crop(self) -> None:
        if self.canvas.ready:
            self.canvas.set_cropping(True)
            self.state_changed.emit()

    @Slot()
    def _cancel_crop(self) -> None:
        self.canvas.set_cropping(False)
        self.grid.setFocus()
        self.state_changed.emit()

    @Slot()
    def _apply_crop(self) -> None:
        if self._editor is None or not self.canvas.cropping:
            return
        try:
            box = self.canvas.selection
            if box is None:
                return
            page_id = self._editor.plan.pages[self.grid.current].page_id
            self._editor.crop(page_id, box)
            self._updated(page_id)
        except UserError as exc:
            self._error(str(exc))

    @Slot()
    def _reset_crop(self) -> None:
        if self._editor and self.canvas.cropping:
            page_id = self._editor.plan.pages[self.grid.current].page_id
            self._editor.crop(page_id, None)
            self._updated(page_id)

    @staticmethod
    def _dropped(data: QMimeData) -> Path | None:
        urls = data.urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return None
        try:
            path = local_path(urls[0].toLocalFile())
        except UserError:
            return None
        return path if path.suffix.lower() == ".pdf" else None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._opening is None and self._dropped(event.mimeData()) is not None:
            event.acceptProposedAction()
            self.drop.highlight = True
            self.drop.update()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.drop.highlight = False
        self.drop.update()
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop.highlight = False
        self.drop.update()
        path = self._dropped(event.mimeData())
        if path is not None and self.open_document(path):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()
