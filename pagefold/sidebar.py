"""注册表驱动的工具侧栏。只发出导航意图，不创建工作区或启动任务。"""

from collections.abc import Mapping
from functools import partial

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import VERSION
from .registry import DEFAULT_REGISTRY, Availability, GroupSpec, ToolRegistry, ToolSpec
from .visual import ACCENT, LOGO, MUTED, button, icon, label, svg


class _Section(QWidget):
    """组头始终可操作，未交付的分组展开后只展示说明。"""

    def __init__(self, group: GroupSpec, registry: ToolRegistry) -> None:
        super().__init__()
        self.group = group
        self.tools: dict[str, QPushButton] = {}
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        self.header = button(group.title, "railGroup")
        self.header.setAccessibleName(group.title)
        self.header.setCheckable(True)
        self.header.setFixedHeight(34)
        self.header.setProperty("groupId", group.id)
        row = QHBoxLayout(self.header)
        row.setContentsMargins(0, 0, 10, 0)
        row.setSpacing(6)
        row.addStretch()
        if group.availability is not Availability.AVAILABLE:
            state = "待开放" if group.availability is Availability.PLANNED else "未启用"
            badge = label(state, "railState")
            badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            row.addWidget(badge)
            self.header.setAccessibleName(f"{group.title}，{state}")
        self.arrow = label("")
        self.arrow.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.arrow.setFixedSize(15, 15)
        row.addWidget(self.arrow)
        box.addWidget(self.header)

        self.body = QWidget()
        items = QVBoxLayout(self.body)
        items.setContentsMargins(0, 0, 0, 0)
        items.setSpacing(3)
        for spec in registry.tools_for(group.id):
            caption = "Office / MD" if spec.id == "convert.office" else spec.title
            nav = button("   " + caption, "nav")
            nav.setAccessibleName(spec.title)
            nav.setAccessibleDescription(spec.description)
            nav.setProperty("toolId", spec.id)
            nav.setCheckable(True)
            nav.setIconSize(QSize(20, 20))
            nav.setFixedHeight(42)
            nav.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            self.tools[spec.id] = nav
            items.addWidget(nav)
        if not self.tools:
            planned = registry.tools_for(group.id, include_unavailable=True)
            titles = "、".join(spec.title for spec in planned)
            if group.availability is Availability.DISABLED:
                message = f"{group.title}尚未启用。"
            else:
                message = f"{titles}将在后续版本开放。" if titles else "本组工具尚未开放。"
            note = label(message, "railNote")
            note.setWordWrap(True)
            items.addWidget(note)
        box.addWidget(self.body)

    def refresh(self, current: ToolSpec) -> None:
        expanded = self.header.isChecked()
        hidden_selection = not expanded and self.group.id == current.group_id
        self.body.setVisible(expanded)
        self.header.setProperty("currentHidden", hidden_selection)
        self.header.style().unpolish(self.header)
        self.header.style().polish(self.header)
        status = "已展开" if expanded else "已折叠"
        if hidden_selection:
            status += f"，当前工具为{current.title}"
        self.header.setAccessibleDescription(status)
        self.header.setToolTip(status)
        arrow = icon("down" if expanded else "chevron_right", ACCENT if hidden_selection else MUTED)
        self.arrow.setPixmap(arrow.pixmap(15, 15))


class Sidebar(QFrame):
    """独立侧栏。稳定 ID 用于信号和状态快照，持久化由全局设置层负责。"""

    tool_activated = Signal(str)
    expansion_changed = Signal(str, bool)
    settings_requested = Signal()
    help_requested = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        registry: ToolRegistry = DEFAULT_REGISTRY,
        current_tool_id: str = "documents.merge",
        expansion: Mapping[str, bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("rail")
        self.setFixedWidth(208)
        self.setAccessibleName("工具导航")
        self._registry = registry
        self._current = registry.resolve(current_tool_id)
        self._sections: dict[str, _Section] = {}
        self._owners: dict[QPushButton, _Section] = {}
        self.scroll_area = QScrollArea()
        self.settings_button = button("  设置", "railFooter", "settings")
        self.help_button = button("  使用帮助", "railFooter", "help")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 25, 1, 12)
        root.setSpacing(0)
        root.addLayout(self._brand())
        root.addSpacing(16)
        self._populate_menu()
        root.addWidget(self.scroll_area, 1)
        root.addLayout(self._footer())

        self._order = [*self._owners, self.settings_button, self.help_button]
        for control in self._order:
            control.setAutoDefault(False)
            control.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            control.installEventFilter(self)
        if expansion is not None:
            self.restore_expansion(expansion)
        initial = self._sections[self._current.group_id]
        focus = self.tool_button(current_tool_id) if initial.header.isChecked() else initial.header
        focus.setFocus(Qt.FocusReason.OtherFocusReason)

    @staticmethod
    def _brand() -> QHBoxLayout:
        brand = QHBoxLayout()
        brand.setContentsMargins(28, 0, 16, 0)
        brand.setSpacing(10)
        logo = label("")
        logo.setPixmap(svg(LOGO, 36, 36))
        brand.addWidget(logo)
        brand.addWidget(label("叠页 PDF", "brand"), 1)
        return brand

    def _populate_menu(self) -> None:
        self.scroll_area.setObjectName("railScroll")
        self.scroll_area.viewport().setObjectName("railViewport")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        menu = QWidget()
        menu.setObjectName("railMenu")
        groups = QVBoxLayout(menu)
        groups.setContentsMargins(16, 2, 15, 8)
        groups.setSpacing(6)
        groups.setSizeConstraint(QLayout.SizeConstraint.SetMinAndMaxSize)
        for group in self._registry.groups():
            section = _Section(group, self._registry)
            self._sections[group.id] = section
            groups.addWidget(section)
            section.header.setChecked(group.default_expanded or group.id == self._current.group_id)
            section.header.toggled.connect(partial(self._on_expansion, section))
            self._owners[section.header] = section
            for key, nav in section.tools.items():
                self._owners[nav] = section
                nav.clicked.connect(partial(self._activate, key))
                self._mark(self._registry.resolve(key), key == self.current_tool_id)
            section.refresh(self._current)
        groups.addStretch()
        self.scroll_area.setWidget(menu)

    def _footer(self) -> QVBoxLayout:
        footer = QVBoxLayout()
        footer.setContentsMargins(16, 6, 16, 0)
        footer.setSpacing(3)
        footer.addWidget(label("", "line"))
        self.settings_button.setAccessibleName("设置")
        self.settings_button.clicked.connect(self.settings_requested)
        footer.addWidget(self.settings_button)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 10, 0)
        self.help_button.setAccessibleName("使用帮助")
        self.help_button.clicked.connect(self.help_requested)
        bottom.addWidget(self.help_button)
        bottom.addStretch()
        bottom.addWidget(label("v" + VERSION, "section"))
        footer.addLayout(bottom)
        return footer

    @property
    def current_tool_id(self) -> str:
        return self._current.id

    def group_button(self, group_id: str) -> QPushButton:
        return self._sections[group_id].header

    def tool_button(self, tool_id: str) -> QPushButton:
        spec = self._registry.resolve(tool_id)
        return self._sections[spec.group_id].tools[tool_id]

    def expansion_state(self) -> dict[str, bool]:
        return {key: section.header.isChecked() for key, section in self._sections.items()}

    def restore_expansion(self, state: Mapping[str, bool]) -> None:
        """忽略过期分组与损坏的配置值，恢复时不触发二次保存。"""
        with QSignalBlocker(self):
            for key, value in state.items():
                if key in self._sections and type(value) is bool:
                    self.set_expanded(key, value)

    def set_expanded(self, group_id: str, expanded: bool) -> None:
        if type(expanded) is not bool:
            raise TypeError("展开状态必须是布尔值")
        self.group_button(group_id).setChecked(expanded)

    def _on_expansion(self, section: _Section, expanded: bool) -> None:
        focus = QApplication.focusWidget()
        if not expanded and focus is not None and section.body.isAncestorOf(focus):
            section.header.setFocus(Qt.FocusReason.OtherFocusReason)
        section.refresh(self._current)
        if section.header.hasFocus():
            self._reveal(section if expanded else section.header)
        self.expansion_changed.emit(section.group.id, expanded)

    def _mark(self, spec: ToolSpec, selected: bool) -> None:
        nav = self._sections[spec.group_id].tools[spec.id]
        nav.setChecked(selected)
        if spec.icon_key is not None:
            nav.setIcon(icon(spec.icon_key, ACCENT if selected else MUTED))

    def set_current_tool(self, tool_id: str) -> None:
        """同步外部选择，展开目标组，不向主窗口回发激活信号。"""
        spec = self._registry.resolve(tool_id)
        previous = self._current
        self._current = spec
        if previous.id != tool_id:
            self._mark(previous, False)
            self._sections[previous.group_id].refresh(spec)
        self._mark(spec, True)
        self.set_expanded(spec.group_id, True)
        self._reveal(self.tool_button(tool_id))

    def _activate(self, tool_id: str) -> None:
        changed = self.current_tool_id != tool_id
        self.set_current_tool(tool_id)
        if changed:
            self.tool_activated.emit(tool_id)

    def _reveal(self, target: QWidget) -> None:
        # 折叠会改变滚动范围，等 Qt 完成本次布局再定位。
        def scroll_to_target() -> None:
            if target.isVisible():
                self.scroll_area.ensureWidgetVisible(target, 0, 3)

        QTimer.singleShot(0, self, scroll_to_target)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if isinstance(watched, QPushButton):
            if event.type() == QEvent.Type.FocusIn and watched in self._owners:
                self._reveal(watched)
            elif (
                event.type() == QEvent.Type.KeyPress
                and isinstance(event, QKeyEvent)
                and event.modifiers()
                in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier)
            ):
                return self._key(watched, event)
        return super().eventFilter(watched, event)

    def _key(self, control: QPushButton, event: QKeyEvent) -> bool:
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                control.click()
            return True
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
            visible = [b for b in self._order if b.isVisible() and b.isEnabled()]
            if control not in visible:
                return False
            index = visible.index(control)
            destinations: dict[int, int] = {
                Qt.Key.Key_Home: 0,
                Qt.Key.Key_End: len(visible) - 1,
                Qt.Key.Key_Up: max(0, index - 1),
                Qt.Key.Key_Down: min(len(visible) - 1, index + 1),
            }
            visible[destinations[key]].setFocus(Qt.FocusReason.TabFocusReason)
            return True
        section = self._owners.get(control)
        if section is None:
            return False
        if key == Qt.Key.Key_Left:
            if control is section.header:
                section.header.setChecked(False)
            else:
                section.header.setFocus(Qt.FocusReason.BacktabFocusReason)
            return True
        if key == Qt.Key.Key_Right:
            if not section.header.isChecked():
                section.header.setChecked(True)
            elif control is section.header and section.tools:
                next(iter(section.tools.values())).setFocus(Qt.FocusReason.TabFocusReason)
            return True
        return False
