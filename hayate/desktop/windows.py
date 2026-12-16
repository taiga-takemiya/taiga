"""Windows desktop backend: SendInput, GDI capture through mss, Win32 window management.

All coordinates are physical pixels of the virtual desktop, which only holds where Windows
does not scale them: the constructor makes the process per-monitor DPI aware, or else its
own thread (``_correct_dpi_awareness``), and records the outcome in ``dpi_awareness``. An
instance belongs to one worker thread; ``poll_user_input`` alone may be called from another
thread (and ``is_elevated``, which only reads what the constructor found).

Importing this module is harmless on any OS. Constructing ``WindowsBackend`` needs Windows.
"""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import subprocess
import sys
import threading
import time
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any, Callable, Generic, Iterator, Sequence, TypeVar

from PIL import Image

from . import win32, win_uia
from .base import (
    BackendError, DesktopBackend, ElementInfo, Monitor, MouseButton, Rect, UserInput, UserKeyHeld, WindowInfo,
)

log = logging.getLogger(__name__)

_T = TypeVar("_T")

_BLOCKED = "Input was blocked by Windows (the target may run as administrator)."
_ELEVATED = (
    "This window belongs to a program running as administrator, which the assistant cannot control. "
    "Ask the user to do this step."
)
_LOCKED = "The screen is locked or showing a Windows security prompt. Wait for the user."
_USER_MODIFIER = "The user is holding a modifier key; nothing was {done}."
_USER_MODIFIER_HELD = (
    "The user was holding a modifier key, so nothing was {done}: the screen may have changed meanwhile. "
    "Look at it again before going on."
)
_CLIPBOARD_BUSY = "The clipboard is in use by another program."
_CLIPBOARD_FAILED = "The clipboard could not be changed."
_QUOTES_INSIDE = "Nothing was opened: {target!r} has quotes inside it. Give the name or path without quotes."
_DPI_UNAWARE = (
    "Windows scales the screen coordinates for this program (DPI awareness: {awareness}), so clicks would miss. "
    "Remove the high-DPI compatibility setting of python(w).exe and start Hayate again."
)

#: Registered clipboard formats that keep a clipboard change out of the Windows clipboard
#: history and out of cloud sync.
_CLIPBOARD_PRIVACY_FORMATS = (
    "ExcludeClipboardContentFromMonitorProcessing",
    "CanIncludeInClipboardHistory",
    "CanUploadToCloudClipboard",
)
#: Registered clipboard format with a random token: content this backend put on the clipboard.
_CLIPBOARD_OWN_FORMAT = "HayateClipboardContent"
_TOKEN_BYTES = 16
_REPLACED_KEEP = 16  # private or owned texts the backend replaced whose privacy it remembers

_MONITOR_CACHE_S = 1.0
_PROCESS_CACHE_S = 10.0  # elevation and executable name per process id
_USER_MODIFIER_WAIT_S = 1.5
#: How long the Esc that cancels the agent's drag waits for the user's modifiers: longer than the summon
#: key is held to talk (a voice input ends after 30 s), with time to let go. Only then is the button let
#: go without it.
_CANCEL_WAIT_S = 45.0
_USER_MODIFIER_POLL_S = 0.01
_OWN_RELEASE_LAG_S = 0.5  # how long a modifier the agent let go of may still read as down without being the user's
_NO_FOREGROUND_WAIT_S = 0.3  # a switch between windows reports "no foreground window" briefly
_CLIPBOARD_WAIT_S = 0.3
_CLIPBOARD_RETRY_S = 0.03
_CLIPBOARD_KEEP_BYTES = 96 * 1024 * 1024  # what a saved clipboard holds at most; a 4K screenshot is two 33 MB DIBs
_CLIPBOARD_MAX_FORMATS = 512
_TEXT_BATCH = 100  # typing steps per SendInput call; each step is a key-down and a key-up
_PAIR_PAUSE_S = 0.05  # before a character outside the BMP, so that it cannot overtake the keys sent before it
_PAIR_ANSWER_S = 1.0  # how long a busy program gets to come back to its messages before such a character
_IME_TIMEOUT_MS = 100
_IME_RESTORE_TIMEOUTS_MS = (100, 300, 600)  # switching an IME on again is checked, and tried again with longer waits
_IME_SETTLE_S = 0.2  # after switching an IME off; on the test machines its suggestion window was gone after 0.1 s
_RESTORE_WAIT_S = 0.5
_FOREGROUND_WAIT_S = 0.6
_HUNG_PROBE_MS = 200
_SHELL_TIMEOUT_S = 20.0
_PATH_TIMEOUT_S = 5.0  # a path on a network share that does not answer keeps GetFileAttributesW waiting
_MENU_SEARCH_LIMIT = 16  # "#32768" windows looked at for an open menu
_START_APPS_TIMEOUT_S = 15.0  # with 6 s the first query on a busy test machine once came back empty, probably cut off
_START_APPS_KEEP_S = 300.0
_START_APPS_RETRY_S = 30.0
_CAPTURE_EXCLUSION_BUILD = 19041  # Windows 10 2004 introduced WDA_EXCLUDEFROMCAPTURE


def _poll(condition: Callable[[], bool], timeout: float, interval: float = 0.02) -> bool:
    """Wait until ``condition`` holds; False if it still does not after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)
    return True


class _TimedCache(Generic[_T]):
    """Answers per process id that expire, because Windows reuses process ids."""

    def __init__(self, ttl: float) -> None:
        self._ttl = ttl
        self._entries: dict[int, tuple[float, _T]] = {}

    def get(self, pid: int, compute: Callable[[int], _T]) -> _T:
        now = time.monotonic()
        entry = self._entries.get(pid)
        if entry is None or entry[0] <= now:
            if len(self._entries) >= 256:
                self._entries = {key: kept for key, kept in self._entries.items() if kept[0] > now}
            entry = (now + self._ttl, compute(pid))
            self._entries[pid] = entry
        return entry[1]


@dataclass(frozen=True)
class SavedClipboard:
    """What ``save_clipboard`` found, format by format, for ``restore_clipboard``."""

    items: tuple[tuple[int, bytes], ...]
    private: bool = False  # marked as not to be recorded (``clipboard_is_private``)
    owner: WindowInfo | None = None  # the window that had put it there

    def __repr__(self) -> str:  # a log line or a traceback must never show what the user copied
        return f"SavedClipboard({len(self.items)} formats, {sum(len(data) for _format, data in self.items)} bytes)"


@dataclass
class _Press:
    """What was injected for a held key, so that ``key_up`` mirrors ``key_down`` exactly."""

    down: win32.INPUT
    up: win32.INPUT
    shift: "_Press | None" = None  # Shift pressed around the key because its character needs it

    def down_events(self) -> list[win32.INPUT]:
        return [self.shift.down, self.down] if self.shift else [self.down]

    def up_events(self) -> list[win32.INPUT]:
        return [self.up, self.shift.up] if self.shift else [self.up]


class WindowsBackend(DesktopBackend):
    name = "windows"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise BackendError("The Windows backend only runs on Windows.")
        #: The DPI awareness this thread got from the process: "per_monitor_v2" once Qt has made
        #: the process aware, which happens before the backend starts, unless a compatibility
        #: setting of the program forces an older mode.
        self.process_dpi_awareness = win32.ensure_dpi_awareness()
        #: The awareness this backend's coordinates are in: "per_monitor_v2" or "per_monitor",
        #: the process's or this thread's own (``_correct_dpi_awareness``); never less.
        self.dpi_awareness = self._correct_dpi_awareness(self.process_dpi_awareness)
        #: This thread's DPI awareness context, for the calls that come from another thread.
        self._dpi_context = win32.thread_dpi_context()
        #: The UI clears this if its self-test of WDA_EXCLUDEFROMCAPTURE fails.
        self.supports_capture_exclusion = sys.getwindowsversion().build >= _CAPTURE_EXCLUSION_BUILD
        self._user32 = win32.user32()
        self._kernel32 = win32.kernel32()
        self._advapi32 = win32.advapi32()
        self._dwmapi = win32.dwmapi()
        self._own_pid = os.getpid()
        self._elevated = self._token_elevated(self._kernel32.GetCurrentProcess()) is True
        self._monitors: list[Monitor] = []
        self._monitors_at = 0.0
        self._mss: Any = None
        self._last_input = UserInput(self._cursor() or (0, 0))
        self._held: dict[str, _Press] = {}
        self._buttons: set[str] = set()  # mouse buttons the agent pressed and has not let go of
        self._let_go: dict[str, float] = {}  # modifier the agent released -> when (``_wait_for_user_modifiers``)
        self._ime_off: list[int] = []  # IME windows switched off for the agent's input, to switch on again
        #: (token, private, owner) of what this backend put on the clipboard last
        self._clipboard_mark: tuple[bytes, bool, WindowInfo | None] | None = None
        #: keyed hash of a text this backend replaced on the clipboard -> (private, owner) it had
        self._replaced: dict[bytes, tuple[bool, WindowInfo | None]] = {}
        self._digest_key = os.urandom(16)
        self._out_of_reach: _TimedCache[bool] = _TimedCache(_PROCESS_CACHE_S)
        self._process_names: _TimedCache[str] = _TimedCache(_PROCESS_CACHE_S)
        self._start_apps: list[tuple[str, str]] | None = None
        self._start_apps_until = 0.0
        self._uia: win_uia.UiaClient | None = None
        self._uia_unavailable = False

    # --------------------------------------------------------------------- DPI
    @staticmethod
    def _correct_dpi_awareness(process: str) -> str:
        """The DPI awareness this backend works in: the process's when that is per-monitor, else
        this thread's own, made per-monitor; ``BackendError`` when neither can be had.

        Below per-monitor awareness Windows scales coordinates on every monitor whose scale is
        not the one the process is drawn for (100 % for an unaware one, the primary monitor's
        scale at sign-in for a system-aware one): pointer positions, window and monitor
        rectangles and screen metrics come and go scaled, a capture is cut short, and clicks
        land beside their targets. Qt makes the process per-monitor aware before the backend
        starts, so this happens only where something forced the mode earlier: a compatibility
        setting of the program (its properties, 互換性, 高 DPI 設定の変更, 「システム」 or
        「システム (拡張)」, an advice often given for blurry programs) or a manifest.

        Running with a correction was chosen over refusing to start: it keeps every coordinate
        right without asking the user to find and undo that setting. Since Windows 10 1607 a
        thread can have an awareness of its own (``win32.raise_thread_dpi_awareness``), and
        this backend does all its work on its one thread; ``poll_user_input``, called from the
        takeover watchdog's thread, borrows the same awareness for its call (``_backend_dpi``),
        and so does the helper thread of the search for access keys.

        The UI thread keeps the process's awareness, so what it reads matches the backend's
        coordinates only in part. The rectangles of the app's own windows come from
        DWMWA_EXTENDED_FRAME_BOUNDS (``hayate.ui.native.window_rect``), which Windows does not
        scale, but DWM has them only for a window that is shown. For one that is not shown yet
        the UI falls back on GetWindowRect, which is scaled on that thread: the capture-exclusion
        probe measures its windows before showing them, and the list of own windows is refreshed
        on the Show event, which comes before the window is on the screen. Such a reading is in
        physical pixels only when it is made inside ``win32.physical_pixels``.

        Only where a thread cannot be made per-monitor aware (Windows before 10 1607, or a
        refusal) does the constructor refuse, with the reason in the log and the app's general
        message on the screen: which monitors are scaled cannot be read reliably from such a
        process (GetDpiForMonitor answers 96 or the system DPI there), and monitors and scales
        change while the app runs, so going on would be right only by chance.
        """
        if process in win32.PER_MONITOR_AWARENESS:
            return process
        awareness = win32.raise_thread_dpi_awareness()
        if awareness not in win32.PER_MONITOR_AWARENESS:
            log.error("The process is DPI %s and this thread could not be made per-monitor aware", process)
            raise BackendError(_DPI_UNAWARE.format(awareness=process))
        log.warning(
            "The process is DPI %s (a compatibility setting of the program?); the backend's thread is %s aware instead",
            process, awareness,
        )  # fmt: skip
        return awareness

    def _backend_dpi(self) -> AbstractContextManager[None]:
        """Give the calling thread the DPI awareness of the backend's thread for a call from it.

        A thread's awareness decides whether the coordinates it gets are scaled, and the
        backend's thread can be per-monitor aware in a process that is not
        (``_correct_dpi_awareness``): the pointer position read in other terms would look as
        if the user had moved the mouse. Nothing changes where the two already agree.
        """
        return win32.borrowed_dpi_awareness(self._dpi_context)

    # ------------------------------------------------------------------ screen
    def monitors(self) -> list[Monitor]:
        now = time.monotonic()
        if not self._monitors or now - self._monitors_at >= _MONITOR_CACHE_S:
            found = self._enumerate_monitors()
            if found:
                self._monitors, self._monitors_at = found, now
        if not self._monitors:
            raise BackendError("No monitor was found (the screen may be locked).")
        return list(self._monitors)

    def _enumerate_monitors(self) -> list[Monitor]:
        handles: list[int] = []

        @win32.MONITORENUMPROC
        def collect(monitor: int, _dc: int, _clip: Any, _data: int) -> int:
            handles.append(monitor)
            return 1

        self._user32.EnumDisplayMonitors(None, None, collect, 0)
        found: list[tuple[Rect, bool, float, str]] = []
        for handle in handles:
            info = win32.MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(info)
            if not self._user32.GetMonitorInfoW(handle, ctypes.byref(info)):
                continue
            area = info.rcMonitor
            rect = Rect(area.left, area.top, area.right - area.left, area.bottom - area.top)
            if rect.area:
                primary = bool(info.dwFlags & win32.MONITORINFOF_PRIMARY)
                found.append((rect, primary, self._monitor_scale(handle), win32.utf16_until_nul(bytes(info.szDevice))))
        found.sort(key=lambda entry: (not entry[1], entry[0].left, entry[0].top))
        return [Monitor(index, *entry) for index, entry in enumerate(found)]

    def _monitor_scale(self, monitor: int) -> float:
        dpi_x, dpi_y = win32.UINT(0), win32.UINT(0)
        try:
            shcore = win32.shcore()
            result = shcore.GetDpiForMonitor(monitor, win32.MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
        except (OSError, AttributeError):  # before Windows 8.1
            return 1.0
        return dpi_x.value / 96 if result == 0 and dpi_x.value else 1.0

    def capture(self, rect: Rect) -> Image.Image:
        if rect.width <= 0 or rect.height <= 0:
            raise BackendError("Cannot capture an empty area.")
        region = {"left": rect.left, "top": rect.top, "width": rect.width, "height": rect.height}
        for _attempt in range(2):  # a display change invalidates the device contexts mss keeps
            try:
                shot = self._grabber().grab(region)
                return Image.frombytes("RGB", (rect.width, rect.height), shot.bgra, "raw", "BGRX")
            except Exception:  # mss raises its own error type; short pixel data is a ValueError
                self._drop_grabber()
        raise BackendError("The screen could not be captured (it may be locked or showing a security prompt).")

    def _grabber(self) -> Any:
        if self._mss is None:
            import mss  # deferred: creating the grabber allocates GDI objects on this thread

            self._mss = (getattr(mss, "MSS", None) or mss.mss)()  # mss 10.2 renamed the factory
        return self._mss

    def _drop_grabber(self) -> None:
        grabber, self._mss = self._mss, None
        if grabber is not None:
            try:
                grabber.close()
            except Exception:  # a device context cannot be released from another thread
                pass

    def cursor_pos(self) -> tuple[int, int]:
        position = self._cursor()
        if position is None:
            raise BackendError(_LOCKED)
        return position

    def _cursor(self) -> tuple[int, int] | None:
        point = win32.POINT()
        if not self._user32.GetCursorPos(ctypes.byref(point)):
            return None  # the input desktop is not ours: lock screen or UAC prompt
        return (point.x, point.y)

    def poll_user_input(self) -> UserInput:
        try:
            with self._backend_dpi():
                position = self._cursor()
            if position is not None:
                escape = bool(self._user32.GetAsyncKeyState(win32.VK_ESCAPE) & 0x8000)
                self._last_input = UserInput(position, escape)
        except Exception:  # the watchdog thread must never die here; report the last known state
            pass
        return self._last_input

    # ------------------------------------------------------------------- input
    def _send(self, events: Sequence[win32.INPUT]) -> None:
        """Inject ``events`` in one uninterrupted SendInput call; the only injection path."""
        count = len(events)
        batch = (win32.INPUT * count)(*events)
        if self._user32.SendInput(count, batch, ctypes.sizeof(win32.INPUT)) != count:
            raise BackendError(_BLOCKED if self._on_default_desktop() else _LOCKED)

    def _release_quietly(self, events: Sequence[win32.INPUT]) -> None:
        """Key releases during clean-up, where a failure leaves nothing more to do.

        One call per event: when Windows accepted only part of a press, every release still
        gets its own chance.
        """
        for event in events:
            try:
                self._send([event])
            except BackendError:
                pass

    def _on_default_desktop(self) -> bool:
        """False while the lock screen or a UAC prompt (the secure desktop) has the input."""
        desktop = self._user32.OpenInputDesktop(0, False, win32.DESKTOP_READOBJECTS)
        if not desktop:
            return False
        try:
            name = ctypes.create_unicode_buffer(64)
            needed = win32.DWORD(0)
            if not self._user32.GetUserObjectInformationW(
                desktop, win32.UOI_NAME, name, ctypes.sizeof(name), ctypes.byref(needed)
            ):
                return True
            return name.value.casefold() == "default"
        finally:
            self._user32.CloseDesktop(desktop)

    def _window_pid(self, window: int) -> int:
        pid = win32.DWORD(0)
        self._user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
        return pid.value

    def is_elevated(self) -> bool:
        """Whether this process has an elevated token (TokenElevation), as read once at start;
        a token that Windows does not describe counts as not elevated. Elevated, the guard in
        ``_check_controllable`` lets input reach every window, and the programs ``open_target``
        starts inherit the token: the app warns about it (see ``DesktopBackend.is_elevated``)."""
        return self._elevated

    def _check_controllable(self, pid: int) -> None:
        """Refuse input for a process that UIPI shields: SendInput would silently do nothing."""
        if self._elevated or pid in (0, self._own_pid):
            return
        if self._out_of_reach.get(pid, lambda target: self._process_elevated(target) is not False):
            raise BackendError(_ELEVATED)

    def _process_elevated(self, pid: int) -> bool | None:
        """Whether a process runs elevated; None when Windows refuses to tell.

        A refusal counts as out of reach for a non-elevated assistant. A process that is
        simply gone does not.
        """
        process = self._kernel32.OpenProcess(win32.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return None if ctypes.get_last_error() == win32.ERROR_ACCESS_DENIED else False
        try:
            return self._token_elevated(process)
        finally:
            self._kernel32.CloseHandle(process)

    def _token_elevated(self, process: int) -> bool | None:
        token = win32.HANDLE()
        if not self._advapi32.OpenProcessToken(process, win32.TOKEN_QUERY, ctypes.byref(token)):
            return None if ctypes.get_last_error() == win32.ERROR_ACCESS_DENIED else False
        try:
            elevation = win32.TOKEN_ELEVATION()
            size = win32.DWORD(0)
            if not self._advapi32.GetTokenInformation(
                token, win32.TOKEN_INFORMATION_ELEVATION, ctypes.byref(elevation), ctypes.sizeof(elevation), ctypes.byref(size)
            ):
                return False
            return bool(elevation.TokenIsElevated)
        finally:
            self._kernel32.CloseHandle(token)

    # ------------------------------------------------------------------- mouse
    def move(self, x: int, y: int) -> None:
        left = self._user32.GetSystemMetrics(win32.SM_XVIRTUALSCREEN)
        top = self._user32.GetSystemMetrics(win32.SM_YVIRTUALSCREEN)
        width = self._user32.GetSystemMetrics(win32.SM_CXVIRTUALSCREEN)
        height = self._user32.GetSystemMetrics(win32.SM_CYVIRTUALSCREEN)
        if width <= 0 or height <= 0:
            raise BackendError("The screen size is unavailable.")
        flags = win32.MOUSEEVENTF_MOVE | win32.MOUSEEVENTF_ABSOLUTE | win32.MOUSEEVENTF_VIRTUALDESK
        self._send(
            [win32.mouse_input(flags, win32.normalize_absolute(x, left, width), win32.normalize_absolute(y, top, height))]
        )
        target = (min(max(x, left), left + width - 1), min(max(y, top), top + height - 1))
        if self._cursor() != target:
            # The rounding of absolute coordinates is undocumented. Place the pointer exactly and
            # add an empty relative move, so applications still receive mouse-move input.
            self._user32.SetCursorPos(*target)
            self._send([win32.mouse_input(win32.MOUSEEVENTF_MOVE)])

    def mouse_down(self, button: MouseButton = "left") -> None:
        down, _up = win32.button_flags(button, self._buttons_swapped())
        self._switch_ime_off(own_windows=False)  # the IME's suggestion window may cover the very spot to click
        # Waited for after the IME (which can take 0.2 s), so that the press follows the check closely.
        self._wait_for_user_modifiers("clicked")
        self._check_pointer_target()
        self._send([win32.mouse_input(down)])
        self._buttons.add(button)

    def mouse_up(self, button: MouseButton = "left") -> None:
        # Never waits for the user's modifiers: a release that failed would leave the button down.
        _down, up = win32.button_flags(button, self._buttons_swapped())
        self._send([win32.mouse_input(up)])
        self._buttons.discard(button)

    def scroll(self, dx: int, dy: int) -> None:
        events = [win32.mouse_input(flags, data=data) for flags, data in win32.scroll_events(dx, dy)]
        if events:
            self._wait_for_user_modifiers("scrolled")
            self._send(events)

    def _buttons_swapped(self) -> bool:
        return bool(self._user32.GetSystemMetrics(win32.SM_SWAPBUTTON))

    def double_click_limits(self) -> tuple[float, int, int]:
        """``GetDoubleClickTime`` and the double-click rectangle, ``SM_CXDOUBLECLK`` x ``SM_CYDOUBLECLK``.

        These are the values Windows compares the physical positions of two presses with. A
        DPI aware process such as this one gets them at the system DPI, which is the scale of
        the primary monitor when the user signed in: 4 x 4 px by default at 100 %, scaled up
        from that on a scaled primary monitor, the same on every monitor. A value Windows does
        not give (0) is replaced by the base default.
        """
        default_time, default_width, default_height = super().double_click_limits()
        return (
            self._user32.GetDoubleClickTime() / 1000 or default_time,
            self._user32.GetSystemMetrics(win32.SM_CXDOUBLECLK) or default_width,
            self._user32.GetSystemMetrics(win32.SM_CYDOUBLECLK) or default_height,
        )

    def _check_pointer_target(self) -> None:
        """Refuse to click on the lock screen or on a window that input cannot reach."""
        position = self._cursor()
        window = self._user32.WindowFromPoint(win32.POINT(*position)) if position else None
        if window:
            self._check_controllable(self._window_pid(window))
        elif not self._on_default_desktop():
            raise BackendError(_LOCKED)

    # ---------------------------------------------------------------- keyboard
    def key_down(self, key: str) -> None:
        held = self._held.get(key)
        if held is not None:
            self._send([held.down])  # already down: another key-down is an auto-repeat
            return
        self._wait_for_user_modifiers(cancelling=key == "esc" and bool(self._buttons))
        self._check_keyboard_target()
        press = self._plan_press(key)
        if (key == "space" or len(key) == 1) and not self._agent_modifiers() & {"ctrl", "alt", "win"}:
            self.prepare_input()  # an IME that is switched on would turn this key into a composition
        try:
            self._send(press.down_events())
        except BackendError:
            self._release_quietly(press.up_events())  # a partly inserted press must not leave Shift down
            self._note_let_go(key, press)
            raise
        self._held[key] = press

    def key_up(self, key: str) -> None:
        press = self._held.get(key)
        if press is None:
            return
        self._send(press.up_events())
        del self._held[key]
        self._note_let_go(key, press)

    def _note_let_go(self, key: str, press: _Press) -> None:
        """The agent let go of ``key``: a modifier among it may still read as down for a while (``_just_let_go``)."""
        now = time.monotonic()
        if key in win32.MODIFIER_VKS:
            self._let_go[key] = now
        if press.shift is not None:  # the Shift a shifted character was typed with
            self._let_go["shift"] = now

    def type_text(self, text: str) -> None:
        steps = win32.text_to_events(text)
        if not steps:
            return
        self._wait_for_user_modifiers()
        self._check_keyboard_target()
        layout = self._keyboard_layout()
        for batch in win32.batch_text_events(steps, _TEXT_BATCH):
            if win32.starts_pair(batch[0]):
                self._let_keys_arrive()
            events: list[win32.INPUT] = []
            for kind, value in batch:
                if kind == "vk":
                    press = self._vk_press(value, False, layout)
                    events += [press.down, press.up]
                else:
                    events += [
                        win32.key_input(0, value, win32.KEYEVENTF_UNICODE),
                        win32.key_input(0, value, win32.KEYEVENTF_UNICODE | win32.KEYEVENTF_KEYUP),
                    ]
            self._send(events)

    def _let_keys_arrive(self) -> None:
        """Before a character outside the BMP: let the receiving program take in the keys sent so far.

        Qt applications hand such a character to the text field the moment they read it from
        their message queue (a synchronous input method event), while every other key waits in
        Qt's own queue until the next round of its event loop begins (qwindowskeymapper.cpp,
        qeventdispatcher_win.cpp). Read in the same round, the character overtakes the keys
        before it, as seen on the test machines ("😀👍 𠮷野家" arrived as "😀👍𠮷 野家").

        An empty message to the window with the focus comes back once its thread reads messages
        again, and the pause after it lets that round end. This is done twice, because the first
        answer can come before the program starts on the keys: taking in the previous character
        can keep it busy for a while (loading the emoji font the first time), and only the
        second answer comes after that. A program that is merely slow gets _PAIR_ANSWER_S to
        answer; with a fixed 200 ms, a test machine showed "家族👨‍👩‍👧 旗🇯🇵" as
        "家族👨‍👩‍👧🇯🇵 旗". A program that does not answer in time, or that Windows considers
        hung, is not waited for any further.
        """
        try:
            target = self._focused_control()
        except Exception:  # best effort: the pause alone suffices for a program that is not busy
            target = 0
        for _round in range(2):
            answered = bool(target) and self._answers_soon(target)
            time.sleep(_PAIR_PAUSE_S)
            if not answered:
                return

    def _answers_soon(self, window: int) -> bool:
        """Whether the thread of ``window`` reads its messages again within _PAIR_ANSWER_S."""
        for _probe in range(max(1, round(_PAIR_ANSWER_S * 1000 / _HUNG_PROBE_MS))):
            started = time.monotonic()
            try:
                if self._responds(window):
                    return True
            except Exception:
                return False
            if time.monotonic() - started < _HUNG_PROBE_MS / 2000:
                return False  # Windows considers it hung: the message was not even delivered
        return False

    def _plan_press(self, key: str) -> _Press:
        layout = self._keyboard_layout()
        fixed = win32.fixed_key(key)
        if fixed is not None:
            return self._vk_press(fixed[0], fixed[1], layout)
        if len(key) != 1 or not "!" <= key <= "~":
            raise BackendError(f"Unknown key {key!r}.")
        found = win32.split_vk_scan(self._user32.VkKeyScanExW(ord(key), layout))
        if found is None or found[1] not in (0, win32.SHIFT_STATE_SHIFT):
            # No plain or shifted key types this character on the layout (AltGr combination or
            # absent): deliver the character itself.
            return _Press(
                win32.key_input(0, ord(key), win32.KEYEVENTF_UNICODE),
                win32.key_input(0, ord(key), win32.KEYEVENTF_UNICODE | win32.KEYEVENTF_KEYUP),
            )
        press = self._vk_press(found[0], False, layout)
        if found[1] == win32.SHIFT_STATE_SHIFT and "shift" not in self._agent_modifiers():
            press.shift = self._vk_press(win32.VK_SHIFT, False, layout)
        return press

    def _vk_press(self, vk: int, extended: bool, layout: int | None) -> _Press:
        scan = win32.SCAN_OVERRIDES.get(vk)
        if scan is None:
            scan = self._user32.MapVirtualKeyExW(vk, win32.MAPVK_VK_TO_VSC, layout) & 0xFF
        flags = win32.KEYEVENTF_EXTENDEDKEY if extended else 0
        return _Press(win32.key_input(vk, scan, flags), win32.key_input(vk, scan, flags | win32.KEYEVENTF_KEYUP))

    def _keyboard_layout(self) -> int | None:
        """Layout of the thread that receives the keys; ours when that one reports none."""
        window = self._user32.GetForegroundWindow()
        thread = self._user32.GetWindowThreadProcessId(window, None) if window else 0
        return self._user32.GetKeyboardLayout(thread) or self._user32.GetKeyboardLayout(0)

    def _agent_modifiers(self) -> set[str]:
        held = {name for name in win32.MODIFIER_VKS if name in self._held}
        if any(press.shift for press in self._held.values()):
            held.add("shift")
        return held

    def _wait_for_user_modifiers(self, done: str = "typed", *, cancelling: bool = False) -> None:
        """Hold the input back while the human holds Ctrl, Alt, Shift or Win, and refuse it once
        they let go (unless it is ``cancelling``, see below).

        Input sent with such a key down would mean something else: typed keys become shortcuts,
        a click becomes Ctrl+click (adds to a selection, opens a link in a new tab), Shift+click
        (extends a selection) or Alt+click, and the wheel zooms (Ctrl) or scrolls sideways
        (Shift). Going on once the key is up would not be safe either: the caller checked the
        window under the point, the safety policy, the window that gets the keys and the
        guard's stop before this call, and a held modifier means the user is busy right then.
        Their shortcut can bring another window or tab under the point or to the keyboard
        (Alt+Tab, Ctrl+Tab, Ctrl+W, Win+D), and taking the mouse with Shift down stops the run,
        which this backend cannot see. The input therefore waits until the keys are up (at most
        _USER_MODIFIER_WAIT_S), so that the caller's next look shows what the user did, and is
        then refused all the same: ``UserKeyHeld`` saying that nothing was ``done``, after which
        everything is looked at and checked afresh. This holds however briefly the key is seen
        down: one already down at the first look may have been held for long, as the Alt of an
        Alt+Tab that ends right then. (Our hot keys do not get here: the app holds the agent's
        input until their Ctrl and Alt are up, ``RunGuard.check``.) The Esc that cancels the
        agent's drag (``cancelling``: Esc while a button the agent pressed is down) waits as well,
        for up to _CANCEL_WAIT_S, as the user may be talking with the summon key held, and is
        never refused once the keys are up: the button is let go right after it, also after a
        stop, and without the Esc that would drop what is dragged wherever the pointer is. It
        never goes out with a key down: Ctrl+Esc opens Start, Alt+Esc switches windows.

        Modifiers the agent holds itself (a Ctrl+click it asked for) do not count, and one it let
        go of less than _OWN_RELEASE_LAG_S ago only delays: Windows updates the key state once
        every low-level keyboard hook of other programs (hot key and overlay tools) has seen the
        release, so a slow hook can keep the key down for a while after ``key_up`` (or after the
        ALT that ``focus_window`` taps). Key releases, button releases and moves never wait: a
        release must always happen, and a move is the same with a modifier down. (The drop at the
        end of a drag takes the modifiers of that moment, so a modifier the user presses during a
        drag still changes the drop.)
        """
        started = time.monotonic()
        limit = _CANCEL_WAIT_S if cancelling else _USER_MODIFIER_WAIT_S
        users = False  # a modifier that can only be the user's was seen down
        while held := self._user_modifiers():
            now = time.monotonic()
            users = users or bool(held - self._just_let_go(now))
            if now - started >= limit:
                raise UserKeyHeld(_USER_MODIFIER.format(done=done))
            time.sleep(_USER_MODIFIER_POLL_S)
        if users and not cancelling:
            raise UserKeyHeld(_USER_MODIFIER_HELD.format(done=done))

    def _user_modifiers(self) -> set[str]:
        """The modifiers that Windows reports down and the agent does not hold itself."""
        ours = self._agent_modifiers()
        return {
            name
            for name, vks in win32.MODIFIER_VKS.items()
            if name not in ours and any(self._user32.GetAsyncKeyState(vk) & 0x8000 for vk in vks)
        }

    def _just_let_go(self, now: float) -> set[str]:
        """The modifiers the agent released less than _OWN_RELEASE_LAG_S ago."""
        return {name for name, released in self._let_go.items() if now - released < _OWN_RELEASE_LAG_S}

    def _check_keyboard_target(self) -> None:
        """Refuse to type on the lock screen or into a window that input cannot reach."""
        if _poll(lambda: bool(self._user32.GetForegroundWindow()), _NO_FOREGROUND_WAIT_S):
            window = self._user32.GetForegroundWindow()
            if window:
                self._check_controllable(self._window_pid(window))
        elif not self._on_default_desktop():
            raise BackendError(_LOCKED)

    # --------------------------------------------------------------------- IME
    def prepare_input(self) -> None:
        self._switch_ime_off(own_windows=True)

    def restore_input(self) -> None:
        switched_off, self._ime_off = self._ime_off, []
        for ime in switched_off:
            try:
                self._switch_ime_on(ime)
            except Exception:  # best effort, like switching it off
                pass

    def _switch_ime_on(self, ime: int) -> None:
        """Switch an IME that ``_switch_ime_off`` switched off on again, and check that it is on.

        On a busy test machine the IME of the practice window once stayed off after a request,
        probably because its program, still busy with the typed text, did not answer in time.
        Each try waits longer for the answer; an IME whose program is gone is not tried again.
        """
        for timeout_ms in _IME_RESTORE_TIMEOUTS_MS:
            if self._ime_control(ime, win32.IMC_SETOPENSTATUS, 1, timeout_ms) is None:
                if ctypes.get_last_error() == win32.ERROR_INVALID_WINDOW_HANDLE:
                    return
                continue
            if self._ime_control(ime, win32.IMC_GETOPENSTATUS, 0, timeout_ms):
                return

    def _switch_ime_off(self, own_windows: bool) -> None:
        """Switch off the IME of the control that has the keyboard focus, until ``restore_input``.

        Measured with the Japanese IME on the test machines: switched on, it turns key presses
        into a composition, and while one is unfinished it takes typed text and shortcuts such
        as Ctrl+A for itself, and its suggestion window takes a click on whatever it covers.
        Switching the IME off ends the composition (what the user had typed stays) and lets
        keys through as written. It stays off until the request is over: there, a Ctrl+A sent
        right after the IME had been switched on again did not select anything.

        A click leaves the assistant's own windows alone: the user types the next request there.
        Best effort by design: whatever goes wrong here, the input itself must still happen.
        """
        try:
            focus = self._focused_control()
            if not focus or (not own_windows and self._window_pid(focus) == self._own_pid):
                return
            ime = win32.imm32().ImmGetDefaultIMEWnd(focus)
            if ime and self._ime_control(ime, win32.IMC_GETOPENSTATUS, 0):
                self._ime_control(ime, win32.IMC_SETOPENSTATUS, 0)
                if ime not in self._ime_off:
                    self._ime_off.append(ime)
                time.sleep(_IME_SETTLE_S)
        except Exception:
            pass

    def _focused_control(self) -> int:
        """The window with the keyboard focus, or the foreground window when Windows does not say; 0 for none."""
        info = win32.GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        focus = info.hwndFocus if self._user32.GetGUIThreadInfo(0, ctypes.byref(info)) else None
        return focus or self._user32.GetForegroundWindow() or 0

    def _ime_control(self, ime: int, command: int, value: int, timeout_ms: int = _IME_TIMEOUT_MS) -> int | None:
        """Answer of the IME window to WM_IME_CONTROL; None when it does not answer in time, or is gone."""
        answer = win32.ULONG_PTR(0)
        delivered = self._user32.SendMessageTimeoutW(
            ime, win32.WM_IME_CONTROL, command, value, win32.SMTO_ABORTIFHUNG, timeout_ms, ctypes.byref(answer)
        )
        return answer.value if delivered else None

    # --------------------------------------------------------------- clipboard
    @contextmanager
    def _clipboard(self) -> Iterator[None]:
        """Hold the clipboard, waiting briefly while another program has it open."""
        if not _poll(lambda: bool(self._user32.OpenClipboard(None)), _CLIPBOARD_WAIT_S, _CLIPBOARD_RETRY_S):
            raise BackendError(_CLIPBOARD_BUSY)
        try:
            yield
        finally:
            self._user32.CloseClipboard()

    def get_clipboard_text(self) -> str | None:
        with self._clipboard():
            return self._open_clipboard_text()

    def _open_clipboard_text(self) -> str | None:
        """The text on the open clipboard; None when there is none."""
        if not self._user32.IsClipboardFormatAvailable(win32.CF_UNICODETEXT):
            return None
        memory = self._user32.GetClipboardData(win32.CF_UNICODETEXT)
        source = self._kernel32.GlobalLock(memory) if memory else None
        if not source:
            return None
        try:
            # bounded by the block size: the text of another program need not be terminated
            return win32.utf16_until_nul(ctypes.string_at(source, self._kernel32.GlobalSize(memory)))
        finally:
            self._kernel32.GlobalUnlock(memory)

    def set_clipboard_text(self, text: str) -> None:
        """Put ``text`` on the clipboard, kept out of clipboard history and cloud sync.

        A text this backend replaced earlier comes back exactly as private as it was then:
        that is how the executor puts the user's text back after a paste.
        """
        with self._clipboard():
            self._empty_clipboard()
            if not self._put_clipboard(win32.CF_UNICODETEXT, text.encode("utf-16-le", "surrogatepass") + b"\0\0"):
                raise BackendError(_CLIPBOARD_FAILED)
            self._mark_private()
            self._mark_own(*self._replaced.get(self._digest(text), (False, None)))

    def clipboard_is_private(self, is_protected: Callable[[WindowInfo], bool] | None = None) -> bool:
        """Whether the clipboard content must not be handed to the model; never raises.

        Private is content marked as not to be recorded, as password managers do, and content
        whose owner window ``is_protected`` calls protected (the owner is often a hidden window
        of the program that copied: its process is what tells). The assistant's own text
        carries the same marks for another reason and is not private. Content that this backend
        puts back is as private as it was before: what ``restore_clipboard`` restores, and a
        text that ``set_clipboard_text`` writes again after it had replaced it. Content that
        cannot be examined, because another program keeps the clipboard open, counts as private.
        """
        try:
            with self._clipboard():
                known = self._own_content()
                private = known[0] if known is not None else self._marked_private()
            if known is not None:
                owner = known[1]  # put there by this backend: the window it had come from
            else:
                owner = self._owner_info(self._user32.GetClipboardOwner()) if is_protected and not private else None
            return private or (owner is not None and is_protected is not None and bool(is_protected(owner)))
        except Exception:
            log.debug("The clipboard could not be examined; treating it as private", exc_info=True)
            return True

    def clipboard_sequence(self) -> int | None:
        """``GetClipboardSequenceNumber``: Windows counts every change of the clipboard there, this
        backend's own included. It answers 0 to a process that may not use the clipboard (another
        window station), and None says that here."""
        return self._user32.GetClipboardSequenceNumber() or None

    def save_clipboard(self) -> SavedClipboard | None:
        """A copy of everything on the clipboard that ``restore_clipboard`` can put back; None for nothing.

        For a paste of the assistant's own text, which must not cost the user a picture or the
        files they copied. Kept are the formats whose data is a block of memory, up to 96 MB in
        all; see ``win32.keeps_clipboard_format``. Asking for each format makes the program that
        copied render the ones it promised but has not provided yet.
        """
        with self._clipboard():
            formats: list[int] = []
            while len(formats) < _CLIPBOARD_MAX_FORMATS:
                following = self._user32.EnumClipboardFormats(formats[-1] if formats else 0)
                if not following:
                    break
                formats.append(following)
            items: list[tuple[int, bytes]] = []
            total = 0
            name = ctypes.create_unicode_buffer(256)
            for clipboard_format in formats:
                named = self._user32.GetClipboardFormatNameW(clipboard_format, name, len(name)) > 0
                if not win32.keeps_clipboard_format(clipboard_format, name.value if named else ""):
                    continue
                memory = self._user32.GetClipboardData(clipboard_format)
                size = self._kernel32.GlobalSize(memory) if memory else 0
                if not size or total + size > _CLIPBOARD_KEEP_BYTES:
                    continue
                source = self._kernel32.GlobalLock(memory)
                if not source:
                    continue
                try:
                    items.append((clipboard_format, ctypes.string_at(source, size)))
                finally:
                    self._kernel32.GlobalUnlock(memory)
                total += size
            if not items:
                return None
            private, owner = self._content_privacy()
        return SavedClipboard(tuple(items), private, owner)

    def restore_clipboard(self, saved: SavedClipboard | None) -> None:
        """Put back what ``save_clipboard`` returned, kept out of clipboard history like the assistant's text.

        The user's picture is in the history already, from when they copied it.
        """
        if saved is None or not saved.items:
            return
        with self._clipboard():
            self._empty_clipboard()
            marks = {self._user32.RegisterClipboardFormatW(name) for name in (*_CLIPBOARD_PRIVACY_FORMATS, _CLIPBOARD_OWN_FORMAT)}
            outcomes = [self._put_clipboard(number, data) for number, data in saved.items if number not in marks]
            if not any(outcomes):
                raise BackendError(_CLIPBOARD_FAILED)
            self._mark_private()
            self._mark_own(saved.private, saved.owner)

    def _empty_clipboard(self) -> None:
        """Empty the open clipboard for this backend's content, noting how private the text on it was.

        The executor puts the text that a paste replaced back with ``set_clipboard_text``, and
        it must come back as private as it was. Kept is a keyed hash of the text, never the
        text, and only for content that was private or had an owner: the assistant's plain
        text needs no entry, so a long run of pastes cannot push the user's text out.
        """
        text = self._open_clipboard_text()
        if text is not None:
            digest = self._digest(text)
            private, owner = self._content_privacy()
            self._replaced.pop(digest, None)  # a later copy of the same text decides
            if private or owner is not None:
                self._replaced[digest] = (private, owner)
                while len(self._replaced) > _REPLACED_KEEP:
                    del self._replaced[next(iter(self._replaced))]
        if not self._user32.EmptyClipboard():
            raise BackendError(_CLIPBOARD_FAILED)

    def _digest(self, text: str) -> bytes:
        """A hash of clipboard text, keyed per process so that it cannot be looked up in a table of common passwords."""
        readable = text.split("\0", 1)[0]  # what ``get_clipboard_text`` reads of it
        return hashlib.blake2b(readable.encode("utf-16-le", "surrogatepass"), key=self._digest_key, digest_size=16).digest()

    def _content_privacy(self) -> tuple[bool, WindowInfo | None]:
        """(private, owner) of the content of the open clipboard, as ``clipboard_is_private`` judges it."""
        known = self._own_content()
        if known is None:
            known = (self._marked_private(), self._owner_info(self._user32.GetClipboardOwner()))
        return known

    def _mark_private(self) -> None:
        """Keep what was just put on the clipboard out of clipboard history and cloud sync; best effort."""
        for name in _CLIPBOARD_PRIVACY_FORMATS:  # each holds a DWORD 0
            registered = self._user32.RegisterClipboardFormatW(name)
            if registered:
                self._put_clipboard(registered, b"\0\0\0\0")

    def _marked_private(self) -> bool:
        """Whether the open clipboard holds content marked as not to be recorded.

        ``ExcludeClipboardContentFromMonitorProcessing`` counts whatever it holds;
        ``CanIncludeInClipboardHistory`` counts when its DWORD is 0 or cannot be read.
        """
        exclude, history = (self._user32.RegisterClipboardFormatW(name) for name in _CLIPBOARD_PRIVACY_FORMATS[:2])
        if exclude and self._user32.IsClipboardFormatAvailable(exclude):
            return True
        if not history or not self._user32.IsClipboardFormatAvailable(history):
            return False
        memory = self._user32.GetClipboardData(history)
        source = self._kernel32.GlobalLock(memory) if memory and self._kernel32.GlobalSize(memory) >= 4 else None
        if not source:
            return True
        try:
            return ctypes.string_at(source, 4) == b"\0\0\0\0"
        finally:
            self._kernel32.GlobalUnlock(memory)

    def _owner_info(self, owner: int | None) -> WindowInfo | None:
        """The clipboard owner window (``GetClipboardOwner``) described; None for none or one that is gone."""
        if not owner or not self._user32.IsWindow(owner):
            return None
        return self._describe_window(owner, self._class_name(owner), False)

    def _mark_own(self, private: bool, owner: WindowInfo | None) -> None:
        """Tag what was just put on the open clipboard as this backend's, with how private it is.

        The tag is a fresh random token in a format of its own, so that no change by another
        program, however soon after, passes for this backend's.
        """
        token = os.urandom(_TOKEN_BYTES)
        registered = self._user32.RegisterClipboardFormatW(_CLIPBOARD_OWN_FORMAT)
        self._clipboard_mark = (token, private, owner) if registered and self._put_clipboard(registered, token) else None

    def _own_content(self) -> tuple[bool, WindowInfo | None] | None:
        """(private, owner) of the content of the open clipboard if this backend put it there, else None."""
        mark = self._clipboard_mark
        registered = self._user32.RegisterClipboardFormatW(_CLIPBOARD_OWN_FORMAT) if mark else 0
        if not mark or not registered or not self._user32.IsClipboardFormatAvailable(registered):
            return None
        memory = self._user32.GetClipboardData(registered)
        source = self._kernel32.GlobalLock(memory) if memory and self._kernel32.GlobalSize(memory) >= _TOKEN_BYTES else None
        if not source:
            return None
        try:
            token = ctypes.string_at(source, _TOKEN_BYTES)
        finally:
            self._kernel32.GlobalUnlock(memory)
        return (mark[1], mark[2]) if token == mark[0] else None

    def _put_clipboard(self, clipboard_format: int, data: bytes) -> bool:
        """Give ``data`` to the open clipboard; False when Windows refuses."""
        memory = self._kernel32.GlobalAlloc(win32.GMEM_MOVEABLE, len(data))
        if not memory:
            return False
        target = self._kernel32.GlobalLock(memory)
        if target:
            ctypes.memmove(target, data, len(data))
            self._kernel32.GlobalUnlock(memory)
            if self._user32.SetClipboardData(clipboard_format, memory):
                return True  # the clipboard owns the memory now
        self._kernel32.GlobalFree(memory)
        return False

    # ----------------------------------------------------------------- windows
    def list_windows(self) -> list[WindowInfo]:
        return [info for info in self._top_level_windows(app_windows_only=True) if info.title]

    def all_windows(self) -> list[WindowInfo]:
        return self._top_level_windows(app_windows_only=False)

    def _top_level_windows(self, app_windows_only: bool) -> list[WindowInfo]:
        """Top-level windows on the screen, front-most first; with ``app_windows_only`` the Alt+Tab ones.

        On the screen means visible, not cloaked (another virtual desktop, a suspended UWP
        application) and not empty; minimised windows are included.
        """
        handles: list[int] = []

        @win32.WNDENUMPROC
        def collect(window: int, _data: int) -> int:
            handles.append(window)
            return 1

        if not self._user32.EnumWindows(collect, 0):
            raise BackendError("The window list is unavailable (the screen may be locked).")
        front = self._user32.GetForegroundWindow()
        front_root = self._user32.GetAncestor(front, win32.GA_ROOTOWNER) if front else None
        windows: list[WindowInfo] = []
        for handle in handles:  # EnumWindows reports in z-order, front-most first
            if not self._user32.IsWindowVisible(handle) or self._cloaked(handle):
                continue
            class_name = self._class_name(handle)
            if app_windows_only and not win32.is_app_window(
                visible=True,
                owned=bool(self._user32.GetWindow(handle, win32.GW_OWNER)),
                ex_style=self._user32.GetWindowLongW(handle, win32.GWL_EXSTYLE),
                cloaked=False,
                class_name=class_name,
            ):
                continue
            info = self._describe_window(handle, class_name, handle in (front, front_root))
            if info.rect.area:
                windows.append(info)
        return windows

    def foreground_window(self) -> WindowInfo | None:
        window = self._user32.GetForegroundWindow()
        return self._describe_window(window, self._class_name(window), True) if window else None

    def _describe_window(self, window: int, class_name: str, foreground: bool) -> WindowInfo:
        pid = self._window_pid(window)
        if class_name == "ApplicationFrameWindow":
            # A UWP application lives in a frame owned by ApplicationFrameHost.exe; its own
            # process owns the CoreWindow child. Report that process, so Calculator is Calculator.
            core = self._user32.FindWindowExW(window, None, "Windows.UI.Core.CoreWindow", None)
            pid = (self._window_pid(core) if core else 0) or pid
        return WindowInfo(
            handle=window,
            title=self._title(window),
            app=self._process_names.get(pid, self._process_name),
            rect=self._frame_rect(window),
            minimized=bool(self._user32.IsIconic(window)),
            maximized=bool(self._user32.IsZoomed(window)),
            foreground=foreground,
            pid=pid,
            class_name=class_name,
            translucent=self._translucent(window, class_name),
        )

    def _translucent(self, window: int, class_name: str) -> bool:
        """Whether a window lets what is behind it show through: a layered window, unless it is
        set to full opacity (``win32.layered_window_translucent``), and always a window of a
        class in ``win32.SEE_THROUGH_WINDOW_CLASSES`` (Windows Terminal, whatever its opacity).
        Other windows that DWM makes see-through without layering (blur behind, acrylic,
        DirectComposition content with alpha) cannot be told from opaque ones and count as opaque."""
        if class_name in win32.SEE_THROUGH_WINDOW_CLASSES:
            return True
        if not self._user32.GetWindowLongW(window, win32.GWL_EXSTYLE) & win32.WS_EX_LAYERED:
            return False
        alpha, flags = win32.BYTE(0), win32.DWORD(0)
        if not self._user32.GetLayeredWindowAttributes(window, None, ctypes.byref(alpha), ctypes.byref(flags)):
            return win32.layered_window_translucent(None)
        return win32.layered_window_translucent((alpha.value, flags.value))

    def _class_name(self, window: int) -> str:
        name = ctypes.create_unicode_buffer(256)
        return name.value if self._user32.GetClassNameW(window, name, len(name)) else ""

    def _title(self, window: int) -> str:
        # InternalGetWindowText reads the caption from the window manager. GetWindowText would send
        # a message to windows of this process and wait for the UI thread to answer.
        title = ctypes.create_unicode_buffer(512)
        return title.value if self._user32.InternalGetWindowText(window, title, len(title)) else ""

    def _cloaked(self, window: int) -> bool:
        cloaked = win32.DWORD(0)
        result = self._dwmapi.DwmGetWindowAttribute(
            window, win32.DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
        )
        return result == 0 and cloaked.value != 0

    def _frame_rect(self, window: int) -> Rect:
        """Visible bounds; GetWindowRect also covers the invisible resize border."""
        box = win32.RECT()
        from_dwm = self._dwmapi.DwmGetWindowAttribute(
            window, win32.DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(box), ctypes.sizeof(box)
        )
        if from_dwm != 0 and not self._user32.GetWindowRect(window, ctypes.byref(box)):
            return Rect(0, 0, 0, 0)
        return Rect(box.left, box.top, box.right - box.left, box.bottom - box.top)

    def _process_name(self, pid: int) -> str:
        """Executable name of a process ("notepad.exe"); "" when Windows does not tell."""
        process = self._kernel32.OpenProcess(win32.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return ""
        try:
            path = ctypes.create_unicode_buffer(32768)
            length = win32.DWORD(len(path))
            if not self._kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(length)):
                return ""
            return PureWindowsPath(path.value).name
        finally:
            self._kernel32.CloseHandle(process)

    def focus_window(self, handle: int) -> bool:
        if not handle or not self._user32.IsWindow(handle):
            return False
        if self._user32.IsIconic(handle):
            # asynchronous, so that a hung application cannot hang this thread
            self._user32.ShowWindowAsync(handle, win32.SW_RESTORE)
            _poll(lambda: not self._user32.IsIconic(handle), _RESTORE_WAIT_S)
        self._user32.SetForegroundWindow(handle)
        if self._wait_foreground(handle):
            return True
        # Windows lifts its foreground lock when ALT is pressed. The unassigned key in between
        # keeps the ALT tap from opening the menu bar of the window that receives it.
        alt = self._vk_press(win32.VK_MENU, False, self._keyboard_layout())
        mask = win32.key_input(win32.VK_UNASSIGNED, 0, 0)
        mask_up = win32.key_input(win32.VK_UNASSIGNED, 0, win32.KEYEVENTF_KEYUP)
        try:
            self._send([alt.down, mask, mask_up, alt.up])
        except BackendError:
            self._release_quietly([mask_up, alt.up])  # ALT must not stay down if only part went through
        self._let_go["alt"] = time.monotonic()  # the agent's own, should a slow hook still show it down
        self._user32.SetForegroundWindow(handle)
        if self._wait_foreground(handle):
            return True
        if self._responds(handle):
            self._activate_attached(handle)
        return self._wait_foreground(handle)

    def _wait_foreground(self, handle: int) -> bool:
        """Success means the window, or a dialog it owns, really is the foreground window."""

        def in_front() -> bool:
            front = self._user32.GetForegroundWindow()
            if not front:
                return False
            return front == handle or self._user32.GetAncestor(front, win32.GA_ROOTOWNER) == self._user32.GetAncestor(
                handle, win32.GA_ROOTOWNER
            )

        return _poll(in_front, _FOREGROUND_WAIT_S)

    def _responds(self, window: int) -> bool:
        answer = win32.ULONG_PTR(0)
        return bool(
            self._user32.SendMessageTimeoutW(
                window, win32.WM_NULL, 0, 0, win32.SMTO_ABORTIFHUNG, _HUNG_PROBE_MS, ctypes.byref(answer)
            )
        )

    def _activate_attached(self, handle: int) -> None:
        """Last resort: share the input state of the foreground and target threads to activate."""
        own = self._kernel32.GetCurrentThreadId()
        front = self._user32.GetForegroundWindow()
        threads = {self._user32.GetWindowThreadProcessId(window, None) for window in (front, handle) if window}
        attached: list[int] = []
        try:
            for thread in threads - {0, own}:
                if self._user32.AttachThreadInput(own, thread, True):
                    attached.append(thread)
            self._user32.BringWindowToTop(handle)
            self._user32.SetForegroundWindow(handle)
        finally:
            for thread in attached:
                self._user32.AttachThreadInput(own, thread, False)

    # ------------------------------------------------------------------- shell
    def open_target(self, target: str) -> None:
        """See ``DesktopBackend.open_target``; ``win32.target_kind`` tells a path from a name or a URI.

        A path is normalised by GetFullPathNameW as Windows itself does it (relative to the
        current directory, "/" read as "\\", "." and ".." resolved, trailing dots and spaces
        dropped) and must then exist for GetFileAttributesW. "~" is not expanded: Windows has
        no such convention, so "~\\Documents" is looked for in a folder called "~".
        """
        target = win32.unquote_target(target)
        if not target:
            raise BackendError("Nothing to open: the target is empty.")
        if "\0" in target:  # Windows would read the target only up to it: "C:\\x\\setup\\0.txt" names C:\\x\\setup
            raise BackendError("Nothing to open: the target contains a NUL character.")
        kind = win32.target_kind(target)
        if kind != "uri" and '"' in target:  # the policy judged it without them; no file name holds one
            raise BackendError(_QUOTES_INSIDE.format(target=target))
        if kind == "path":
            self._open_path(target)
            return
        code = self._shell_execute(target)
        if code == 0:
            return
        if code not in win32.NOT_FOUND_ERRORS:
            raise BackendError(win32.shell_error_message(target, code))
        # Not a file, folder, URL or registered program: try it as an application's display name.
        # A shortcut with exactly that name is opened right away. Anything vaguer is decided among
        # all applications, so that "word" never opens WordPad while Word comes from the Store.
        shortcuts = _start_menu_shortcuts()
        matches = win32.match_apps(target, shortcuts, exact=True) or win32.match_apps(
            target, shortcuts + self._start_app_entries()
        )
        if len(matches) > 1:
            names = ", ".join(name for name, _target in matches[:6])
            raise BackendError(f"Several applications match {target!r}: {names}. Use the exact name.")
        if matches:
            code = self._shell_execute(matches[0][1])
            if code == 0:
                return
            if code not in win32.NOT_FOUND_ERRORS:
                raise BackendError(win32.shell_error_message(matches[0][0], code))
        raise BackendError(f"Could not find anything named {target!r} to open.")

    def _open_path(self, target: str) -> None:
        """Open what exists at a path, by its full path, and never a program of the same name.

        For a name the shell would first look for "setup.exe", "setup.bat", "setup.lnk" ...
        next to "C:\\x\\setup" and run what it finds, also when "C:\\x\\setup" is a folder. A
        folder, and a file the shell sees no extension on, are therefore handed over as their
        item ID list, which names that very item. Where nothing exists the shell is not asked
        at all, and the target is not tried as an application name either.
        """
        found = self._locate(target)
        if found is None:
            raise BackendError(f"Nothing exists at {target!r}.")
        path, folder = found
        code = self._shell_execute(path, by_item=folder or not win32.has_extension(path))
        if code == 0:
            return
        if code in win32.NOT_FOUND_ERRORS:  # gone meanwhile, or nothing the shell can open
            raise BackendError(f"Nothing exists at {target!r}.")
        raise BackendError(win32.shell_error_message(target, code))

    def _locate(self, target: str) -> tuple[str, bool] | None:
        """(full path, whether it is a folder) of what exists at the path ``target``; None for nothing.

        Asked on a short-lived thread and given up on after a while: a path on a network share
        that does not answer keeps GetFileAttributesW waiting for a long time.
        """
        outcome: list[tuple[str, int]] = []

        def run() -> None:
            full = ctypes.create_unicode_buffer(win32.MAX_FULL_PATH)
            length = self._kernel32.GetFullPathNameW(target, len(full), full, None)
            if 0 < length < len(full):
                outcome.append((full.value, self._kernel32.GetFileAttributesW(full.value)))

        thread = threading.Thread(target=run, name="hayate-path", daemon=True)
        thread.start()
        thread.join(_PATH_TIMEOUT_S)
        if thread.is_alive():
            raise BackendError(
                f"Windows did not tell in time whether anything exists at {target!r}; a network location may be unreachable."
            )
        if not outcome or outcome[0][1] == win32.INVALID_FILE_ATTRIBUTES:
            return None
        path, attributes = outcome[0]
        return path, bool(attributes & win32.FILE_ATTRIBUTE_DIRECTORY)

    def _shell_execute(self, file: str, *, by_item: bool = False) -> int:
        """Open ``file`` with the shell exactly as given; 0 or the Win32 error code.

        ``file`` is the whole ``lpFile`` and there are no parameters, so a target can never
        smuggle in a command line. With ``by_item`` the shell gets the item ID list of ``file``
        (a full path that exists) instead: it opens that very folder or file and looks for no
        program of the same name. The call runs on a short-lived thread in a single-threaded
        apartment, which is what Microsoft documents for ShellExecuteEx (this worker is
        multithreaded), and is given up on after a while: a UAC prompt blocks it until the
        user answers.
        """
        outcome: list[int] = []

        def run() -> None:
            ole32 = win32.ole32()
            flags = win32.COINIT_APARTMENTTHREADED | win32.COINIT_DISABLE_OLE1DDE
            initialised = ole32.CoInitializeEx(None, flags) >= 0
            try:
                outcome.append(_execute(file, by_item))
            finally:
                if initialised:
                    ole32.CoUninitialize()

        thread = threading.Thread(target=run, name="hayate-shell", daemon=True)
        thread.start()
        thread.join(_SHELL_TIMEOUT_S)
        if thread.is_alive():
            raise BackendError("Windows has not finished opening it; a security prompt may be waiting for the user.")
        return outcome[0] if outcome else win32.ERROR_GEN_FAILURE

    def _start_app_entries(self) -> list[tuple[str, str]]:
        """(display name, shell target) of the Start-menu applications, Store apps included.

        Asking PowerShell takes seconds, so the answer is kept; it is refreshed now and then
        because applications get installed while the assistant runs.
        """
        now = time.monotonic()
        if self._start_apps is None or now >= self._start_apps_until:
            listed = _query_start_apps()
            if listed or self._start_apps is None:
                self._start_apps = listed
            self._start_apps_until = now + (_START_APPS_KEEP_S if listed else _START_APPS_RETRY_S)
        return self._start_apps

    # ----------------------------------------------------------- accessibility
    def element_at(self, x: int, y: int) -> ElementInfo | None:
        client = self._uia_client()
        if client is None:
            return None
        window = self._user32.WindowFromPoint(win32.POINT(x, y))
        if not window:
            return client.element_at(x, y, 0)
        return client.element_at(x, y, self._window_pid(window), self._chromium_rect(window))

    def focused_element(self) -> ElementInfo | None:
        client = self._uia_client()
        if client is None:
            return None
        window = self._user32.GetForegroundWindow()
        if not window:
            return client.focused_element(0)
        return client.focused_element(self._window_pid(window), self._chromium_rect(window))

    def access_key_controls(self) -> list[ElementInfo] | None:
        """The enabled buttons, split buttons, check boxes and menu items that a letter or
        Alt+letter can press now, with their access keys (see ``win_uia.UiaClient.access_key_controls``):
        those of the classic pop-up menu on the screen if there is one, else those of the menu
        that has the keyboard focus or of the foreground window. Returns within about
        ``win_uia.ACCESS_KEY_BUDGET_S``: all of them, [] only when a complete search found none,
        and None when that is not known (no UI Automation, no foreground window to search, no
        answer in time, a search that failed, too many controls, the focus in a menu that was
        not found); never a part, nor another window's controls, that would pass for the whole.
        """
        client = self._uia_client()
        if client is None:
            return None
        menu = self._open_menu()
        window = menu or self._user32.GetForegroundWindow()
        if not window:  # a switch between windows, or the lock screen: whose keys they are is not known
            return None
        return client.access_key_controls(window, self._window_pid(window), menu=bool(menu), dpi_context=self._dpi_context)

    def _open_menu(self) -> int:
        """The front-most classic pop-up menu on the screen (a visible "#32768" window), or 0.

        Windows keeps such a window around while no menu is open, hidden: visibility decides.
        """
        menu = self._user32.FindWindowExW(None, None, win32.MENU_WINDOW_CLASS, None)
        for _ in range(_MENU_SEARCH_LIMIT):
            if not menu:
                break
            if self._user32.IsWindowVisible(menu):
                return menu
            menu = self._user32.FindWindowExW(None, menu, win32.MENU_WINDOW_CLASS, None)
        return 0

    def _chromium_rect(self, window: int) -> Rect | None:
        """Where ``window`` is if a Chromium-based program owns it, for telling its placeholder answer; else None."""
        if not win_uia.is_chromium_window(self._class_name(window)):
            return None
        box = win32.RECT()
        if not self._user32.GetWindowRect(window, ctypes.byref(box)):
            return Rect(0, 0, 0, 0)  # gone meanwhile: no element fills it
        return Rect(box.left, box.top, box.right - box.left, box.bottom - box.top)

    def _uia_client(self) -> win_uia.UiaClient | None:
        if self._uia is None and not self._uia_unavailable:
            self._uia = win_uia.create_client()
            self._uia_unavailable = self._uia is None
        return self._uia

    # --------------------------------------------------------------- lifecycle
    def close(self) -> None:
        for press in self._held.values():
            self._release_quietly(press.up_events())
        self._held.clear()
        self.restore_input()
        self._drop_grabber()
        if self._uia is not None:
            self._uia.close()
        self._uia, self._uia_unavailable = None, True


def _execute(file: str, by_item: bool) -> int:
    """One ShellExecuteEx call for ``WindowsBackend._shell_execute``; 0 or the Win32 error code."""
    shell32 = win32.shell32()
    info = win32.SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = win32.SEE_MASK_NOASYNC | win32.SEE_MASK_FLAG_NO_UI
    info.nShow = win32.SW_SHOWNORMAL
    item = None
    if by_item:
        item = shell32.ILCreateFromPathW(file)
        if not item:
            return win32.ERROR_FILE_NOT_FOUND  # the shell cannot name it (it went away meanwhile)
        info.fMask |= win32.SEE_MASK_IDLIST
        info.lpIDList = item
    else:
        info.lpFile = file
    try:
        if shell32.ShellExecuteExW(ctypes.byref(info)):
            return 0
        return ctypes.get_last_error() or win32.ERROR_GEN_FAILURE
    finally:
        if item:
            shell32.ILFree(item)


def _start_menu_shortcuts() -> list[tuple[str, str]]:
    """(display name, path) of every shortcut in the all-users and per-user Start menus."""
    paths: list[str] = []
    for variable in ("ProgramData", "AppData"):
        base = os.environ.get(variable)
        if base:
            programs = os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs")
            for folder, _folders, files in os.walk(programs):
                paths.extend(os.path.join(folder, name) for name in files if name.lower().endswith(".lnk"))
    return win32.shortcut_entries(paths)


def _query_start_apps() -> list[tuple[str, str]]:
    """Ask PowerShell for the Start-menu applications; [] when that fails.

    The names are the localised ones the Start menu shows ("メモ帳", "電卓"), which file names
    of shortcuts are not. Each target opens through the shell's AppsFolder.
    """
    powershell = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    try:
        finished = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", win32.START_APPS_COMMAND],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_START_APPS_TIMEOUT_S,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("The Start-menu applications could not be listed: %s", type(error).__name__)
        return []
    apps = [(name, "shell:AppsFolder\\" + app_id) for name, app_id in win32.parse_start_apps(finished.stdout)]
    if not apps:
        log.warning("PowerShell listed no Start-menu applications (exit code %d)", finished.returncode)
    return apps
