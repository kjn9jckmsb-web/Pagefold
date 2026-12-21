"""办公工具的参数栏与提交前的本地执行计划。"""

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QListWidget,
    QMessageBox,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .model import UserError
from .office_plan import (
    DIFF,
    FORMATS,
    LANGS,
    MODES,
    OCR,
    OFFICE,
    PIPELINE,
    PRINT,
    SCAN,
    STEPS,
    Plan,
)
from .visual import button, label

HINTS = {
    OCR: "绿色框表示置信度达到 80%，红框建议复核。JSON 记录每页文字、坐标与置信度。",
    SCAN: "左侧为原图，右侧为增强预览。拆页时红线为分割位置，先左后右。输出为静态图片。",
    PRINT: "预览按打印面排列。打印时选择 A4 实际大小，小册子采用横向双面短边翻转。",
    OFFICE: "仅重排正文和基础表格。图片、公式运算、复杂版式和字体可能无法保留，请核对输出。",
    DIFF: "左侧原件，右侧新版。此处按原页码预览，导出时自动对齐并框选变化。",
    PIPELINE: "显示第一份原件。每份按相同顺序处理，任一步失败或取消均不发布整批结果。",
}


class OfficeControls(QWidget):
    changed = Signal()
    refresh = Signal()
    swap = Signal()

    def __init__(self, tool: str) -> None:
        super().__init__()
        self.tool = tool
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        if tool == OCR:
            self.language = QComboBox()
            self.language.addItems(["简体中文 + 英文", "简体中文", "英文"])
            self.language.currentIndexChanged.connect(lambda _value: self.changed.emit())
            self.searchable = QCheckBox("同时生成可搜索 PDF")
            self.searchable.setChecked(True)
            self.searchable.toggled.connect(lambda _value: self.changed.emit())
            row.addWidget(self.language)
            row.addWidget(self.searchable)
        elif tool == SCAN:
            self.shadows = QCheckBox("去阴影")
            self.tilt = QCheckBox("自动纠偏")
            self.split = QCheckBox("拆双页")
            self.line = QSpinBox()
            self.line.setRange(20, 80)
            self.line.setValue(50)
            self.line.setSuffix("%")
            self.line.setEnabled(False)
            self.line.valueChanged.connect(lambda _value: self.changed.emit())
            self.split.toggled.connect(self.line.setEnabled)
            for option in (self.shadows, self.tilt, self.split):
                option.setChecked(option is not self.split)
                option.toggled.connect(lambda _value: self.changed.emit())
                row.addWidget(option)
            row.addWidget(self.line)
        elif tool == PRINT:
            self.mode = QComboBox()
            self.mode.addItems(["单面", "双面补白", "小册子"])
            self.mode.currentIndexChanged.connect(self._mode)
            self.nup = QComboBox()
            self.nup.addItems(["每面 2 页", "每面 4 页", "每面 6 页"])
            self.nup.currentIndexChanged.connect(lambda _value: self.changed.emit())
            self.margin = QSpinBox()
            self.margin.setRange(5, 30)
            self.margin.setValue(10)
            self.margin.setSuffix(" mm")
            self.margin.valueChanged.connect(lambda _value: self.changed.emit())
            row.addWidget(self.mode)
            row.addWidget(self.nup)
            row.addWidget(label("边距"))
            row.addWidget(self.margin)
        elif tool == OFFICE:
            self.target = QComboBox()
            self.target.addItems([s.upper() for s in FORMATS])
            self.target.currentIndexChanged.connect(lambda _value: self.changed.emit())
            row.addWidget(label("输出格式"))
            row.addWidget(self.target)
            row.addWidget(label("预览仅展示原文或重排文本", "muted"))
        elif tool == DIFF:
            self.order = label("")
            self.order.setMaximumWidth(420)
            row.addWidget(self.order, 1)
            self.switch = button("交换原件与新版")
            self.switch.clicked.connect(self.swap.emit)
            row.addWidget(self.switch)
        elif tool == PIPELINE:
            self.steps: Sequence[str] = (SCAN, OCR)
            self.sequence = label("")
            self.sequence.setMaximumWidth(420)
            row.addWidget(self.sequence, 1)
            edit = button("编排步骤")
            edit.clicked.connect(self._edit)
            row.addWidget(edit)
        row.addStretch()
        if tool in (SCAN, PRINT, OCR):
            self.apply = button("刷新预览")
            self.apply.clicked.connect(self.refresh.emit)
            row.addWidget(self.apply)

    def _mode(self, index: int) -> None:
        if index == 2:
            self.nup.setCurrentIndex(0)
        self.nup.setEnabled(index != 2)
        self.changed.emit()

    def show_sources(self, paths: Sequence[Path]) -> None:
        if self.tool == DIFF:
            text = paths[0].name + "   →   " + paths[1].name
            self.order.setToolTip(text)
            self.order.setText(
                self.order.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, 360)
            )
        if self.tool == PIPELINE:
            text = f"{len(paths)} 份  ·  " + " → ".join(STEPS[s] for s in self.steps)
            self.sequence.setText(
                self.sequence.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, 390)
            )
            self.sequence.setToolTip(text)
        if self.tool == OFFICE:
            ext = paths[0].suffix[1:].lower()
            if FORMATS[self.target.currentIndex()] == ext:
                self.target.setCurrentIndex(4 if ext == "pdf" else 0)

    def plan(self) -> Plan:
        if self.tool == OCR:
            return Plan(
                language=LANGS[self.language.currentIndex()], searchable=self.searchable.isChecked()
            )
        if self.tool == SCAN:
            return Plan(
                shadows=self.shadows.isChecked(),
                straighten=self.tilt.isChecked(),
                split=self.line.value() if self.split.isChecked() else 0,
            )
        if self.tool == PRINT:
            return Plan(
                nup=(2, 4, 6)[self.nup.currentIndex()],
                mode=MODES[self.mode.currentIndex()],
                margin=self.margin.value(),
            )
        if self.tool == OFFICE:
            return Plan(target=FORMATS[self.target.currentIndex()])
        if self.tool == PIPELINE:
            return Plan(steps=self.steps)
        return Plan()

    def _edit(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("编排本地流水线")
        layout = QVBoxLayout(dialog)
        layout.addWidget(label("从上到下依次执行，每项最多添加一次。"))
        options = QComboBox()
        options.addItems(list(STEPS.values()))
        layout.addWidget(options)
        items = QListWidget()
        layout.addWidget(items)
        rows = list(self.steps)

        def refresh(i: int) -> None:
            items.clear()
            items.addItems([STEPS[x] for x in rows])
            items.setCurrentRow(min(i, len(rows) - 1))

        def add() -> None:
            key = tuple(STEPS)[options.currentIndex()]
            if key not in rows:
                rows.append(key)
                refresh(len(rows) - 1)

        def remove() -> None:
            i = items.currentRow()
            if i >= 0:
                rows.pop(i)
                refresh(i)

        def move(delta: int) -> None:
            i = items.currentRow()
            if i >= 0 and 0 <= i + delta < len(rows):
                rows.insert(i + delta, rows.pop(i))
                refresh(i + delta)

        def accept() -> None:
            try:
                plan = Plan(steps=rows)
                plan.validate(PIPELINE, (), True)
            except UserError as exc:
                QMessageBox.warning(dialog, "请调整步骤", str(exc))
                return
            self.steps = tuple(rows)
            dialog.accept()

        refresh(0)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        for name, callback in (
            ("添加", add),
            ("移除", remove),
            ("上移", lambda: move(-1)),
            ("下移", lambda: move(1)),
            ("完成", accept),
        ):
            control = button(name)
            control.clicked.connect(callback)
            buttons.addWidget(control)
        if dialog.exec():
            self.changed.emit()
        dialog.deleteLater()

    def confirm(self, paths: Sequence[Path]) -> bool:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("核对本地流水线")
        dialog.setText(f"处理 {len(paths)} 份文件，预计生成 {len(paths)} 份 PDF")
        dialog.setInformativeText(
            " → ".join(STEPS[key] for key in self.steps)
            + "\n每份串行执行，按输入顺序编号。任一步失败或取消将撤回整批，包括压缩无收益的情况。原件保留。"
        )
        dialog.setDetailedText("\n".join(f"{i:04d}  {p}" for i, p in enumerate(paths, 1)))
        start = dialog.addButton("执行全部", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton("返回检查", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        return dialog.clickedButton() == start
