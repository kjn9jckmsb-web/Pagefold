"""源文件只打开一次，执行阶段仅向处理器提供经核对的只读快照。"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Buffer, Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import BinaryIO
from uuid import uuid4

from .model import MAX_FILES, Job, Limits, UserError, local_path

CHUNK_BYTES = 4 * 1024**2
type ByteProgress = Callable[[int, int], None]


@dataclass(frozen=True, slots=True)
class DiskBudget:
    """仅计算当前任务的输入快照。输出文件仍受 Output 的独立限额约束。"""

    max_bytes: int = 512 * 1024**2
    reserve_bytes: int = 64 * 1024**2

    def __post_init__(self) -> None:
        if (
            type(self.max_bytes) is not int
            or self.max_bytes <= 0
            or type(self.reserve_bytes) is not int
            or self.reserve_bytes < 0
        ):
            raise UserError("临时磁盘预算无效。")

    def check(self, work: Path, written: int, total: int) -> None:
        if not 0 <= written <= total <= self.max_bytes:
            raise UserError("源文件快照总大小超过临时磁盘预算。")
        try:
            free = shutil.disk_usage(work).free
        except OSError as exc:
            raise UserError("无法核对临时磁盘空间，已停止创建快照。") from exc
        if free < total - written + self.reserve_bytes:
            raise UserError("临时磁盘可用空间不足，请释放空间后重试。")


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _check_work(work: Path) -> os.stat_result:
    local_path(str(work))
    for folder in (*reversed(work.parents), work):
        info = folder.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise UserError("任务工作目录无效，禁止使用目录链接。")
    return info


@dataclass(frozen=True, slots=True)
class SourceEntry:
    path: Path
    info: os.stat_result
    offset: int
    expected: str | None

    def verify(self, current: os.stat_result) -> None:
        if (
            not stat.S_ISREG(current.st_mode)
            or _is_link(current)
            or not os.path.samestat(self.info, current)
            or self.info.st_size != current.st_size
            or self.info.st_mtime_ns != current.st_mtime_ns
        ):
            raise UserError(f"{self.path.name} 在读取期间发生变化，请重新添加。")

    @contextmanager
    def open(self) -> Iterator[io.FileIO]:
        with self.path.open("rb", buffering=0) as stream:
            self.verify(os.fstat(stream.fileno()))
            yield stream
            self.verify(os.fstat(stream.fileno()))
            self.verify(self.path.lstat())


def plan_sources(job: Job, limits: Limits) -> Sequence[SourceEntry]:
    """复制请求清单并按实际文件大小做整批预算，避免前几份写完才发现越限。"""
    paths, hashes = tuple(job.paths), tuple(job.digests)
    if not 1 <= len(paths) <= MAX_FILES or len(set(paths)) != len(paths):
        raise UserError("源文件数量无效或包含重复文件。")
    if len(hashes) != (len(paths) if job.destination is not None else 0) or any(
        not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest) for digest in hashes
    ):
        raise UserError("源文件摘要无效，请重新添加文件。")
    entries = []
    size = 0
    for index, path in enumerate(paths):
        local_path(str(path))
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or _is_link(info):
            raise UserError(f"请选择普通文件，无法处理 {path.name}。")
        if info.st_size <= 0:
            raise UserError(f"{path.name} 为空，请重新选择文件。")
        if info.st_size > limits.max_bytes - size:
            raise UserError(f"输入总大小超过 {limits.max_bytes // 1024**2} MB。")
        entries.append(SourceEntry(path, info, size, hashes[index] if hashes else None))
        size += info.st_size
    return tuple(entries)


def transfer(
    entry: SourceEntry,
    source: io.FileIO,
    target: BinaryIO | None,
    total: int,
    progress: ByteProgress | None,
    check_space: Callable[[int], None] | None = None,
) -> str:
    """进度以整批字节数表示。回调可在任意块前后抛出取消异常。"""
    expected_size = entry.info.st_size
    block = bytearray(min(expected_size, CHUNK_BYTES))
    digest = hashlib.sha256()
    copied = 0
    while copied < expected_size:
        if progress is not None:
            progress(entry.offset + copied, total)
        view = memoryview(block)[: expected_size - copied]
        count = source.readinto(view)
        if count is None or count <= 0:
            raise UserError(f"{entry.path.name} 在读取期间发生变化，请重新添加。")
        chunk = view[:count]
        digest.update(chunk)
        if target is not None:
            if check_space is not None:
                check_space(entry.offset + copied)
            if target.write(chunk) != count:
                raise UserError("写入源文件快照不完整，已停止处理。")
        copied += count
        if progress is not None:
            progress(entry.offset + copied, total)
    if source.read(1) != b"":
        raise UserError(f"{entry.path.name} 在读取期间发生变化，请重新添加。")
    actual = digest.hexdigest()
    if entry.expected is not None and entry.expected != actual:
        raise UserError(f"{entry.path.name} 添加后发生变化，请移除并重新添加。")
    return actual


def _exclusive_temp(name: str, _flags: int) -> int:
    """拒绝其他句柄改写或替换快照。进程被强制结束时也由 Windows 删除文件。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    read_write = 0x80000000 | 0x40000000
    create_new = 1
    delete_on_close = 0x04000000
    handle = create(name, read_write, 0, None, create_new, delete_on_close, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_NOINHERIT | os.O_BINARY | os.O_RDWR)
    except OSError:
        if not kernel.CloseHandle(wintypes.HANDLE(handle)):
            raise ctypes.WinError(ctypes.get_last_error()) from None
        raise
    return fd


if sys.platform == "win32":

    def _temporary(work: Path) -> io.FileIO:
        path = work / f"{uuid4().hex}.snapshot"
        return open(path, "x+b", buffering=0, opener=_exclusive_temp)
else:

    def _temporary(work: Path) -> io.FileIO:
        return tempfile.TemporaryFile(dir=work, buffering=0)


class _Cursor(io.RawIOBase):
    """共享同一个底层文件，给每个解析器独立的逻辑位置，不交出可写句柄。"""

    def __init__(self, stream: io.FileIO, lock: Lock) -> None:
        super().__init__()
        self._stream = stream
        self._lock = lock
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        with self._lock:
            if whence == os.SEEK_CUR:
                offset += self._position
                whence = os.SEEK_SET
            self._position = self._stream.seek(offset, whence)
            return self._position

    def readinto(self, buffer: Buffer) -> int:
        with self._lock:
            self._stream.seek(self._position)
            count = self._stream.readinto(buffer)
            if count is None:
                raise OSError("读取快照失败。")
            self._position += count
            return count


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    path: Path
    size: int
    digest: str
    _stream: io.FileIO = field(repr=False)
    _stack: ExitStack = field(repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def open(self) -> io.BufferedReader[_Cursor]:
        """返回从头开始的只读流，调用方可提前关闭，任务结束时统一兜底。"""
        if self._stream.closed:
            raise ValueError("文件快照已关闭。")
        return self._stack.enter_context(io.BufferedReader(_Cursor(self._stream, self._lock)))


@contextmanager
def open_sources(
    job: Job,
    limits: Limits,
    *,
    work: Path | None = None,
    progress: ByteProgress,
    disk: DiskBudget = DiskBudget(),
) -> Iterator[list[FileSnapshot]]:
    """预检保留源句柄并在退出时复核。写任务在 staging 内使用 TaskStorage.work。"""
    entries = plan_sources(job, limits)
    total = sum(entry.info.st_size for entry in entries)
    if job.destination is not None:
        if work is None or work == job.destination:
            raise UserError("写任务需要独立的私有工作目录。")
        identity = _check_work(work)
        disk.check(work, 0, total)
    elif work is not None:
        raise UserError("预检任务无需写入快照目录。")

    def check_space(written: int) -> None:
        if work is None or not os.path.samestat(identity, _check_work(work)):
            raise UserError("任务工作目录发生变化，已停止创建快照。")
        disk.check(work, written, total)

    with ExitStack() as stack:
        snapshots: list[FileSnapshot] = []
        for entry in entries:
            if work is None:
                stream = stack.enter_context(entry.open())
                digest = transfer(entry, stream, None, total, progress)
                entry.verify(os.fstat(stream.fileno()))
            else:
                check_space(entry.offset)
                try:
                    stream = stack.enter_context(_temporary(work))
                    with entry.open() as source:
                        digest = transfer(entry, source, stream, total, progress, check_space)
                except OSError as exc:
                    if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
                        raise UserError("临时磁盘已满，无法完成源文件快照。") from exc
                    raise
                if stream.tell() != entry.info.st_size:
                    raise UserError("源文件快照大小不符，已停止处理。")
            snapshots.append(FileSnapshot(entry.path, entry.info.st_size, digest, stream, stack))
        yield snapshots
