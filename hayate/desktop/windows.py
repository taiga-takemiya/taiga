"""Windows desktop backend: SendInput, GDI capture through mss, Win32 window management.

All coordinates are physical pixels of the virtual desktop, which only holds in a
per-monitor DPI aware process: the constructor makes the process aware and records the
outcome in ``dpi_awareness``. An instance belongs to one worker thread; ``poll_user_input``
alone may be called from another thread.

Importing this module is harmless on any OS. Constructing ``WindowsBackend`` needs Windows.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any, Callable, Generic, Iterator, Sequence, TypeVar

from PIL import Image

from . import win32, win_uia
from .base import BackendError, DesktopBackend, ElementInfo, Monitor, MouseButton, Rect, UserInput, WindowInfo

_T = TypeVar("_T")

_BLOCKED = "Input was blocked by Windows (the target may run as administrator)."
_ELEVATED = (
    "This window belongs to a program running as administrator, which the assistant cannot control. "
    "Ask the user to do this step."
)
_LOCKED = "The screen is locked or showing a Windows security prompt. Wait for the user."
_USER_MODIFIER = "The user is holding a modifier key; nothing was typed."
_CLIPBOARD_BUSY = "The clipboard is in use by another program."
_CLIPBOARD_FAILED = "The clipboard could not be changed."

#: Registered clipboard formats that keep a clipboard change out of the Windows clipboard
#: history and out of cloud sync.
_CLIPBOARD_PRIVACY_FORMATS = (
    "ExcludeClipboardContentFromMonitorProcessing",
    "CanIncludeInClipboardHistory",
    "CanUploadToCloudClipboard",
)

_MONITOR_CACHE_S = 1.0
_PROCESS_CACHE_S = 10.0  # elevation and executable name per process id
_USER_MODIFIER_WAIT_S = 1.5
_NO_FOREGROUND_WAIT_S = 0.3  # a switch between windows reports "no foreground window" briefly
_CLIPBOARD_WAIT_S = 0.3
_CLIPBOARD_RETRY_S = 0.03
_TEXT_BATCH = 100  # typing steps per SendInput call; each step is a key-down and a key-up
_IME_TIMEOUT_MS = 100
_IME_REOPEN_DELAY_S = 0.03
_IME_SETTLE_S = 0.1  # for a composition to end and the IME's suggestion window to leave the screen
_IME_QUIET_S = 1.0  # agent input closer together than this leaves the user no time to type
_RESTORE_WAIT_S = 0.5
_FOREGROUND_WAIT_S = 0.6
_HUNG_PROBE_MS = 200
_SHELL_TIMEOUT_S = 20.0
_START_APPS_TIMEOUT_S = 6.0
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


@dataclass
class _Press:
    """What was injected for a held key, so that ``key_up`` mirrors ``key_down`` exactly."""

    down: win32.INPUT
    up: win32.INPUT
    shift: "_Press | None" = None  # Shift pressed around the key because its character needs it
    ime_window: int = 0  # IME that was closed for this key and is opened again on release

    def down_events(self) -> list[win32.INPUT]:
        return [self.shift.down, self.down] if self.shift else [self.down]

    def up_events(self) -> list[win32.INPUT]:
        return [self.up, self.shift.up] if self.shift else [self.up]


class WindowsBackend(DesktopBackend):
    name = "windows"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise BackendError("The Windows backend only runs on Windows.")
        #: "per_monitor_v2" or "per_monitor" when coordinates can be trusted on every monitor
        self.dpi_awareness = win32.ensure_dpi_awareness()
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
        self._ime_seen: tuple[int, float] = (0, 0.0)  # IME window the agent last dealt with, and when
        self._out_of_reach: _TimedCache[bool] = _TimedCache(_PROCESS_CACHE_S)
        self._process_names: _TimedCache[str] = _TimedCache(_PROCESS_CACHE_S)
        self._start_apps: list[tuple[str, str]] | None = None
        self._start_apps_until = 0.0
        self._uia: win_uia.UiaClient | None = None
        self._uia_unavailable = False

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
        self._finish_composition()  # the IME's suggestion window may cover the very spot to click
        self._check_pointer_target()
        self._send([win32.mouse_input(down)])

    def mouse_up(self, button: MouseButton = "left") -> None:
        _down, up = win32.button_flags(button, self._buttons_swapped())
        self._send([win32.mouse_input(up)])

    def scroll(self, dx: int, dy: int) -> None:
        events = [win32.mouse_input(flags, data=data) for flags, data in win32.scroll_events(dx, dy)]
        if events:
            self._send(events)

    def _buttons_swapped(self) -> bool:
        return bool(self._user32.GetSystemMetrics(win32.SM_SWAPBUTTON))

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
        self._wait_for_user_modifiers()
        self._check_keyboard_target()
        press = self._plan_press(key)
        if (key == "space" or len(key) == 1) and not self._agent_modifiers() & {"ctrl", "alt", "win"}:
            press.ime_window = self._close_ime()  # an open IME would start a composition
        else:
            self._finish_composition()
        try:
            self._send(press.down_events())
        except BackendError:
            self._release_quietly(press.up_events())  # a partly inserted press must not leave Shift down
            self._open_ime(press.ime_window)
            raise
        self._held[key] = press

    def key_up(self, key: str) -> None:
        press = self._held.get(key)
        if press is None:
            return
        self._send(press.up_events())
        del self._held[key]
        if press.ime_window:
            time.sleep(_IME_REOPEN_DELAY_S)  # let the application read the key before the IME is back
            self._open_ime(press.ime_window)

    def type_text(self, text: str) -> None:
        steps = win32.text_to_events(text)
        if not steps:
            return
        self._wait_for_user_modifiers()
        self._check_keyboard_target()
        self._finish_composition()
        layout = self._keyboard_layout()
        for batch in win32.batch_text_events(steps, _TEXT_BATCH):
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

    def _wait_for_user_modifiers(self) -> None:
        """Typing while the human holds Ctrl, Alt or Win would trigger shortcuts instead."""

        def released() -> bool:
            ours = self._agent_modifiers()
            return not any(
                self._user32.GetAsyncKeyState(vk) & 0x8000
                for name, vks in win32.MODIFIER_VKS.items()
                if name not in ours
                for vk in vks
            )

        if not _poll(released, _USER_MODIFIER_WAIT_S, 0.01):
            raise BackendError(_USER_MODIFIER)

    def _check_keyboard_target(self) -> None:
        """Refuse to type on the lock screen or into a window that input cannot reach."""
        if _poll(lambda: bool(self._user32.GetForegroundWindow()), _NO_FOREGROUND_WAIT_S):
            window = self._user32.GetForegroundWindow()
            if window:
                self._check_controllable(self._window_pid(window))
        elif not self._on_default_desktop():
            raise BackendError(_LOCKED)

    # The IME steps are best effort by design: whatever goes wrong in them, the input itself
    # must still happen.
    def _finish_composition(self) -> None:
        """End what the user was typing through an IME before the agent clicks or types.

        Seen with the Japanese IME on the test machines: while a composition is unfinished,
        typed text and shortcuts such as Ctrl+A go into it, and a click on the control below
        does not arrive. Closing the IME ends the composition; it is switched on again
        afterwards because that is how the user left it, and idle it lets typed text through.
        """
        try:
            ime = self._focused_ime()
            if ime and self._user_may_have_typed(ime) and self._ime_control(ime, win32.IMC_GETOPENSTATUS, 0):
                self._ime_control(ime, win32.IMC_SETOPENSTATUS, 0)
                time.sleep(_IME_SETTLE_S)
                self._ime_control(ime, win32.IMC_SETOPENSTATUS, 1)
        except Exception:
            pass

    def _close_ime(self) -> int:
        """Close the IME of the focused control if it is open; returns its window, else 0."""
        try:
            ime = self._focused_ime()
            unfinished = bool(ime) and self._user_may_have_typed(ime)
            if ime and self._ime_control(ime, win32.IMC_GETOPENSTATUS, 0):
                self._ime_control(ime, win32.IMC_SETOPENSTATUS, 0)
                if unfinished:
                    time.sleep(_IME_SETTLE_S)
                return ime
        except Exception:
            pass
        return 0

    def _focused_ime(self) -> int:
        """The IME window serving the control that has the keyboard focus; 0 without one."""
        info = win32.GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        focus = info.hwndFocus if self._user32.GetGUIThreadInfo(0, ctypes.byref(info)) else None
        target = focus or self._user32.GetForegroundWindow()
        return (win32.imm32().ImmGetDefaultIMEWnd(target) if target else None) or 0

    def _user_may_have_typed(self, ime: int) -> bool:
        """Whether the user had time to start a composition since the agent last used this IME.

        Keeps a run of clicks and keystrokes from switching the IME off and on at every step.
        """
        now = time.monotonic()
        last_ime, last_time = self._ime_seen
        self._ime_seen = (ime, now)
        return ime != last_ime or now - last_time > _IME_QUIET_S

    def _open_ime(self, ime: int) -> None:
        if ime:
            try:
                self._ime_control(ime, win32.IMC_SETOPENSTATUS, 1)
            except Exception:  # best effort, like closing it
                pass

    def _ime_control(self, ime: int, command: int, value: int) -> int:
        """Answer of the IME window to WM_IME_CONTROL; 0 when it does not answer in time."""
        answer = win32.ULONG_PTR(0)
        delivered = self._user32.SendMessageTimeoutW(
            ime, win32.WM_IME_CONTROL, command, value, win32.SMTO_ABORTIFHUNG, _IME_TIMEOUT_MS, ctypes.byref(answer)
        )
        return answer.value if delivered else 0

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
        with self._clipboard():
            if not self._user32.EmptyClipboard():
                raise BackendError(_CLIPBOARD_FAILED)
            if not self._put_clipboard(win32.CF_UNICODETEXT, text.encode("utf-16-le", "surrogatepass") + b"\0\0"):
                raise BackendError(_CLIPBOARD_FAILED)
            for name in _CLIPBOARD_PRIVACY_FORMATS:  # each holds a DWORD 0; best effort
                registered = self._user32.RegisterClipboardFormatW(name)
                if registered:
                    self._put_clipboard(registered, b"\0\0\0\0")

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
            if not self._user32.IsWindowVisible(handle):
                continue
            class_name = self._class_name(handle)
            if not win32.is_app_window(
                visible=True,
                owned=bool(self._user32.GetWindow(handle, win32.GW_OWNER)),
                ex_style=self._user32.GetWindowLongW(handle, win32.GWL_EXSTYLE),
                cloaked=self._cloaked(handle),
                class_name=class_name,
            ):
                continue
            info = self._describe_window(handle, class_name, handle in (front, front_root))
            if info.title and info.rect.area:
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
        )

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
        target = target.strip()
        if not target:
            raise BackendError("Nothing to open: the target is empty.")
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

    def _shell_execute(self, file: str) -> int:
        """Open ``file`` with the shell exactly as given; 0 or the Win32 error code.

        ``file`` is the whole ``lpFile`` and there are no parameters, so a target can never
        smuggle in a command line. The call runs on a short-lived thread in a single-threaded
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
                info = win32.SHELLEXECUTEINFOW()
                info.cbSize = ctypes.sizeof(info)
                info.fMask = win32.SEE_MASK_NOASYNC | win32.SEE_MASK_FLAG_NO_UI
                info.lpFile = file
                info.nShow = win32.SW_SHOWNORMAL
                if win32.shell32().ShellExecuteExW(ctypes.byref(info)):
                    outcome.append(0)
                else:
                    outcome.append(ctypes.get_last_error() or win32.ERROR_GEN_FAILURE)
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

        Asking PowerShell takes about a second, so the answer is kept; it is refreshed now and
        then because applications get installed while the assistant runs.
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
        return client.element_at(x, y, self._window_pid(window) if window else 0)

    def focused_element(self) -> ElementInfo | None:
        client = self._uia_client()
        if client is None:
            return None
        window = self._user32.GetForegroundWindow()
        return client.focused_element(self._window_pid(window) if window else 0)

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
        self._drop_grabber()
        if self._uia is not None:
            self._uia.close()
        self._uia, self._uia_unavailable = None, True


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
    except (OSError, subprocess.SubprocessError):
        return []
    return [(name, "shell:AppsFolder\\" + app_id) for name, app_id in win32.parse_start_apps(finished.stdout)]
