"""Windows 任务登记。父进程持有实例锁，工作进程独占暂存区，确认结果后才撤销登记。"""

import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from .model import LIMIT_RULES, Job, Report, Tool, UserError, local_path
from .preferences import default_preferences_path

TASK_ENV = "PAGEFOLD_TASK_ID"
_MAX_RECORD = 65536
_UNSAFE = "任务目录或文件身份发生变化，已停止操作并保留现场。"
_BAD_RECORD = "任务登记无效或无法解密，请核对任务结果。"


class OutputKind(StrEnum):
    """新版工具的输出类型与旧 Tool 中文协议分开维护。"""

    PAGES = "页面管理"
    ENCRYPT = "PDF 加密"
    DECRYPT = "PDF 解密"
    IDENTITY = "证件 A4 拼版"
    COMPRESS = "压缩副本"
    REDACT = "脱敏副本"
    READER = "阅读批注"
    SIGNATURE = "手写签名"
    OCR = "文字识别"
    SCAN = "增强扫描"
    PRINT = "打印拼版"
    OFFICE = "办公转换"
    DIFF = "比对报告"
    PIPELINE = "批处理结果"


@dataclass(frozen=True, slots=True)
class PageExportRegistration:
    """只登记已验证请求的指纹，保护页序、裁剪坐标和资源限额。"""

    destination: Path
    fingerprint: str

    def __post_init__(self) -> None:
        if not isinstance(self.fingerprint, str) or not re.fullmatch(
            "[a-f0-9]{64}", self.fingerprint
        ):
            raise UserError("页面导出请求指纹无效。")
        local_path(str(self.destination))

    @property
    def tool(self) -> OutputKind:
        return OutputKind.PAGES


@dataclass(frozen=True, slots=True)
class PasswordRegistration:
    """指纹覆盖公开参数和随机化后的密文。登记不包含可还原的密码或密文本身。"""

    destination: Path
    tool: OutputKind
    fingerprint: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.tool, OutputKind)
            or self.tool not in (OutputKind.ENCRYPT, OutputKind.DECRYPT)
            or not isinstance(self.destination, Path)
            or not isinstance(self.fingerprint, str)
            or not re.fullmatch("[a-f0-9]{64}", self.fingerprint)
        ):
            raise UserError("密码任务登记信息无效。")
        local_path(str(self.destination))


OFFLINE_KINDS = (
    OutputKind.IDENTITY,
    OutputKind.COMPRESS,
    OutputKind.REDACT,
    OutputKind.READER,
    OutputKind.SIGNATURE,
    OutputKind.OCR,
    OutputKind.SCAN,
    OutputKind.PRINT,
    OutputKind.OFFICE,
    OutputKind.DIFF,
    OutputKind.PIPELINE,
)


@dataclass(frozen=True, slots=True)
class OfflineRegistration:
    destination: Path
    tool: OutputKind
    fingerprint: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.tool, OutputKind)
            or self.tool not in OFFLINE_KINDS
            or not isinstance(self.destination, Path)
            or not isinstance(self.fingerprint, str)
            or not re.fullmatch("[a-f0-9]{64}", self.fingerprint)
        ):
            raise UserError("本机任务登记无效。")
        local_path(str(self.destination))


type Registration = Job | PageExportRegistration | PasswordRegistration | OfflineRegistration


_NAMES: dict[Tool | OutputKind, str] = {
    Tool.MERGE: r"合并文档\.pdf",
    Tool.SPLIT: r"[0-9]{4}_第[0-9]{1,4}(-[0-9]{1,4})?页\.pdf",
    Tool.TEXT: r"提取文字\.txt",
    Tool.STAMP: r"水印文档\.pdf",
    Tool.UNSTAMP: r"去水印文档\.pdf",
    Tool.RENDER: r"[0-9]{4}_第[0-9]{1,4}页\.(png|jpg)",
    Tool.COMPOSE: r"图片合集\.pdf",
    OutputKind.PAGES: r"页面管理\.pdf",
    OutputKind.ENCRYPT: r"加密文档\.pdf",
    OutputKind.DECRYPT: r"解密文档\.pdf",
    **{kind: re.escape(kind.value + ".pdf") for kind in OFFLINE_KINDS},
    OutputKind.OCR: r"文字识别\.(pdf|json)",
    OutputKind.OFFICE: r"办公转换\.(pdf|md|docx|xlsx|pptx)",
    OutputKind.PIPELINE: r"([0-9]{4}_流水线|中间步骤[1-4])\.pdf",
}


class CommitStatus(StrEnum):
    NOT_PUBLISHED = "未发布"
    PUBLISHED = "已发布"
    UNCONFIRMED = "结果待核对"


@dataclass(frozen=True, slots=True)
class Recovery:
    status: CommitStatus
    directory: Path | None = None
    count: int = 0


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _protect(data: bytes, *, decrypt: bool = False, entropy: bytes = b"") -> bytes:
    """仅使用当前 Windows 用户的 DPAPI，禁止交互弹窗和明文降级。"""
    if sys.platform != "win32":
        raise UserError("当前系统不支持受保护的任务登记。")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    transform = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(buffer))
    extra = ctypes.create_string_buffer(entropy)
    context = _Blob(len(entropy), ctypes.addressof(extra))
    result = _Blob()
    try:
        # 旧登记的可选熵仍传 NULL，保证已有记录可以跨版本恢复。
        if not transform(
            ctypes.byref(source),
            None,
            ctypes.byref(context) if entropy else None,
            None,
            None,
            1,
            ctypes.byref(result),
        ):
            if entropy:
                raise UserError("无法验证或保护本次 PDF 密码，请重新输入。")
            raise UserError(_BAD_RECORD if decrypt else "无法保护任务登记，已停止写入。")
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(ctypes.addressof(buffer), 0, ctypes.sizeof(buffer))
        if result.data:
            ctypes.memset(result.data, 0, result.size)
            free(result.data)


def _password_context(task_id: str, binding: bytes) -> bytes:
    if (
        not isinstance(task_id, str)
        or not re.fullmatch("[a-f0-9]{32}", task_id)
        or not isinstance(binding, bytes)
        or len(binding) != 32
    ):
        raise UserError("密码任务标识无效。")
    return b"PageFold/v2/pdf-password\x00" + bytes.fromhex(task_id) + binding


def protect_password(password: str, *, task_id: str, binding: bytes) -> bytes:
    """入队前调用。公开绑定仅隔离用途，密码保护由当前用户的 DPAPI 提供。"""
    if not isinstance(password, str) or not 1 <= len(password) <= 127 or "\x00" in password:
        raise UserError("请输入有效的 PDF 密码。")
    try:
        raw = password.encode("utf-8")
    except UnicodeError:
        raise UserError("PDF 密码包含无效字符。") from None
    if len(raw) > 127:
        raise UserError("PDF 密码的 UTF-8 长度不能超过 127 字节。")
    return _protect(raw, entropy=_password_context(task_id, binding))


def _identity(info: os.stat_result) -> str:
    if (
        not info.st_ino
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise UserError(_UNSAFE)
    return f"{info.st_dev}:{info.st_ino}"


def _directory(path: Path) -> str:
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise UserError(_UNSAFE)
        identity = _identity(info)
    return identity


def _regular(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UserError(_UNSAFE)
    return f"{_identity(info)}:{info.st_size}:{info.st_mtime_ns}"


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _private_directory(path: Path) -> None:
    if not _present(path):
        if path == path.parent:
            raise UserError(_UNSAFE)
        _private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    _directory(path)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, default=str, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _Record:
    task_id: str
    parent: str
    parent_id: str
    tool: Tool | OutputKind
    stamp: str
    request_hash: str
    work_id: str = ""
    stage_id: str = ""
    count: int = 0
    manifest: str = ""

    @property
    def stage(self) -> Path:
        return Path(self.parent) / f".pagefold-{self.task_id}.tmp"

    @property
    def final(self) -> Path:
        return Path(self.parent) / f"{self.tool.value}_{self.stamp}_{self.task_id[:12]}"

    def check_parent(self) -> None:
        if _directory(local_path(self.parent)) != self.parent_id:
            raise UserError(_UNSAFE)

    @classmethod
    def decode(cls, data: bytes, task_id: str) -> "_Record":
        try:
            raw = json.loads(data)
            if not isinstance(raw, dict):
                raise ValueError
            kind = raw["tool"]
            raw["tool"] = OutputKind(kind) if kind in OutputKind else Tool(kind)
            record = cls(**raw)
            if (
                raw.keys() != asdict(record).keys()
                or record.task_id != task_id
                or not re.fullmatch(r"[0-9]{8}_[0-9]{6}", record.stamp)
                or not re.fullmatch(r"[a-f0-9]{64}", record.request_hash)
                or not re.fullmatch(r"[0-9]+:[0-9]+", record.parent_id)
                or any(
                    not re.fullmatch(r"([0-9]+:[0-9]+)?", key)
                    for key in (record.work_id, record.stage_id)
                )
                or (record.stage_id and not record.work_id)
                or type(record.count) is not int
                or not 0 <= record.count <= LIMIT_RULES["max_pages"].maximum
                or not re.fullmatch(r"[a-f0-9]{64}" if record.count else "", record.manifest)
                or (record.count and not record.stage_id)
            ):
                raise ValueError
            local_path(record.parent)
            return record
        except (KeyError, ValueError, TypeError, RecursionError) as exc:
            raise UserError(_BAD_RECORD) from exc


def _inventory(folder: Path, tool: Tool | OutputKind) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in folder.iterdir():
        if len(files) >= LIMIT_RULES["max_pages"].maximum or not re.fullmatch(
            _NAMES[tool], path.name
        ):
            raise UserError(_UNSAFE)
        files[path.name] = _regular(path)
    return files


def _status(record: _Record) -> Recovery:
    if not record.count:
        return Recovery(CommitStatus.NOT_PUBLISHED)
    if _present(record.stage):
        if _directory(record.stage) == record.stage_id and not _present(record.final):
            return Recovery(CommitStatus.NOT_PUBLISHED)
    elif _present(record.final) and _directory(record.final) == record.stage_id:
        files = _inventory(record.final, record.tool)
        if len(files) == record.count and _digest(files) == record.manifest:
            return Recovery(CommitStatus.PUBLISHED, record.final, record.count)
    return Recovery(CommitStatus.UNCONFIRMED)


class TaskStorage:
    """登记只包含派生路径所需的信息。父进程可用同一任务 ID 重新打开登记。"""

    def __init__(self, task_id: str | None = None, *, root: Path | None = None) -> None:
        key = uuid4().hex if task_id is None else task_id
        if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
            raise UserError("任务编号无效。")
        self.task_id = key
        self.root = local_path(str(root or default_preferences_path().parent / "tasks"))
        self.record = self.root / f"{key}.task"
        self.work = self.root / f"{key}.work"

    @classmethod
    def from_environment(cls) -> "TaskStorage | None":
        key = os.environ.get(TASK_ENV)
        return None if key is None else cls(key)

    @contextmanager
    def _lock(self, suffix: str) -> Iterator[None]:
        if sys.platform != "win32":
            raise UserError("当前系统不支持受保护的任务登记。")
        _directory(self.root)
        try:
            fd = os.open(
                self.record.with_suffix(suffix),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_TEMPORARY,
                0o600,
            )
        except (FileExistsError, PermissionError) as exc:
            raise UserError("任务正由其他进程使用或无法取得任务锁。") from exc
        try:
            yield
        finally:
            os.close(fd)

    @contextmanager
    def lease(self) -> Iterator[None]:
        """父进程从登记前持有至回执处理完毕，系统在进程退出时释放。"""
        _private_directory(self.root)
        with self._lock(".owner"):
            yield

    def _save(self, record: _Record, *, initial: bool = False) -> None:
        data = _protect(json.dumps(asdict(record), ensure_ascii=False).encode())
        if len(data) > _MAX_RECORD:
            raise UserError("任务登记过大。")
        _directory(self.root)
        pending = self.record.with_suffix(".new")
        stream = pending.open("xb")
        try:
            with stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if initial:
                # Windows rename 拒绝覆盖。只有更新自己已登记的记录才使用 replace。
                pending.rename(self.record)
            else:
                _regular(self.record)
                pending.replace(self.record)
        finally:
            pending.unlink(missing_ok=True)

    def _load(self) -> _Record:
        _directory(self.root)
        _regular(self.record)
        with self.record.open("rb") as stream:
            data = stream.read(_MAX_RECORD + 1)
        if not 0 < len(data) <= _MAX_RECORD:
            raise UserError(_BAD_RECORD)
        record = _Record.decode(_protect(data, decrypt=True), self.task_id)
        record.check_parent()
        return record

    def register(self, job: Registration) -> Path:
        """仅登记写任务。源文件名、摘要列表和选项不写入登记。"""
        if job.destination is None:
            raise UserError("预检任务无需登记结果目录。")
        parent = local_path(str(job.destination))
        record = _Record(
            self.task_id,
            str(parent),
            _directory(parent),
            job.tool,
            datetime.now().strftime("%Y%m%d_%H%M%S"),
            _digest(asdict(job)),
        )
        local_path(str(record.final))
        _private_directory(self.root)
        with self._lock(".active"):
            if any(_present(p) for p in (self.record, self.work, record.stage, record.final)):
                raise UserError("任务目录已存在，禁止重复登记。")
            self._save(record, initial=True)
        return record.final

    def _create(self, record: _Record, folder: Path) -> _Record:
        folder.mkdir(mode=0o700)
        identity = _directory(folder)
        updated = (
            replace(record, work_id=identity)
            if folder == self.work
            else replace(record, stage_id=identity)
        )
        try:
            self._save(updated)
        except (OSError, UserError):
            # 目录身份尚未落盘，只有创建它的进程能确认并移除这个空目录。
            if _directory(folder) == identity:
                folder.rmdir()
            raise
        return updated

    @contextmanager
    def staging(self, job: Registration) -> Iterator[tuple[Path, Path]]:
        """工作进程独占写入。先落盘路径，再逐个登记新建目录的卷和文件编号。"""
        with self._lock(".active"):
            record = self._load()
            if (
                record.work_id
                or record.tool != job.tool
                or _digest(asdict(job)) != record.request_hash
            ):
                raise UserError("任务与登记不符或已执行，禁止重复写入。")
            if any(_present(p) for p in (self.work, record.stage, record.final)):
                raise UserError("任务目录冲突，已停止写入。")
            try:
                record = self._create(record, self.work)
                record = self._create(record, record.stage)
                yield record.stage, record.final
            finally:
                self._cleanup()

    def open_password(self, protected: bytes, *, binding: bytes) -> str:
        """在工作进程已取得暂存区之后调用，任务编号来自父进程环境。"""
        try:
            return _protect(
                protected, decrypt=True, entropy=_password_context(self.task_id, binding)
            ).decode("utf-8")
        except UnicodeError:
            raise UserError("PDF 密码数据无效，请重新输入。") from None

    def commit(self, count: int, report: Report) -> None:
        """写前记录不等于完成。只有原暂存目录移动至登记的最终路径才算发布。"""
        record = self._load()
        if record.count or not count or _directory(record.stage) != record.stage_id:
            raise UserError("暂存结果无效。")
        files = _inventory(record.stage, record.tool)
        if record.tool == OutputKind.PIPELINE and set(files) != {
            f"{n:04d}_流水线.pdf" for n in range(1, count + 1)
        }:
            raise UserError("流水线尚有未完成步骤。")
        if len(files) != count or _present(record.final):
            raise UserError("结果文件数量异常或目标目录冲突。")
        prepared = replace(record, count=count, manifest=_digest(files))
        self._save(prepared)
        report(97, "正在核对结果文件")
        prepared.check_parent()
        if (
            _directory(prepared.stage) != prepared.stage_id
            or _present(prepared.final)
            or _inventory(prepared.stage, prepared.tool) != files
        ):
            raise UserError(_UNSAFE)
        report(98, "正在保存结果")
        prepared.check_parent()
        if _directory(prepared.stage) != prepared.stage_id:
            raise UserError(_UNSAFE)
        prepared.stage.rename(prepared.final)

    def reconcile(self) -> Recovery:
        """丢失回执时只读核对。无法证明提交状态时禁止自动重跑。"""
        try:
            return _status(self._load())
        except (OSError, UserError):
            return Recovery(CommitStatus.UNCONFIRMED)

    def _cleanup_once(self) -> None:
        record = self._load()
        if _present(record.stage):
            if _directory(record.stage) != record.stage_id:
                raise UserError(_UNSAFE)
            files = _inventory(record.stage, record.tool)
            if record.count:
                if _digest(files) != record.manifest or _present(record.final):
                    raise UserError(_UNSAFE)
                # 先记录撤销，再回收暂存区，避免下次启动时将已取消误判为丢失结果。
                self._save(replace(record, count=0, manifest=""))
            for name, identity in files.items():
                path = record.stage / name
                if _regular(path) != identity:
                    raise UserError(_UNSAFE)
                path.unlink()
            record.stage.rmdir()
        if _present(self.work):
            if _directory(self.work) != record.work_id or any(self.work.iterdir()):
                raise UserError(_UNSAFE)
            self.work.rmdir()

    def _cleanup(self) -> None:
        for delay in (0.02, 0.06, 0.0):
            try:
                self._cleanup_once()
                return
            except OSError as exc:
                if not delay:
                    raise UserError("临时文件清理失败，已保留任务登记供稍后重试。") from exc
                time.sleep(delay)

    def cleanup(self, *, acknowledge: bool = False) -> Recovery:
        """父进程确认工作进程退出后调用。绝不删除最终目录，也不撤销未决登记。"""
        with self._lock(".active"):
            self._cleanup()
            result = self.reconcile()
            if acknowledge and result.status != CommitStatus.UNCONFIRMED:
                self.record.unlink()
            return result
