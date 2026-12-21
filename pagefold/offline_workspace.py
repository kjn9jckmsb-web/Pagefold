"""本机工具共享打开、翻页、草稿和导出流程。每个工具各自持有状态。"""

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .imposition import Layout
from .mark_canvas import SheetView
from .marks import Mark, validate
from .model import Tool, UserError
from .office_controls import HINTS, OfficeControls
from .office_plan import DIFF, OCR, OFFICE, PIPELINE, PRINT, PRO_TOOLS, SCAN, Plan
from .offline import COMPRESS, EDITORS, IDENTITY, READER, REDACT, SIGNATURE, OfflineRequest, Sheet
from .preferences import LimitSnapshot, Preferences
from .task_queue import Phase, TaskEvent, TaskKind, TaskQueue
from .visual import DropArea, button, label

_HINTS = {
    **HINTS,
    READER: "拖动框选高亮，批注文字可选。点击「本页批注」可查看已有批注和新标记。",
    SIGNATURE: "在页面上直接手写。签名仅为可见笔迹，可编辑，不具有数字证书验证功能。",
    REDACT: "框选需要清除的范围，请完整覆盖敏感内容并留出边缘。整份副本将转为图片。",
    IDENTITY: "正面在上，反面在下。等比放入指定区域，打印请选择实际大小（100%）。",
    COMPRESS: "默认无损整理。仅在体积减小且通过页面、文字和渲染复核后保存。",
}


class OfflineWorkspace(QStackedWidget):
    state_changed = Signal()

    def __init__(self, tool: str, action: str, queue: TaskQueue, limits: LimitSnapshot) -> None:
        super().__init__()
        self.tool = tool
        self.action_label = action
        self.queue = queue
        self.limits = limits
        self.generation = 0
        self.paths: Sequence[Path] = ()
        self.sheet: Sheet | None = None
        self.destination: Path | None = None
        self.output_parent: Path | None = None
        self.result_path: Path | None = None
        self.notice = ""
        self._prefs = Preferences()
        self._task: str | None = None
        self._pending: OfflineRequest | None = None
        self.marks: list[Mark] = []
        self.redo_marks: list[Mark] = []
        self._saved: Sequence[Mark] = ()
        self._layout: Layout | None = None
        self._preview_plan: Plan | None = None
        self.controls = OfficeControls(tool) if tool in PRO_TOOLS else None
        self._fields: list[QDoubleSpinBox] = []
        self.setAcceptDrops(True)
        self.drop = DropArea()
        self.drop.art.setMinimumHeight(1)
        self.drop.set_tool(
            Tool.COMPOSE if tool == IDENTITY else Tool.SPLIT,
            "选择正面和反面图片，支持单面  ·  JPG、PNG、WebP、BMP"
            if tool == IDENTITY
            else "选择一份 PDF  ·  文件仅在本机处理",
        )
        self.drop.choose.connect(self.choose)
        if tool == OFFICE:
            self.drop.title.setText("拖放办公文档到这里")
            self.drop.tip.setText("支持 DOCX、XLSX、PPTX、MD 和 PDF  ·  本机文字重排")
            self.drop.pick.setText(" 选择文档")
        elif tool in (DIFF, PIPELINE):
            self.drop.tip.setText(
                "同时选择原件和新版两份 PDF，可交换顺序"
                if tool == DIFF
                else "可多选 PDF，预检后编排处理步骤"
            )
        elif tool in PRO_TOOLS:
            self.drop.tip.setText(_HINTS[tool])
        self.addWidget(self.drop)
        self.form = QWidget()
        self.addWidget(self.form)
        box = QVBoxLayout(self.form)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(6)
        top = QHBoxLayout()
        box.addLayout(top)
        self.name = label("")
        self.name.setMinimumWidth(20)
        self.name.setMaximumWidth(190)
        top.addWidget(self.name, 1)
        self.page = QSpinBox()
        self.page.setKeyboardTracking(False)
        self.page.valueChanged.connect(self._navigate)
        if tool != IDENTITY:
            prev = button("上一页")
            prev.clicked.connect(self.page.stepDown)
            nxt = button("下一页")
            nxt.clicked.connect(self.page.stepUp)
            for widget in (prev, self.page, nxt):
                top.addWidget(widget)
        else:
            swap = button("交换正反面")
            swap.clicked.connect(self._swap)
            top.addWidget(swap)
        self.view = SheetView(tool)
        self.view.canvas.added.connect(self._add)
        self.view.canvas.failed.connect(self._error)
        self.zoom = QSpinBox()
        self.zoom.setRange(50, 500)
        self.zoom.setSuffix("%")
        self.zoom.setToolTip("相对整页预览缩放")
        self.zoom.setSingleStep(25)
        self.zoom.setValue(100)
        self.zoom.valueChanged.connect(self.view.fit)
        top.addWidget(self.zoom)
        choose = button("更换")
        choose.clicked.connect(self.choose)
        top.addWidget(choose)
        clear = button("清空")
        clear.clicked.connect(self.clear)
        top.addWidget(clear)
        options = QHBoxLayout()
        box.addLayout(options)
        if self.controls:
            options.addWidget(self.controls, 1)
            self.controls.changed.connect(self._plan_changed)
            self.controls.refresh.connect(self._refresh_plan)
            self.controls.swap.connect(self._swap)
        self.note = QLineEdit(self.form)
        self.note.setMaxLength(500)
        self.note.setPlaceholderText("先输入批注，再拖动框选高亮（可留空）")
        self.note.setVisible(tool == READER)
        if tool == READER:
            options.addWidget(self.note, 1)
            notes = button("本页批注")
            notes.clicked.connect(self._show_notes)
            options.addWidget(notes)
        self.lossy = QCheckBox("允许图片降采样（有损，可能降低清晰度）", self.form)
        self.lossy.setVisible(tool == COMPRESS)
        if tool == COMPRESS:
            self.lossy.toggled.connect(self._edited)
            options.addWidget(self.lossy)
        if tool == IDENTITY:
            for title, default, low, high in (
                ("宽", 85.6, 20, 190),
                ("高", 54, 20, 130),
                ("上边距", 40, 5, 150),
                ("间隔", 20, 0, 100),
            ):
                spin = QDoubleSpinBox()
                spin.setDecimals(1)
                spin.setRange(low, high)
                spin.setValue(default)
                spin.setSuffix(" mm")
                spin.valueChanged.connect(self._layout_changed)
                self._fields.append(spin)
                options.addWidget(label(title))
                options.addWidget(spin)
            preview = button("刷新预览")
            preview.clicked.connect(self._refresh_layout)
            options.addWidget(preview)
        if tool in EDITORS:
            self.counter = label("", "muted")
            self.undo = button("撤销")
            self.redo = button("重做")
            self.undo.clicked.connect(self._undo)
            self.redo.clicked.connect(self._redo)
            if tool != READER:
                options.addStretch()
            options.addWidget(self.counter)
            options.addWidget(self.undo)
            options.addWidget(self.redo)
        box.addWidget(self.view, 1)
        hint = label(_HINTS[tool], "muted")
        hint.setWordWrap(True)
        box.addWidget(hint)
        queue.changed.connect(self._event)
        self._refresh()

    @property
    def busy(self) -> bool:
        return self._task is not None

    @property
    def dirty(self) -> bool:
        return tuple(self.marks) != self._saved

    @property
    def ready(self) -> bool:
        return bool(
            not self.busy
            and self.sheet
            and self.output_parent
            and (self.tool != IDENTITY or self._layout == self._settings())
            and self._plan_ready()
            and (self.tool not in EDITORS or self.marks)
        )

    def _plan_ready(self) -> bool:
        if not self.controls:
            return True
        try:
            plan = self.controls.plan()
            plan.validate(self.tool, self.paths, True)
        except UserError:
            return False
        return self.tool not in (SCAN, PRINT, OCR) or plan == self._preview_plan

    def _plan_changed(self) -> None:
        self._edited()
        if self.paths and not self.ready:
            self._error(
                "请选择与原件不同的输出格式。"
                if self.tool == OFFICE
                else "参数已更改，请刷新预览后保存。"
            )

    def _refresh_plan(self) -> None:
        if self.sheet:
            index = 0 if self.tool == PRINT else self.sheet.state.page_id.source_index
            self._start(self.paths, index, True)

    def _settings(self) -> Layout:
        return Layout(*(round(s.value() * 10) for s in self._fields))

    def _layout_changed(self) -> None:
        self._edited()
        if self._layout != self._settings():
            self._error("尺寸已变化，请刷新预览后保存。")

    def _refresh_layout(self) -> None:
        self._start(self.paths, 0, True)

    def _swap(self) -> None:
        if len(self.paths) == 2:
            self._start(tuple(reversed(self.paths)), 0, True, swap=True)
        else:
            self._error("请选择两张证件图片。")

    def _navigate(self, n: int) -> None:
        if self.sheet and n - 1 != self.sheet.state.page_id.source_index:
            self._start(self.paths, n - 1, True)

    def set_output(self, preferences: Preferences, destination: Path | None) -> None:
        self._prefs = preferences
        parent = preferences.output_parent(destination, self.paths[0] if self.paths else None)
        self.destination = destination
        if parent != self.output_parent:
            self.output_parent = parent
            self.result_path = None
            self.notice = ""
        self._refresh()

    def _error(self, message: str) -> None:
        self.notice = message
        self.result_path = None
        self._refresh()

    def _edited(self) -> None:
        self.generation += 1
        self.notice = ""
        self.result_path = None
        self._refresh()

    def _refresh(self) -> None:
        self.form.setEnabled(not self.busy)
        self.drop.pick.setEnabled(not self.busy)
        self.setCurrentWidget(self.form if self.sheet else self.drop)
        if self.sheet:
            name = "、".join(p.name for p in self.paths)
            if self.controls and self.tool == PIPELINE:
                self.controls.show_sources(self.paths)
            self.name.setToolTip(name)
            self.name.setText(
                self.name.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, 155)
            )
            with QSignalBlocker(self.page):
                self.page.setRange(1, self.sheet.total)
                self.page.setSuffix(f" / {self.sheet.total}")
                self.page.setValue(self.sheet.state.page_id.source_index + 1)
        if self.tool in EDITORS:
            self.counter.setText(f"共 {len(self.marks)} 处")
            self.undo.setEnabled(bool(self.marks))
            self.redo.setEnabled(bool(self.redo_marks))
            self.view.canvas.marks = tuple(self.marks)
            self.view.canvas.update()
        self.state_changed.emit()

    def _add(self, mark: Mark) -> None:
        if self.busy or not self.sheet or self.tool not in EDITORS:
            return
        if self.tool == READER:
            try:
                mark = replace(mark, text=self.note.text().strip())
            except UserError as exc:
                self._error(str(exc))
                return
        try:
            mark.bounds(self.sheet.state)
            validate([*self.marks, mark], self.sheet.total, EDITORS[self.tool])
        except UserError as exc:
            self._error(str(exc))
            return
        self.marks.append(mark)
        self.redo_marks.clear()
        self.note.clear()
        self._edited()

    def _show_notes(self) -> None:
        if not self.sheet:
            return
        index = self.sheet.state.page_id.source_index
        rows = [f"已保存  ·  {text}" for text in self.sheet.notes]
        rows.extend(f"当前标记  ·  {m.text or '高亮'}" for m in self.marks if m.page == index)
        dialog = QDialog(self)
        dialog.setWindowTitle(f"第 {index + 1} 页批注")
        dialog.resize(460, 320)
        layout = QVBoxLayout(dialog)
        content = QPlainTextEdit()
        content.setReadOnly(True)
        content.setPlainText("\n\n".join(rows) or "本页暂无文字批注。")
        layout.addWidget(content)
        done = button("关闭")
        done.clicked.connect(dialog.accept)
        layout.addWidget(done)
        dialog.exec()
        dialog.deleteLater()

    def _undo(self) -> None:
        if self.marks and not self.busy:
            self.redo_marks.append(self.marks.pop())
            self._edited()

    def _redo(self) -> None:
        if self.redo_marks and not self.busy:
            self.marks.append(self.redo_marks.pop())
            self._edited()

    def _discard(self) -> bool:
        return (
            not self.dirty
            or QMessageBox.question(
                self,
                "放弃未保存的标记",
                "放弃当前文档尚未保存的标记？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _reset(self) -> None:
        self.paths = ()
        self.sheet = None
        self.view.canvas.load(None)
        self.name.clear()
        self.name.setToolTip("")
        self.marks.clear()
        self.redo_marks.clear()
        self.note.clear()
        self._saved = ()
        self._layout = None
        self.zoom.setValue(100)
        with QSignalBlocker(self.lossy):
            self.lossy.setChecked(False)

    def clear(self) -> None:
        if not self.busy and self._discard():
            self._reset()
            self.output_parent = self._prefs.output_parent(self.destination, None)
            self._edited()

    def choose(self) -> None:
        if self.busy:
            return
        if self.tool == OFFICE:
            name, _ = QFileDialog.getOpenFileName(
                self, "选择办公文档", "", "文档 (*.docx *.xlsx *.pptx *.md *.pdf)"
            )
            names = [name] if name else []
        elif self.tool in (DIFF, PIPELINE):
            names, _ = QFileDialog.getOpenFileNames(self, "选择 PDF 文件", "", "PDF (*.pdf)")
        elif self.tool == IDENTITY:
            names, _ = QFileDialog.getOpenFileNames(
                self, "选择证件正面和反面", "", "图片 (*.jpg *.jpeg *.png *.webp *.bmp)"
            )
        else:
            name, _ = QFileDialog.getOpenFileName(self, "选择 PDF 文件", "", "PDF (*.pdf)")
            names = [name] if name else []
        if names:
            self.open_files([Path(n) for n in names])

    def open_files(self, paths: Sequence[Path]) -> None:
        if paths and not self.busy and self._discard():
            self._start(paths, 0, False)

    def _start(
        self,
        paths: Sequence[Path],
        index: int,
        reuse: bool,
        *,
        swap: bool = False,
        save: bool = False,
    ) -> None:
        if self.busy or not paths:
            return
        self.generation += 1
        hashes: Sequence[str] = self.sheet.digests if self.sheet and reuse else ()
        if swap:
            hashes = tuple(reversed(hashes))
        req = OfflineRequest(
            self.tool,
            paths,
            self.generation,
            index,
            hashes,
            self.output_parent if save else None,
            self._settings(),
            save and self.lossy.isChecked(),
            self.marks if save else (),
            self.controls.plan() if self.controls else None,
        )
        try:
            self._prefs.output_parent(self.destination, paths[0])
            self._task = self.queue.submit_offline(req, self.limits)
        except UserError as exc:
            self._error(str(exc))
            return
        self._pending = req
        self.result_path = None
        self.notice = ""
        self._refresh()

    def _confirm(self) -> bool:
        pages = sorted({m.page + 1 for m in self.marks})
        dialog = QMessageBox(self)
        dialog.setWindowTitle("确认不可逆脱敏")
        dialog.setText(
            f"永久清除副本中 {len(self.marks)} 处区域，涉及第 {'、'.join(map(str, pages))} 页。"
        )
        dialog.setInformativeText(
            "将额外清除选区边缘。整份 PDF 将转为 144 DPI 静态图片，失去可搜索文字、矢量缩放和交互功能，附件与元数据会移除，体积可能增大。未框选的可见内容仍会保留。请核对所有页面，原文件保持不变。"
        )
        dialog.setDetailedText(
            "原页坐标（左、下、右、上）\n"
            + "\n".join(
                f"第 {m.page + 1} 页    {m.box.left:.2f}, {m.box.bottom:.2f}, {m.box.right:.2f}, {m.box.top:.2f}"
                for m in self.marks
            )
        )
        yes = dialog.addButton("确认并生成副本", QMessageBox.ButtonRole.DestructiveRole)
        no = dialog.addButton("返回检查", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(no)
        dialog.setEscapeButton(no)
        dialog.exec()
        return dialog.clickedButton() == yes

    def submit(self) -> None:
        if not self.sheet or not self.ready:
            return
        version = self.generation
        if self.tool == REDACT and not self._confirm():
            return
        if self.tool == PIPELINE and self.controls and not self.controls.confirm(self.paths):
            return
        if version == self.generation and self.ready:
            self._start(self.paths, self.sheet.state.page_id.source_index, True, save=True)

    def _event(self, event: TaskEvent) -> None:
        req = self._pending
        if (
            not req
            or event.task_id != self._task
            or event.tool_id != self.tool
            or event.revision != req.revision
            or not event.terminal
        ):
            return
        self._task = None
        self._pending = None
        result = event.result
        if event.phase != Phase.COMPLETED or result is None:
            self._error(event.message)
            return
        if event.kind == TaskKind.INSPECT and result.sheet:
            if not req.digests:
                self._reset()
            self.paths = req.paths
            self.sheet = result.sheet
            self._layout = req.layout
            self._preview_plan = req.plan
            if self.controls:
                with QSignalBlocker(self.controls):
                    self.controls.show_sources(self.paths)
            self.view.canvas.load(self.sheet)
            self.view.fit()
            self.view.verticalScrollBar().setValue(0)
            self.output_parent = self._prefs.output_parent(self.destination, self.paths[0])
        elif result.directory:
            self.result_path = result.directory
            self.notice = result.note
            self._saved = tuple(req.marks)
        else:
            self._error("没有收到有效结果，请重新打开文件。")
            return
        self._refresh()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if (
            not self.busy
            and event.mimeData().hasUrls()
            and all(u.isLocalFile() for u in event.mimeData().urls())
        ):
            event.acceptProposedAction()
            self.drop.highlight = True
            self.drop.update()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.drop.highlight = False
        self.drop.update()

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop.highlight = False
        self.drop.update()
        urls = event.mimeData().urls()
        if not self.busy and urls and all(u.isLocalFile() for u in urls):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.open_files([Path(u.toLocalFile()) for u in urls])
