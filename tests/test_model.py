import os
import unittest
from pathlib import Path
from unittest.mock import patch

from pagefold.model import Job, Limits, Options, Tool, UserError, local_path, page_groups


class PageTests(unittest.TestCase):
    def test_chinese_comma_and_display_order(self) -> None:
        groups = page_groups(" 4，1 - 2, 5 ", 5)
        self.assertEqual([list(segment) for segment in groups], [[3], [0, 1], [4]])

    def test_last_short_group(self) -> None:
        self.assertEqual(page_groups("", 5, 2), [range(2), range(2, 4), range(4, 5)])
        self.assertEqual(page_groups("", 4), [range(4)])

    def test_invalid_ranges(self) -> None:
        for invalid in ("0", "1-4,3", "4-2", "8", "-1", "1,", "3a", "1,,3", "9" * 10000):
            with self.subTest(invalid=invalid[:20]), self.assertRaises(UserError):
                page_groups(invalid, 6)

    def test_only_one_split_mode(self) -> None:
        for options in ({}, {"pages": "1", "every": 2}, {"every": False}):
            with self.subTest(options=options), self.assertRaises(UserError):
                Options.parse(Tool.SPLIT, options)


class RequestTests(unittest.TestCase):
    def test_configured_limits(self) -> None:
        with patch.dict(os.environ, {"PAGEFOLD_MAX_MB": "3", "PAGEFOLD_TIMEOUT": "30"}):
            limits = Limits.from_env()
            self.assertEqual(limits.max_bytes, 3 * 1024**2)
            self.assertEqual(limits.timeout, 30)
        with patch.dict(os.environ, {"PAGEFOLD_MAX_MP": "0"}), self.assertRaises(UserError):
            Limits.from_env()

    def test_reject_wrong_options(self) -> None:
        for tool, opts in [
            (Tool.STAMP, {"text": " "}),
            (Tool.STAMP, {"text": "X", "opacity": 0}),
            (Tool.RENDER, {"dpi": 301}),
            (Tool.RENDER, {"format": "PDF"}),
            (Tool.TEXT, {"paper": "A4"}),
            (Tool.COMPOSE, {"paper": "unknown"}),
        ]:
            with self.subTest(options=opts), self.assertRaises(UserError):
                Options.parse(tool, opts)

    def test_untrusted_paths(self) -> None:
        for name in [
            "relative.pdf",
            str(Path.cwd() / ".." / "x.pdf"),
            r"\\localhost\share\x.pdf",
            str(Path.cwd() / "name") + "\0.pdf",
        ]:
            with self.subTest(name=name), self.assertRaises(UserError):
                local_path(name)

    def test_duplicate_and_single_input_tools(self) -> None:
        path = str(Path.cwd() / "a.pdf")
        request: dict[str, object] = {
            "tool": Tool.MERGE,
            "paths": [path, path],
            "digests": [],
            "destination": None,
            "options": {},
        }
        with self.assertRaises(UserError):
            Job.parse(request)
        request.update(tool=Tool.TEXT, paths=[path, str(Path.cwd() / "b.pdf")])
        with self.assertRaises(UserError):
            Job.parse(request)
