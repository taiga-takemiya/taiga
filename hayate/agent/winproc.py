"""Child processes on Windows: no console windows, and none left behind.

The app runs without a console (``pythonw`` / GUI launcher). A console program started
from such a process gets a brand-new visible console window unless it is created with
``CREATE_NO_WINDOW``. The Agent SDK starts ``claude.exe`` through ``anyio.open_process``
without that flag, so we add it there.

The same hook puts every Claude Code process into one Job Object that ends its processes
when its last handle closes (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``). Only Hayate holds that
handle, and Windows closes it when Hayate ends, however it ends: Claude Code (and whatever it
started) does not go on running after a crash. Hayate itself is not in the job.

Everything is a no-op on other platforms.
"""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
from typing import Any

log = logging.getLogger("hayate.winproc")

_PATCHED_ATTR = "_hayate_no_window"

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9  # the information class of SetInformationJobObject
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel32() -> Any:
    """kernel32 with the signatures the job needs (a library object of our own: no clash with other users)."""
    api = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    handle = ctypes.c_void_p
    api.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    api.CreateJobObjectW.restype = handle
    api.SetInformationJobObject.argtypes = [handle, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    api.SetInformationJobObject.restype = ctypes.c_int
    api.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    api.OpenProcess.restype = handle
    api.AssignProcessToJobObject.argtypes = [handle, handle]
    api.AssignProcessToJobObject.restype = ctypes.c_int
    api.CloseHandle.argtypes = [handle]
    api.CloseHandle.restype = ctypes.c_int
    return api


class KillOnCloseJob:
    """A Job Object whose processes end when its handle closes (by ``close()``, or as Hayate ends)."""

    def __init__(self, api: Any, handle: int):
        self._api = api
        self._handle: int | None = handle

    @classmethod
    def create(cls, api: Any = None) -> KillOnCloseJob | None:
        """A new job; None off Windows, or when Windows refuses one (then nothing is contained)."""
        if api is None:
            if sys.platform != "win32":
                return None
            api = _kernel32()
        handle = api.CreateJobObjectW(None, None)  # no name, and a handle no child inherits
        if not handle:
            log.warning("no job object for Claude Code (error %s)", ctypes.get_last_error() if sys.platform == "win32" else "")
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)):
            log.warning("the job object for Claude Code takes no limit (error %s)", ctypes.get_last_error() if sys.platform == "win32" else "")
            api.CloseHandle(handle)
            return None
        return cls(api, handle)

    def assign(self, pid: int) -> bool:
        """Put the process ``pid`` into the job; the processes it starts from then on go in with it."""
        if self._handle is None:
            return False
        process = self._api.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if not process:
            return False
        try:
            return bool(self._api.AssignProcessToJobObject(self._handle, process))
        finally:
            self._api.CloseHandle(process)

    def close(self) -> None:
        """Close the handle: every process still in the job ends."""
        handle, self._handle = self._handle, None
        if handle is not None:
            self._api.CloseHandle(handle)


_job: KillOnCloseJob | None = None  # kept open as long as Hayate runs
_job_failed = False  # Windows refused one: not asked again for every session


def _contain(pid: int) -> None:
    """Put a Claude Code process into the job (created at the first one). Never raises."""
    global _job, _job_failed
    try:
        if _job is None and not _job_failed:
            _job = KillOnCloseJob.create()
            _job_failed = _job is None
        if _job is not None and not _job.assign(pid):
            log.warning("Claude Code (pid %s) is not in the job object: it may outlive Hayate after a crash", pid)
    except Exception as e:  # the session must start whatever happens here
        log.warning("job object failed: %s", type(e).__name__)


def no_window_kwargs() -> dict[str, Any]:
    """Extra ``subprocess`` keyword arguments that suppress the console window."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def hide_child_consoles() -> bool:
    """Make every process the Agent SDK spawns start without a console window, in the job.

    Returns True when the patch is (already) in place. Call before the first connect.
    """
    if sys.platform != "win32":
        return False
    import anyio

    original = anyio.open_process
    if getattr(original, _PATCHED_ATTR, False):
        return True

    async def open_process(*args: Any, **kwargs: Any) -> Any:
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | subprocess.CREATE_NO_WINDOW
        process = await original(*args, **kwargs)
        pid = getattr(process, "pid", None)
        if pid:
            _contain(pid)
        return process

    setattr(open_process, _PATCHED_ATTR, True)
    anyio.open_process = open_process  # the SDK calls it through the module attribute
    return True


def console_patch_active() -> bool:
    """For the self-test: is the SDK going to start claude.exe hidden?"""
    if sys.platform != "win32":
        return True
    import anyio

    return bool(getattr(anyio.open_process, _PATCHED_ATTR, False))
