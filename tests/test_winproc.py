"""Claude Code ends with Hayate: the Windows Job Object (pure tests with a stand-in, one real one on Windows)."""

import asyncio
import ctypes
import os
import subprocess
import sys

import anyio
import pytest

from hayate.agent import winproc


class FakeKernel32:
    """Stands in for the kernel32 calls the job uses, and records them."""

    def __init__(self, *, create=0x50, open_process=0x70, assign=1, set_info=1):
        self.calls = []
        self.limit_flags = None
        self._create, self._open, self._assign, self._set_info = create, open_process, assign, set_info

    def CreateJobObjectW(self, attributes, name):
        self.calls.append(("CreateJobObjectW", attributes, name))
        return self._create

    def SetInformationJobObject(self, job, info_class, info, size):
        self.calls.append(("SetInformationJobObject", job, info_class, size))
        self.limit_flags = info._obj.BasicLimitInformation.LimitFlags
        return self._set_info

    def OpenProcess(self, access, inherit, pid):
        self.calls.append(("OpenProcess", access, inherit, pid))
        return self._open

    def AssignProcessToJobObject(self, job, process):
        self.calls.append(("AssignProcessToJobObject", job, process))
        return self._assign

    def CloseHandle(self, handle):
        self.calls.append(("CloseHandle", handle))
        return 1


def test_the_processes_of_the_job_end_when_it_closes():
    api = FakeKernel32()
    job = winproc.KillOnCloseJob.create(api)
    assert job is not None
    assert len(api.calls) == 2  # created and limited, and kept open: closing it would end what it holds
    assert api.calls[0] == ("CreateJobObjectW", None, None)  # unnamed, and its handle is not inherited
    assert api.calls[1] == ("SetInformationJobObject", 0x50, 9, ctypes.sizeof(winproc.JOBOBJECT_EXTENDED_LIMIT_INFORMATION))
    assert api.limit_flags == winproc.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x2000
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(winproc.JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144  # as in the Windows headers

    api.calls.clear()
    assert job.assign(4321) is True
    assert api.calls == [
        ("OpenProcess", winproc.PROCESS_SET_QUOTA | winproc.PROCESS_TERMINATE, False, 4321),
        ("AssignProcessToJobObject", 0x50, 0x70),
        ("CloseHandle", 0x70),  # the process handle only: the job's stays open as long as Hayate runs
    ]
    api.calls.clear()
    job.close()
    job.close()
    assert api.calls == [("CloseHandle", 0x50)]
    assert job.assign(4321) is False and api.calls == [("CloseHandle", 0x50)]  # a closed job takes no process


@pytest.mark.parametrize("failing", ["create", "set_info"])
def test_no_job_when_windows_refuses_one(failing):
    api = FakeKernel32(**{failing: 0})
    assert winproc.KillOnCloseJob.create(api) is None
    if failing == "set_info":
        assert api.calls[-1] == ("CloseHandle", 0x50)  # a job without the limit is not kept


@pytest.mark.parametrize("failing", ["open_process", "assign"])
def test_a_process_that_cannot_be_put_in_the_job_is_reported(failing):
    api = FakeKernel32(**{failing: 0})
    job = winproc.KillOnCloseJob.create(api)
    assert job.assign(4321) is False
    if failing == "assign":
        assert api.calls[-1] == ("CloseHandle", 0x70)


def test_claude_code_goes_into_the_job_as_soon_as_it_starts(monkeypatch):
    class Process:
        pid = 4321

    started = []

    async def open_process(command, **kwargs):
        started.append((command, kwargs))
        return Process()

    jobs = []

    class Job:
        def __init__(self):
            self.assigned = []
            jobs.append(self)

        def assign(self, pid):
            self.assigned.append(pid)
            return True

    monkeypatch.setattr(winproc.sys, "platform", "win32")
    monkeypatch.setattr(winproc.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(anyio, "open_process", open_process)
    monkeypatch.setattr(winproc, "_job", None)
    monkeypatch.setattr(winproc, "_job_failed", False)
    monkeypatch.setattr(winproc.KillOnCloseJob, "create", classmethod(lambda cls, api=None: Job()))

    assert winproc.hide_child_consoles() is True
    assert winproc.hide_child_consoles() is True  # once only
    process = asyncio.run(anyio.open_process(["claude.exe", "--print"]))
    asyncio.run(anyio.open_process(["claude.exe", "--print"]))
    assert isinstance(process, Process)
    assert started[0][1]["creationflags"] & 0x08000000  # still without a console window
    assert len(jobs) == 1 and jobs[0].assigned == [4321, 4321]  # one job for every session Hayate starts


def test_a_job_windows_refuses_does_not_keep_claude_code_from_starting(monkeypatch):
    class Process:
        pid = 4321

    async def open_process(command, **kwargs):
        return Process()

    created = []

    def refuse(cls, api=None):
        created.append(1)
        return None

    monkeypatch.setattr(winproc.sys, "platform", "win32")
    monkeypatch.setattr(winproc.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(anyio, "open_process", open_process)
    monkeypatch.setattr(winproc, "_job", None)
    monkeypatch.setattr(winproc, "_job_failed", False)
    monkeypatch.setattr(winproc.KillOnCloseJob, "create", classmethod(refuse))
    winproc.hide_child_consoles()
    assert isinstance(asyncio.run(anyio.open_process(["claude.exe"])), Process)
    assert isinstance(asyncio.run(anyio.open_process(["claude.exe"])), Process)
    assert created == [1]  # not asked again for every session


@pytest.mark.skipif(sys.platform == "win32", reason="checks the behaviour off Windows")
def test_nothing_changes_off_windows():
    assert winproc.hide_child_consoles() is False
    assert winproc.KillOnCloseJob.create() is None
    assert winproc.no_window_kwargs() == {}


def _ended(pid, timeout):
    """Has the process ``pid`` ended within ``timeout`` seconds? (Windows)"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return True  # no such process any more
    try:
        return kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0  # WAIT_OBJECT_0
    finally:
        kernel32.CloseHandle(handle)


CHILD = (
    "import subprocess, sys, time\n"
    "sys.stdin.readline()\n"  # starts its own child only once it is in the job
    "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "print(grandchild.pid, flush=True)\n"
    "time.sleep(120)\n"
)


@pytest.mark.skipif(sys.platform != "win32", reason="a Job Object holds Windows programs only")
def test_closing_the_job_ends_the_process_and_its_children():
    job = winproc.KillOnCloseJob.create()
    assert job is not None
    # The interpreter itself: a virtual environment's python.exe is a launcher that starts the
    # real one as its child at once, possibly before the launcher is in the job.
    python = getattr(sys, "_base_executable", None) or sys.executable
    child = subprocess.Popen(
        [python, "-c", CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        **winproc.no_window_kwargs(),
    )
    grandchild = None
    try:
        assert job.assign(child.pid)
        child.stdin.write("go\n")
        child.stdin.flush()
        grandchild = int(child.stdout.readline())
        assert child.poll() is None and not _ended(grandchild, 0)
        job.close()  # what Windows does when Hayate ends, however it ends
        assert child.wait(timeout=10) is not None
        assert _ended(grandchild, 10)
    finally:
        if child.poll() is None:
            child.kill()
        if grandchild is not None and not _ended(grandchild, 0):
            os.kill(grandchild, 9)  # TerminateProcess on Windows
        child.stdin.close()
        child.stdout.close()
        job.close()
