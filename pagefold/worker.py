"""工作进程入口。只接收一个任务，后续的管道消息用于取消。"""

import json
import logging
import math
import os
import sys
import threading
import traceback
from typing import BinaryIO, Never

from .model import MAX_REQUEST, Job, Limits, UserError
from .requests_v2 import DEFAULT_ROUTER, VERSION, Capabilities, RequestV2

_MAX_RESPONSE = 8 * 1024**2


def _pipe(incoming: bool) -> BinaryIO:
    stream = sys.stdin if incoming else sys.stdout
    if stream is not None:
        return stream.buffer
    # Windows 无控制台的 EXE 有时没有 Python 标准流，QProcess 仍提供继承的管道句柄。
    import ctypes
    import msvcrt
    from ctypes import wintypes

    handle = ctypes.WinDLL("kernel32", use_last_error=True).GetStdHandle
    handle.argtypes = [wintypes.DWORD]
    handle.restype = wintypes.HANDLE
    flags = os.O_BINARY | (os.O_RDONLY if incoming else os.O_WRONLY)
    descriptor = msvcrt.open_osfhandle(handle(-10 if incoming else -11), flags)
    return os.fdopen(descriptor, "rb" if incoming else "wb")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise UserError("任务包含重复字段。")
        result[key] = value
    return result


def _invalid_number(_text: str) -> Never:
    raise UserError("任务包含无效数值。")


def _finite_number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        _invalid_number(text)
    return value


def _decode(data: bytearray) -> dict[str, object]:
    try:
        raw = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_fields,
            parse_constant=_invalid_number,
            parse_float=_finite_number,
        )
    except (ValueError, RecursionError) as exc:
        raise UserError("任务不是有效的 UTF-8 JSON。") from exc
    if not isinstance(raw, dict):
        raise UserError("任务必须为 JSON 对象。")
    return raw


def _request(pipe: BinaryIO, cancelled: threading.Event) -> dict[str, object]:
    # 用户可能在进程启动前就按下取消。避免 readline 预读并丢失同一批到达的控制字节。
    data = bytearray()
    while len(data) < MAX_REQUEST:
        chunk = os.read(pipe.fileno(), min(8192, MAX_REQUEST - len(data)))
        if not chunk:
            break
        line, newline, tail = chunk.partition(b"\n")
        data.extend(line)
        if newline:
            if tail:
                cancelled.set()
            return _decode(data)
    raise UserError("任务过大或传输不完整。")


def _watch(descriptor: int, cancelled: threading.Event) -> None:
    try:
        os.read(descriptor, 1)
    except OSError:
        logging.warning("任务管道中断，正在取消。")
    finally:
        cancelled.set()
        os.close(descriptor)


def _encode(data: dict[str, object], *, versioned: bool) -> bytes:
    if versioned:
        data = {**data, "version": VERSION}
    try:
        encoded = (json.dumps(data, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise UserError("任务回执无法编码。") from exc
    if versioned and len(encoded) > _MAX_RESPONSE:
        raise UserError("任务回执过大，请减少本次处理的内容。")
    return encoded


def main() -> int:
    pipe_in = _pipe(True)
    pipe_out = _pipe(False)
    cancelled = threading.Event()
    versioned = False

    def emit(data: dict[str, object]) -> None:
        pipe_out.write(_encode(data, versioned=versioned))
        pipe_out.flush()

    previous = -1

    def report(percent: int, message: str) -> None:
        nonlocal previous
        if cancelled.is_set():
            raise UserError("任务已取消。")
        if versioned and (
            type(percent) is not int
            or not previous <= percent < 100
            or not isinstance(message, str)
        ):
            raise UserError("新版工具返回的进度无效。")
        if previous != percent:
            previous = percent
            emit({"type": "progress", "percent": percent, "message": message})

    try:
        raw = _request(pipe_in, cancelled)
        # 只按版本字段分流。新版校验失败时绝不重试旧协议。
        task: Job | RequestV2 | Capabilities
        if "version" in raw:
            versioned = type(raw["version"]) is int and raw["version"] == VERSION
            task = DEFAULT_ROUTER.parse(raw, Limits.from_env())
        else:
            task = Job.parse(raw)
        if isinstance(task, Capabilities):
            if cancelled.is_set():
                raise UserError("任务已取消。")
            result = task.response()
        else:
            descriptor = os.dup(pipe_in.fileno())
            try:
                threading.Thread(target=_watch, args=(descriptor, cancelled), daemon=True).start()
            except (RuntimeError, MemoryError, OSError):
                os.close(descriptor)
                raise
            report(1, "正在加载处理工具")
            if isinstance(task, Job):
                from .engine import execute

                result = execute(task, Limits.from_env(), report)
            else:
                result = task.execute(report)
    except UserError as exc:
        result = {"type": "error", "message": str(exc)}
    except PermissionError:
        result = {"type": "error", "message": "没有读写权限或文件正被占用，请检查文件和输出目录。"}
    except FileNotFoundError:
        result = {"type": "error", "message": "未找到文件或目录，请重新选择。"}
    except OSError as exc:
        result = {
            "type": "error",
            "message": f"文件读写失败（{exc.errno}），请检查文件格式和磁盘空间。",
        }
    except (MemoryError, RecursionError):
        result = {"type": "error", "message": "文件过大或结构过于复杂，请缩小任务范围。"}
    except Exception as exc:
        # 原生解析器和第三方库的异常只在进程边界收敛，避免向界面暴露文件内容。
        if not versioned and sys.stderr is not None:
            traceback.print_exc()
        result = {
            "type": "error",
            "message": f"处理失败（{type(exc).__name__}），请检查文件是否损坏或格式不受支持。",
        }
    try:
        emit(result)
    except UserError as exc:
        emit({"type": "error", "message": str(exc)})
    return 0
