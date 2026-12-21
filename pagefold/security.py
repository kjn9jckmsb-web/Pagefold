"""本机工作进程的 PDF 密码处理器。只在受控暂存区写副本，发布由任务登记层负责。"""

import io
import os
import secrets
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pypdfium2 as pdfium
from pypdf import PasswordType, PdfReader, PdfWriter
from pypdf._crypt_providers import crypt_provider
from pypdf._encryption import _saslprep
from pypdf.errors import DependencyError, PyPdfError
from pypdf.generic import ArrayObject, ByteStringObject, DictionaryObject

from .model import Limits, Report, UserError
from .page_export import _OutputFile
from .source_streams import FileSnapshot
from .sources import InputSnapshot, Output, Snapshot

ENCRYPTED_NAME = "加密文档.pdf"
DECRYPTED_NAME = "解密文档.pdf"
_ALGORITHM = "AES-256"


@dataclass(frozen=True, slots=True)
class SecurityInfo:
    """加密文档在密码验证前不读取页面树，也不生成缩略图。"""

    encrypted: bool
    pages: int | None


class _CopyWriter(PdfWriter):
    def generate_file_identifiers(self) -> None:
        # pypdf 6.21.4 默认会先将整份未加密文档序列化进 BytesIO 计算 ID。
        # 这是全新副本，使用新文件的同一对随机标识，避免这次额外的明文复制。
        identifier = ByteStringObject(secrets.token_bytes(16))
        self._ID = ArrayObject((identifier, identifier))


def _check_password(password: str, *, creating: bool) -> None:
    if not isinstance(password, str) or not password or (creating and not password.strip()):
        raise UserError("请输入 PDF 密码。")
    if len(password) > 127 or "\x00" in password:
        raise UserError("密码过长或含有无效字符。")
    try:
        encoded = password.encode("utf-8")
    except UnicodeError:
        raise UserError("密码含有无效字符。") from None
    if len(encoded) > 127:
        raise UserError("PDF 密码的 UTF-8 长度不能超过 127 字节。")
    if creating:
        # 两个阅读器对全角字符和可忽略字符的规范化可能不同。拒绝无提示改写和截断。
        try:
            normalized = _saslprep(password)
        except (ValueError, IndexError):
            raise UserError("密码包含 PDF 不支持的字符，请更换密码。") from None
        if normalized != password:
            raise UserError("密码包含会被自动转换的字符，请使用普通字符后重试。")


@contextmanager
def _pdf_errors() -> Iterator[None]:
    """隔离第三方库的错误详情。取消与磁盘错误保留已有的任务边界处理。"""
    try:
        yield
    except (DependencyError, NotImplementedError):
        raise UserError("缺少所需的加密组件，或该 PDF 使用了不支持的加密方式。") from None
    except (
        PyPdfError,
        pdfium.PdfiumError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
    ):
        raise UserError("无法核对 PDF 结构或密码保护信息，请检查文件。") from None


@contextmanager
def _reader(source: InputSnapshot, limits: Limits) -> Iterator[PdfReader]:
    if not isinstance(source, (Snapshot, FileSnapshot)) or not 0 < source.size <= limits.max_bytes:
        raise UserError("源文件为空或超过输入上限。")
    with source.open() as stream:
        if b"%PDF-" not in stream.read(1024):
            raise UserError("源文件缺少 PDF 文件头。")
        stream.seek(0)
        with PdfReader(stream, strict=True) as reader:
            yield reader


def _static_pages(reader: PdfReader, limits: Limits, report: Report) -> int:
    total = len(reader.pages)
    if not 1 <= total <= limits.pages:
        raise UserError("PDF 为空或页数超过上限。")
    root = reader.root_object
    if "/AcroForm" in root:
        form = root["/AcroForm"]
        if not isinstance(form, DictionaryObject) or form.get("/Fields") or "/XFA" in form:
            raise UserError("为保护签名及表单，无法重写此文档。")
    if "/Perms" in root or "/DSS" in root:
        raise UserError("为保护签名及表单，无法重写此文档。")
    for index, page in enumerate(reader.pages):
        report(30 + 20 * index // total, f"正在核对第 {index + 1} / {total} 页")
        for annotation in page.annotations or []:
            obj = annotation.get_object()
            if (
                not isinstance(obj, DictionaryObject)
                or obj.get("/Subtype") == "/Widget"
                or obj.get("/FT") == "/Sig"
            ):
                raise UserError("文档包含交互控件、签名或无效批注，请使用普通静态 PDF。")
    return total


def inspect_security(source: InputSnapshot, limits: Limits, report: Report) -> SecurityInfo:
    """专用只读预检。受保护的输入必须在执行解密时重新验证密码和可重写性。"""
    report(20, "正在检查 PDF 保护状态")
    with _pdf_errors(), _reader(source, limits) as reader:
        encrypted = reader.is_encrypted
        count = None if encrypted else _static_pages(reader, limits, report)
    report(95, "已检查 PDF 保护状态")
    return SecurityInfo(encrypted, count)


def _unlock(reader: PdfReader, password: str) -> None:
    if not reader.is_encrypted:
        raise UserError("此文件未加密，无需解密。")
    encryption = reader.trailer["/Encrypt"]
    if not isinstance(encryption, DictionaryObject) or encryption.get("/Filter") != "/Standard":
        raise UserError("只支持使用标准 PDF 密码保护的文件。")
    revision = encryption.get("/R")
    if revision not in (2, 3, 4, 5, 6):
        raise UserError("不支持此 PDF 的加密版本。")
    if revision in (2, 3, 4):
        # 旧格式会只比较前 32 字节。避免把带额外后缀的输入误报为正确密码。
        try:
            legacy = password.encode("latin-1")
        except UnicodeEncodeError:
            legacy = password.encode("utf-8")
        if len(legacy) > 32:
            raise UserError("此旧版 PDF 的密码不能超过 32 字节。")
    else:
        normalized = _saslprep(password)
        if not normalized or len(normalized.encode("utf-8")) > 127:
            raise UserError("规范化后的 PDF 密码为空或超过 127 字节。")

    # 即便文件可用空密码打开，也必须核对本次实际输入，不能沿用读取器的解锁状态。
    role = reader.decrypt(password)
    if role == PasswordType.NOT_DECRYPTED:
        raise UserError("PDF 密码不正确。")
    if reader.are_permissions_valid is not True:
        raise UserError("PDF 权限完整性校验失败，已停止处理。")
    permissions = reader.user_access_permissions
    if role != PasswordType.OWNER_PASSWORD and (
        role != PasswordType.USER_PASSWORD
        or permissions is None
        or not all(permissions.to_dict().values())
    ):
        raise UserError("此密码只能受限访问文档，请使用所有者密码。")


def _verify(target: Path, password: str | None, count: int, report: Report) -> None:
    report(90, "正在重新打开副本")
    with target.open("rb") as stream, PdfReader(stream, strict=True) as reader:
        if password is None:
            if reader.is_encrypted:
                raise UserError("解密副本仍有密码保护。")
        else:
            if not reader.is_encrypted or reader.decrypt(b"") != PasswordType.NOT_DECRYPTED:
                raise UserError("副本未正确启用打开密码。")
            _unlock(reader, password)
            entry = reader.trailer["/Encrypt"]
            if not isinstance(entry, DictionaryObject) or (
                entry.get("/V"),
                entry.get("/R"),
                entry.get("/Length"),
                entry.get("/StmF"),
                entry.get("/StrF"),
            ) != (5, 6, 256, "/StdCF", "/StdCF"):
                raise UserError("副本加密参数与 AES-256 不符。")
            filters = entry["/CF"]
            if (
                not isinstance(filters, DictionaryObject)
                or not isinstance(cipher := filters["/StdCF"], DictionaryObject)
                or cipher.get("/CFM") != "/AESV3"
            ):
                raise UserError("副本未使用预期的 AES 加密过滤器。")
        if len(reader.pages) != count:
            raise UserError("副本页数校验失败。")
    # 独立阅读器复核打开密码、页面树和逐页加载，所有句柄在任务提交之前释放。
    report(91, "正在验证副本可读性")
    with pdfium.PdfDocument(str(target), password=password) as document:
        if len(document) != count:
            raise UserError("副本页数与原件不一致。")
        for index in range(count):
            report(91 + 5 * index // count, f"正在验证第 {index + 1} / {count} 页")
            with closing(document[index]) as page:
                if not all(0 < side < float("inf") for side in page.get_size()):
                    raise UserError("副本包含无法读取的页面。")


def _copy(
    source: InputSnapshot,
    limits: Limits,
    output: Output,
    report: Report,
    *,
    password: str,
    encrypt: bool,
) -> Path:
    _check_password(password, creating=encrypt)
    if crypt_provider[0] != "cryptography":
        raise UserError("AES 加密组件不可用，已停止处理。")
    budget = min(output.budget, limits.output_bytes)
    if budget <= 0:
        raise UserError("没有可用的输出空间。")
    target = output.folder / (ENCRYPTED_NAME if encrypt else DECRYPTED_NAME)
    created: os.stat_result | None = None
    verified = False
    try:
        report(20, "正在检查源文档")
        with _pdf_errors(), _reader(source, limits) as reader:
            if encrypt:
                if reader.is_encrypted:
                    raise UserError("源文件已加密，请先解密后再设置新密码。")
            else:
                report(25, "正在核对密码与访问权限")
                _unlock(reader, password)
            count = _static_pages(reader, limits, report)
            report(52, "正在复制文档结构")
            with closing(_CopyWriter(clone_from=reader, strict=True)) as writer:
                if encrypt:
                    report(72, "正在应用 AES-256 密码保护")
                    writer.pdf_header = "%PDF-2.0"
                    writer.encrypt(password, algorithm=_ALGORITHM)
                report(85, "正在写入 PDF 副本")
                # 复用页面导出的独占、限额、分块可取消写入流，不额外落盘中间文件。
                with _OutputFile(target, budget, report) as raw:
                    created = os.fstat(raw.fileno())
                    with io.BufferedWriter(raw) as stream:
                        writer.write(stream)
        sealed = target.lstat()
        if (
            not os.path.samestat(created, sealed)
            or sealed.st_nlink != 1
            or not 0 < sealed.st_size <= budget
        ):
            raise UserError("暂存副本大小或文件身份异常。")
        with _pdf_errors():
            _verify(target, password if encrypt else None, count, report)
        report(96, "副本已核验")
        current = target.lstat()
        if (
            not os.path.samestat(sealed, current)
            or current.st_nlink != 1
            or current.st_size != sealed.st_size
            or current.st_mtime_ns != sealed.st_mtime_ns
        ):
            raise UserError("验证期间副本发生变化。")
        output.budget -= current.st_size
        output.count += 1
        verified = True
        return target
    finally:
        if created is not None and not verified:
            try:
                remaining = target.lstat()
            except FileNotFoundError:
                remaining = None
            if remaining is not None and os.path.samestat(created, remaining):
                target.unlink()


def encrypt_pdf(
    source: InputSnapshot, limits: Limits, output: Output, report: Report, *, password: str
) -> Path:
    """只写 AES-256 R6 副本。密码不进入选项、任务描述、返回值或文件名。"""
    return _copy(source, limits, output, report, password=password, encrypt=True)


def decrypt_pdf(
    source: InputSnapshot, limits: Limits, output: Output, report: Report, *, password: str
) -> Path:
    """凭本次提供的有效密码导出无密码副本。"""
    return _copy(source, limits, output, report, password=password, encrypt=False)
