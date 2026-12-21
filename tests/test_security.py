"""独立测试 PDF 密码处理器。只使用本轮生成的文档和测试密码。"""

import hashlib
import io
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pypdfium2 as pdfium
from pypdf import PasswordType, PdfReader, PdfWriter
from pypdf.constants import UserAccessPermissions
from pypdf.generic import DictionaryObject, NameObject, RectangleObject
from reportlab.pdfgen.canvas import Canvas

from pagefold.engine import inspect_source
from pagefold.model import Job, Limits, Options, Report, Tool, UserError
from pagefold.page_export import inspect_pages
from pagefold.security import (
    DECRYPTED_NAME,
    ENCRYPTED_NAME,
    SecurityInfo,
    decrypt_pdf,
    encrypt_pdf,
    inspect_security,
)
from pagefold.sources import Output, Snapshot, open_sources


def _report(_percent: int, _message: str) -> None:
    """默认允许测试任务执行到最后。"""


def _snapshot(path: Path) -> Snapshot:
    data = path.read_bytes()
    return Snapshot(path, data, hashlib.sha256(data).hexdigest())


class SecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stage = self.root / "暂存"
        self.stage.mkdir()
        self.limits = Limits()
        self.output = Output(self.stage, self.limits.output_bytes)
        self.encrypted = self.stage / ENCRYPTED_NAME
        self.decrypted = self.stage / DECRYPTED_NAME
        self.password = "测试用-Example-410! "
        first = self.root / "起始.pdf"
        pdf = Canvas(str(first), pagesize=(240, 360), pageCompression=0)
        pdf.setTitle("TitleMarker2026")
        for i in range(3):
            pdf.bookmarkPage(str(i))
            pdf.addOutlineEntry(f"Chapter {i}", str(i))
            pdf.drawString(45, 120, f"ContentMarker2026 page {i + 1}")
            pdf.showPage()
        pdf.save()
        path = self.root / "原件.pdf"
        with closing(PdfWriter(clone_from=first)) as writer:
            writer.pages[1].rotation = 90
            writer.pages[2].cropbox = RectangleObject((20, 30, 200, 300))
            writer.add_attachment("data.bin", b"AttachmentMarker2026")
            writer.write(path)
        self.source = _snapshot(path)

    def _protected(
        self,
        user: str = "reader-key",
        owner: str = "owner-key",
        *,
        restricted: bool = False,
        algorithm: str = "AES-256",
    ) -> Snapshot:
        path = self.root / "已有保护.pdf"
        permissions = UserAccessPermissions.all().to_dict()
        permissions["extract"] = not restricted
        with closing(PdfWriter(clone_from=self.source.path)) as writer:
            writer.encrypt(
                user,
                owner,
                algorithm=algorithm,
                permissions_flag=UserAccessPermissions.from_dict(permissions),
            )
            writer.write(path)
        return _snapshot(path)

    def _encrypt(self, password: str, report: Report = _report) -> Path:
        return encrypt_pdf(self.source, self.limits, self.output, report, password=password)

    def _decrypt(self, source: Snapshot, password: str, report: Report = _report) -> Path:
        return decrypt_pdf(source, self.limits, self.output, report, password=password)

    def _no_output(self) -> None:
        self.assertEqual(list(self.stage.iterdir()), [])
        self.assertEqual(self.output.count, 0)
        self.assertEqual(self.output.budget, self.limits.output_bytes)
        self.assertEqual(self.source.path.read_bytes(), self.source.data)

    def test_inspection_never_generates_unlocked_content(self) -> None:
        self.assertEqual(
            inspect_security(self.source, self.limits, _report), SecurityInfo(False, 3)
        )
        for user in ("", "reader-key"):
            protected = self._protected(user)
            info = inspect_security(protected, self.limits, _report)
            self.assertEqual(info, SecurityInfo(True, None))
            self.assertNotIn("ContentMarker", repr(info))
        self._no_output()

    def test_aes256_r6_protects_text_metadata_and_embedded_streams(self) -> None:
        self.assertEqual(self._encrypt(self.password), self.encrypted)
        data = self.encrypted.read_bytes()
        self.assertTrue(data.startswith(b"%PDF-2.0"))
        for marker in (b"TitleMarker2026", b"ContentMarker2026", b"AttachmentMarker2026"):
            self.assertIn(marker, self.source.data)
            self.assertNotIn(marker, data)
        self.assertNotIn(self.password.encode(), data)
        with PdfReader(self.encrypted) as reader:
            self.assertTrue(reader.is_encrypted)
            entry = reader.trailer["/Encrypt"]
            assert isinstance(entry, DictionaryObject)
            self.assertEqual((entry["/V"], entry["/R"], entry["/Length"]), (5, 6, 256))
            self.assertEqual(reader.decrypt(""), PasswordType.NOT_DECRYPTED)
            self.assertEqual(reader.decrypt(self.password.strip()), PasswordType.NOT_DECRYPTED)
            self.assertNotEqual(reader.decrypt(self.password), PasswordType.NOT_DECRYPTED)
            self.assertTrue(reader.are_permissions_valid)
            self.assertEqual(reader.attachments["data.bin"], [b"AttachmentMarker2026"])
        for bad in (None, "wrong-password"):
            with (
                self.assertRaises(pdfium.PdfiumError),
                pdfium.PdfDocument(str(self.encrypted), password=bad),
            ):
                self.fail("错误或缺失的密码不应打开文档")
        with pdfium.PdfDocument(str(self.encrypted), password=self.password) as document:
            self.assertEqual(len(document), 3)
        self.assertEqual(self.output.count, 1)
        self.assertEqual(self.output.budget, self.limits.output_bytes - len(data))

    def test_round_trip_keeps_bookmarks_text_crop_rotation_and_attachment(self) -> None:
        protected = _snapshot(self._encrypt(self.password))
        result = self._decrypt(protected, self.password)
        self.assertEqual(result, self.decrypted)
        with PdfReader(result) as reader:
            self.assertFalse(reader.is_encrypted)
            self.assertNotIn("/Encrypt", reader.trailer)
            self.assertEqual(len(reader.outline), 3)
            self.assertEqual([p.rotation for p in reader.pages], [0, 90, 0])
            self.assertEqual(list(reader.pages[2].cropbox), [20, 30, 200, 300])
            self.assertEqual(reader.pages[0].extract_text().strip(), "ContentMarker2026 page 1")
            self.assertEqual(reader.attachments["data.bin"], [b"AttachmentMarker2026"])
            assert reader.metadata is not None
            self.assertEqual(reader.metadata.title, "TitleMarker2026")
        self.assertEqual(self.source.path.read_bytes(), self.source.data)
        self.assertEqual(self.encrypted.read_bytes(), protected.data)
        self.assertEqual(self.output.count, 2)
        self.assertEqual(
            self.output.budget, self.limits.output_bytes - protected.size - result.stat().st_size
        )

    def test_fresh_ids_and_randomized_encryption_without_in_memory_serialization(self) -> None:
        with patch.object(PdfWriter, "_compute_document_identifier", side_effect=AssertionError):
            first = self._encrypt(self.password).read_bytes()
            self.encrypted.rename(self.root / "第一次.pdf")
            second = self._encrypt(self.password).read_bytes()
        self.assertNotEqual(first, second)
        with PdfReader(io.BytesIO(first)) as a, PdfReader(io.BytesIO(second)) as b:
            self.assertNotEqual(a.trailer["/ID"], b.trailer["/ID"])

    def test_password_limits_and_normalization_never_silently_change_input(self) -> None:
        for invalid in (
            "",
            "  ",
            "\x00",
            "a\x00b",
            "x" * 128,
            "文" * 43,
            "\ud800",
            "ＡＢＣ",
            "a\u00adb",
            "\u200b",
        ):
            with self.subTest(length=len(invalid)), self.assertRaises(UserError):
                self._encrypt(invalid)
        self._no_output()
        accepted = "文" * 42 + "!"
        protected = _snapshot(self._encrypt(accepted))
        with self.assertRaisesRegex(UserError, "127"):
            self._decrypt(protected, accepted + "x")
        self.assertTrue(self._decrypt(protected, accepted).is_file())

    def test_wrong_missing_and_unexpected_passwords_leave_no_plaintext(self) -> None:
        protected = self._protected()
        messages: list[str] = []
        for password in ("", "wrong-secret", "owner-key-not-correct"):
            with self.assertRaises(UserError) as error:
                self._decrypt(protected, password, lambda _p, m: messages.append(m))
            if password:
                self.assertNotIn(password, str(error.exception))
                self.assertNotIn(password, str(messages))
        with self.assertRaisesRegex(UserError, "未加密"):
            self._decrypt(self.source, "unused")
        with self.assertRaisesRegex(UserError, "已加密"):
            encrypt_pdf(protected, self.limits, self.output, _report, password="new-secret")
        self._no_output()

    def test_restricted_reader_password_requires_owner_authorization(self) -> None:
        protected = self._protected(restricted=True)
        with self.assertRaisesRegex(UserError, "所有者"):
            self._decrypt(protected, "reader-key")
        self._no_output()
        with PdfReader(self._decrypt(protected, "owner-key")) as reader:
            self.assertFalse(reader.is_encrypted)
            self.assertEqual(len(reader.pages), 3)

    def test_empty_user_password_does_not_bypass_explicit_authentication(self) -> None:
        protected = self._protected("", restricted=True)
        for password in ("", "not-the-key"):
            with self.assertRaises(UserError):
                self._decrypt(protected, password)
        self._no_output()
        self.assertTrue(self._decrypt(protected, "owner-key").is_file())

    def test_unrestricted_reader_can_export_supported_encryption_versions(self) -> None:
        for algorithm in ("AES-256", "AES-256-R5", "AES-128", "RC4-128"):
            with self.subTest(algorithm=algorithm):
                protected = self._protected(algorithm=algorithm)
                result = self._decrypt(protected, "reader-key")
                with PdfReader(result) as reader:
                    self.assertFalse(reader.is_encrypted)
                result.rename(self.root / f"{algorithm}.pdf")

    def test_permission_integrity_failure_is_fatal(self) -> None:
        protected = self._protected()
        with (
            patch.object(PdfReader, "are_permissions_valid", False),
            self.assertRaisesRegex(UserError, "完整性"),
        ):
            self._decrypt(protected, "owner-key")
        self._no_output()

    def test_unavailable_backend_never_downgrades(self) -> None:
        with (
            patch("pagefold.security.crypt_provider", ("local_crypt_fallback", "0")),
            self.assertRaisesRegex(UserError, "AES"),
        ):
            self._encrypt(self.password)
        self._no_output()

    def test_legacy_handlers_and_page_editor_still_reject_encrypted_input(self) -> None:
        protected = self._protected()
        for tool in Tool:
            if tool is Tool.COMPOSE:
                continue
            with self.subTest(tool=tool), self.assertRaisesRegex(UserError, "加密"):
                inspect_source(protected, tool, self.limits, self.limits.pages)
        with self.assertRaisesRegex(UserError, "加密"):
            inspect_pages(protected, self.limits, _report)
        self._no_output()

    def test_interactive_documents_signatures_and_invalid_headers_are_rejected(self) -> None:
        signature = self.root / "签名.pdf"
        with closing(PdfWriter(clone_from=self.source.path)) as writer:
            writer.root_object[NameObject("/Perms")] = DictionaryObject()
            writer.write(signature)
        form = self.root / "表单.pdf"
        canvas = Canvas(str(form))
        canvas.acroForm.textfield(name="field", x=20, y=100)
        canvas.showPage()
        canvas.save()
        for src in (
            _snapshot(signature),
            _snapshot(form),
            replace(self.source, data=b"not PDF"),
            replace(self.source, data=b"%PDF-1.7\nbroken\n"),
        ):
            with self.assertRaises(UserError):
                encrypt_pdf(src, self.limits, self.output, _report, password=self.password)
        self._no_output()

    def test_input_page_and_output_budgets_are_enforced(self) -> None:
        for limits in (Limits(max_bytes=5), Limits(pages=1), Limits(output_bytes=32)):
            with self.assertRaises(UserError):
                encrypt_pdf(self.source, limits, self.output, _report, password=self.password)
        with self.assertRaisesRegex(UserError, "页数"):
            decrypt_pdf(
                self._protected(), Limits(pages=2), self.output, _report, password="owner-key"
            )
        self._no_output()

    def test_cancelled_copy_is_removed_even_after_reopening(self) -> None:
        protected = self._protected()
        for stop in (20, 30, 52, 85, 90, 91, 96):

            def cancel(percent: int, _message: str, threshold: int = stop) -> None:
                if percent >= threshold:
                    raise UserError("已取消")

            with self.subTest(stop=stop), self.assertRaisesRegex(UserError, "取消"):
                self._decrypt(protected, "owner-key", cancel)
            self._no_output()

    def test_large_stream_write_cancel_stops_and_removes_partial_copy(self) -> None:
        large = self.root / "大附件.pdf"
        with closing(PdfWriter(clone_from=self.source.path)) as writer:
            writer.add_attachment("large.bin", bytes(5 * 1024**2))
            writer.write(large)

        def cancel(percent: int, _message: str) -> None:
            if percent == 85 and self.encrypted.exists():
                raise UserError("写入时取消")

        with self.assertRaisesRegex(UserError, "写入时取消"):
            encrypt_pdf(_snapshot(large), self.limits, self.output, cancel, password=self.password)
        self._no_output()

    def test_readback_failure_does_not_publish_or_expose_password(self) -> None:
        with (
            patch(
                "pagefold.security.pdfium.PdfDocument",
                side_effect=pdfium.PdfiumError(self.password),
            ),
            self.assertRaises(UserError) as error,
        ):
            self._encrypt(self.password)
        self.assertNotIn(self.password, str(error.exception))
        self._no_output()

    def test_collision_and_replacement_do_not_delete_another_file(self) -> None:
        self.encrypted.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            self._encrypt(self.password)
        self.assertEqual(self.encrypted.read_bytes(), b"existing")
        self.encrypted.rename(self.root / "已存在.pdf")

        def swap(percent: int, _message: str) -> None:
            if percent == 96:
                self.encrypted.rename(self.root / "已验证.pdf")
                self.encrypted.write_bytes(b"replacement")

        with self.assertRaisesRegex(UserError, "变化"):
            self._encrypt(self.password, swap)
        self.assertEqual(self.encrypted.read_bytes(), b"replacement")
        self.assertEqual(self.output.count, 0)

    def test_file_snapshot_not_original_path_drives_output_and_progress(self) -> None:
        work = self.root / "工作"
        work.mkdir()
        job = Job(Tool.TEXT, [self.source.path], [self.source.digest], self.stage, Options())
        events: list[tuple[int, str]] = []
        with open_sources(
            job, self.limits, work=work, progress=lambda _done, _total: None
        ) as sources:
            self.source.path.write_bytes(b"replaced")
            encrypt_pdf(
                sources[0],
                self.limits,
                self.output,
                lambda p, m: events.append((p, m)),
                password=self.password,
            )
        self.assertEqual(list(work.iterdir()), [])
        self.assertEqual(self.source.path.read_bytes(), b"replaced")
        self.assertEqual([p for p, _ in events], sorted(p for p, _ in events))
        self.assertLess(events[-1][0], 100)
        self.assertNotIn(self.password, str(events))
        with PdfReader(self.encrypted, password=self.password) as reader:
            self.assertEqual(len(reader.pages), 3)


if __name__ == "__main__":
    unittest.main()
