"""离屏验证侧栏。不同缩放比例通过独立进程的 QT_SCALE_FACTOR 设置。"""

import os
import unittest
from dataclasses import replace
from typing import cast

from PySide6.QtCore import QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QWidget

from pagefold import VERSION
from pagefold.registry import DEFAULT_REGISTRY, RegistryError, ToolRegistry
from pagefold.sidebar import Sidebar
from pagefold.visual import configure


def settle() -> None:
    # 依次处理布局更新、滚动范围变化和延迟的焦点定位，不依赖固定睡眠时长。
    for _ in range(4):
        QApplication.processEvents()


class SidebarTests(unittest.TestCase):
    app: QApplication

    @classmethod
    def setUpClass(cls) -> None:
        existing = QApplication.instance()
        if existing is None:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            cls.app = QApplication([])
            configure(cls.app)
        elif isinstance(existing, QApplication):
            cls.app = existing
        else:
            raise RuntimeError("侧栏测试需要 QApplication")

    def setUp(self) -> None:
        self.host = QWidget()
        self.host.setObjectName("root")
        self.addCleanup(self._close)
        self.host.resize(930, 540)
        layout = QHBoxLayout(self.host)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.rail = Sidebar()
        layout.addWidget(self.rail)
        layout.addStretch()
        self.host.show()
        self.host.activateWindow()
        settle()

    def _close(self) -> None:
        self.host.close()
        self.host.deleteLater()
        settle()

    def _key(self, key: Qt.Key) -> None:
        target = QApplication.focusWidget()
        assert target is not None
        QTest.keyClick(target, key)
        settle()

    def _expand_all(self) -> None:
        for group in DEFAULT_REGISTRY.groups():
            self.rail.set_expanded(group.id, True)
        settle()

    def _assert_in_view(self, widget: QWidget) -> None:
        viewport = self.rail.scroll_area.viewport()
        rect = QRect(widget.mapTo(viewport, QPoint()), widget.size())
        self.assertTrue(widget.isVisible())
        self.assertTrue(viewport.rect().contains(rect), (viewport.rect(), rect))

    def test_default_state_matches_registry(self) -> None:
        groups = DEFAULT_REGISTRY.groups()
        self.assertEqual(self.rail.expansion_state(), {g.id: g.default_expanded for g in groups})
        self.assertEqual(self.rail.current_tool_id, "documents.merge")
        self.assertTrue(self.rail.tool_button("documents.merge").isChecked())
        self.assertEqual(
            [self.rail.group_button(g.id).text() for g in groups], [g.title for g in groups]
        )
        for group in groups:
            for spec in DEFAULT_REGISTRY.tools_for(group.id):
                item = self.rail.tool_button(spec.id)
                self.assertEqual(item.isVisible(), group.default_expanded)
                self.assertEqual(item.accessibleName(), spec.title)
                self.assertFalse(item.icon().isNull())
                self.assertEqual(item.height(), 42)

    def test_group_order_and_title_come_from_injected_registry(self) -> None:
        groups = DEFAULT_REGISTRY.groups()
        registry = ToolRegistry()
        for group in groups:
            if group.id == "security":
                group = replace(group, title="安全工具", order=1)
            registry.register(group)
            for tool in DEFAULT_REGISTRY.tools_for(group.id, include_unavailable=True):
                registry.register(tool)
        rail = Sidebar(self.host, registry=registry.freeze(), current_tool_id="security.unstamp")
        rail.resize(208, 540)
        rail.show()
        settle()
        security = rail.group_button("security")
        self.assertEqual(security.text(), "安全工具")
        self.assertLess(
            security.mapTo(rail, QPoint()).y(), rail.group_button("edit").mapTo(rail, QPoint()).y()
        )
        self.assertTrue(rail.tool_button("security.unstamp").isVisible())

    def test_unavailable_sections_only_show_status(self) -> None:
        self._expand_all()
        buttons = self.rail.findChildren(QPushButton, "nav")
        self.assertEqual(len(buttons), 7)
        notes = self.rail.findChildren(QLabel, "railNote")
        self.assertEqual(len(notes), 2)
        self.assertTrue(all(note.isVisible() and note.wordWrap() for note in notes))
        self.assertTrue(any("未启用" in note.text() for note in notes))
        self.assertTrue(any("后续" in note.text() for note in notes))
        self.assertIn("待开放", self.rail.group_button("edit").accessibleName())
        self.assertIn("未启用", self.rail.group_button("ai").accessibleName())

    def test_collapse_is_independent_and_preserves_selection(self) -> None:
        toggled = QSignalSpy(self.rail.expansion_changed)
        selected = QSignalSpy(self.rail.tool_activated)
        self.rail.group_button("convert").click()
        self.rail.group_button("documents").click()
        settle()
        self.assertTrue(self.rail.tool_button("convert.render").isVisible())
        self.assertFalse(self.rail.tool_button("documents.merge").isVisible())
        self.assertEqual(self.rail.current_tool_id, "documents.merge")
        header = self.rail.group_button("documents")
        self.assertTrue(header.property("currentHidden"))
        self.assertIn("合并 PDF", header.accessibleDescription())
        self.assertEqual(toggled.count(), 2)
        self.assertEqual(toggled.at(0), ["convert", True])
        self.assertEqual(toggled.at(1), ["documents", False])
        self.assertEqual(selected.count(), 0)
        self.rail.set_expanded("documents", True)
        self.rail.set_expanded("documents", True)
        self.assertFalse(header.property("currentHidden"))
        self.assertEqual(toggled.count(), 3)

    def test_mouse_activation_is_exclusive_and_idempotent(self) -> None:
        selected = QSignalSpy(self.rail.tool_activated)
        self.rail.set_expanded("documents", False)
        header = self.rail.group_button("security")
        QTest.mouseClick(header, Qt.MouseButton.LeftButton)
        settle()
        item = self.rail.tool_button("security.stamp")
        for _ in range(2):
            QTest.mouseClick(item, Qt.MouseButton.LeftButton)
        self.assertEqual(selected.count(), 1)
        self.assertEqual(selected.at(0), ["security.stamp"])
        self.assertFalse(self.rail.group_button("documents").property("currentHidden"))
        checked = [b for b in self.rail.findChildren(QPushButton, "nav") if b.isChecked()]
        self.assertEqual(checked, [item])

    def test_external_selection_reveals_tool_without_feedback(self) -> None:
        self._expand_all()
        self.rail.set_expanded("documents", False)
        selected = QSignalSpy(self.rail.tool_activated)
        self.rail.set_current_tool("documents.text")
        settle()
        self.assertEqual(self.rail.current_tool_id, "documents.text")
        self.assertTrue(self.rail.group_button("documents").isChecked())
        self._assert_in_view(self.rail.tool_button("documents.text"))
        self.assertEqual(selected.count(), 0)

    def test_rejected_selection_has_no_side_effects(self) -> None:
        original = self.rail.expansion_state()
        with self.assertRaises(RegistryError):
            self.rail.set_current_tool("ai.plan")
        with self.assertRaises(KeyError):
            self.rail.set_current_tool("missing")
        with self.assertRaises(KeyError):
            self.rail.set_expanded("unknown", True)
        with self.assertRaises(TypeError):
            self.rail.set_expanded("edit", cast(bool, 1))
        self.assertEqual(self.rail.expansion_state(), original)
        self.assertTrue(self.rail.tool_button("documents.merge").isChecked())

    def test_restore_by_id_does_not_write_back_or_mutate_input(self) -> None:
        toggled = QSignalSpy(self.rail.expansion_changed)
        state = {"documents": False, "edit": True, "removed": True, "security": cast(bool, "false")}
        self.rail.restore_expansion(state)
        snapshot = self.rail.expansion_state()
        self.assertFalse(snapshot["security"])
        self.assertNotIn("removed", snapshot)
        self.assertFalse(snapshot["documents"])
        self.assertTrue(snapshot["edit"])
        self.assertTrue(self.rail.group_button("documents").property("currentHidden"))
        self.assertEqual(toggled.count(), 0)
        restored = Sidebar(self.host, expansion=snapshot)
        self.assertEqual(snapshot, restored.expansion_state())
        snapshot.clear()
        self.assertTrue(restored.group_button("edit").isChecked())

    def test_left_right_enter_space_and_arrows(self) -> None:
        header = self.rail.group_button("security")
        header.setFocus()
        self._key(Qt.Key.Key_Right)
        self.assertTrue(header.isChecked())
        self._key(Qt.Key.Key_Right)
        self.assertTrue(self.rail.tool_button("security.stamp").hasFocus())
        self._key(Qt.Key.Key_Down)
        self.assertTrue(self.rail.tool_button("security.unstamp").hasFocus())
        self.assertEqual(self.rail.current_tool_id, "documents.merge")
        self._key(Qt.Key.Key_Return)
        self.assertEqual(self.rail.current_tool_id, "security.unstamp")
        self._key(Qt.Key.Key_Up)
        self._key(Qt.Key.Key_Space)
        self.assertEqual(self.rail.current_tool_id, "security.stamp")
        self._key(Qt.Key.Key_Left)
        self.assertTrue(header.hasFocus())
        self._key(Qt.Key.Key_Left)
        self.assertFalse(header.isChecked())
        self._key(Qt.Key.Key_Enter)
        self.assertTrue(header.isChecked())

    def test_focus_returns_to_header_if_active_child_is_hidden(self) -> None:
        self.rail.tool_button("documents.text").setFocus()
        self.rail.set_expanded("documents", False)
        settle()
        self.assertTrue(self.rail.group_button("documents").hasFocus())
        self._key(Qt.Key.Key_Down)
        self.assertTrue(self.rail.group_button("ai").hasFocus())

    def test_tab_order_skips_hidden_and_disabled_buttons(self) -> None:
        self.rail.group_button("convert").setFocus()
        self._key(Qt.Key.Key_Tab)
        self.assertTrue(self.rail.group_button("security").hasFocus())
        self._key(Qt.Key.Key_Backtab)
        self.assertTrue(self.rail.group_button("convert").hasFocus())
        self._key(Qt.Key.Key_Home)
        self.assertTrue(self.rail.group_button("edit").hasFocus())
        self.rail.settings_button.setDisabled(True)
        self._key(Qt.Key.Key_End)
        self.assertTrue(self.rail.help_button.hasFocus())
        self._key(Qt.Key.Key_Up)
        self.assertTrue(self.rail.group_button("ai").hasFocus())

    def test_keyboard_navigation_scrolls_to_offscreen_controls(self) -> None:
        self._expand_all()
        self.rail.help_button.setFocus()
        self._key(Qt.Key.Key_Home)
        self._assert_in_view(self.rail.group_button("edit"))
        for _ in range(11):
            self._key(Qt.Key.Key_Down)
        self.assertTrue(self.rail.group_button("ai").hasFocus())
        self._assert_in_view(self.rail.group_button("ai"))
        self.assertGreater(self.rail.scroll_area.verticalScrollBar().value(), 0)
        self._key(Qt.Key.Key_Home)
        self._assert_in_view(self.rail.group_button("edit"))

    def test_settings_and_help_do_not_select_a_tool(self) -> None:
        settings = QSignalSpy(self.rail.settings_requested)
        help_requests = QSignalSpy(self.rail.help_requested)
        tools = QSignalSpy(self.rail.tool_activated)
        self.rail.settings_button.setFocus()
        self._key(Qt.Key.Key_Return)
        QTest.mouseClick(self.rail.help_button, Qt.MouseButton.LeftButton)
        self.assertEqual((settings.count(), help_requests.count(), tools.count()), (1, 1, 0))
        self.assertEqual(self.rail.current_tool_id, "documents.merge")
        self.assertFalse(self.rail.settings_button.icon().isNull())

    def test_wheel_moves_only_the_middle_menu(self) -> None:
        self._expand_all()
        view = self.rail.scroll_area.viewport()
        bar = self.rail.scroll_area.verticalScrollBar()
        bar.setValue(0)
        fixed: list[QWidget] = [self.rail.settings_button, self.rail.help_button]
        fixed.extend(
            w for w in self.rail.findChildren(QLabel) if w.text() in {"叠页 PDF", "v" + VERSION}
        )
        self.assertEqual(len(fixed), 4)
        positions = [item.mapTo(self.host, QPoint()) for item in fixed]
        center = view.rect().center()
        event = QWheelEvent(
            QPointF(center),
            QPointF(view.mapToGlobal(center)),
            QPoint(),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.ScrollUpdate,
            False,
        )
        QApplication.sendEvent(view, event)
        settle()
        self.assertGreater(bar.value(), 0)
        bar.setValue(bar.maximum())
        settle()
        self.assertEqual([item.mapTo(self.host, QPoint()) for item in fixed], positions)
        for item in fixed:
            self.assertTrue(
                self.host.rect().contains(QRect(item.mapTo(self.host, QPoint()), item.size()))
            )

    def test_layout_at_supported_sizes_and_scale(self) -> None:
        scale = float(os.environ.get("QT_SCALE_FACTOR", "1"))
        self.assertAlmostEqual(self.rail.devicePixelRatioF(), scale, places=2)
        for width, height in ((930, 540), (1060, 708)):
            with self.subTest(width=width, height=height, scale=scale):
                self.host.resize(width, height)
                self._expand_all()
                self.assertEqual(self.rail.width(), 208)
                self.assertEqual(self.rail.height(), height)
                self.assertEqual(self.rail.scroll_area.horizontalScrollBar().maximum(), 0)
                self.assertGreater(self.rail.scroll_area.verticalScrollBar().maximum(), 0)
                for item in self.rail.findChildren(QPushButton, "nav"):
                    self.assertEqual(item.height(), 42)
                    self.assertGreaterEqual(
                        item.width(), item.fontMetrics().horizontalAdvance(item.text()) + 54
                    )
                image = self.rail.grab()
                self.assertEqual(image.width(), round(208 * scale))
                self.assertEqual(image.height(), int(height * scale + 0.5))
                self.rail.restore_expansion(dict.fromkeys(self.rail.expansion_state(), False))
                settle()
                self.assertEqual(self.rail.scroll_area.verticalScrollBar().maximum(), 0)


if __name__ == "__main__":
    unittest.main()
