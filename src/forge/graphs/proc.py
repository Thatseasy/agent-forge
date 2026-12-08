"""Cross-platform managed subprocess execution (Win32 Job Object / POSIX pgid) & port blocks."""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

if sys.platform == "win32":
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class ManagedProcessResult(BaseModel):
    """Structured outcome of `run_managed_process`."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    duration_s: float = 0.0
    killed_tree: bool = False


def allocate_node_port_block(
    node_idx: int,
    *,
    base: int = 14000,
    stride: int = 10,
) -> dict[str, str]:
    """Allocate a disjoint `[FORGE_PORT_BASE, FORGE_PORT_END]` range for a parallel node."""
    if node_idx < 0:
        raise ValueError(f"node_idx must be >= 0, got {node_idx}")
    if stride < 1:
        raise ValueError(f"stride must be >= 1, got {stride}")
    if base < 1024:
        raise ValueError(f"base port must be >= 1024, got {base}")
    start = base + node_idx * stride
    end = start + stride - 1
    if end > 65535:
        raise ValueError(f"Allocated port range {start}..{end} exceeds 65535")
    return {
        "FORGE_PORT_BASE": str(start),
        "FORGE_PORT_END": str(end),
    }


if sys.platform == "win32":

    def _create_win32_kill_on_close_job() -> Any:
        """Create a Win32 Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`."""
        windll = getattr(ctypes, "windll", None)
        if windll is None:
            return None
        kernel32 = windll.kernel32
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return job

else:

    def _create_win32_kill_on_close_job() -> Any:
        """No-op stub on non-Windows platforms."""
        return None


def _terminate_win32_tree(proc: subprocess.Popen[bytes], job_handle: Any, assigned: bool) -> None:
    windll = getattr(ctypes, "windll", None)
    if assigned and job_handle and windll is not None:
        windll.kernel32.TerminateJobObject(job_handle, 1)
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        proc.kill()


def run_managed_process(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
    input_bytes: bytes | None = None,
) -> ManagedProcessResult:
    """Run a subprocess with deadlock-free pipe I/O, `PYTHONUTF8=1`, and tree termination."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    merged_env["PYTHONUTF8"] = "1"

    t0 = time.perf_counter()
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": merged_env,
        "stdin": subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if sys.platform != "win32":
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[bytes] = subprocess.Popen(list(cmd), **popen_kwargs)
    job_handle: Any = None
    job_assigned = False

    if sys.platform == "win32":
        job_handle = _create_win32_kill_on_close_job()
        if job_handle:
            windll = getattr(ctypes, "windll", None)
            proc_handle = getattr(proc, "_handle", None)
            if windll is not None and proc_handle is not None:
                job_assigned = bool(
                    windll.kernel32.AssignProcessToJobObject(job_handle, int(proc_handle))
                )

    timed_out = False
    killed_tree = False
    stdout_bytes = b""
    stderr_bytes = b""
    try:
        stdout_bytes, stderr_bytes = proc.communicate(input=input_bytes, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        killed_tree = True
        if sys.platform == "win32":
            _terminate_win32_tree(proc, job_handle, job_assigned)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
        try:
            rem_out, rem_err = proc.communicate(timeout=5)
            stdout_bytes = (exc.stdout or b"") + (rem_out or b"")
            stderr_bytes = (exc.stderr or b"") + (rem_err or b"")
        except subprocess.TimeoutExpired:
            stdout_bytes = exc.stdout or b""
            stderr_bytes = exc.stderr or b""
    finally:
        if sys.platform == "win32" and job_handle:
            windll = getattr(ctypes, "windll", None)
            if windll is not None:
                windll.kernel32.CloseHandle(job_handle)

    duration = round(time.perf_counter() - t0, 4)
    return ManagedProcessResult(
        returncode=-1 if timed_out else int(proc.returncode or 0),
        stdout=stdout_bytes.decode("utf-8", errors="replace"),
        stderr=stderr_bytes.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        duration_s=duration,
        killed_tree=killed_tree,
    )
