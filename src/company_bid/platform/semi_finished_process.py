"""Run one SDK process tree under the platform lease."""

from __future__ import annotations

from errno import EINVAL
import os
import select
import signal
import subprocess
import sys
import time
from threading import Thread
from uuid import uuid4

from ..provider import ProviderFailure


_JOB_ENV = "COMPANY_BID_LOCAL_JOB_NAME"


class _WindowsJob:
    """Fence descendants, including SDK workers and the MCP server, with the root."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                        ("process_limit", wintypes.DWORD), ("affinity", ctypes.c_size_t),
                        ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", ctypes.c_uint64 * 6),
                        ("memory", ctypes.c_size_t * 4)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        native = ctypes.WinDLL("ntdll")
        self._resume = native.NtResumeProcess
        self._resume.argtypes = [wintypes.HANDLE]
        self._resume.restype = ctypes.c_long
        self._kernel = kernel
        self.name = "Local\\CompanyBid-" + uuid4().hex
        self._handle = kernel.CreateJobObjectW(None, self.name)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def attach(self, proc):
        if not self._kernel.AssignProcessToJobObject(self._handle, int(proc._handle)):
            import ctypes

            raise ctypes.WinError(ctypes.get_last_error())

    def resume(self, proc):
        if self._resume(int(proc._handle)) != 0:
            raise OSError("The owned Windows process could not resume.")

    def close(self):
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


def _windows_watchdog(descriptor, job_name):
    """Check the liveness pipe without acquiring a lasting Job handle."""
    import ctypes
    from ctypes import wintypes
    from msvcrt import get_osfhandle

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenJobObjectW.restype = wintypes.HANDLE
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.PeekNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                     wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]

    def open_job():
        return kernel.OpenJobObjectW(0x0008, False, job_name)  # JOB_OBJECT_TERMINATE

    handle = open_job()
    if not handle:
        raise OSError("Cannot verify independent Windows Job watchdog access.")
    kernel.CloseHandle(handle)
    pipe = get_osfhandle(descriptor)

    def watch():
        expires = time.monotonic() + 5
        present = wintypes.DWORD()
        while time.monotonic() < expires:
            if not kernel.PeekNamedPipe(pipe, None, 0, None, ctypes.byref(present), None):
                break
            if present.value:
                if not os.read(descriptor, min(present.value, 8192)):
                    break
                expires = time.monotonic() + 5
            time.sleep(0.10)
        handle = open_job()
        if handle:
            kernel.TerminateJobObject(handle, 1)
            kernel.CloseHandle(handle)
        os._exit(1)

    return watch


def wait_for_parent():
    """Require the parent's gate and stop the isolated tree on missing pulses."""
    descriptor = sys.stdin.fileno()
    if os.read(descriptor, 1) != b"1":
        return False
    if os.name == "nt":
        watch = _windows_watchdog(descriptor, os.environ.pop(_JOB_ENV))
    else:
        def watch():
            while select.select([descriptor], [], [], 5)[0] and os.read(descriptor, 8192):
                pass
            os.killpg(0, signal.SIGKILL)

    Thread(target=watch, name="semi-finished-parent-liveness", daemon=True).start()
    return True


def _closed_stdin_pipe(error, windows):
    # The Windows C runtime can report a closed pipe as EINVAL instead of EPIPE.
    return isinstance(error, BrokenPipeError) or (windows and error.errno == EINVAL)


def run_process(command, *, cwd, env, stdout_path, stderr_path, guard, deadline, gated=False):
    """Launch a child, admit it only after fencing, and wait with bounded cleanup."""
    guard()
    if time.monotonic() >= deadline:
        raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")
    windows = os.name == "nt"
    job = _WindowsJob() if windows else None
    process = None
    gate_sent = False
    try:
        # CREATE_SUSPENDED stops even the Windows virtual-environment
        # launcher from spawning real Python before the root joins the Job.
        options = {"creationflags": subprocess.CREATE_NO_WINDOW | 0x00000004} if windows else {"start_new_session": True}
        child_env = {**env, _JOB_ENV: job.name} if gated and job else env
        with stdout_path.open("xb") as stdout, stderr_path.open("xb") as stderr:
            process = subprocess.Popen(command, cwd=cwd, env=child_env, stdout=stdout, stderr=stderr,
                                       stdin=subprocess.PIPE if gated else subprocess.DEVNULL, bufsize=0, **options)
            if job:
                job.attach(process)
                job.resume(process)
            if gated:
                guard()
                process.stdin.write(b"1")
                process.stdin.flush()
                gate_sent = True
            send_pulses = gate_sent
            while True:
                guard()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProviderFailure("SEMI_FINISHED_TIME_LIMIT")
                try:
                    return process.wait(timeout=min(0.20, remaining))
                except subprocess.TimeoutExpired:
                    if send_pulses:
                        try:
                            process.stdin.write(b"1")
                            process.stdin.flush()
                        except OSError as exc:
                            if not _closed_stdin_pipe(exc, windows):
                                raise
                            send_pulses = False
    finally:
        if job:
            job.close()
        elif process is not None:
            # The process can already have exited while a child still owns
            # the session. Address the group rather than the parent process.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process is not None and process.poll() is None:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                raise ProviderFailure("SEMI_FINISHED_PROCESS_STOP_FAILED") from None
        if process is not None and process.stdin is not None:
            try:
                process.stdin.close()
            except OSError as exc:
                if not gate_sent or not _closed_stdin_pipe(exc, windows):
                    raise
