"""配置和旧进程限额契约。所有写入均位于独立的临时目录。"""

import json
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from pagefold.model import Limits, Tool, UserError
from pagefold.preferences import (
    CONFIG_VERSION,
    MAX_CONFIG_BYTES,
    LimitSource,
    Preferences,
    PreferencesStore,
    resolve_limits,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

    from pagefold.password_workspace import PasswordWorkspace
    from pagefold.task_queue import TaskEvent
    from pagefold.ui import Window

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024**2
# 固定 v1.1.0 的边界，避免测试跟随生产配置一起改变。
BOUNDS = {
    "max_mb": ("PAGEFOLD_MAX_MB", 1, 512),
    "max_pages": ("PAGEFOLD_MAX_PAGES", 1, 5000),
    "max_mp": ("PAGEFOLD_MAX_MP", 1, 64),
    "timeout": ("PAGEFOLD_TIMEOUT", 5, 3600),
    "output_mb": ("PAGEFOLD_OUTPUT_MB", 1, 4096),
}


class LimitTests(unittest.TestCase):
    def test_legacy_defaults_and_units(self) -> None:
        expected = Limits(128 * MIB, 1000, 32_000_000, 180, 1024 * MIB)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Limits.from_env(), expected)
            snapshot = resolve_limits(Preferences())
        self.assertEqual(snapshot.limits, expected)
        self.assertEqual(set(snapshot.sources.values()), {LimitSource.DEFAULT})
        self.assertEqual(
            snapshot.worker_env(),
            {
                "PAGEFOLD_MAX_MB": "128",
                "PAGEFOLD_MAX_PAGES": "1000",
                "PAGEFOLD_MAX_MP": "32",
                "PAGEFOLD_TIMEOUT": "180",
                "PAGEFOLD_OUTPUT_MB": "1024",
            },
        )

    def test_bounds_match_legacy_environment_and_typed_preferences(self) -> None:
        for key, (name, minimum, maximum) in BOUNDS.items():
            for valid in (minimum, maximum):
                with (
                    self.subTest(key=key, value=valid),
                    patch.dict(os.environ, {name: str(valid).zfill(5)}, clear=True),
                ):
                    from_preferences = resolve_limits(
                        Preferences(limits={key: valid}), environment={}
                    )
                    self.assertEqual(from_preferences.limits, Limits.from_env())
                    self.assertEqual(resolve_limits(Preferences()).limits, Limits.from_env())
            for invalid in (minimum - 1, maximum + 1):
                with self.subTest(key=key, value=invalid):
                    with self.assertRaisesRegex(UserError, name):
                        Preferences(limits={key: invalid})
                    with self.assertRaisesRegex(UserError, name):
                        resolve_limits(Preferences(), environment={}, hard_limits={key: invalid})
                    with (
                        patch.dict(os.environ, {name: str(invalid)}, clear=True),
                        self.assertRaisesRegex(UserError, name),
                    ):
                        Limits.from_env()

    def test_malformed_environment_is_not_silently_ignored(self) -> None:
        prefs = Preferences(limits={"max_mb": 120})
        for bad in ("", "0", "+2", " 12", "1.5", "000001", "１", "20\n", "513"):
            with (
                self.subTest(value=bad),
                patch.dict(os.environ, {"PAGEFOLD_MAX_MB": bad}, clear=True),
            ):
                with self.assertRaisesRegex(UserError, "PAGEFOLD_MAX_MB"):
                    Limits.from_env()
                with self.assertRaisesRegex(UserError, "PAGEFOLD_MAX_MB"):
                    resolve_limits(prefs, hard_limits={"max_mb": 100})

    def test_each_limit_has_an_independent_source(self) -> None:
        prefs = Preferences(limits={"max_mb": 96, "max_pages": 750, "timeout": 40})
        snapshot = resolve_limits(
            prefs,
            environment={
                "PAGEFOLD_MAX_MB": "300",
                "PAGEFOLD_TIMEOUT": "200",
                "PAGEFOLD_FONT": "local",
            },
            hard_limits={"max_mb": 150, "max_pages": 900, "output_mb": 800},
        )
        self.assertEqual(snapshot.limits, Limits(150 * MIB, 750, 32_000_000, 200, 800 * MIB))
        self.assertEqual(
            snapshot.sources,
            {
                "max_mb": LimitSource.DEPLOYMENT,
                "max_pages": LimitSource.USER,
                "max_mp": LimitSource.DEFAULT,
                "timeout": LimitSource.ENVIRONMENT,
                "output_mb": LimitSource.DEPLOYMENT,
            },
        )
        self.assertEqual(prefs.limits, {"max_mb": 96, "max_pages": 750, "timeout": 40})
        self.assertNotIn("PAGEFOLD_FONT", snapshot.worker_env())

    def test_queued_snapshot_cannot_follow_later_changes(self) -> None:
        inputs = {"max_mp": 10}
        environment = {"PAGEFOLD_MAX_PAGES": "250"}
        caps = {"max_mb": 75}
        prefs = Preferences(limits=inputs)
        first = resolve_limits(prefs, environment=environment, hard_limits=caps)
        inputs["max_mp"] = 24
        environment["PAGEFOLD_MAX_PAGES"] = "500"
        caps["max_mb"] = 42
        second = resolve_limits(
            Preferences(limits=inputs), environment=environment, hard_limits=caps
        )
        self.assertEqual(first.limits, Limits(75 * MIB, 250, 10_000_000))
        self.assertEqual(second.limits, Limits(42 * MIB, 500, 24_000_000))
        self.assertEqual(prefs.limits["max_mp"], 10)
        self.assertRaises(FrozenInstanceError, setattr, first.limits, "timeout", 5)
        with self.assertRaises(TypeError):
            cast(dict[str, int], first.values)["max_mp"] = 3
        with self.assertRaises(TypeError):
            cast(dict[str, LimitSource], first.sources)["timeout"] = LimitSource.USER

    def test_worker_environment_round_trip_without_global_changes(self) -> None:
        with patch.dict(os.environ, {"PAGEFOLD_MAX_MB": "36", "PAGEFOLD_FONT": "same"}, clear=True):
            before = dict(os.environ)
            snapshot = resolve_limits(Preferences(limits={"max_pages": 222, "timeout": 50}))
            env = snapshot.worker_env()
            self.assertEqual(dict(os.environ), before)
            self.assertEqual(set(env), {row[0] for row in BOUNDS.values()})
            self.assertEqual(snapshot.limits.max_bytes, 36 * MIB)
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(Limits.from_env(), snapshot.limits)
            env["PAGEFOLD_MAX_MB"] = "512"
            self.assertEqual(snapshot.worker_env()["PAGEFOLD_MAX_MB"], "36")
            self.assertEqual(dict(os.environ), before)

    def test_untrusted_values_cannot_define_deployment_policy(self) -> None:
        for invalid in (True, False, "50", 7.5, None, ["100"]):
            with self.subTest(value=invalid), self.assertRaises(UserError):
                Preferences.parse({"version": 1, "limits": {"timeout": invalid}})
        with self.assertRaises(UserError):
            Limits.from_values({"max_bytes": 128})
        with self.assertRaises(UserError):
            resolve_limits(Preferences(), environment={}, hard_limits={"memory": 32})
        with self.assertRaises(UserError):
            Preferences.parse({"version": 1, "hard_limits": {"max_mb": 512}})


class PreferencesTests(unittest.TestCase):
    def test_standard_library_only_and_no_gui_side_effects(self) -> None:
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pagefold.preferences import Preferences, resolve_limits\n"
            "assert resolve_limits(Preferences(),environment={}).limits.timeout == 180\n"
            "assert not {'PySide6','pagefold.ui','pagefold.engine','pagefold.worker'} & sys.modules.keys()"
        )
        subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c", script, str(ROOT)], check=True, timeout=10
        )

    def test_output_directory_precedence_without_silent_redirection(self) -> None:
        configured = ROOT / "尚未创建的输出目录"
        selected = ROOT / "本次保存目录"
        first = ROOT / "输入" / "文档.pdf"
        prefs = Preferences(default_directory=configured)
        self.assertEqual(prefs.output_parent(selected, first), selected)
        self.assertEqual(prefs.output_parent(None, first), configured)
        self.assertEqual(Preferences().output_parent(None, first), first.parent)
        self.assertIsNone(Preferences().output_parent(None, None))
        with self.assertRaises(UserError):
            prefs.output_parent(Path("relative"), first)

    def test_invalid_paths_are_rejected(self) -> None:
        for raw in (
            "",
            "relative",
            str(ROOT / ".." / "outer"),
            r"\\host\share\private",
            str(ROOT) + "\0",
            111,
            True,
        ):
            with self.subTest(path=raw), self.assertRaises(UserError):
                Preferences.parse({"version": 1, "default_directory": raw})

    def test_menu_ids_keyboard_normalization_and_defensive_copies(self) -> None:
        shortcuts = {"security.unstamp": " shift + ctrl + u ", "documents.text": "f8"}
        expansion = {"edit": True, "documents": False}
        prefs = Preferences(shortcuts=shortcuts, expansion=expansion)
        shortcuts.clear()
        expansion.clear()
        self.assertEqual(
            prefs.shortcuts, {"security.unstamp": "Ctrl+Shift+U", "documents.text": "F8"}
        )
        self.assertEqual(prefs.expansion, {"edit": True, "documents": False})
        with self.assertRaises(TypeError):
            cast(dict[str, bool], prefs.expansion)["ai"] = True
        self.assertEqual(Preferences.parse(prefs.to_dict()), prefs)
        self.assertFalse(replace(prefs, shortcuts={}).shortcuts)

    def test_disabled_unknown_or_conflicting_bindings_are_rejected(self) -> None:
        for bindings in (
            {"ai.plan": "Ctrl+1"},
            {"ai.translate": "Alt+W"},
            {"edit.pages": "Alt+W", "documents.text": "alt+w"},
            {"security.password": "Ctrl+F", "edit.pages": "ctrl+f"},
            {"security.password": "Ctrl+C"},
            {"security.password": "Ctrl+V"},
            {"未知": "F2"},
            {"documents.merge": "Alt+Ctrl+D", "documents.split": "CTRL+ALT+d"},
        ):
            with self.subTest(bindings=bindings), self.assertRaises(UserError):
                Preferences(shortcuts=bindings)
        for invalid in (
            "",
            "a",
            "Shift+W",
            "Alt+F4",
            "Ctrl+C",
            "Ctrl+Ctrl+B",
            "F13",
            "Ctrl+1,Ctrl+2",
            "Ctrl+Tab",
            "Ctrl+",
        ):
            with self.subTest(value=invalid), self.assertRaises(UserError):
                Preferences(shortcuts={"documents.merge": invalid})

    def test_page_shortcut_round_trip_and_editor_key_reservations(self) -> None:
        preferred = Preferences(shortcuts={"edit.pages": " shift + ctrl + p "})
        self.assertEqual(preferred.shortcuts, {"edit.pages": "Ctrl+Shift+P"})
        self.assertEqual(Preferences.parse(preferred.to_dict()), preferred)
        for key in ("Ctrl+Z", "Ctrl+Y", "Ctrl+Shift+Z", "Ctrl+Left", "Ctrl+Right", "Esc"):
            with self.subTest(key=key), self.assertRaises(UserError):
                Preferences(shortcuts={"edit.pages": key})

    def test_preferences_reject_secrets_and_invalid_shapes(self) -> None:
        invalid_cases: list[dict[str, object]] = [
            {"theme": "unknown"},
            {"ai_provider": "online"},
            {"shortcuts": []},
            {"limits": None},
            {"expansion": {"documents": 1}},
            {"expansion": {"other": False}},
            {"expansion": []},
            {"ai_provider": {"api_key": "private"}},
            {"api_key": "private"},
            {"pdf_password": "private"},
            {"recent_files": []},
        ]
        for fields in invalid_cases:
            with self.subTest(fields=tuple(fields)), self.assertRaises(UserError):
                Preferences.parse({"version": 1, **fields})


class _WindowCase(unittest.TestCase):
    """每项测试独占设置文件和用户任务目录。"""

    app: "QApplication"

    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication

        from pagefold.visual import configure

        existing = QApplication.instance()
        if existing is None:
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            cls.app = QApplication([])
            configure(cls.app)
        elif isinstance(existing, QApplication):
            cls.app = existing
        else:
            raise RuntimeError("快捷键集成测试需要 QApplication")

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": temp.name}))
        self.root = Path(temp.name)
        self.store = PreferencesStore(self.root / "preferences.json")

    def _open(self, *, legacy: bool = False) -> "Window":
        from pagefold.task_queue import TaskQueue
        from pagefold.ui import Window

        window = Window(Limits(), store=self.store, queue=TaskQueue() if legacy else None)
        self.addCleanup(self._dispose, window)
        window.show()
        window.activateWindow()
        self.app.processEvents()
        return window

    def _dispose(self, window: "Window") -> None:
        from PySide6.QtCore import QEvent

        window.hide()
        window.queue.shutdown()
        deadline = monotonic() + 10
        while (
            not window.queue.is_stopped or window.queue.recovery is None
        ) and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.005)
        self.assertTrue(window.queue.is_stopped)
        self.assertIsNotNone(window.queue.recovery)
        window.close()
        window.deleteLater()
        self.app.sendPostedEvents(window, QEvent.Type.DeferredDelete)


class PageShortcutTests(_WindowCase):
    def test_bind_persist_reopen_activate_and_clear_page_shortcut(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        first = self._open()
        first.rail.settings_button.click()
        first.preferences_page.tabs.setCurrentIndex(1)
        controls = first.preferences_page.shortcuts
        self.assertEqual(len(controls), 20)
        self.assertIn("security.password", controls)
        control = controls["edit.pages"]
        control.setFocus()
        QTest.keyClick(control, Qt.Key.Key_F8)
        self.assertTrue(first.editing_preferences)
        first.save_preferences.click()
        self.assertFalse(first.editing_preferences)
        self.assertEqual(self.store.load().preferences.shortcuts, {"edit.pages": "F8"})
        first.hide()
        second = self._open()
        second.rail.set_expanded("edit", False)
        target = second.rail.tool_button("edit.pages")
        self.assertIn("F8", target.toolTip())
        QTest.keyClick(second, Qt.Key.Key_F8)
        self.app.processEvents()
        self.assertTrue(target.isChecked())
        self.assertTrue(target.isVisible())
        self.assertIs(second.workspace_stack.currentWidget(), second.page_workspace)
        second.rail.settings_button.click()
        second.preferences_page.reset_shortcuts.click()
        second.save_preferences.click()
        second.select_tool("documents.merge")
        QTest.keyClick(second, Qt.Key.Key_F8)
        self.assertEqual(second.rail.current_tool_id, "documents.merge")
        self.assertEqual(target.toolTip(), "")
        self.assertFalse(self.store.load().preferences.shortcuts)

    def test_unavailable_binding_is_dormant_and_survives_other_settings_changes(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QKeySequence
        from PySide6.QtTest import QTest

        original = Preferences(shortcuts={"edit.pages": "F8", "documents.text": "F7"})
        self.store.save(original, previous=self.store.load())
        legacy = self._open(legacy=True)
        self.assertFalse(legacy.loaded.warning)
        QTest.keyClick(legacy, Qt.Key.Key_F8)
        self.assertEqual(legacy.rail.current_tool_id, "documents.merge")
        self.assertIsNone(legacy.page_workspace)
        QTest.keyClick(legacy, Qt.Key.Key_F7)
        self.assertEqual(legacy.rail.current_tool_id, "documents.text")
        legacy.rail.settings_button.click()
        settings = legacy.preferences_page
        self.assertNotIn("edit.pages", settings.shortcuts)
        settings.shortcuts["documents.text"].setKeySequence(QKeySequence("F8"))
        legacy.save_preferences.click()
        self.assertTrue(legacy.editing_preferences)
        self.assertEqual(settings.tabs.currentIndex(), 1)
        self.assertIn("未启用", legacy.status.text())
        self.assertEqual(self.store.load().preferences.shortcuts, original.shortcuts)
        settings.reset_shortcuts.click()
        legacy.save_preferences.click()
        self.assertFalse(legacy.editing_preferences)
        self.assertEqual(self.store.load().preferences.shortcuts, {"edit.pages": "F8"})


class PasswordShortcutTests(_WindowCase):
    def test_bind_restart_activate_and_clear_password_shortcut(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        first = self._open()
        first.rail.settings_button.click()
        first.preferences_page.tabs.setCurrentIndex(1)
        control = first.preferences_page.shortcuts["security.password"]
        self.assertTrue(control.keySequence().isEmpty())
        control.setFocus()
        QTest.keyClick(control, Qt.Key.Key_F9)
        self.assertTrue(first.editing_preferences)
        first.save_preferences.click()
        self.assertFalse(first.editing_preferences)
        self.assertEqual(self.store.load().preferences.shortcuts, {"security.password": "F9"})
        first.hide()

        window = self._open()
        window.rail.set_expanded("security", False)
        target = window.rail.tool_button("security.password")
        self.assertIn("F9", target.toolTip())
        self.assertIsNone(window.password_workspace)
        QTest.keyClick(window, Qt.Key.Key_F9)
        self.app.processEvents()
        self.assertTrue(target.isChecked() and target.isVisible())
        self.assertIs(window.workspace_stack.currentWidget(), window.password_workspace)
        self.assertFalse(window.action.isEnabled())
        window.rail.settings_button.click()
        window.preferences_page.reset_shortcuts.click()
        window.save_preferences.click()
        window.select(Tool.MERGE)
        QTest.keyClick(window, Qt.Key.Key_F9)
        self.assertEqual(window.rail.current_tool_id, "documents.merge")
        self.assertEqual(target.toolTip(), "")
        self.assertFalse(self.store.load().preferences.shortcuts)

    def test_inactive_password_shortcut_stays_reserved_in_legacy_window(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QKeySequence
        from PySide6.QtTest import QTest

        original = Preferences(shortcuts={"security.password": " f9 ", "edit.pages": "F8"})
        self.store.save(original, previous=self.store.load())
        window = self._open(legacy=True)
        self.assertFalse(window.loaded.warning)
        QTest.keyClick(window, Qt.Key.Key_F9)
        self.assertIsNone(window.password_workspace)
        self.assertEqual(window.rail.current_tool_id, "documents.merge")
        window.rail.settings_button.click()
        controls = window.preferences_page.shortcuts
        self.assertNotIn("security.password", controls)
        self.assertNotIn("edit.pages", controls)
        controls["documents.text"].setKeySequence(QKeySequence("F9"))
        window.save_preferences.click()
        self.assertTrue(window.editing_preferences)
        self.assertEqual(window.preferences_page.tabs.currentIndex(), 1)
        self.assertEqual(self.store.load().preferences.shortcuts, original.shortcuts)
        controls["documents.text"].setKeySequence(QKeySequence("F7"))
        window.save_preferences.click()
        self.assertFalse(window.editing_preferences)
        self.assertEqual(
            self.store.load().preferences.shortcuts,
            {"security.password": "F9", "edit.pages": "F8", "documents.text": "F7"},
        )

    def test_active_password_shortcut_conflict_cannot_overwrite_settings(self) -> None:
        from PySide6.QtGui import QKeySequence

        original = Preferences(shortcuts={"security.password": "Ctrl+Shift+K", "edit.pages": "F8"})
        self.store.save(original, previous=self.store.load())
        window = self._open()
        window.rail.settings_button.click()
        controls = window.preferences_page.shortcuts
        controls["security.password"].setKeySequence(QKeySequence("F8"))
        window.save_preferences.click()
        self.assertTrue(window.editing_preferences)
        self.assertEqual(window.preferences_page.tabs.currentIndex(), 1)
        self.assertEqual(self.store.load().preferences.shortcuts, original.shortcuts)
        window.cancel_preferences.click()
        self.assertIn("Ctrl+Shift+K", window.rail.tool_button("security.password").toolTip())

    def test_password_capability_is_independent_of_pages_and_legacy_protocol(self) -> None:
        from pagefold.registry import DEFAULT_REGISTRY, Availability, RegistryError, ToolRegistry

        key = "security.password"
        for capabilities in ((), ("edit.pages",), (key,), (key, "edit.pages")):
            catalog = DEFAULT_REGISTRY.for_desktop(capabilities)
            for tool_id in (key, "edit.pages"):
                if tool_id in capabilities:
                    self.assertEqual(catalog.resolve(tool_id).accepts_encrypted, tool_id == key)
                else:
                    with self.assertRaises(RegistryError):
                        catalog.resolve(tool_id)
            for group in DEFAULT_REGISTRY.groups():
                for tool in DEFAULT_REGISTRY.tools_for(group.id):
                    self.assertIs(catalog.resolve(tool.id), tool)
                    self.assertFalse(tool.accepts_encrypted)

        enabled = DEFAULT_REGISTRY.for_desktop((key,))
        spec = enabled.resolve(key)
        self.assertIsNone(spec.legacy_tool)
        self.assertFalse(spec.supports_batch)
        self.assertEqual(spec.workspace_key, "password")
        self.assertIs(spec.availability, Availability.AVAILABLE)
        entries = [
            item
            for group in enabled.groups()
            for item in enabled.tools_for(group.id, include_unavailable=True)
            if item.id != key
        ]
        for invalid in (
            replace(spec, accepts_encrypted=False),
            replace(spec, supports_batch=True),
            replace(spec, handler_key="editor.pages"),
            replace(spec, workspace_key="legacy"),
            replace(spec, icon_key="compose"),
        ):
            with self.subTest(spec=invalid), self.assertRaises(RegistryError):
                ToolRegistry([*enabled.groups(), *entries, invalid]).freeze()


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 本机凭据保护和工作进程")
class PasswordWindowTests(_WindowCase):
    """从侧栏打开工作区，实际运行受限进程，检查界面切换和副本发布。"""

    def setUp(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from reportlab.pdfgen.canvas import Canvas

        super().setUp()
        self.source = self.root / "内部资料.pdf"
        self.target = self.root / "副本"
        self.target.mkdir()
        canvas = Canvas(str(self.source), pagesize=(240, 320))
        for number in (1, 2, 3):
            canvas.drawString(20, 160, f"Private page {number}")
            canvas.showPage()
        canvas.save()
        self.original = self.source.read_bytes()
        self.secret = "测试" + secrets.token_hex(16)
        self.store.save(
            Preferences(shortcuts={"security.password": "F9", "documents.text": "F7"}),
            previous=self.store.load(),
        )
        self.win = self._open()
        self.win.resize(930, 540)
        self.win.rail.set_expanded("security", True)
        self.assertIsNone(self.win.password_workspace)
        QTest.mouseClick(self.win.rail.tool_button("security.password"), Qt.MouseButton.LeftButton)
        self.app.processEvents()
        page = self.win.password_workspace
        assert page is not None
        self.page: PasswordWorkspace = page
        self.assertIs(self.win.workspace_stack.currentWidget(), self.page)
        self.assertTrue(page.drop.isVisible())
        self.assertFalse(self.win.action.isEnabled())

    def _idle(self) -> None:
        deadline = monotonic() + 25
        while self.win.queue.active and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.005)
        self.assertFalse(self.win.queue.active, "等待密码任务超时")
        self.assertFalse(self.page.busy)
        self.assertIsNone(self.win.current_task_id)

    def _inspect(self) -> None:
        self.win.inspect([str(self.source)])
        self._idle()
        source = self.page.source
        assert source is not None
        self.assertEqual((source.path, source.encrypted, source.pages), (self.source, False, 3))
        self.assertTrue(self.page.confirm.isVisible())

    def _enter(self, value: str) -> None:
        self.page.password.setText(value)
        self.page.confirm.setText(value)

    def _assert_cleared(self) -> None:
        from PySide6.QtWidgets import QLineEdit

        for field in (self.page.password, self.page.confirm):
            self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
            self.assertFalse(field.text(), "密码控件未清空")
            field.undo()
            self.assertFalse(field.text(), "撤销操作恢复了旧密码")

    def test_drop_only_one_local_pdf_and_preserve_compact_layout(self) -> None:
        from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
        from PySide6.QtGui import QDropEvent

        data = QMimeData()
        source = QUrl.fromLocalFile(str(self.source))
        for urls in (
            [source, source],
            [QUrl("https://example.invalid/report.pdf")],
            [QUrl.fromLocalFile(str(self.source.with_suffix(".txt")))],
            [source, QUrl("https://example.invalid/")],
        ):
            data.setUrls(urls)
            self.assertIsNone(self.page._dropped(data))
        data.setUrls([source])
        event = QDropEvent(
            QPointF(15, 15),
            Qt.DropAction.CopyAction,
            data,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.page.dropEvent(event)
        self.assertTrue(event.isAccepted())
        self._idle()
        self.assertIsNotNone(self.page.source)
        self.assertEqual(self.win.location.text(), str(self.root))
        for width, height in ((930, 540), (1060, 708)):
            self.win.resize(width, height)
            self.app.processEvents()
            self.assertEqual((self.win.width(), self.win.height()), (width, height))
            self.assertLess(self.win.workspace_stack.geometry().bottom(), self.win.output_box.y())
            self.assertTrue(self.page.confirm.isVisible() and self.win.output_box.isVisible())

    def test_confirmation_utf8_boundaries_and_stale_action(self) -> None:
        self._inspect()
        for invalid in ("", "   ", "x" * 128, "密" * 43, "a\x00b"):
            self._enter(invalid)
            self.assertFalse(self.win.action.isEnabled())
        self._enter("密" * 42 + "x")
        self.assertTrue(self.win.action.isEnabled())
        self.page.confirm.setText("不匹配")
        self.assertFalse(self.win.action.isEnabled())
        self.assertIn("不一致", self.page.validation.text())
        self._enter(self.secret)
        self.win._capture_action()
        self._enter("changed")
        self.win._action()
        self.assertFalse(self.win.queue.active)
        self.assertEqual(len(self.win.queue.snapshot()), 1)

    def test_hold_reveal_and_switch_by_keyboard_erases_input_and_undo(self) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLineEdit

        self._inspect()
        self._enter(self.secret)
        QTest.mousePress(self.page.reveal, Qt.MouseButton.LeftButton)
        self.assertEqual(self.page.password.echoMode(), QLineEdit.EchoMode.Normal)
        QTest.mouseRelease(self.page.reveal, Qt.MouseButton.LeftButton)
        self.assertEqual(self.page.password.echoMode(), QLineEdit.EchoMode.Password)
        self.page.password.setFocus()
        QTest.keyClick(self.page.password, Qt.Key.Key_F7)
        self.app.processEvents()
        self.assertEqual(self.win.rail.current_tool_id, "documents.text")
        self._assert_cleared()
        QTest.keyClick(self.win, Qt.Key.Key_F9)
        self.app.processEvents()
        self.assertIs(self.win.workspace_stack.currentWidget(), self.page)
        self.assertFalse(self.win.action.isEnabled())
        self._enter(self.secret)
        self.win.rail.settings_button.click()
        self._assert_cleared()
        self.win.cancel_preferences.click()
        self.assertFalse(self.win.action.isEnabled())

    def test_default_manual_and_reset_paths_are_independent_of_legacy_tools(self) -> None:
        self._inspect()
        self.win.rail.settings_button.click()
        self.win.preferences_page.directory.setText(str(self.target))
        self.win.save_preferences.click()
        self.assertEqual(self.win.location.text(), str(self.target))
        self.win._set_destination(self.root)
        self.assertEqual(self.win.location.text(), str(self.root))
        self.assertTrue(self.win.reset.isVisible())
        self.win.select(Tool.STAMP)
        self.assertEqual(self.win.location.text(), str(self.target))
        self.win.select_tool("security.password")
        self.assertEqual(self.win.location.text(), str(self.root))
        self.win.reset.click()
        self.assertEqual(self.win.location.text(), str(self.target))

    def test_publish_in_background_wrong_password_and_decrypt_retry(self) -> None:
        from pypdf import PdfReader
        from PySide6.QtWidgets import QFileDialog

        from pagefold.task_queue import Phase

        self._inspect()
        self.win._set_destination(self.target)
        empty_when_queued: list[bool] = []

        def observe(event: "TaskEvent") -> None:
            if event.phase is Phase.QUEUED and event.tool_id == "security.password":
                empty_when_queued.append(
                    not self.page.password.text() and not self.page.confirm.text()
                )

        self.win.queue.changed.connect(observe)
        self._enter(self.secret)
        self.win.action.click()
        self._assert_cleared()
        self.assertFalse(self.win.action.isEnabled() or self.win.browse.isEnabled())
        self.win.select(Tool.MERGE)
        self._idle()
        self.assertIsNone(self.win.result_path)
        self.win.select_tool("security.password")
        encrypted = self.win.result_path
        assert encrypted is not None
        self.assertEqual(encrypted.parent, self.target)
        self.assertTrue(self.win.open_folder.isVisible())
        (protected,) = encrypted.iterdir()
        with PdfReader(protected) as reader:
            self.assertTrue(reader.is_encrypted)
            self.assertTrue(reader.decrypt(self.secret))
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(protected), "")):
            self.page.replace_file.click()
        self._idle()
        source = self.page.source
        assert source is not None
        self.assertTrue(source.encrypted)
        self.assertIsNone(source.pages)
        self.assertFalse(self.page.confirm.isVisible())
        self.assertIsNone(self.win.result_path)
        self.page.password.setText("wrong")
        self.win.action.click()
        self._idle()
        self._assert_cleared()
        self.assertEqual(self.win.queue.snapshot()[-1].phase, Phase.FAILED)
        self.assertIn("密码不正确", self.win.status.text())
        self.assertEqual(list(self.target.iterdir()), [encrypted])
        self.page.password.setText(self.secret)
        self.assertTrue(self.win.action.isEnabled())
        self.win.action.click()
        self._idle()
        self._assert_cleared()
        decrypted = self.win.result_path
        assert decrypted is not None
        self.assertEqual(decrypted.parent, self.target)
        (restored,) = decrypted.iterdir()
        with PdfReader(restored) as reader:
            self.assertFalse(reader.is_encrypted)
            self.assertEqual(
                [p.extract_text().strip() for p in reader.pages],
                ["Private page 1", "Private page 2", "Private page 3"],
            )
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(empty_when_queued, [True] * 4)
        self.assertFalse(self.secret.encode() in self.store.path.read_bytes())
        self.assertFalse(self.secret in repr(self.win.queue.snapshot()))

    def test_clear_missing_file_and_reselect(self) -> None:
        self._inspect()
        self._enter(self.secret)
        self.page.clear_file.click()
        self._assert_cleared()
        self.assertTrue(self.page.drop.isVisible())
        self.assertFalse(self.win.action.isEnabled())
        self.win.inspect([str(self.root / "已移除.pdf")])
        self._idle()
        self.assertIsNone(self.page.source)
        self.assertTrue(self.page.notice)
        self._inspect()
        self.assertFalse(self.page.notice)
        self._assert_cleared()


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "config" / "preferences.json"
        self.store = PreferencesStore(self.path)

    def test_first_run_reads_defaults_without_writing(self) -> None:
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            store = PreferencesStore()
            self.assertEqual(store.path, self.root / "PageFold" / "preferences.json")
            loaded = store.load()
            self.assertIsNone(loaded.warning)
            self.assertIsNone(loaded.revision)
            self.assertEqual(loaded.preferences, Preferences())
            self.assertEqual(loaded.preferences.theme, "light")
            self.assertEqual(loaded.preferences.ai_provider, "off")
            self.assertEqual(list(self.root.iterdir()), [])

    def test_local_config_directory_is_fixed_for_the_session(self) -> None:
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            store = PreferencesStore()
            initial = store.load()
            os.environ["LOCALAPPDATA"] = str(self.root / "changed")
            store.save(Preferences(), previous=initial)
        self.assertTrue((self.root / "PageFold" / "preferences.json").is_file())
        self.assertFalse((self.root / "changed").exists())

    def test_invalid_storage_location_does_not_fall_back_to_cwd(self) -> None:
        with patch.dict(os.environ, {"LOCALAPPDATA": "relative"}):
            store = PreferencesStore()
            loaded = store.load()
            self.assertIsNotNone(loaded.warning)
            with self.assertRaises(UserError):
                store.save(Preferences(), previous=loaded)

    def test_existing_file_at_config_directory_is_preserved(self) -> None:
        previous = self.store.load()
        self.path.parent.write_bytes(b"keep")
        self.assertIsNotNone(self.store.load().warning)
        with self.assertRaises(UserError):
            self.store.save(Preferences(), previous=previous)
        self.assertEqual(self.path.parent.read_bytes(), b"keep")

    def test_utf8_and_versioned_round_trip(self) -> None:
        output = self.root / "我的导出"
        prefs = Preferences(
            default_directory=output,
            theme="dark",
            ai_provider="ollama",
            shortcuts={"documents.merge": "ctrl+1"},
            expansion={"documents": False},
            limits={"max_mb": 32},
        )
        with patch.dict(os.environ, {"PAGEFOLD_MAX_MB": "64", "PAGEFOLD_API_KEY": "private"}):
            saved = self.store.save(prefs, previous=self.store.load())
            loaded = PreferencesStore(self.path).load()
            self.assertEqual(resolve_limits(loaded.preferences).limits.max_bytes, 64 * MIB)
        self.assertEqual(saved, loaded)
        self.assertIsNotNone(saved.revision)
        self.assertEqual(loaded.preferences, prefs)
        data = self.path.read_text(encoding="utf-8")
        self.assertIn("我的导出", data)
        self.assertNotIn("private", data)
        self.assertEqual(json.loads(data)["version"], CONFIG_VERSION)
        self.assertEqual(json.loads(data)["limits"], {"max_mb": 32})
        self.assertFalse(output.exists())
        restored = self.store.save(Preferences(), previous=loaded)
        self.assertEqual(self.store.load(), restored)
        self.assertEqual(restored.preferences, Preferences())
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_damaged_or_newer_files_are_preserved(self) -> None:
        self.path.parent.mkdir()
        for data in (
            b"",
            b"\xff",
            b"{}",
            b"[]",
            b'{"version":1',
            b'{"version":true}',
            b'{"version":1.0}',
            b'{"version":2}',
            b'{"version":1,"version":1}',
            b'{"version":1,"shortcuts":{"a":"F1","a":"F2"}}',
            b'{"version":1,"ai_provider":"byok","limits":{"timeout":4}}',
            b'{"version":1,"api_key":"private"}',
            b"[" * 1200 + b"]" * 1200,
            b" " * MAX_CONFIG_BYTES + b'{"version":1}',
        ):
            with self.subTest(sample=data[:40]):
                self.path.write_bytes(data)
                loaded = self.store.load()
                self.assertEqual(loaded.preferences, Preferences())
                self.assertIsNotNone(loaded.warning)
                self.assertNotIn("private", str(loaded.warning))
                with self.assertRaises(UserError):
                    self.store.save(Preferences(), previous=loaded)
                self.assertEqual(self.path.read_bytes(), data)

    def test_read_error_is_reported_without_modifying_user_data(self) -> None:
        self.path.parent.mkdir()
        self.path.write_bytes(b'{"version":1}')
        with patch.object(Path, "open", side_effect=PermissionError("private")):
            loaded = self.store.load()
        self.assertIn("权限", str(loaded.warning))
        self.assertNotIn("private", str(loaded.warning))
        self.assertEqual(self.path.read_bytes(), b'{"version":1}')

    def test_non_regular_file_is_not_replaced(self) -> None:
        self.path.mkdir(parents=True)
        loaded = self.store.load()
        self.assertIsNotNone(loaded.warning)
        with self.assertRaises(UserError):
            self.store.save(Preferences(), previous=loaded)
        self.assertTrue(self.path.is_dir())

    def test_recheck_damaged_file_even_if_previously_readable(self) -> None:
        old = self.store.save(Preferences(), previous=self.store.load())
        self.path.write_bytes(b'{"version":7}')
        with self.assertRaises(UserError):
            self.store.save(Preferences(theme="dark"), previous=old)
        self.assertEqual(self.path.read_bytes(), b'{"version":7}')

    def test_stale_window_cannot_overwrite_another_save(self) -> None:
        first = self.store.load()
        other = PreferencesStore(self.path)
        stale = other.load()
        saved = self.store.save(Preferences(limits={"max_mb": 100}), previous=first)
        with self.assertRaisesRegex(UserError, "重新加载"):
            other.save(Preferences(), previous=stale)
        fresh = other.load()
        self.assertEqual(fresh, saved)
        changed = other.save(replace(fresh.preferences, theme="dark"), previous=fresh)
        with self.assertRaisesRegex(UserError, "重新加载"):
            self.store.save(Preferences(), previous=saved)
        self.assertEqual(self.store.load(), changed)

    def test_atomic_save_failure_keeps_original_and_cleans_up(self) -> None:
        saved = self.store.save(Preferences(theme="dark"), previous=self.store.load())
        original = self.path.read_bytes()
        for operation in ("fsync", "replace"):
            with (
                self.subTest(operation=operation),
                patch("pagefold.preferences.os." + operation, side_effect=OSError("private")),
            ):
                with self.assertRaises(UserError) as error:
                    self.store.save(Preferences(), previous=saved)
                self.assertNotIn("private", str(error.exception))
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.store.load(), saved)

    def test_concurrent_save_fails_promptly_and_can_retry(self) -> None:
        baseline = self.store.load()
        other = PreferencesStore(self.path)
        replace_file = os.replace

        def competing_save(source: Path, destination: Path) -> None:
            self.assertEqual(source.parent, self.path.parent)
            self.assertEqual(destination, self.path)
            with self.assertRaises(UserError):
                other.save(Preferences(), previous=baseline)
            replace_file(source, destination)

        with patch("pagefold.preferences.os.replace", side_effect=competing_save):
            saved = self.store.save(Preferences(theme="dark"), previous=baseline)
        self.assertEqual(saved, other.load())
        other.save(Preferences(), previous=saved)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
