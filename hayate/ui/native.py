"""The few Win32 calls the UI shell needs, through ctypes.

Every function is safe to call on any platform: off Windows it returns False / None /
0 or does nothing, so callers never need their own platform checks. Nothing happens at
import time; the DLLs are loaded and prototyped on first use. Handles are pointer
sized, so every function gets explicit ``argtypes`` / ``restype``.

All rectangles are physical pixels (Qt makes the process per-monitor-v2 DPI aware).
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import sys
import threading
from ctypes import wintypes
from types import SimpleNamespace

from ..desktop import win32
from ..desktop.base import Rect

log = logging.getLogger("hayate.native")

WDA_EXCLUDEFROMCAPTURE = 0x00000011
MIN_BUILD_CAPTURE_EXCLUSION = 19041  # Windows 10 2004; older builds show a black box instead
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
ASFW_ANY = 0xFFFFFFFF  # AllowSetForegroundWindow: any process (the running Hayate's id is not known here)

_HRESULT = ctypes.c_long  # plain integer: a failing HRESULT must not raise

#: GetSysColor indices of the colours a Windows contrast theme sets, in its pairs: text on
#: window, highlighted text on highlight, hyperlinks and disabled text on window. Windows 10
#: and 11 support only these and the button pair (Microsoft's GetSysColor documentation).
SYSTEM_COLOURS = (
    ("window", 5),  # COLOR_WINDOW
    ("window_text", 8),  # COLOR_WINDOWTEXT
    ("highlight", 13),  # COLOR_HIGHLIGHT
    ("highlight_text", 14),  # COLOR_HIGHLIGHTTEXT
    ("gray_text", 17),  # COLOR_GRAYTEXT
    ("hotlight", 26),  # COLOR_HOTLIGHT
)

TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_TYPE = 18  # TOKEN_INFORMATION_CLASS.TokenElevationType
TOKEN_ELEVATION = 20  # TOKEN_INFORMATION_CLASS.TokenElevation
ELEVATION_TYPE_DEFAULT = 1  # TokenElevationTypeDefault: no limited token beside this one (2 = full, 3 = limited)


def is_windows() -> bool:
    return sys.platform == "win32"


@functools.cache
def _api() -> SimpleNamespace | None:
    """user32 / dwmapi / shell32 / kernel32 / advapi32 with prototypes, or None off Windows."""
    if not is_windows():
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    # Instances of our own: the prototypes set here do not reach other modules' kernel32.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    def proto(function, restype, *argtypes):
        function.restype = restype
        function.argtypes = list(argtypes)

    proto(user32.GetSysColor, wintypes.DWORD, ctypes.c_int)
    proto(kernel32.GetCurrentProcess, wintypes.HANDLE)
    proto(kernel32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
    proto(advapi32.OpenProcessToken, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    proto(
        advapi32.GetTokenInformation, wintypes.BOOL,
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    proto(user32.SetWindowDisplayAffinity, wintypes.BOOL, wintypes.HWND, wintypes.DWORD)
    proto(user32.GetWindowRect, wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    proto(user32.GetForegroundWindow, wintypes.HWND)
    proto(user32.GetWindowThreadProcessId, wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    proto(user32.GetAsyncKeyState, ctypes.c_short, ctypes.c_int)
    proto(user32.RegisterHotKey, wintypes.BOOL, wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
    proto(user32.UnregisterHotKey, wintypes.BOOL, wintypes.HWND, ctypes.c_int)
    proto(user32.AllowSetForegroundWindow, wintypes.BOOL, wintypes.DWORD)
    proto(dwmapi.DwmSetWindowAttribute, _HRESULT, wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    proto(dwmapi.DwmGetWindowAttribute, _HRESULT, wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    proto(dwmapi.DwmFlush, _HRESULT)
    proto(shell32.SetCurrentProcessExplicitAppUserModelID, _HRESULT, wintypes.LPCWSTR)
    return SimpleNamespace(user32=user32, dwmapi=dwmapi, shell32=shell32, kernel32=kernel32, advapi32=advapi32)


def _last_error() -> int:
    """The calling thread's last Win32 error code (0 where there is none to ask for)."""
    get = getattr(ctypes, "get_last_error", None)
    return int(get()) if get is not None else 0


def windows_build() -> int:
    """The Windows build number (19041 = Windows 10 2004, 22000 = Windows 11); 0 off Windows."""
    if not is_windows():
        return 0
    return int(sys.getwindowsversion().build)


def exclude_from_capture(hwnd: int) -> bool:
    """Keep a top-level window of this process out of screenshots and screen sharing.

    The window stays visible on the monitor. False when Windows refuses, or on builds
    where the call would blank the window to a black box instead of removing it.
    """
    api = _api()
    if api is None or not hwnd or windows_build() < MIN_BUILD_CAPTURE_EXCLUSION:
        return False
    if api.user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE):
        return True
    log.warning("SetWindowDisplayAffinity failed (error %d)", _last_error())
    return False


def round_corners(hwnd: int) -> None:
    """Ask Windows 11 to round the corners of a frameless window (a hint; errors are ignored)."""
    api = _api()
    if api is None or not hwnd:
        return
    preference = ctypes.c_int(DWMWCP_ROUND)
    api.dwmapi.DwmSetWindowAttribute(
        wintypes.HWND(hwnd), DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(preference), ctypes.sizeof(preference),
    )


def window_rect(hwnd: int) -> Rect | None:
    """Visible bounds of a window (without the invisible resize border), or None."""
    api = _api()
    if api is None or not hwnd:
        return None
    rect = wintypes.RECT()
    # Physical pixels, as the desktop backend reads them, also where something holds this process
    # below per-monitor DPI awareness: GetWindowRect is scaled then (win32.physical_pixels).
    with win32.physical_pixels():
        result = api.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect),
        )
        if result != 0 or rect.right <= rect.left or rect.bottom <= rect.top:
            # DWM has no bounds for a window that is not shown yet: the plain rectangle then.
            if not api.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
                return None
    if rect.right <= rect.left or rect.bottom <= rect.top:
        return None
    return Rect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def foreground_handle() -> int | None:
    """Handle of the foreground window when it belongs to another process, else None."""
    api = _api()
    if api is None:
        return None
    hwnd = api.user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    api.user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    if pid.value == 0 or pid.value == os.getpid():
        return None
    return int(hwnd)


_flush_busy = threading.Lock()


def dwm_flush(timeout: float = 0.1) -> None:
    """Wait for the next desktop composition, but never longer than ``timeout`` seconds.

    ``DwmFlush`` can block for a long time while the display is asleep, so it runs on
    a helper thread; while one call is still stuck, later calls return at once.
    """
    api = _api()
    if api is None or not _flush_busy.acquire(blocking=False):
        return

    def flush() -> None:
        try:
            api.dwmapi.DwmFlush()
        finally:
            _flush_busy.release()

    thread = threading.Thread(target=flush, name="hayate-dwm-flush", daemon=True)
    try:
        thread.start()
    except RuntimeError:  # no more threads: skip this wait rather than block every later one
        _flush_busy.release()
        return
    thread.join(timeout)


def set_app_id(app_id: str) -> None:
    """Give the process its own taskbar identity (otherwise it is grouped under Python)."""
    api = _api()
    if api is None:
        return
    result = api.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    if result != 0:
        log.debug("SetCurrentProcessExplicitAppUserModelID failed (0x%08X)", result & 0xFFFFFFFF)


def allow_set_foreground() -> None:
    """Let another process bring its window to the front (we were just started by the user).

    A second start calls this before it asks the running Hayate for its panel: Windows lets
    only the process the user is working with take the foreground, and hands that right on.
    """
    api = _api()
    if api is None:
        return
    if not api.user32.AllowSetForegroundWindow(ASFW_ANY):
        log.debug("AllowSetForegroundWindow failed (error %d)", _last_error())


def is_elevated() -> bool:
    """Does this process run with raised rights (「管理者として実行」)? False off Windows or when unknown.

    The fallback for when no desktop backend can say (``DesktopBackend.is_elevated`` reads the
    token's elevation). While UAC is on, ``IsUserAnAdmin`` is true only for an elevated token:
    an administrator's normal token holds the Administrators group for deny only. With UAC
    off every program of an administrator has full rights, and it is true as well. The
    prototype is set here, not in ``_api``: should the function ever be missing, only this
    check goes, not every other call of this module.
    """
    api = _api()
    if api is None:
        return False
    try:
        function = api.shell32.IsUserAnAdmin
        function.restype = wintypes.BOOL
        function.argtypes = []
        return bool(function())
    except (AttributeError, OSError):
        log.debug("IsUserAnAdmin could not be asked", exc_info=True)
        return False


def always_elevated() -> bool:
    """Does every program of this user run with raised rights, Hayate started normally included?

    So it is when Windows gives the account no limited token beside its full one: UAC is off
    (EnableLUA 0), or it is Windows' built-in Administrator account. The token is then elevated
    and its elevation type is "default"; started 「管理者として実行」 while UAC is on, the type is
    "full", and a normal start helps. False off Windows, for a token that is not elevated, or
    when Windows does not say.
    """
    api = _api()
    if api is None:
        return False
    try:
        token = wintypes.HANDLE()
        if not api.advapi32.OpenProcessToken(api.kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
            return False
        try:
            elevated = _token_dword(api, token, TOKEN_ELEVATION)
            return bool(elevated) and _token_dword(api, token, TOKEN_ELEVATION_TYPE) == ELEVATION_TYPE_DEFAULT
        finally:
            api.kernel32.CloseHandle(token)
    except (AttributeError, OSError):
        log.debug("the token's elevation type could not be read", exc_info=True)
        return False


def _token_dword(api: SimpleNamespace, token: wintypes.HANDLE, information: int) -> int | None:
    """A DWORD-sized piece of information about a token (TokenElevation, TokenElevationType), or None."""
    value, size = wintypes.DWORD(0), wintypes.DWORD(0)
    if not api.advapi32.GetTokenInformation(token, information, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(size)):
        return None
    return int(value.value)


def system_colours() -> dict[str, str] | None:
    """Windows' system colours as "#RRGGBB", by the names of ``SYSTEM_COLOURS``; None off Windows.

    While a contrast theme is on, these are the theme's own colours (what its settings page
    calls background, text, selected text, hyperlink and inactive text).
    """
    api = _api()
    if api is None:
        return None
    colours = {}
    for name, index in SYSTEM_COLOURS:
        value = int(api.user32.GetSysColor(index))  # a COLORREF: 0x00BBGGRR
        colours[name] = f"#{value & 0xFF:02X}{(value >> 8) & 0xFF:02X}{(value >> 16) & 0xFF:02X}"
    return colours


def key_is_down(vk: int) -> bool:
    """Is the key with this virtual-key code physically held right now?"""
    api = _api()
    if api is None:
        return False
    return bool(api.user32.GetAsyncKeyState(int(vk)) & 0x8000)


def register_hotkey(hotkey_id: int, modifiers: int, vk: int) -> bool:
    """Register a system-wide hot key for the calling thread (``WM_HOTKEY`` goes to its queue).

    False when Windows refuses, typically because another program owns the combination.
    """
    api = _api()
    if api is None:
        return False
    if api.user32.RegisterHotKey(None, int(hotkey_id), int(modifiers) | MOD_NOREPEAT, int(vk)):
        return True
    log.info("RegisterHotKey refused (error %d)", _last_error())
    return False


def unregister_hotkey(hotkey_id: int) -> None:
    """Must run on the thread that registered the hot key."""
    api = _api()
    if api is not None:
        api.user32.UnregisterHotKey(None, int(hotkey_id))
