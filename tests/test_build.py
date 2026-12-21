"""便携版的版本、第三方文件和发布边界。在临时目录内核对，不改动已发布的版本。"""

import hashlib
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from importlib.metadata import distribution
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import build
from pagefold import FILE_VERSION, RELEASE_VERSION, VERSION


class BuildTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(dir=build.ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_sidebar_windows_and_archive_versions_match(self) -> None:
        major, minor, patch_number, batch = FILE_VERSION
        base = f"{major}.{minor}.{patch_number}"
        self.assertEqual(batch, 106)
        self.assertEqual(VERSION, f"{base} C6")
        self.assertEqual(RELEASE_VERSION, f"{base}-preview.C6")
        resource = build.version_resource(self.root).read_text(encoding="utf-8")
        self.assertIn(f"filevers={FILE_VERSION}", resource)
        self.assertIn(f"prodvers={FILE_VERSION}", resource)
        self.assertIn(f"StringStruct('ProductVersion', '{RELEASE_VERSION}')", resource)
        self.assertIn("StringStruct('OriginalFilename', 'PageFold.exe')", resource)

    def test_all_pinned_packages_and_crypto_licenses_are_included(self) -> None:
        bundle = self.root / "PageFold"
        build.include_notices(bundle)
        licenses = bundle / "licenses"
        notice = (licenses / "NOTICE.txt").read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(notice[0], f"叠页 PDF {RELEASE_VERSION}")
        for name, version in build.dependencies().items():
            self.assertIn(f"{name} {version}", notice)
            self.assertTrue(any(p.is_file() for p in (licenses / name).rglob("*")))
        for name, files in (
            ("cryptography", ("LICENSE", "LICENSE.APACHE", "LICENSE.BSD")),
            ("cffi", ("LICENSE",)),
            ("pycparser", ("LICENSE",)),
        ):
            installed = distribution(name)
            for filename in files:
                with self.subTest(package=name, filename=filename):
                    (original,) = [
                        item
                        for item in installed.files or ()
                        if item.as_posix().endswith(".dist-info/licenses/" + filename)
                    ]
                    shipped = licenses / name / "licenses" / filename
                    self.assertTrue(shipped.stat().st_size)
                    self.assertEqual(shipped.read_bytes(), original.read_binary())

    def test_bad_or_incomplete_dependency_list_stops_build(self) -> None:
        pins = "cryptography==1.0\ncffi==1.0\npycparser==1.0\n"
        with patch.object(build, "ROOT", self.root):
            for content in (
                "",
                "cryptography==1.0\n",
                pins + "pypdf>=6",
                pins + "cffi==3.0",
                pins + "../bad==1",
            ):
                (self.root / "requirements.txt").write_text(content, encoding="utf-8")
                with self.subTest(content=content), self.assertRaises(ValueError):
                    build.dependencies()

    def test_wrong_version_or_missing_license_stops_build(self) -> None:
        for version in ("0.9", "1.0"):
            with (
                self.subTest(version=version),
                patch.object(build, "dependencies", return_value={"cffi": "1.0"}),
                patch.object(
                    build, "distribution", return_value=SimpleNamespace(version=version, files=[])
                ),
                self.assertRaises(RuntimeError),
            ):
                build.include_notices(self.root / version)

    def _bundle(self, run: str) -> tuple[Path, Path]:
        work = self.root / run
        folder = work / "release" / "PageFold"
        (folder / "_internal").mkdir(parents=True)
        (folder / "PageFold.exe").write_bytes(run.encode("ascii"))
        (folder / "_internal" / "sample.dat").write_bytes(b"runtime")
        return work, folder

    def test_checksums_and_archive_survive_a_second_build(self) -> None:
        output = self.root / "便携版"
        output.mkdir()
        base = f"PageFold-{RELEASE_VERSION}"
        first = self._bundle("first")
        second = self._bundle("second")
        with redirect_stdout(StringIO()):
            build._publish(*first, output)
            before = {p: p.read_bytes() for p in output.rglob("*") if p.is_file()}
            build._publish(*second, output)
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(len(list(output.glob("*-SHA256.txt"))), 2)
        self.assertEqual(len(list(output.glob("*.zip"))), 2)
        self.assertTrue((output / f"{base}-win64.zip").exists())
        for sums in output.glob("*-SHA256.txt"):
            rows = sums.read_text(encoding="ascii").splitlines()
            self.assertEqual(len(rows), 2)
            paths = []
            for row in rows:
                digest, relative = row.split("  ")
                file = output / relative
                self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), digest)
                paths.append(file)
            with zipfile.ZipFile(paths[0]) as archive:
                self.assertIsNone(archive.testzip())
                self.assertEqual(archive.read("PageFold/PageFold.exe"), paths[1].read_bytes())
                self.assertEqual(archive.read("PageFold/_internal/sample.dat"), b"runtime")

    def test_incomplete_bundle_or_corrupt_archive_cannot_be_published(self) -> None:
        output = self.root / "release"
        output.mkdir()
        work, bundle = self._bundle("bad")
        (bundle / "PageFold.exe").write_bytes(b"")
        with self.assertRaises(RuntimeError):
            build._publish(work, bundle, output)
        self.assertFalse(list(output.iterdir()))
        work, bundle = self._bundle("broken")
        with (
            patch.object(zipfile.ZipFile, "testzip", return_value="bad.dat"),
            self.assertRaises(RuntimeError),
        ):
            build._publish(work, bundle, output)
        self.assertFalse(list(output.iterdir()))
