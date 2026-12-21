"""全局设置编辑器。启动时应用已保存的输入限额，编辑草稿不影响当前会话。"""

import os
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .model import LIMIT_RULES, MAX_FILES, Limits, UserError, local_path
from .preferences import LimitSnapshot, LimitSource, Preferences
from .process_limits import MEMORY_VARIABLE, ProcessBudget
from .registry import ToolRegistry
from .runner import _STARTUP_MEMORY
from .source_streams import DiskBudget
from .task_queue import startup_snapshot
from .visual import button, icon, label


def _input_ceiling(memory_mb: int) -> int:
    # 共用一个输入上限，按七项工具中内存压力最大的图片转 PDF 留出余量。
    if memory_mb >= 1536:
        return 256
    if memory_mb >= 1024:
        return 192
    return LIMIT_RULES["max_mb"].default


def _session_limits(
    startup: LimitSnapshot, preferences: Preferences, ceiling: int
) -> LimitSnapshot:
    if startup.sources["max_mb"] is not LimitSource.DEFAULT or "max_mb" not in preferences.limits:
        return startup
    requested = preferences.limits["max_mb"]
    source = LimitSource.USER if requested <= ceiling else LimitSource.DEPLOYMENT
    return LimitSnapshot(
        {**startup.values, "max_mb": min(requested, ceiling)},
        {**startup.sources, "max_mb": source},
    )


def _note(text: str) -> QLabel:
    note = label(text, "muted")
    note.setWordWrap(True)
    return note


class _ShortcutEdit(QKeySequenceEdit):
    def __init__(self, title: str) -> None:
        super().__init__()
        self.setMaximumSequenceLength(1)
        self.setClearButtonEnabled(True)
        self.setAccessibleName(title + "快捷键")
        self.setMinimumWidth(130)
        # Qt 每次录入或清空后都会重新设置内置提示。
        self.editingFinished.connect(self.refresh_prompt)
        self.keySequenceChanged.connect(self.refresh_prompt)
        self.refresh_prompt()

    def refresh_prompt(self) -> None:
        editor = self.findChild(QLineEdit)
        if editor is not None:
            editor.setPlaceholderText("按下快捷键")


class PreferencesPage(QFrame):
    def __init__(self, registry: ToolRegistry, limits: Limits) -> None:
        super().__init__()
        self.setObjectName("box")
        self._startup = startup_snapshot(limits)
        self._session_bound = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 8, 16, 10)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet("""
            QTabWidget::pane { border: none; border-top: 1px solid #eceef2; }
            QTabBar::tab { background: white; color: #586577; font-size: 14px;
                padding: 12px 16px; border-bottom: 2px solid transparent; }
            QTabBar::tab:hover { color: #d8422f; }
            QTabBar::tab:selected { color: #d8422f; font-weight: 600;
                border-bottom: 2px solid #ed503b; }
            QTabBar::tab:focus { background: #fff7f4; }
            QScrollArea, QWidget#settingsBody { background: white; border: none; }
            QScrollBar:vertical { width: 7px; background: white; }
            QScrollBar::handle:vertical { background: #dce1e7; border-radius: 3px; min-height: 26px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            QLabel#preferenceHeading { font-size: 15px; font-weight: 600; }
        """)
        layout.addWidget(self.tabs)
        self._general()
        self._keys(registry)
        self._performance()
        self._models()

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Polish and not self._session_bound:
            self._bind_session()
        return super().event(event)

    def _bind_session(self) -> None:
        # 设置页嵌入窗口后才有对应的配置存储。每个窗口只在首次显示前绑定一次，
        # 避免重载设置或编辑草稿改变正在排队的任务及其预检回执校验。
        from .ui import Window

        host = self.window()
        if not isinstance(host, Window) or host.preferences_page is not self:
            return
        self._session_bound = True
        if host.loaded.warning or host.queue.active:
            return
        current = _session_limits(self._startup, host.loaded.preferences, self._ceiling)
        if current is self._startup:
            return
        host._limits = current
        host.limits = current.limits
        self._input_value.setText(f"{current.values['max_mb']} MiB")
        self._input_source.setText(current.sources["max_mb"].value)
        host.select_tool(host.workspace.spec.id)

    def _tab(self, title: str) -> QVBoxLayout:
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        body = QWidget()
        body.setObjectName("settingsBody")
        content = QVBoxLayout(body)
        content.setContentsMargins(10, 20, 12, 14)
        content.setSpacing(12)
        scroll.setWidget(body)
        self.tabs.addTab(scroll, title)
        return content

    def _general(self) -> None:
        box = self._tab("常规与保存")
        box.addWidget(label("默认保存位置", "preferenceHeading"))
        self.directory = QLineEdit()
        self.directory.setPlaceholderText("与首份源文件相同的目录")
        self.directory.setAccessibleName("默认保存位置")
        self.directory.addAction(icon("folder"), QLineEdit.ActionPosition.LeadingPosition)
        self.browse = button("选择目录")
        self.browse.clicked.connect(self._browse)
        self.reset_directory = button("恢复默认", "flat")
        self.reset_directory.setAccessibleName("恢复到源文件所在目录")
        self.reset_directory.clicked.connect(self.directory.clear)
        row = QHBoxLayout()
        row.addWidget(self.directory, 1)
        row.addWidget(self.browse)
        row.addWidget(self.reset_directory)
        box.addLayout(row)
        box.addWidget(
            _note("工具中手动选择的位置优先。处理敏感文档前，请检查目标目录是否会同步到云端。")
        )
        box.addSpacing(6)
        box.addWidget(label("", "line"))
        box.addSpacing(4)
        box.addWidget(label("外观与导航", "preferenceHeading"))
        box.addWidget(label("浅色主题  ·  暖珊瑚红", "field"))
        box.addWidget(_note("侧栏会自动记住各分组的展开状态。当前版本仅支持浅色主题。"))
        box.addStretch()

    def _browse(self) -> None:
        try:
            initial = str(local_path(self.directory.text())) if self.directory.text() else ""
        except UserError:
            initial = ""
        directory = QFileDialog.getExistingDirectory(self, "选择默认保存位置", initial)
        if directory:
            self.directory.setText(str(Path(directory)))

    def _keys(self, registry: ToolRegistry) -> None:
        box = self._tab("快捷键")
        heading = QHBoxLayout()
        heading.addWidget(label("切换工具", "preferenceHeading"))
        heading.addStretch()
        self.reset_shortcuts = button("清空快捷键", "flat")
        self.reset_shortcuts.clicked.connect(self._clear_keys)
        heading.addWidget(self.reset_shortcuts)
        box.addLayout(heading)
        box.addWidget(
            _note("点击输入框后按下组合键。支持 Ctrl 或 Alt 加字母、数字，以及 F1 至 F12。")
        )
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(1, 1)
        grid.setColumnMinimumWidth(2, 12)
        grid.setColumnStretch(4, 1)
        self.shortcuts: dict[str, _ShortcutEdit] = {}
        for group in registry.groups():
            for spec in registry.tools_for(group.id):
                edit = _ShortcutEdit(spec.title)
                row, column = divmod(len(self.shortcuts), 2)
                grid.addWidget(label(spec.title, "field"), row, column * 3)
                grid.addWidget(edit, row, column * 3 + 1)
                self.shortcuts[spec.id] = edit
        box.addLayout(grid)
        box.addStretch()

    def _clear_keys(self) -> None:
        for edit in self.shortcuts.values():
            edit.clear()
            edit.refresh_prompt()

    def _performance(self) -> None:
        box = self._tab("性能与存储")
        try:
            memory = ProcessBudget.parse(_STARTUP_MEMORY).memory_mb
        except UserError:
            memory = 0
        self._ceiling = _input_ceiling(memory)
        box.addWidget(label("下次启动的总输入上限", "preferenceHeading"))
        self.input_limit = QComboBox()
        self.input_limit.setAccessibleName("下次启动的总输入上限")
        self.input_limit.setMinimumContentsLength(14)
        self.input_limit.setEnabled(
            self._startup.sources["max_mb"] is LimitSource.DEFAULT and memory > 0
        )
        box.addWidget(self.input_limit)
        self._limit_hint = _note("")
        box.addWidget(self._limit_hint)
        self._restore_limit(Preferences())
        box.addWidget(label("", "line"))
        box.addWidget(label("当前运行限额", "preferenceHeading"))
        startup = self._startup
        rows = (
            ("max_mb", "总输入大小", "MiB"),
            ("max_pages", "总页数", "页"),
            ("max_mp", "单张图片", "百万像素"),
            ("output_mb", "总输出大小", "MiB"),
            ("timeout", "单次超时", "秒"),
        )
        grid = QGridLayout()
        grid.setColumnStretch(0, 2)
        grid.setColumnStretch(1, 2)
        grid.setColumnStretch(2, 3)
        grid.setVerticalSpacing(12)
        for column, title in enumerate(("项目", "生效值", "来源")):
            grid.addWidget(label(title, "field"), 0, column)
        for index, (key, title, unit) in enumerate(rows, 1):
            source = startup.sources[key].value
            if startup.sources[key] is LimitSource.ENVIRONMENT:
                source = LIMIT_RULES[key].variable
            elif startup.sources[key] is LimitSource.DEPLOYMENT:
                source = "启动参数"
            grid.addWidget(label(title), index, 0)
            value_label = label(f"{startup.values[key]} {unit}")
            source_label = label(source, "muted")
            grid.addWidget(value_label, index, 1)
            grid.addWidget(source_label, index, 2)
            if key == "max_mb":
                self._input_value = value_label
                self._input_source = source_label
        grid.addWidget(label("进程树内存"), 6, 0)
        grid.addWidget(label(f"{memory} MiB" if memory else "配置无效"), 6, 1)
        grid.addWidget(
            label(MEMORY_VARIABLE if _STARTUP_MEMORY is not None else "默认值", "muted"), 6, 2
        )
        box.addLayout(grid)
        box.addWidget(label("", "line"))
        box.addWidget(
            _note(
                f"每次最多添加 {MAX_FILES} 个文件。写入时会在本机创建私有快照，"
                f"工作目录所在磁盘需在输入总大小之外另留 {DiskBudget().reserve_bytes // 1024**2} MiB 空间。"
            )
        )
        box.addStretch()

    def _restore_limit(self, preferences: Preferences) -> None:
        control = self.input_limit
        control.clear()
        default = LIMIT_RULES["max_mb"].default
        if self._startup.sources["max_mb"] is not LimitSource.DEFAULT:
            control.addItem(f"{self._startup.values['max_mb']} MiB")
            self._limit_hint.setText("环境变量或启动参数已指定输入上限，本机偏好将保留。")
            return
        saved = preferences.limits.get("max_mb")
        control.addItem(f"默认 · {default} MiB", None)
        values = {value for value in (32, 64, 192, 256) if value <= self._ceiling}
        if saved is not None and saved <= self._ceiling:
            values.add(saved)
        for value in sorted(values - {default}):
            control.addItem(f"{value} MiB", value)
        if saved is not None and saved > self._ceiling:
            control.addItem(f"已保存 {saved} MiB · 生效上限 {self._ceiling} MiB", saved)
        if saved is not None and saved != default:
            control.setCurrentIndex(control.findData(saved))
        self._limit_hint.setText(
            f"保存并重启后生效。按当前内存预算，设置页最多可选 {self._ceiling} MiB。"
            "复杂 PDF 或大图仍可能触及内存上限。"
        )

    def _models(self) -> None:
        box = self._tab("AI 模型")
        box.addWidget(label("AI 智能助手未启用", "preferenceHeading"))
        box.addWidget(_note("当前版本仅在本机处理文档，不会连接模型服务或发送文档内容。"))
        box.addSpacing(6)
        self.ollama = button("暂未开放")
        self.byok = button("暂未开放")
        for title, control in (("Ollama 本地模型", self.ollama), ("自带密钥（BYOK）", self.byok)):
            row = QHBoxLayout()
            row.addWidget(label(title, "field"))
            row.addStretch()
            control.setEnabled(False)
            control.setAccessibleName(title + "暂未开放")
            row.addWidget(control)
            box.addLayout(row)
        box.addStretch()

    def restore(self, preferences: Preferences) -> None:
        self._restore_limit(preferences)
        directory = preferences.default_directory
        self.directory.setText(str(directory) if directory else "")
        for tool_id, edit in self.shortcuts.items():
            edit.setKeySequence(
                QKeySequence.fromString(
                    preferences.shortcuts.get(tool_id, ""), QKeySequence.SequenceFormat.PortableText
                )
            )
            edit.refresh_prompt()
        self.tabs.setCurrentIndex(0)
        for scroll in self.tabs.findChildren(QScrollArea):
            scroll.verticalScrollBar().setValue(0)

    def draft(self, original: Preferences, expansion: Mapping[str, bool]) -> Preferences:
        try:
            text = self.directory.text()
            path = local_path(text) if text else None
            updated = replace(original, default_directory=path, expansion=expansion)
            if (
                path is not None
                and path != original.default_directory
                and (not path.is_dir() or not os.access(path, os.W_OK))
            ):
                raise UserError("目录不存在或不可写。")
        except (OSError, UserError) as exc:
            self.tabs.setCurrentIndex(0)
            self.directory.setFocus()
            raise UserError("默认保存位置无效，请选择已存在且可写的本机目录。") from exc
        bindings = {
            tool_id: edit.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
            for tool_id, edit in self.shortcuts.items()
            if not edit.keySequence().isEmpty()
        }
        limits = dict(updated.limits)
        if self.input_limit.isEnabled():
            selected = self.input_limit.currentData()
            if selected is None:
                if limits.get("max_mb") != LIMIT_RULES["max_mb"].default:
                    limits.pop("max_mb", None)
            elif selected != limits.get("max_mb"):
                if LIMIT_RULES["max_mb"].validate(selected) > self._ceiling:
                    self.tabs.setCurrentIndex(2)
                    raise UserError("总输入大小超过当前可选上限。")
                limits["max_mb"] = selected
        try:
            return replace(updated, shortcuts=bindings, limits=limits)
        except UserError:
            self.tabs.setCurrentIndex(1)
            raise
