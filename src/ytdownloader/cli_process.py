"""CLI 자식 프로세스를 Windows 작업 객체로 묶어 수명을 관리합니다."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
import subprocess
import time


class ProcessTreeError(RuntimeError):
    """프로세스 트리의 안전한 시작 또는 종료를 확인하지 못한 오류입니다."""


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


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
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


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


def _kernel32():
    """공식 Windows API의 포인터 크기와 인자 형식을 지정합니다."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    definitions = {
        "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": (
            [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL,
        ),
        "QueryInformationJobObject": (
            [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p],
            wintypes.BOOL,
        ),
        "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        "TerminateJobObject": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "CreateToolhelp32Snapshot": ([wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
        "Thread32First": ([wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
        "Thread32Next": ([wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
        "OpenThread": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "ResumeThread": ([wintypes.HANDLE], wintypes.DWORD),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
    }
    for name, (arguments, result) in definitions.items():
        function = getattr(api, name)
        function.argtypes = arguments
        function.restype = result
    return api


class WindowsJob:
    """하위 프로세스의 실행 전 등록과 전체 종료를 보장하는 작업 객체입니다."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise ProcessTreeError("CLI 다운로드는 Windows 10 이상에서 지원합니다.")
        self._api = _kernel32()
        self._handle = self._api.CreateJobObjectW(None, None)
        if not self._handle:
            self._fail("프로세스 작업 객체 생성 실패")
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # 마지막 핸들 종료 시 전체 종료
        if not self._api.SetInformationJobObject(
            self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits),
        ):
            error_code = ctypes.get_last_error()
            self.close()
            raise ProcessTreeError(f"프로세스 작업 객체 설정 실패: Windows 오류 {error_code}")

    @staticmethod
    def _fail(message: str) -> None:
        raise ProcessTreeError(f"{message}: Windows 오류 {ctypes.get_last_error()}")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        """상속되지 않는 전용 핸들을 닫아 잔존 프로세스도 종료합니다."""
        if self._handle:
            if not self._api.CloseHandle(self._handle):
                self._fail("프로세스 작업 객체 핸들 종료 실패")
            self._handle = None

    def assign_and_resume(self, process_id: int) -> None:
        """정지 상태의 프로세스를 작업 객체에 등록한 뒤 실행합니다."""
        process_handle = self._api.OpenProcess(0x0101, False, process_id)
        if not process_handle:
            self._fail("시작할 프로세스 확인 실패")
        try:
            if not self._api.AssignProcessToJobObject(self._handle, process_handle):
                self._fail("프로세스 작업 객체 등록 실패")
        finally:
            self._api.CloseHandle(process_handle)

        snapshot = self._api.CreateToolhelp32Snapshot(0x00000004, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            self._fail("프로세스 스레드 조회 실패")
        thread_ids = []
        try:
            entry = _ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            has_entry = self._api.Thread32First(snapshot, ctypes.byref(entry))
            while has_entry:
                if entry.th32OwnerProcessID == process_id:
                    thread_ids.append(entry.th32ThreadID)
                entry.dwSize = ctypes.sizeof(entry)
                has_entry = self._api.Thread32Next(snapshot, ctypes.byref(entry))
            if ctypes.get_last_error() != 18:  # 모든 스레드 열거 완료
                self._fail("프로세스 스레드 열거 실패")
        finally:
            self._api.CloseHandle(snapshot)
        if len(thread_ids) != 1:
            raise ProcessTreeError("정지 상태 프로세스의 시작 스레드를 확인하지 못했습니다.")
        thread = self._api.OpenThread(0x0002, False, thread_ids[0])
        if not thread:
            self._fail("프로세스 시작 스레드 열기 실패")
        try:
            if self._api.ResumeThread(thread) != 1:
                self._fail("프로세스 시작 스레드 실행 실패")
        finally:
            self._api.CloseHandle(thread)

    def _active_count(self) -> int:
        information = _Accounting()
        if not self._api.QueryInformationJobObject(
            self._handle, 1, ctypes.byref(information), ctypes.sizeof(information), None,
        ):
            self._fail("하위 프로세스 종료 상태 확인 실패")
        return information.ActiveProcesses

    def stop(self, *, timeout: float = 10) -> None:
        """부모의 종료 여부와 무관하게 전체 프로세스 수가 0인지 확인합니다."""
        if not self._active_count():
            return
        if not self._api.TerminateJobObject(self._handle, 1):
            self._fail("하위 프로세스 전체 종료 실패")
        deadline = time.monotonic() + timeout
        while self._active_count():
            if time.monotonic() >= deadline:
                raise ProcessTreeError("하위 프로세스의 종료를 제한 시간 안에 확인하지 못했습니다.")
            time.sleep(0.01)


@contextmanager
def managed_process(arguments: list[str], **options):
    """실행 전 작업 객체에 등록하고 모든 종료 경로에서 자식을 정리합니다."""
    with WindowsJob() as job:
        options["creationflags"] = options.get("creationflags", 0) | 0x00000004  # 정지 상태로 생성
        with subprocess.Popen(arguments, **options) as process:
            try:
                job.assign_and_resume(process.pid)
                yield process
            finally:
                try:
                    job.stop()
                finally:
                    # 등록 전에 오류가 난 정지 상태 프로세스도 종료합니다.
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=10)
