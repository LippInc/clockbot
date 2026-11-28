"""One process group (POSIX) or job object (Windows) per command, so a kill reaches grandchildren too.

`Group.terminate()` asks politely (SIGTERM to the group; CTRL_BREAK to the new process group on Windows),
`Group.kill()` is final (SIGKILL to the group; TerminateJobObject), `Group.alive()` says whether any member
is still running. Starting a command is `spawn(argv, env)`: no shell, no stdin, the working folder `work_dir()`, stdout and
stderr on one pipe.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys

WINDOWS = sys.platform == "win32"


def work_dir() -> str:
    """`/`, or the system drive root on Windows: a command never starts inside a folder of the app."""
    return (os.environ.get("SystemDrive") or "C:") + "\\" if WINDOWS else "/"


if WINDOWS:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _nt = ctypes.WinDLL("ntdll")
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                               ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _nt.NtResumeProcess.argtypes = [wintypes.HANDLE]

    CREATE_SUSPENDED = 0x00000004
    _KILL_ON_CLOSE = 0x00002000

    class _Basic(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("c", ctypes.c_int64), ("d", ctypes.c_int64),
                    ("e", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("g", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class _BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _ExtLimit(ctypes.Structure):
        _fields_ = [("Basic", _BasicLimit), ("Io", _IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]


class Group:
    def __init__(self, proc: subprocess.Popen, job=None):
        self.proc = proc
        self._job = job

    def terminate(self) -> None:
        try:
            if WINDOWS:
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(self.proc.pid, signal.SIGTERM)
        except (OSError, ValueError):
            pass  # already gone, or no console to signal: kill() follows

    def kill(self) -> None:
        try:
            if WINDOWS:
                if self._job is not None:
                    _k32.TerminateJobObject(self._job, 1)
                self.proc.kill()
            else:
                os.killpg(self.proc.pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass

    def alive(self) -> bool:
        if WINDOWS:
            if self._job is None:
                return self.proc.poll() is None
            info = _Basic()
            ok = _k32.QueryInformationJobObject(self._job, 1, ctypes.byref(info), ctypes.sizeof(info), None)
            return bool(ok) and info.ActiveProcesses > 0
        self.proc.poll()  # reap the leader so a finished one is not counted
        try:
            os.killpg(self.proc.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def close(self) -> None:
        """Release the job object; on Windows its KILL_ON_JOB_CLOSE flag ends anything still in it."""
        if WINDOWS and self._job is not None:
            _k32.CloseHandle(self._job)
            self._job = None


def spawn(argv: list[str], env: dict[str, str]) -> Group:
    """Start argv without a shell, in its own group, with exactly `env`. Raises OSError if it cannot start."""
    kw: dict = dict(args=argv, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, env=env, cwd=work_dir(), close_fds=True)
    if not WINDOWS:
        proc = subprocess.Popen(start_new_session=True, **kw)
        return Group(proc)
    proc = subprocess.Popen(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED, **kw)
    job = _k32.CreateJobObjectW(None, None)
    handle = None
    try:
        if not job:
            raise OSError("could not create a job object for the command")
        limits = _ExtLimit()
        limits.Basic.LimitFlags = _KILL_ON_CLOSE
        if not _k32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise OSError("could not set the job object's limits")
        handle = _k32.OpenProcess(0x0100 | 0x0001 | 0x0800, False, proc.pid)  # SET_QUOTA | TERMINATE | SUSPEND_RESUME
        if not handle or not _k32.AssignProcessToJobObject(job, handle):
            raise OSError("could not put the command in its job object")
        if _nt.NtResumeProcess(handle) != 0:
            raise OSError("could not start the suspended command")
    except BaseException:
        proc.kill()
        proc.wait()
        proc.stdout.close()
        if job:
            _k32.CloseHandle(job)
        raise
    finally:
        if handle:
            _k32.CloseHandle(handle)
    return Group(proc, job)
