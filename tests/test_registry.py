"""注册表契约测试。只读核对实现文件，不加载桌面或 PDF 依赖。"""

import ast
import json
import subprocess
import sys
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import cast

from pagefold.model import MAX_FILES, Job, Tool
from pagefold.registry import (
    DEFAULT_REGISTRY,
    Availability,
    GroupSpec,
    InputPolicy,
    PrivacyPolicy,
    RegistryError,
    ToolRegistry,
    ToolSpec,
    build_default_registry,
)

ROOT = Path(__file__).resolve().parents[1]
# 独立固定 v1.1.0 的线上协议，避免测试和实现一起随枚举值漂移。
LEGACY = {
    "documents.merge": (Tool.MERGE, "合并 PDF", "documents.merge"),
    "documents.split": (Tool.SPLIT, "拆分 PDF", "documents.split"),
    "documents.text": (Tool.TEXT, "提取文字", "documents.extract"),
    "security.stamp": (Tool.STAMP, "添加水印", "documents.stamp"),
    "security.unstamp": (Tool.UNSTAMP, "去水印", "documents.unstamp"),
    "convert.render": (Tool.RENDER, "PDF 转图片", "images.render"),
    "convert.compose": (Tool.COMPOSE, "图片转 PDF", "images.compose"),
}


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = build_default_registry()
        self.groups = self.registry.groups()
        self.tools = [
            spec
            for group in self.groups
            for spec in self.registry.tools_for(group.id, include_unavailable=True)
        ]
        self.entries: list[GroupSpec | ToolSpec] = [*self.groups, *self.tools]
        self.merge = self.registry.resolve("documents.merge")

    def assert_invalid(self, spec: GroupSpec | ToolSpec, reason: str) -> None:
        entries = [spec if item.id == spec.id else item for item in self.entries]
        with self.assertRaisesRegex(RegistryError, reason):
            ToolRegistry(entries).freeze()

    def test_import_without_gui_or_site_packages(self) -> None:
        script = (
            "import sys, json\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import pagefold.registry\n"
            "print(json.dumps(sorted(sys.modules)))"
        )
        run = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", script, str(ROOT)],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        modules = set(json.loads(run.stdout))
        self.assertIn("pagefold.registry", modules)
        self.assertFalse(
            modules.intersection(
                {
                    "PySide6",
                    "tkinter",
                    "pagefold.ui",
                    "pagefold.visual",
                    "pagefold.engine",
                    "pypdf",
                    "pypdfium2",
                }
            )
        )

    def test_group_order_and_startup_state(self) -> None:
        self.assertEqual(
            [(g.id, g.title) for g in self.groups],
            [
                ("edit", "阅读与编辑"),
                ("convert", "转换与优化"),
                ("security", "安全与证件"),
                ("documents", "文档与批处理"),
                ("ai", "AI 智能助手"),
            ],
        )
        self.assertEqual([g.id for g in self.groups if g.default_expanded], ["documents"])
        self.assertIs(self.groups[0].availability, Availability.PLANNED)
        self.assertIs(self.groups[-1].availability, Availability.DISABLED)
        self.assertEqual(
            [[spec.legacy_tool for spec in self.registry.tools_for(g.id)] for g in self.groups],
            [
                [],
                [Tool.RENDER, Tool.COMPOSE],
                [Tool.STAMP, Tool.UNSTAMP],
                [Tool.MERGE, Tool.SPLIT, Tool.TEXT],
                [],
            ],
        )

    def test_order_does_not_depend_on_registration_order(self) -> None:
        reverse = ToolRegistry(reversed(self.entries)).freeze()
        self.assertEqual(reverse.groups(), DEFAULT_REGISTRY.groups())
        for group in self.groups:
            self.assertEqual(
                reverse.tools_for(group.id, include_unavailable=True),
                self.registry.tools_for(group.id, include_unavailable=True),
            )

    def test_legacy_identity_and_input_policy(self) -> None:
        active = [s for s in self.tools if s.availability is Availability.AVAILABLE]
        self.assertEqual({s.id for s in active}, set(LEGACY))
        self.assertCountEqual([s.legacy_tool for s in active], list(Tool))
        for key, (tool, title, handler) in LEGACY.items():
            with self.subTest(key=key):
                spec = self.registry.resolve(key)
                self.assertIs(spec.legacy_tool, tool)
                self.assertEqual(spec.title, title)
                self.assertEqual(spec.handler_key, handler)
                self.assertEqual(spec.workspace_key, "legacy")
                self.assertEqual(spec.icon_key, tool.name.lower())
                self.assertIs(spec.privacy_policy, PrivacyPolicy.LOCAL_ONLY)
                self.assertIs(spec.accepts_encrypted, False)
                self.assertIs(spec.supports_batch, False)
                policy = spec.input_policy
                assert policy is not None
                self.assertIsInstance(policy.extensions, frozenset)
                self.assertEqual(policy.extensions, tool.extensions)
                self.assertEqual(policy.multiple, tool.multiple)
                self.assertEqual(policy.max_files, MAX_FILES if tool.multiple else 1)
                self.assertEqual(policy.min_files, 2 if tool is Tool.MERGE else 1)

    def test_five_field_protocol_round_trip(self) -> None:
        for key, (tool, wire_value, _) in LEGACY.items():
            with self.subTest(key=key):
                spec = self.registry.resolve(key)
                assert spec.legacy_tool is not None
                self.assertEqual(spec.legacy_tool.value, wire_value)
                suffix = ".png" if tool is Tool.COMPOSE else ".pdf"
                request: dict[str, object] = {
                    "tool": spec.legacy_tool,
                    "paths": [str(ROOT / ("a" + suffix))],
                    "digests": [],
                    "destination": None,
                    "options": {},
                }
                self.assertIs(Job.parse(json.loads(json.dumps(request))).tool, tool)
                if tool is Tool.MERGE:
                    request["paths"] = [str(ROOT / "a.pdf"), str(ROOT / "b.pdf")]
                request.update(
                    digests=["a" * 64] * (2 if tool is Tool.MERGE else 1),
                    destination=str(ROOT),
                    options={Tool.SPLIT: {"every": 1}, Tool.STAMP: {"text": "内部"}}.get(tool, {}),
                )
                self.assertIs(Job.parse(json.loads(json.dumps(request))).tool, tool)

    def test_icon_and_handler_keys_exist_in_source(self) -> None:
        def parse(module: str) -> ast.Module:
            return ast.parse((ROOT / "pagefold" / f"{module}.py").read_text(encoding="utf-8"))

        icons = next(
            ast.literal_eval(node.value)
            for node in parse("visual").body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "PATHS" for target in node.targets
            )
        )
        handlers = {
            f"{module}.{node.name}"
            for module in ("documents", "images")
            for node in parse(module).body
            if isinstance(node, ast.FunctionDef)
        }
        for key in LEGACY:
            spec = self.registry.resolve(key)
            self.assertIn(spec.icon_key, icons)
            self.assertIn(spec.handler_key, handlers)

    def test_unavailable_entries_have_no_execution_capabilities(self) -> None:
        pending = [s for s in self.tools if s.availability is not Availability.AVAILABLE]
        self.assertEqual(len(pending), 17)
        for spec in pending:
            with self.subTest(key=spec.id):
                self.assertNotIn(spec, self.registry.tools_for(spec.group_id))
                self.assertIsNone(spec.handler_key)
                self.assertIsNone(spec.workspace_key)
                self.assertIsNone(spec.legacy_tool)
                self.assertFalse(spec.supports_batch or spec.accepts_encrypted)
                with self.assertRaises(RegistryError):
                    self.registry.resolve(spec.id)
        self.assert_invalid(replace(pending[0], handler_key="documents.merge"), "尚不可用")
        self.assert_invalid(replace(pending[0], supports_batch=True), "尚不可用")

    def test_unknown_ids_are_rejected(self) -> None:
        with self.assertRaises(KeyError):
            self.registry.resolve("合并 PDF")
        with self.assertRaises(KeyError):
            self.registry.tools_for("missing")

    def test_specs_and_published_views_are_immutable(self) -> None:
        for spec in (self.groups[0], self.merge, self.merge.input_policy):
            with self.assertRaises(FrozenInstanceError):
                setattr(spec, "order" if not isinstance(spec, InputPolicy) else "min_files", 99)
        self.assertIsInstance(self.groups, tuple)
        self.assertIsInstance(self.registry.tools_for("edit"), tuple)
        self.assertIs(self.registry.freeze(), self.registry)
        with self.assertRaises(RuntimeError):
            self.registry.register(self.merge)

    def test_freeze_failure_is_atomic_and_recoverable(self) -> None:
        registry = ToolRegistry(s for s in self.entries if s is not self.merge)
        with self.assertRaises(RuntimeError):
            registry.groups()
        with self.assertRaisesRegex(RegistryError, "MERGE"):
            registry.freeze()
        with self.assertRaises(RuntimeError):
            registry.resolve("security.stamp")
        with self.assertRaises(RuntimeError):
            registry.tools_for("documents")
        registry.register(self.merge)
        self.assertIs(registry.freeze().resolve(self.merge.id), self.merge)

    def test_duplicate_ids_including_cross_kind(self) -> None:
        for extra in (self.groups[0], self.merge, replace(self.groups[0], id=self.merge.id)):
            with self.subTest(extra=extra.id), self.assertRaisesRegex(RegistryError, "重复 ID"):
                ToolRegistry([*self.entries, extra]).freeze()

    def test_missing_group_and_conflicting_orders(self) -> None:
        self.assert_invalid(replace(self.merge, group_id="unknown"), "不存在的分组")
        self.assert_invalid(replace(self.merge, order=20), "order")
        self.assert_invalid(replace(self.groups[0], order=self.groups[1].order), "order")

    def test_malformed_metadata_is_rejected(self) -> None:
        for bad_id in ("", "  ", "bad id", "a..b", "../unsafe"):
            with self.subTest(bad_id=bad_id), self.assertRaisesRegex(RegistryError, "无效 ID"):
                ToolRegistry([*self.entries, GroupSpec(bad_id, "无效组", 60)]).freeze()
        self.assert_invalid(replace(self.merge, order=True), "order")
        self.assert_invalid(replace(self.merge, title=" "), "标题")
        self.assert_invalid(replace(self.merge, action_label=""), "按钮")
        self.assert_invalid(
            replace(self.merge, availability=cast(Availability, "available")), "availability"
        )
        self.assert_invalid(replace(self.merge, supports_batch=cast(bool, 1)), "布尔值")

    def test_mismatched_group_availability(self) -> None:
        self.assert_invalid(
            replace(self.groups[0], availability=Availability.AVAILABLE), "分组状态"
        )
        self.assert_invalid(replace(self.groups[1], availability=Availability.DISABLED), "分组状态")

    def test_wrong_missing_or_swapped_keys(self) -> None:
        for value in (None, "", "unknown", "split"):
            self.assert_invalid(replace(self.merge, icon_key=value), "icon_key")
        for value in (None, "", "unknown"):
            self.assert_invalid(replace(self.merge, workspace_key=value), "workspace_key")
        for value in (None, "", "unknown", "documents.split"):
            self.assert_invalid(replace(self.merge, handler_key=value), "handler_key")

    def test_legacy_mapping_must_be_unique_and_typed(self) -> None:
        extra = replace(self.merge, id="documents.copy", order=90)
        with self.assertRaisesRegex(RegistryError, "重复旧工具"):
            ToolRegistry([*self.entries, extra]).freeze()
        self.assert_invalid(replace(self.merge, legacy_tool=None), "旧工具映射")
        raw = cast(Tool, Tool.MERGE.value)
        self.assert_invalid(replace(self.merge, legacy_tool=raw), "旧工具映射")
        self.assert_invalid(replace(self.merge, group_id="edit", order=90), "分组不符")

    def test_unsafe_capability_changes(self) -> None:
        self.assert_invalid(replace(self.merge, accepts_encrypted=True), "加密")
        self.assert_invalid(replace(self.merge, privacy_policy=PrivacyPolicy.AI_OPTIONAL), "隐私")
        wrong = InputPolicy.from_legacy(Tool.COMPOSE)
        self.assert_invalid(replace(self.merge, input_policy=wrong), "input_policy")
        mutable = InputPolicy(cast(frozenset[str], {".pdf"}), 2, MAX_FILES)
        self.assert_invalid(replace(self.merge, input_policy=mutable), "input_policy")


if __name__ == "__main__":
    unittest.main()
