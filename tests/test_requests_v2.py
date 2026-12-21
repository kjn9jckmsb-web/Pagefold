"""验证两代工作进程协议。测试处理器只在测试进程注入，不修改生产注册表。"""

import base64
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from pagefold import worker
from pagefold.model import LIMIT_RULES, MAX_REQUEST, Job, Limits, Report, Tool, UserError
from pagefold.page_editor import Box, PageId, PagePlan, PageState
from pagefold.page_preview import PreviewBatch, PreviewKey, PreviewSize
from pagefold.registry import (
    DEFAULT_REGISTRY,
    Availability,
    PrivacyPolicy,
    RegistryError,
    ToolRegistry,
)
from pagefold.requests_v2 import (
    DEFAULT_ROUTER,
    PASSWORD_TOOL,
    Binding,
    Capabilities,
    RequestV2,
    Run,
    V2Router,
    export_payload,
    password_payload,
    preview_payload,
)
from pagefold.task_storage import TASK_ENV, CommitStatus, PasswordRegistration, TaskStorage

_QUERY = {"version": 2, "operation": "capabilities"}
_TOOL_ID = "edit.pages"
_HANDLER_KEY = "editor.pages"


def _request(page: int = 1) -> dict[str, object]:
    return {
        "version": 2,
        "operation": "execute",
        "tool_id": _TOOL_ID,
        "limits": {key: rule.default for key, rule in LIMIT_RULES.items()},
        "payload": {"page": page},
    }


def _legacy(path: Path, tool: Tool = Tool.TEXT) -> dict[str, object]:
    return {
        "tool": tool.value,
        "paths": [str(path)],
        "digests": [],
        "destination": None,
        "options": {},
    }


def _frame(raw: object) -> bytes:
    return json.dumps(raw, ensure_ascii=False).encode("utf-8") + b"\n"


def _prepare(payload: Mapping[str, object], limits: Limits) -> Run:
    page = payload.get("page")
    if payload.keys() != {"page"} or type(page) is not int or not 1 <= page <= limits.pages:
        raise UserError("测试页号无效。")

    def run(report: Report) -> dict[str, object]:
        report(30, "检查页号")
        report(30, "重复进度")
        report(90, "已检查")
        return {"page": page}

    return run


def _catalog() -> ToolRegistry:
    # 模拟下一轮就绪的工具，不给实际的计划条目添加虚假的可用状态。
    registry = Mock(spec_set=ToolRegistry)
    registry.resolve.return_value = replace(
        DEFAULT_REGISTRY.resolve("documents.text"),
        id=_TOOL_ID,
        group_id="edit",
        legacy_tool=None,
        workspace_key="pages",
        handler_key=_HANDLER_KEY,
    )
    return registry


def _router() -> V2Router:
    return V2Router(_catalog(), {_HANDLER_KEY: Binding(_TOOL_ID, _prepare)})


def _fixture_main(fault: str) -> int:
    def prepare(payload: Mapping[str, object], limits: Limits) -> Run:
        action = _prepare(payload, limits)

        def run(report: Report) -> dict[str, object]:
            result = action(report)
            if fault == "regress":
                report(50, "进度倒退")
            elif fault == "premature":
                report(100, "提前完成")
            elif fault == "encoding":
                return {"invalid": float("nan")}
            elif fault == "private":
                raise RuntimeError("sensitive.pdf")
            return result

        return run

    router = V2Router(_catalog(), {_HANDLER_KEY: Binding(_TOOL_ID, prepare)})
    with patch.object(worker, "DEFAULT_ROUTER", router):
        return worker.main()


class RouterTests(unittest.TestCase):
    def test_worker_capabilities_do_not_activate_desktop_entries(self) -> None:
        query = DEFAULT_ROUTER.parse(_QUERY, Limits())
        self.assertIsInstance(query, Capabilities)
        assert isinstance(query, Capabilities)
        self.assertEqual(
            query.response(),
            {
                "type": "capabilities",
                "tool_ids": [
                    "convert.compress",
                    "convert.ocr",
                    "convert.office",
                    "convert.print",
                    "convert.scan",
                    "documents.diff",
                    "documents.pipeline",
                    _TOOL_ID,
                    "edit.reader",
                    "edit.signature",
                    "security.identity",
                    PASSWORD_TOOL,
                    "security.redact",
                ],
            },
        )
        with self.assertRaises(RegistryError):
            DEFAULT_REGISTRY.resolve(PASSWORD_TOOL)
        with self.assertRaises(RegistryError):
            DEFAULT_REGISTRY.resolve(_TOOL_ID)
        with self.assertRaisesRegex(UserError, "页面管理"):
            DEFAULT_ROUTER.parse(_request(), Limits())
        for tool in Tool:
            spec = next(
                item
                for group in DEFAULT_REGISTRY.groups()
                for item in DEFAULT_REGISTRY.tools_for(group.id)
                if item.legacy_tool is tool
            )
            with self.assertRaisesRegex(UserError, "未登记"):
                DEFAULT_ROUTER.parse({**_request(), "tool_id": spec.id}, Limits())

    def test_missing_binding_and_wrong_or_disabled_tools_are_rejected(self) -> None:
        registry = _catalog()
        with self.assertRaises(UserError):
            V2Router(registry, {}).parse(_request(), Limits())
        with self.assertRaises(RegistryError):
            V2Router(registry, {"unexpected": Binding(_TOOL_ID, _prepare)})
        for tool_id in (_TOOL_ID, "missing", "documents.text"):
            with self.subTest(tool_id=tool_id), self.assertRaises(RegistryError):
                V2Router(DEFAULT_REGISTRY, {_HANDLER_KEY: Binding(tool_id, _prepare)})
        legacy = DEFAULT_REGISTRY.resolve("documents.text")
        with self.assertRaises(RegistryError):
            V2Router(DEFAULT_REGISTRY, {"documents.extract": Binding(legacy.id, _prepare)})
        for change in (
            {"availability": Availability.DISABLED},
            {"privacy_policy": PrivacyPolicy.AI_OPTIONAL},
        ):
            catalog = Mock(spec_set=ToolRegistry)
            catalog.resolve.return_value = replace(
                legacy, id=_TOOL_ID, handler_key=_HANDLER_KEY, legacy_tool=None, **change
            )
            with self.assertRaises(RegistryError):
                V2Router(catalog, {_HANDLER_KEY: Binding(_TOOL_ID, _prepare)})

    def test_tool_binding_and_prepared_arguments_do_not_follow_later_edits(self) -> None:
        handlers = {_HANDLER_KEY: Binding(_TOOL_ID, _prepare)}
        router = V2Router(_catalog(), handlers)
        handlers.clear()
        raw = _request(7)
        task = router.parse(raw, Limits())
        assert isinstance(task, RequestV2)
        payload = raw["payload"]
        assert isinstance(payload, dict)
        payload["page"] = 12
        field = "tool_id"
        with self.assertRaises(FrozenInstanceError):
            setattr(task, field, "other")
        self.assertEqual(task.execute(lambda _p, _m: None)["result"], {"page": 7})
        query = router.parse(_QUERY, Limits())
        assert isinstance(query, Capabilities)
        self.assertEqual(query.response()["tool_ids"], [_TOOL_ID])

    def test_unknown_versions_and_operations_never_execute(self) -> None:
        router = _router()
        version: object
        operation: object
        for version in (None, True, False, 0, 1, 2.0, "2", 3, [], {}):
            with self.subTest(version=version), self.assertRaisesRegex(UserError, "版本"):
                router.parse({**_request(), "version": version}, Limits())
        for operation in ("", "run", None, 2, {}, "capabilities"):
            with self.subTest(operation=operation), self.assertRaises(UserError):
                router.parse({**_request(), "operation": operation}, Limits())
        for field in _request():
            raw = _request()
            del raw[field]
            with self.subTest(field=field), self.assertRaises(UserError):
                router.parse(raw, Limits())

    def test_unknown_fields_handler_injection_and_invalid_payload(self) -> None:
        router = _router()
        tool_id: object
        payload: object
        for field in ("handler_key", "module", "tool", "paths", "destination", "task_id"):
            with self.subTest(field=field), self.assertRaises(UserError):
                router.parse({**_request(), field: "os.system"}, Limits())
        for tool_id in ("os.system", _HANDLER_KEY, "edit.pages ", "合并 PDF", None, [], True):
            with self.subTest(tool_id=tool_id), self.assertRaises(UserError):
                router.parse({**_request(), "tool_id": tool_id}, Limits())
        for payload in (
            None,
            [],
            True,
            {},
            {"page": True},
            {"page": 3, "extra": 2},
            {"page": 1001},
        ):
            with self.subTest(payload=payload), self.assertRaises(UserError):
                router.parse({**_request(), "payload": payload}, Limits())

    def test_limits_are_complete_in_range_and_match_parent_snapshot(self) -> None:
        prepare = Mock(side_effect=_prepare)
        router = V2Router(_catalog(), {_HANDLER_KEY: Binding(_TOOL_ID, prepare)})
        values = {name: rule.default for name, rule in LIMIT_RULES.items()}
        limits: object
        for limits in (None, [], {}, {**values, "memory": 10}):
            with self.assertRaises(UserError):
                router.parse({**_request(), "limits": limits}, Limits())
        for key, rule in LIMIT_RULES.items():
            for value in (
                rule.minimum - 1,
                rule.maximum + 1,
                True,
                "1",
                1.0,
                rule.default - 1,
                rule.default + 1,
            ):
                with self.subTest(key=key, value=value), self.assertRaises(UserError):
                    router.parse({**_request(), "limits": {**values, key: value}}, Limits())
            with self.subTest(missing=key), self.assertRaises(UserError):
                router.parse(
                    {**_request(), "limits": {k: v for k, v in values.items() if k != key}},
                    Limits(),
                )
        prepare.assert_not_called()
        custom = {**values, "timeout": 30, "max_pages": 7}
        task = router.parse({**_request(7), "limits": custom}, Limits.from_values(custom))
        assert isinstance(task, RequestV2)
        self.assertEqual(task.limits.pages, 7)
        prepare.assert_called_once()

    def test_duplicate_fields_invalid_json_and_nonfinite_values_are_rejected(self) -> None:
        cases = (
            b'{"version":2,"version":1}',
            b'{"payload":{"a":3,"\\u0061":4}}',
            b'{"version":2,"payload":NaN}',
            b'{"x":Infinity}',
            b'{"x":-Infinity}',
            b'{"x":1e999}',
            b'{"x":"\xff"}',
            b'{"tool":',
            b"[]",
            b"null",
            b"[" * 2000 + b"]" * 2000,
        )
        for frame in cases:
            with self.subTest(prefix=frame[:30]), self.assertRaises(UserError):
                worker._decode(bytearray(frame))

    def test_response_limit_counts_utf8_bytes_and_terminating_newline(self) -> None:
        data: dict[str, object] = {"type": "done", "result": {"text": "文件"}}
        encoded = worker._encode(data, versioned=True)
        self.assertEqual(encoded[-1:], b"\n")
        self.assertNotIn("version", data)
        with patch.object(worker, "_MAX_RESPONSE", len(encoded)):
            self.assertEqual(worker._encode(data, versioned=True), encoded)
        with (
            patch.object(worker, "_MAX_RESPONSE", len(encoded) - 1),
            self.assertRaisesRegex(UserError, "过大"),
        ):
            worker._encode(data, versioned=True)

    def test_frame_limit_includes_newline_and_handles_fragmented_utf8(self) -> None:
        frame = _frame(_legacy(Path.cwd() / "测试.pdf"))
        split = frame.index("提".encode()) + 1
        with (
            tempfile.TemporaryDirectory(dir=Path.cwd()) as folder,
            (Path(folder) / "frame").open("w+b", buffering=0) as pipe,
        ):
            event = Event()
            with patch(
                "pagefold.worker.os.read", side_effect=[frame[:split], frame[split:] + b"x"]
            ):
                parsed = worker._request(pipe, event)
            self.assertEqual(Job.parse(parsed).tool, Tool.TEXT)
            self.assertTrue(event.is_set())
            for size in (MAX_REQUEST, MAX_REQUEST + 1):
                pipe.seek(0)
                pipe.write(frame[:-1] + b" " * (size - len(frame)) + b"\n")
                pipe.seek(0)
                if size == MAX_REQUEST:
                    self.assertEqual(worker._request(pipe, Event()), parsed)
                else:
                    with self.assertRaisesRegex(UserError, "过大"):
                        worker._request(pipe, Event())


class _WorkerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.environment = os.environ.copy()
        for key in tuple(self.environment):
            if key.startswith("PAGEFOLD_"):
                del self.environment[key]

    def _run(
        self, frame: bytes, *, fixture: bool = False, fault: str = ""
    ) -> list[dict[str, object]]:
        root = Path(__file__).resolve().parents[1]
        arguments = ["main.py", "--worker"]
        if fixture:
            arguments = [
                "-c",
                "import runpy, sys; raise SystemExit(runpy.run_path('tests/test_requests_v2.py')['_fixture_main'](sys.argv[1]))",
                fault,
            ]
        # 与 QProcess 一样保持写端打开，避免 EOF 被工作进程视作父进程断开并取消。
        incoming, outgoing = os.pipe()
        with (
            os.fdopen(incoming, "rb") as reader,
            os.fdopen(outgoing, "wb") as writer,
            subprocess.Popen(
                [sys.executable, "-B", *arguments],
                stdin=reader,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.environment,
                cwd=root,
            ) as process,
        ):
            try:
                writer.write(frame)
                writer.flush()
                stdout, stderr = process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
                raise
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stderr, b"")
        events = [json.loads(line) for line in stdout.splitlines()]
        self.assertTrue(events)
        self.assertEqual([item for item in events if item["type"] != "progress"], [events[-1]])
        return events


def _pages(payload: dict[str, object]) -> dict[str, object]:
    return {**_request(), "payload": payload}


def _parsed(payload: dict[str, object]) -> RequestV2:
    task = DEFAULT_ROUTER.parse(_pages(payload), Limits())
    assert isinstance(task, RequestV2)
    return task


class PageWorkerTests(_WorkerCase):
    def setUp(self) -> None:
        super().setUp()
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.output = self.base / "副本"
        self.output.mkdir()
        self.path = self.base / "原始文档.pdf"
        canvas = Canvas(str(self.path), pagesize=(200, 300))
        for text in ("First", "Second"):
            canvas.drawString(55, 160, text)
            canvas.setFillColorRGB(1, 0, 0)
            canvas.rect(50, 90, 20, 20, fill=1, stroke=0)
            canvas.showPage()
        canvas.save()
        self.original = self.path.read_bytes()
        self.digest = hashlib.sha256(self.original).hexdigest()
        box = Box(0, 0, 200, 300)
        self.plan = PagePlan(
            [
                PageState(PageId(self.digest, 1), box, 90, crop=Box(20, 30, 180, 220)),
                PageState(PageId(self.digest, 0), box, 180),
            ],
            revision=12,
        )
        self.export = export_payload(self.path, self.output, self.plan)
        keys = [PreviewKey(page, 12, PreviewSize(300, 300, 1)) for page in self.plan.pages]
        self.preview = preview_payload(self.path, PreviewBatch(2, keys))
        self.inspect: dict[str, object] = {"action": "inspect", "path": str(self.path)}
        local = str(self.base / "用户")
        self.environment["LOCALAPPDATA"] = local
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": local}))

    def _register(self, payload: dict[str, object]) -> tuple[TaskStorage, Path]:
        registration = _parsed(payload).registration
        assert registration is not None
        store = TaskStorage()
        self.enterContext(store.lease())
        final = store.register(registration)
        self.environment[TASK_ENV] = store.task_id
        return store, final

    def _result(self, payload: dict[str, object]) -> dict[str, object]:
        events = self._run(_frame(_pages(payload)))
        self.assertTrue(all(event["version"] == 2 for event in events))
        progress = [int(str(event["percent"])) for event in events[:-1]]
        self.assertEqual(progress, sorted(set(progress)))
        self.assertEqual(progress[0], 1)
        self.assertLess(progress[-1], 100)
        last = events[-1]
        self.assertEqual(last["type"], "done", last.get("message"))
        self.assertEqual(last["tool_id"], _TOOL_ID)
        result = last["result"]
        assert isinstance(result, dict)
        return result

    def test_inspection_reads_geometry_without_writing_or_exposing_path(self) -> None:
        self.assertIsNone(_parsed(self.inspect).registration)
        result = self._result(self.inspect)
        self.assertEqual(result["digest"], self.digest)
        self.assertEqual(
            result["pages"],
            [
                {
                    "box": {"left": 0, "bottom": 0, "right": 200, "top": 300},
                    "rotation": 0,
                    "user_unit": 1,
                }
            ]
            * 2,
        )
        self.assertNotIn(str(self.path), str(result))
        self.assertEqual(list(self.output.iterdir()), [])

    def test_preview_preserves_order_rotation_crop_and_rgb_pixels(self) -> None:
        self.assertIsNone(_parsed(self.preview).registration)
        result = self._result(self.preview)
        self.assertEqual((result["revision"], result["digest"]), (12, self.digest))
        frames = result["frames"]
        assert isinstance(frames, list)
        self.assertEqual([f["index"] for f in frames], [1, 0])
        self.assertEqual([(f["width"], f["height"]) for f in frames], [(190, 160), (200, 300)])
        rgb = base64.b64decode(frames[0]["rgb"], validate=True)
        self.assertEqual(len(rgb), 190 * 160 * 3)
        offset = (40 * 190 + 70) * 3
        self.assertEqual(rgb[offset : offset + 3], b"\xff\x00\x00")
        self.assertEqual(self.original, self.path.read_bytes())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_maximum_preview_fits_worker_response_limit(self) -> None:
        state = replace(self.plan.pages[1], crop=Box(0, 0, 150, 100))
        key = PreviewKey(state, 13, PreviewSize(1536, 1024))
        payload = preview_payload(self.path, PreviewBatch(2, [key]))
        result = self._result(payload)
        frames = result["frames"]
        assert isinstance(frames, list)
        self.assertEqual(len(frames), 1)
        self.assertEqual(len(frames[0]["rgb"]), 6 * 1024**2)

    def test_preview_cancel_before_encoding_does_not_return_partial_frames(self) -> None:
        def cancel(percent: int, _message: str) -> None:
            if percent == 97:
                raise UserError("正在取消预览")

        with (
            patch("pagefold.requests_v2.base64.b64encode") as encode,
            self.assertRaisesRegex(UserError, "取消预览"),
        ):
            _parsed(self.preview).execute(cancel)
        encode.assert_not_called()

    def test_page_worker_refuses_disabled_or_remote_catalog_entries(self) -> None:
        spec = next(
            item
            for item in DEFAULT_REGISTRY.tools_for("edit", include_unavailable=True)
            if item.id == _TOOL_ID
        )
        catalog = Mock(spec_set=ToolRegistry)
        for item in (
            replace(spec, availability=Availability.DISABLED),
            replace(spec, privacy_policy=PrivacyPolicy.AI_OPTIONAL),
        ):
            catalog.tools_for.return_value = (item,)
            with self.assertRaises(RegistryError):
                V2Router(catalog, {}, page_worker=True)

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows DPAPI")
    def test_registered_export_reopens_and_reconciles_without_changing_original(self) -> None:
        store, final = self._register(self.export)
        result = self._result(self.export)
        self.assertEqual(result["directory"], str(final))
        self.assertTrue(final.name.startswith("页面管理_"))
        self.assertEqual(result["count"], 1)
        self.assertIn("仍可恢复", str(result["note"]))
        self.assertEqual(list(self.output.iterdir()), [final])
        self.assertFalse(store.work.exists())
        self.assertEqual(TaskStorage(store.task_id).reconcile().status, CommitStatus.PUBLISHED)
        self.assertEqual(store.cleanup(acknowledge=True).directory, final)
        self.assertFalse(store.record.exists())
        with PdfReader(final / "页面管理.pdf") as reader:
            self.assertEqual([page.rotation for page in reader.pages], [90, 180])
            self.assertEqual(
                [page.extract_text().strip() for page in reader.pages], ["Second", "First"]
            )
            self.assertEqual(list(reader.pages[0].cropbox), [20, 30, 180, 220])
        self.assertEqual(self.original, self.path.read_bytes())

    def test_export_without_registration_never_creates_output(self) -> None:
        error = self._run(_frame(_pages(self.export)))[-1]
        self.assertEqual(error["type"], "error")
        self.assertIn("登记", str(error["message"]))
        self.assertEqual(list(self.output.iterdir()), [])

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows DPAPI")
    def test_changed_plan_cannot_reuse_registration(self) -> None:
        store, final = self._register(self.export)
        changed = export_payload(
            self.path, self.output, PagePlan(list(reversed(self.plan.pages)), 12)
        )
        error = self._run(_frame(_pages(changed)))[-1]
        self.assertEqual(error["type"], "error")
        self.assertIn("登记不符", str(error["message"]))
        self.assertFalse(final.exists())
        self.assertEqual(store.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED)

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows DPAPI")
    def test_cancel_during_copy_write_and_at_commit_rolls_back(self) -> None:
        for boundary in (3, 87, 98):
            store, final = self._register(self.export)
            progress: list[int] = []

            def cancel(
                percent: int, _message: str, events: list[int] = progress, stop: int = boundary
            ) -> None:
                events.append(percent)
                if percent >= stop:
                    raise UserError("用户取消")

            with (
                self.subTest(boundary=boundary),
                patch.dict(os.environ, {TASK_ENV: store.task_id}),
                self.assertRaisesRegex(UserError, "用户取消"),
            ):
                _parsed(self.export).execute(cancel)
            self.assertEqual(progress, sorted(progress))
            self.assertFalse(final.exists())
            self.assertFalse(store.work.exists())
            self.assertEqual(list(self.output.iterdir()), [])
            self.assertEqual(store.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED)
            self.assertEqual(self.original, self.path.read_bytes())

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows DPAPI")
    def test_changed_source_blocks_preview_and_export_and_cleans_up(self) -> None:
        store, final = self._register(self.export)
        self.path.write_bytes(self.original + b"\n")
        for payload in (self.preview, self.export):
            error = self._run(_frame(_pages(payload)))[-1]
            self.assertEqual(error["type"], "error")
            self.assertIn("变化", str(error["message"]))
        self.assertFalse(final.exists())
        self.assertFalse(store.work.exists())
        self.assertEqual(store.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED)

    def test_early_pipe_cancel_stops_real_page_operations(self) -> None:
        for payload in (self.inspect, self.preview, self.export):
            events = self._run(_frame(_pages(payload)) + b"x")
            self.assertEqual(events[-1]["type"], "error")
            self.assertIn("取消", str(events[-1]["message"]))
        self.assertEqual(list(self.output.iterdir()), [])

    def test_preparation_is_io_free_and_copies_nested_preview_arguments(self) -> None:
        with patch("pagefold.source_streams.open_sources") as opened:
            task = _parsed(self.preview)
            opened.assert_not_called()
        sizes = self.preview["sizes"]
        assert isinstance(sizes, list)
        sizes[0][0] = 1
        self.preview.clear()
        result = task.execute(lambda _p, _msg: None)["result"]
        assert isinstance(result, dict)
        self.assertEqual(result["frames"][0]["width"], 190)

    def test_rejects_foreign_fields_and_untrusted_paths_before_opening(self) -> None:
        bad: list[dict[str, object]] = [
            {**self.inspect, "action": "open"},
            {**self.inspect, "path": "relative.pdf"},
            {**self.inspect, "path": str(self.base / "file.txt")},
            {**self.inspect, "path": r"\\host\share\file.pdf"},
            {**self.inspect, "digest": self.digest},
            {**self.preview, "destination": str(self.output)},
            {**self.preview, "digest": "x" * 64},
            {**self.preview, "revision": True},
            {**self.preview, "revision": -1},
            {**self.preview, "page_count": True},
            {**self.export, "page_count": 1001},
            {**self.export, "destination": "."},
            {**self.export, "task_id": "a" * 32},
            {**self.export, "handler": "editor.pages"},
        ]
        for valid in (self.inspect, self.preview, self.export):
            for field in valid:
                bad.append({k: v for k, v in valid.items() if k != field})
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(UserError):
                _parsed(payload)

    def test_invalid_binary_edits_and_pixel_overflow_are_rejected(self) -> None:
        raw = base64.b64decode(str(self.export["edits"]))
        invalid = [
            raw[:-1],
            raw[:36] * 2,
            raw + b"\x00",
            raw[:36] + raw[36:40] + struct.pack("!4d", 1, 2, 3, 4),
        ]
        for index, turns, flag, right in (
            (2, 0, 1, 3),
            (1, 4, 1, 3),
            (1, 0, 2, 3),
            (1, 0, 1, float("nan")),
        ):
            invalid.append(struct.pack("!HBB4d", index, turns, flag, 1, 1, right, 10) + raw[36:])
        for data in invalid:
            with self.assertRaises(UserError):
                _parsed({**self.export, "edits": base64.b64encode(data).decode("ascii")})
        with self.assertRaises(UserError):
            _parsed({**self.export, "edits": "!" * 96})
        for sizes in (
            [],
            [[1, 2]],
            [[True, 2, 1]] * 2,
            [[2, 2, None]] * 9,
            [[1024, 1024, None]] * 2,
        ):
            with self.assertRaises(UserError):
                _parsed({**self.preview, "sizes": sizes})

    def test_rechecks_crop_and_page_count_against_file(self) -> None:
        key = PreviewKey(
            PageState(PageId(self.digest, 0), Box(0, 0, 500, 500), crop=Box(1, 1, 400, 400)),
            3,
            PreviewSize(144, 192),
        )
        for payload in (
            preview_payload(self.path, PreviewBatch(2, [key])),
            {**self.preview, "page_count": 3},
        ):
            with self.assertRaises(UserError):
                _parsed(payload).execute(lambda _p, _msg: None)

    def test_full_5000_page_crop_plan_fits_without_losing_precision(self) -> None:
        box = Box(0, 0, 200, 300)
        crop = Box(1.00000001234, 2.234567899, 150.556677889, 200.125)
        plan = PagePlan(
            [PageState(PageId(self.digest, i), box, 270, crop=crop) for i in reversed(range(5000))]
        )
        payload = export_payload(self.path, self.output, plan)
        raw = _pages(payload)
        values = raw["limits"]
        assert isinstance(values, dict)
        values["max_pages"] = 5000
        frame = _frame(raw)
        self.assertLess(len(frame), MAX_REQUEST)
        task = DEFAULT_ROUTER.parse(worker._decode(bytearray(frame)), Limits(pages=5000))
        assert isinstance(task, RequestV2)
        self.assertIsNotNone(task.registration)
        first = struct.unpack("!HBB4d", base64.b64decode(str(payload["edits"]))[:36])
        self.assertEqual(first, (4999, 3, 1, crop.left, crop.bottom, crop.right, crop.top))


def _password_request(payload: dict[str, object]) -> dict[str, object]:
    return {**_request(), "tool_id": PASSWORD_TOOL, "payload": payload}


def _password_task(payload: dict[str, object]) -> RequestV2:
    task = DEFAULT_ROUTER.parse(_password_request(payload), Limits())
    assert isinstance(task, RequestV2)
    return task


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 当前用户 DPAPI")
class PasswordWorkerTests(_WorkerCase):
    def setUp(self) -> None:
        super().setUp()
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "保存位置"
        self.output.mkdir()
        self.source = self.root / "报告.pdf"
        canvas = Canvas(str(self.source), pagesize=(240, 320))
        canvas.drawString(30, 110, "Private document marker")
        canvas.showPage()
        canvas.save()
        self.original = self.source.read_bytes()
        self.secret = "测试密码-" + os.urandom(16).hex()
        self.environment["LOCALAPPDATA"] = str(self.root / "配置")
        self.enterContext(
            patch.dict(os.environ, {"LOCALAPPDATA": self.environment["LOCALAPPDATA"]})
        )

    def _payload(
        self, storage: TaskStorage, source: Path | None = None, *, password: str | None = None
    ) -> dict[str, object]:
        path = source or self.source
        return password_payload(
            path,
            self.output,
            action="decrypt" if source else "encrypt",
            digest=hashlib.sha256(path.read_bytes()).hexdigest(),
            revision=7,
            limits=Limits(),
            task_id=storage.task_id,
            password=self.secret if password is None else password,
        )

    def _register(self, storage: TaskStorage, payload: dict[str, object]) -> Path:
        registration = _password_task(payload).registration
        assert isinstance(registration, PasswordRegistration)
        self.environment[TASK_ENV] = storage.task_id
        return storage.register(registration)

    def _assert_private(self, data: bytes, payload: dict[str, object]) -> None:
        token = str(payload["credential"]).encode("ascii")
        raw = self.secret.encode()
        for value in (
            token,
            base64.b64decode(token, validate=True),
            raw,
            self.secret.encode("utf-16-le"),
            hashlib.sha256(raw).hexdigest().encode(),
        ):
            self.assertFalse(value in data, "发现密码、凭据或密码摘要泄漏")

    def _write(self, source: Path | None = None) -> Path:
        storage = TaskStorage()
        payload = self._payload(storage, source)
        with storage.lease():
            final = self._register(storage, payload)
            events = self._run(_frame(_password_request(payload)))
            progress = [int(str(e["percent"])) for e in events[:-1]]
            self.assertEqual(progress, sorted(set(progress)))
            self.assertEqual(progress[-1], 98)
            self.assertTrue(all(e["version"] == 2 for e in events))
            self.assertEqual(
                events[-1],
                {
                    "type": "done",
                    "version": 2,
                    "tool_id": PASSWORD_TOOL,
                    "result": {
                        "action": payload["action"],
                        "revision": 7,
                        "directory": str(final),
                        "count": 1,
                    },
                },
            )
            self._assert_private(_frame(events), payload)
            self._assert_private(_frame(asdict(storage._load())), payload)
            self.assertEqual(storage.cleanup(acknowledge=True).status, CommitStatus.PUBLISHED)
            self.assertFalse(storage.work.exists())
            self.assertFalse(storage.record.exists())
        (result,) = final.iterdir()
        return result

    def test_inspect_and_round_trip_in_real_worker(self) -> None:
        from pagefold.security import DECRYPTED_NAME, ENCRYPTED_NAME

        protected = self._write()
        self.assertEqual(protected.name, ENCRYPTED_NAME)
        for path, encrypted in ((self.source, False), (protected, True)):
            request = _password_request({"action": "inspect", "path": str(path)})
            task = DEFAULT_ROUTER.parse(request, Limits())
            assert isinstance(task, RequestV2)
            self.assertIsNone(task.registration)
            result = self._run(_frame(request))[-1]["result"]
            self.assertEqual(
                result,
                {
                    "action": "inspect",
                    "encrypted": encrypted,
                    "pages": None if encrypted else 1,
                    "digest": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "size": path.stat().st_size,
                },
            )
        with PdfReader(protected) as reader:
            self.assertTrue(reader.is_encrypted)
            self.assertEqual(reader.decrypt("wrong"), 0)
            self.assertNotEqual(reader.decrypt(self.secret), 0)
        decrypted = self._write(protected)
        self.assertEqual(decrypted.name, DECRYPTED_NAME)
        with PdfReader(decrypted) as reader:
            self.assertFalse(reader.is_encrypted)
            self.assertEqual(reader.pages[0].extract_text().strip(), "Private document marker")
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_no_plaintext_on_wire_or_credentials_in_registration_and_preferences(self) -> None:
        from pagefold.preferences import Preferences, PreferencesStore, resolve_limits
        from pagefold.runner import encode_request

        storage = TaskStorage()
        first, second = self._payload(storage), self._payload(storage)
        self.assertNotEqual(first["credential"], second["credential"])
        raw = _password_request(first)
        wire = encode_request(raw, snapshot=resolve_limits(Preferences(), environment={}))
        self.assertFalse(self.secret.encode() in wire)
        self.assertFalse(self.secret in str(self.environment))
        task = _password_task(first)
        self._assert_private(repr((task, task.run, task.registration)).encode(), first)
        config = PreferencesStore()
        config.save(Preferences(), previous=config.load())
        before = config.path.read_bytes()
        with storage.lease():
            self._register(storage, first)
            self._assert_private(storage.record.read_bytes(), first)
            self._assert_private(_frame(asdict(storage._load())), first)
            self._assert_private(_frame(self._run(wire)), first)
            storage.cleanup(acknowledge=True)
        self.assertEqual(config.path.read_bytes(), before)
        self.assertEqual(list(storage.root.iterdir()), [])

    def test_password_input_is_strict_and_dpapi_never_falls_back(self) -> None:
        storage = TaskStorage()
        for value in ("", "bad\x00value", "字" * 43, "\ud800"):
            with self.assertRaises(UserError):
                self._payload(storage, password=value)
        with (
            patch("pagefold.task_storage._protect", side_effect=UserError("无法保护")),
            self.assertRaisesRegex(UserError, "无法保护"),
        ):
            self._payload(storage)
        self.assertFalse(storage.record.exists())

    def test_untrusted_parameters_never_open_files_or_decrypt_during_parse(self) -> None:
        valid = self._payload(TaskStorage())
        invalid: list[dict[str, object]] = [
            {"action": "inspect", "path": str(self.source), "credential": valid["credential"]},
            {"action": "inspect", "path": "relative.pdf"},
            {"action": "inspect", "path": str(self.root / "a.txt")},
        ]
        for field in valid:
            invalid.append({k: v for k, v in valid.items() if k != field})
        for field, value in (
            ("action", "unlock"),
            ("password", self.secret),
            ("task_id", "0" * 32),
            ("owner_password", self.secret),
            ("algorithm", "RC4"),
            ("digest", "z" * 64),
            ("destination", "relative"),
            ("destination", str(self.source)),
            ("path", r"\\server\share\a.pdf"),
            ("revision", True),
            ("revision", -1),
            ("credential", None),
            ("credential", "x" * 5000),
            ("credential", "!" * 128),
            ("credential", base64.b64encode(b"short").decode()),
        ):
            invalid.append({**valid, field: value})
        with (
            patch("pagefold.source_streams.open_sources") as opened,
            patch.object(TaskStorage, "open_password") as unwrap,
        ):
            self.assertIsNotNone(_password_task(valid).registration)
            for item in invalid:
                with self.assertRaises(UserError) as error:
                    _password_task(item)
                self.assertNotIn(self.secret, str(error.exception))
            opened.assert_not_called()
            unwrap.assert_not_called()

    def test_wrong_password_and_source_change_do_not_publish(self) -> None:
        protected = self._write()
        for change in (False, True):
            storage = TaskStorage()
            payload = self._payload(storage, protected, password="incorrect")
            with storage.lease():
                final = self._register(storage, payload)
                if change:
                    protected.write_bytes(protected.read_bytes() + b"\n")
                error = self._run(_frame(_password_request(payload)))[-1]
                self.assertEqual(error["type"], "error")
                self.assertNotIn("incorrect", str(error))
                self.assertIn("变化" if change else "密码不正确", str(error["message"]))
                self.assertFalse(final.exists())
                self.assertFalse(storage.work.exists())
                self.assertEqual(
                    storage.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED
                )

    def test_task_identity_context_and_ciphertext_are_bound(self) -> None:
        for change in ("task", "revision", "action", "bytes"):
            storage = TaskStorage()
            payload = self._payload(TaskStorage() if change == "task" else storage)
            if change == "revision":
                payload["revision"] = 8
            if change == "action":
                payload["action"] = "decrypt"
            if change == "bytes":
                blob = bytearray(base64.b64decode(str(payload["credential"])))
                blob[-1] ^= 1
                payload["credential"] = base64.b64encode(blob).decode()
            with self.subTest(change=change), storage.lease():
                final = self._register(storage, payload)
                error = self._run(_frame(_password_request(payload)))[-1]
                self.assertEqual(error["type"], "error")
                self.assertIn("验证或保护", str(error["message"]))
                self.assertFalse(final.exists())
                self.assertEqual(
                    storage.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED
                )

    def test_swapping_credential_after_registration_is_rejected_and_replay_fails(self) -> None:
        storage = TaskStorage()
        payload = self._payload(storage)
        wire = _frame(_password_request(payload))
        with storage.lease():
            final = self._register(storage, payload)
            swapped = self._payload(storage, password="different")
            error = self._run(_frame(_password_request(swapped)))[-1]
            self.assertIn("登记不符", str(error["message"]))
            self.assertFalse(final.exists())
            self.assertEqual(self._run(wire)[-1]["type"], "done")
            self.assertEqual(self._run(wire)[-1]["type"], "error")
            self.assertEqual(storage.cleanup(acknowledge=True).status, CommitStatus.PUBLISHED)
            self.assertEqual(list(self.output.iterdir()), [final])

    def test_registration_required_and_pipe_cancel_prevents_work(self) -> None:
        storage = TaskStorage()
        payload = self._payload(storage)
        wire = _frame(_password_request(payload))
        self.assertIn("登记", str(self._run(wire)[-1]["message"]))
        with storage.lease():
            final = self._register(storage, payload)
            self.assertIn("取消", str(self._run(wire + b"x")[-1]["message"]))
            self.assertFalse(final.exists())
            self.assertEqual(storage.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED)

    def test_cancellation_at_write_verify_and_commit_removes_plaintext(self) -> None:
        protected = self._write()
        for stop in (85, 96, 98):
            storage = TaskStorage()
            payload = self._payload(storage, protected)

            def cancel(percent: int, _msg: str, boundary: int = stop) -> None:
                if percent >= boundary:
                    raise UserError("用户取消")

            with (
                self.subTest(stop=stop),
                storage.lease(),
                patch.dict(os.environ, {TASK_ENV: storage.task_id}),
            ):
                final = self._register(storage, payload)
                with self.assertRaisesRegex(UserError, "用户取消"):
                    _password_task(payload).execute(cancel)
                self.assertFalse(final.exists())
                self.assertFalse(storage.work.exists())
                self.assertEqual(
                    storage.cleanup(acknowledge=True).status, CommitStatus.NOT_PUBLISHED
                )
                self.assertEqual(list(self.output.iterdir()), [protected.parent])

    def test_crash_recovery_on_both_sides_of_plaintext_publication(self) -> None:
        from pagefold.task_queue import recover_tasks

        protected = self._write()
        # 真实子进程在最终重命名前后退出，跳过 Python finally，验证启动回收无需密码。
        script = """
import os,sys
from pathlib import Path
from pagefold.worker import main
rename = Path.rename
def interrupt(source,target):
    if source.suffix != '.tmp':
        return rename(source,target)
    if sys.argv[1]=='after':
        rename(source,target)
    os._exit(23)
Path.rename = interrupt
raise SystemExit(main())
"""
        for mode in ("before", "after"):
            storage = TaskStorage()
            payload = self._payload(storage, protected)
            with storage.lease():
                final = self._register(storage, payload)
                read, write = os.pipe()
                with (
                    os.fdopen(read, "rb") as receiver,
                    os.fdopen(write, "wb") as sender,
                    subprocess.Popen(
                        [sys.executable, "-B", "-c", script, mode],
                        cwd=Path(__file__).resolve().parents[1],
                        stdin=receiver,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=self.environment,
                    ) as child,
                ):
                    try:
                        sender.write(_frame(_password_request(payload)))
                        sender.flush()
                        stdout, stderr = child.communicate(timeout=20)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.communicate(timeout=5)
                        raise
                self.assertEqual(child.returncode, 23, stderr)
                self._assert_private(stdout + stderr, payload)
            recovered = recover_tasks()
            self.assertEqual(recovered.pending, 0)
            self.assertEqual(recovered.discarded, int(mode == "before"))
            self.assertEqual(recovered.published, (final,) if mode == "after" else ())
            self.assertEqual(final.exists(), mode == "after")
            self.assertEqual(set(self.output.iterdir()), {protected.parent, *recovered.published})
            self.assertFalse(storage.work.exists())
            self.assertFalse(storage.record.exists())
            self.assertFalse(recover_tasks().published)


class WorkerProtocolTests(_WorkerCase):
    def test_production_worker_supports_pages_and_rejects_invalid_actions(self) -> None:
        self.assertEqual(
            self._run(_frame(_QUERY)),
            [
                {
                    "version": 2,
                    "type": "capabilities",
                    "tool_ids": [
                        "convert.compress",
                        "convert.ocr",
                        "convert.office",
                        "convert.print",
                        "convert.scan",
                        "documents.diff",
                        "documents.pipeline",
                        _TOOL_ID,
                        "edit.reader",
                        "edit.signature",
                        "security.identity",
                        PASSWORD_TOOL,
                        "security.redact",
                    ],
                }
            ],
        )
        events = self._run(_frame(_request()))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["version"], 2)
        self.assertEqual(events[0]["type"], "error")
        self.assertIn("页面管理", str(events[0]["message"]))

    def test_original_chinese_request_and_receipts_are_unchanged(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            path = Path(temp) / "文档.pdf"
            canvas = Canvas(str(path))
            canvas.drawString(30, 120, "Version one")
            canvas.save()
            request = _legacy(path)
            inspected = self._run(_frame(request))
            self.assertTrue(all("version" not in event for event in inspected))
            self.assertEqual(inspected[-1]["type"], "inspected")
            self.assertEqual(set(inspected[-1]), {"type", "sources"})
            rows = inspected[-1]["sources"]
            assert isinstance(rows, list)
            request.update(destination=temp, digests=[rows[0]["digest"]])
            result = self._run(_frame(request))[-1]
            self.assertEqual(set(result), {"type", "count", "directory", "note"})
            self.assertEqual(result["type"], "done")
            output = Path(str(result["directory"])) / "提取文字.txt"
            self.assertIn("Version one", output.read_text(encoding="utf-8-sig"))

    def test_legacy_fields_with_version_do_not_fall_back_or_expose_paths(self) -> None:
        legacy = _legacy(Path.cwd() / "sensitive.pdf")
        for raw in (
            {**legacy, "version": 2},
            {**legacy, "version": 3},
            {**legacy, "tool_id": _TOOL_ID},
        ):
            with self.subTest(raw=raw):
                events = self._run(_frame(raw))
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["type"], "error")
                self.assertNotIn("sensitive", str(events))

    def test_fixture_dispatch_progress_and_single_final_response(self) -> None:
        events = self._run(_frame(_request(9)), fixture=True)
        self.assertEqual([event["percent"] for event in events[:-1]], [1, 30, 90])
        self.assertTrue(all(event["version"] == 2 for event in events))
        self.assertEqual(
            events[-1], {"version": 2, "type": "done", "tool_id": _TOOL_ID, "result": {"page": 9}}
        )

    def test_faulty_handler_cannot_report_false_success_or_leak_details(self) -> None:
        for fault in ("regress", "premature", "encoding", "private"):
            with self.subTest(fault=fault):
                events = self._run(_frame(_request()), fixture=True, fault=fault)
                self.assertEqual([event["percent"] for event in events[:-1]], [1, 30, 90])
                self.assertEqual(events[-1]["type"], "error")
                self.assertEqual(events[-1]["version"], 2)
                self.assertNotIn("sensitive", str(events))

    def test_worker_rechecks_resource_snapshot_before_starting(self) -> None:
        self.environment["PAGEFOLD_MAX_PAGES"] = "3"
        events = self._run(_frame(_request()), fixture=True)
        self.assertEqual(len(events), 1)
        self.assertIn("快照", str(events[0]["message"]))
        raw = _request(3)
        limits = raw["limits"]
        assert isinstance(limits, dict)
        limits["max_pages"] = 3
        self.assertEqual(self._run(_frame(raw), fixture=True)[-1]["result"], {"page": 3})

    def test_early_cancel_is_honored_by_both_routes(self) -> None:
        for raw, fixture in ((_legacy(Path.cwd() / "not-opened.pdf"), False), (_request(), True)):
            with self.subTest(fixture=fixture):
                events = self._run(_frame(raw) + b"x", fixture=fixture)
                self.assertEqual(events[-1]["type"], "error")
                self.assertIn("取消", str(events[-1]["message"]))

    def test_protocol_imports_stay_independent_of_gui_and_pdf_libraries(self) -> None:
        script = (
            "import sys, pagefold.worker; "
            "assert not {'PySide6','pypdf','pypdfium2','PIL','pagefold.engine'} & sys.modules.keys()"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            timeout=10,
            env=self.environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
