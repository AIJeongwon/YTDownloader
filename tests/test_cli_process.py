from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ytdownloader.cli_process import ProcessTreeError, WindowsJob, managed_process


_CHILD_PROGRAM = """
import subprocess
import sys
import time
child = subprocess.Popen(
    [sys.executable, '-c', 'import time; time.sleep(60)'],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    creationflags=subprocess.CREATE_NO_WINDOW,
)
print(child.pid, flush=True)
if sys.argv[1] != 'exit':
    time.sleep(60)
"""


@unittest.skipUnless(os.name == "nt", "Windows 작업 객체 검사")
class CliProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    @contextmanager
    def observe(self, process_id):
        # 검사 실패 시에도 이 테스트가 생성한 프로세스만 정리합니다.
        handle = self.kernel.OpenProcess(0x00100000 | 0x0001, False, process_id)
        self.assertTrue(handle)
        try:
            yield handle
        finally:
            if self.kernel.WaitForSingleObject(handle, 0) == 258:
                self.kernel.TerminateProcess(handle, 1)
                self.kernel.WaitForSingleObject(handle, 5000)
            self.kernel.CloseHandle(handle)

    def start(self, mode="sleep"):
        return managed_process(
            [sys.executable, "-u", "-c", _CHILD_PROGRAM, mode],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def test_cancel_terminates_real_parent_and_child(self) -> None:
        with ExitStack() as observation:
            with self.assertRaises(KeyboardInterrupt):
                with self.start() as process:
                    child_id = int(process.stdout.readline())
                    child = observation.enter_context(self.observe(child_id))
                    raise KeyboardInterrupt
            self.assertIsNotNone(process.returncode)
            self.assertEqual(self.kernel.WaitForSingleObject(child, 5000), 0)

    def test_context_exit_terminates_child_even_after_parent_exits(self) -> None:
        with ExitStack() as observation:
            with self.start("exit") as process:
                child_id = int(process.stdout.readline())
                child = observation.enter_context(self.observe(child_id))
                process.wait(timeout=10)
                self.assertEqual(process.returncode, 0)
            self.assertEqual(self.kernel.WaitForSingleObject(child, 5000), 0)

    def test_timeout_terminates_real_process_tree(self) -> None:
        with ExitStack() as observation:
            with self.assertRaises(subprocess.TimeoutExpired):
                with self.start() as process:
                    child_id = int(process.stdout.readline())
                    child = observation.enter_context(self.observe(child_id))
                    process.communicate(timeout=0.05)
            self.assertEqual(self.kernel.WaitForSingleObject(child, 5000), 0)

    def test_job_close_still_kills_children_when_explicit_stop_fails(self) -> None:
        with ExitStack() as observation:
            with patch.object(WindowsJob, "stop", side_effect=ProcessTreeError("종료 확인 실패")):
                with self.assertRaises(ProcessTreeError):
                    with self.start() as process:
                        child_id = int(process.stdout.readline())
                        child = observation.enter_context(self.observe(child_id))
            self.assertEqual(self.kernel.WaitForSingleObject(child, 5000), 0)

    def test_registration_failure_never_executes_unmanaged_child_code(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "실행됨"
            program = "from pathlib import Path; import sys; Path(sys.argv[1]).touch()"
            with patch.object(WindowsJob, "assign_and_resume", side_effect=ProcessTreeError("등록 실패")):
                with self.assertRaises(ProcessTreeError):
                    with managed_process([sys.executable, "-c", program, str(marker)]) as process:
                        self.fail("등록 실패 시 실행을 계속할 수 없습니다.")
            self.assertFalse(marker.exists())

    def test_parent_crash_closes_job_and_terminates_child(self) -> None:
        program = """
import subprocess
import sys
import time
from ytdownloader.cli_process import managed_process
with managed_process([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as process:
    print(process.pid, flush=True)
    time.sleep(60)
"""
        wrapper = subprocess.Popen(
            [sys.executable, "-u", "-c", program], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            child_id = int(wrapper.stdout.readline())
            with self.observe(child_id) as child:
                wrapper.kill()
                wrapper.wait(timeout=10)
                self.assertEqual(self.kernel.WaitForSingleObject(child, 5000), 0)
        finally:
            if wrapper.poll() is None:
                wrapper.kill()
            wrapper.communicate(timeout=10)
            wrapper.stdout.close()
            wrapper.stderr.close()


if __name__ == "__main__":
    unittest.main()
