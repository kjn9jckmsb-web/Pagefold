"""Windows 工作进程树的提交内存限额与生命周期管理，不依赖 Qt。"""

import ctypes
import re
import sys
from ctypes import wintypes
from dataclasses import dataclass
from weakref import finalize

from .model import UserError

MEMORY_VARIABLE = "PAGEFOLD_JOB_MEMORY_MB"
_JOB_MEMORY = 0x00000200
_KILL_ON_CLOSE = 0x00002000
_BASIC_ACCOUNTING = 1
_PROCESS_IDS = 3
_SYNCHRONIZE = 0x00100000
_ERROR_INVALID_PARAMETER = 87
_WAIT_TIMEOUT = 258
_EXTENDED_LIMITS = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


@dataclass(frozen=True, slots=True)
class ProcessBudget:
    """独立于文件大小和磁盘输出的进程树预算。部署值按 MiB 计。"""

    memory_mb: int = 1024

    def __post_init__(self) -> None:
        if type(self.memory_mb) is not int or not 128 <= self.memory_mb <= 8192:
            raise UserError(f"{MEMORY_VARIABLE} 必须为 128 至 8192 的整数。")

    @property
    def memory_bytes(self) -> int:
        return self.memory_mb * 1024**2

    @classmethod
    def parse(cls, raw: str | None) -> "ProcessBudget":
        if raw is None:
            return cls()
        if not isinstance(raw, str) or not re.fullmatch("[0-9]{3,4}", raw):
            raise UserError(f"{MEMORY_VARIABLE} 必须为 128 至 8192 的整数。")
        return cls(int(raw))


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Members(ctypes.Structure):
    # 固定查询缓冲上限。异常大进程树仍会被整体终止，但不宣告已核对完成。
    _fields_ = [
        ("NumberOfAssignedProcesses", wintypes.DWORD),
        ("NumberOfProcessIdsInList", wintypes.DWORD),
        ("ProcessIdList", ctypes.c_size_t * 1024),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


if sys.platform == "win32":
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    # Win64 的 HANDLE 是指针宽度，不能使用 ctypes 默认的 32 位返回类型。
    _kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel.OpenProcess.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.CloseHandle.restype = wintypes.BOOL
    _kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel.WaitForSingleObject.restype = wintypes.DWORD
    _kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel.TerminateJobObject.restype = wintypes.BOOL
    _info_args = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _kernel.SetInformationJobObject.argtypes = _info_args
    _kernel.SetInformationJobObject.restype = wintypes.BOOL
    _kernel.QueryInformationJobObject.argtypes = [*_info_args, ctypes.POINTER(wintypes.DWORD)]
    _kernel.QueryInformationJobObject.restype = wintypes.BOOL


def _check(result: object) -> None:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())


def _release(handle: int) -> None:
    _check(_kernel.CloseHandle(handle))


def _close_job(handle: int, members: list[int]) -> None:
    # 先关闭 Job，确保清理观察句柄时即使报错，内核也已经收到终止请求。
    failed = not _kernel.CloseHandle(handle)
    error = ctypes.get_last_error() if failed else 0
    while members:
        if not _kernel.CloseHandle(members.pop()):
            error = ctypes.get_last_error()
    if error:
        raise ctypes.WinError(error)


class ProcessJob:
    """一个任务独占一个匿名 Job。父进程退出时，系统关闭最后的句柄并终止成员。"""

    def __init__(self, budget: ProcessBudget) -> None:
        if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise UserError("此版本的进程内存保护需要 64 位 Windows。")
        handle = _kernel.CreateJobObjectW(None, None)
        _check(handle)
        self._handle = int(handle)
        self._members: list[int] = []
        self._release = finalize(self, _close_job, self._handle, self._members)
        self._terminating = False
        self._observed_total: int | None = None
        self._assigned = False
        self.budget = budget
        try:
            self._configure()
        except (OSError, UserError):
            self.close()
            raise

    def _configure(self) -> None:
        flags = _JOB_MEMORY | _KILL_ON_CLOSE
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = flags
        limits.JobMemoryLimit = self.budget.memory_bytes
        _check(
            _kernel.SetInformationJobObject(
                self._handle, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
            )
        )
        actual = self._limits()
        if (
            actual.BasicLimitInformation.LimitFlags & flags != flags
            or actual.JobMemoryLimit != self.budget.memory_bytes
        ):
            raise UserError("系统未应用预定的进程树限额。")

    @property
    def _open_handle(self) -> int:
        if not self._release.alive:
            raise RuntimeError("进程树句柄已关闭。")
        return self._handle

    def _query(self, category: int, output: ctypes.Structure) -> None:
        _check(
            _kernel.QueryInformationJobObject(
                self._open_handle, category, ctypes.byref(output), ctypes.sizeof(output), None
            )
        )

    def _limits(self) -> _ExtendedLimits:
        limits = _ExtendedLimits()
        self._query(_EXTENDED_LIMITS, limits)
        return limits

    @property
    def peak_bytes(self) -> int:
        return int(self._limits().PeakJobMemoryUsed)

    def _accounting(self) -> _Accounting:
        accounting = _Accounting()
        self._query(_BASIC_ACCOUNTING, accounting)
        return accounting

    @property
    def active_processes(self) -> int:
        return int(self._accounting().ActiveProcesses)

    def assign(self, pid: int) -> None:
        """在可信 worker 等待首条请求时绑定。该任务此后派生的进程继承 Job。"""
        if self._assigned or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            raise UserError("工作进程编号无效或进程已绑定。")
        handle = self._open_handle
        process = _kernel.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        _check(process)
        try:
            _check(_kernel.AssignProcessToJobObject(handle, process))
            self._assigned = True
        finally:
            _release(process)

    def _observe_members(self) -> None:
        total = int(self._accounting().TotalProcesses)
        members = _Members()
        self._query(_PROCESS_IDS, members)
        if members.NumberOfProcessIdsInList != members.NumberOfAssignedProcesses:
            raise OSError("进程树成员列表不完整。")
        for pid in members.ProcessIdList[: members.NumberOfProcessIdsInList]:
            handle = _kernel.OpenProcess(_SYNCHRONIZE, False, pid)
            if not handle and ctypes.get_last_error() == _ERROR_INVALID_PARAMETER:
                # 枚举和打开之间进程可能已消失。只用句柄等待，绝不按 PID 终止。
                continue
            _check(handle)
            self._members.append(int(handle))
        self._observed_total = total

    def terminate(self) -> None:
        handle = self._open_handle
        if self._terminating:
            return
        try:
            self._observe_members()
        finally:
            _check(_kernel.TerminateJobObject(handle, 1))
            self._terminating = True

    @property
    def drained(self) -> bool:
        """活跃计数可能先于文件句柄清理归零，还需等待各进程对象收到退出信号。"""
        if self._observed_total is None:
            return False
        accounting = self._accounting()
        # 枚举期间新生的成员可能没有观察句柄，此时不能凭活跃计数批准文件回收。
        if accounting.ActiveProcesses or accounting.TotalProcesses != self._observed_total:
            return False
        for handle in self._members:
            status = _kernel.WaitForSingleObject(handle, 0)
            if status == _WAIT_TIMEOUT:
                return False
            if status != 0:
                raise ctypes.WinError(ctypes.get_last_error())
        return True

    def close(self) -> None:
        self._release()
