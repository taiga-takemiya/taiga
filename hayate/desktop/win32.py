"""Win32 declarations and the platform-independent logic of the Windows backend.

This module imports and runs on every OS, so structure layouts and the pure decisions (key
table, coordinate normalisation, text splitting, window filter, application-name matching,
what a target to open is, layered-window translucency) are unit-tested on Linux. No Windows
DLL is touched until a library accessor (``user32()``, ``kernel32()``, ...) is called.

Structures use fixed-width ctypes types: ``wintypes.DWORD`` and ``c_long`` are 8 bytes on
Linux, which would give layouts that differ from the ones Windows expects.
"""

from __future__ import annotations

import base64
import ctypes
import json
import re
import sys
import threading
import unicodedata
from contextlib import contextmanager
from pathlib import PureWindowsPath
from types import SimpleNamespace
from typing import Any, Iterable, Iterator, Sequence

from .base import BackendError

# ----------------------------------------------------------------------------- C types
BOOL = ctypes.c_int32
BYTE = ctypes.c_uint8
INT = ctypes.c_int32
UINT = ctypes.c_uint32
LONG = ctypes.c_int32
DWORD = ctypes.c_uint32
WORD = ctypes.c_uint16
SHORT = ctypes.c_int16
WCHAR = ctypes.c_uint16  # ``c_wchar`` is 4 bytes on Linux
HRESULT = ctypes.c_int32  # a plain integer: ``ctypes.HRESULT`` raises by itself and is Windows only
HANDLE = ctypes.c_void_p  # HWND, HMONITOR, HDC, HKL, HGLOBAL, HDESK, DPI_AWARENESS_CONTEXT
ULONG_PTR = ctypes.c_size_t
SIZE_T = ctypes.c_size_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
LPWSTR = ctypes.c_wchar_p  # strings in, ``create_unicode_buffer`` arrays out

# --------------------------------------------------------------------------- constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

VK_BACK = 0x08
VK_TAB = 0x09
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_PAUSE = 0x13
VK_CAPITAL = 0x14
VK_KANA = 0x15
VK_KANJI = 0x19
VK_ESCAPE = 0x1B
VK_CONVERT = 0x1C
VK_NONCONVERT = 0x1D
VK_SPACE = 0x20
VK_PRIOR = 0x21
VK_NEXT = 0x22
VK_END = 0x23
VK_HOME = 0x24
VK_LEFT = 0x25
VK_UP = 0x26
VK_RIGHT = 0x27
VK_DOWN = 0x28
VK_SNAPSHOT = 0x2C
VK_INSERT = 0x2D
VK_DELETE = 0x2E
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_APPS = 0x5D
VK_F1 = 0x70
VK_NUMLOCK = 0x90
VK_SCROLL = 0x91
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_UNASSIGNED = 0xE8  # documented as unassigned: a key press that no application reacts to

MAPVK_VK_TO_VSC = 0
SHIFT_STATE_SHIFT = 1  # high byte of VkKeyScanEx: the character needs Shift and nothing else

SM_SWAPBUTTON = 23
SM_CXDOUBLECLK = 36
SM_CYDOUBLECLK = 37
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

MONITORINFOF_PRIMARY = 0x1
MDT_EFFECTIVE_DPI = 0
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE = -3
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
PROCESS_PER_MONITOR_DPI_AWARE = 2

GW_OWNER = 4
GA_ROOTOWNER = 3
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
LWA_COLORKEY = 0x00000001
LWA_ALPHA = 0x00000002
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
SW_SHOWNORMAL = 1
SW_RESTORE = 9

WM_NULL = 0x0000
WM_IME_CONTROL = 0x0283
IMC_GETOPENSTATUS = 0x0005
IMC_SETOPENSTATUS = 0x0006
SMTO_ABORTIFHUNG = 0x0002

CF_TEXT = 1
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_DIB = 8
CF_PALETTE = 9
CF_UNICODETEXT = 13
CF_ENHMETAFILE = 14
CF_OWNERDISPLAY = 0x0080
CF_DSPBITMAP = 0x0082
CF_DSPMETAFILEPICT = 0x0083
CF_DSPENHMETAFILE = 0x008E
CF_PRIVATEFIRST = 0x0200  # up to CF_PRIVATELAST 0x02FF: the owner frees these handles itself
CF_GDIOBJLAST = 0x03FF  # from CF_GDIOBJFIRST 0x0300: not freed when the clipboard is emptied
GMEM_MOVEABLE = 0x0002

#: Standard clipboard formats whose data is a GDI handle rather than a block of memory.
#: Windows recreates CF_BITMAP from CF_DIB whenever a program asks for it.
HANDLE_CLIPBOARD_FORMATS = frozenset(
    {CF_BITMAP, CF_METAFILEPICT, CF_PALETTE, CF_ENHMETAFILE, CF_OWNERDISPLAY, CF_DSPBITMAP, CF_DSPMETAFILEPICT, CF_DSPENHMETAFILE}
)
#: Registered formats through which OLE refers to the program that copied; stale once it lets go.
OLE_CLIPBOARD_FORMATS = frozenset(
    {
        "DataObject", "Ole Private Data", "Object Descriptor", "Link Source Descriptor", "Embed Source",
        "Embedded Object", "Link Source", "OwnerLink", "ObjectLink", "Native",
    }
)  # fmt: skip

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_INFORMATION_ELEVATION = 20  # TOKEN_INFORMATION_CLASS.TokenElevation
UOI_NAME = 2
DESKTOP_READOBJECTS = 0x0001

SEE_MASK_IDLIST = 0x00000004
SEE_MASK_NOASYNC = 0x00000100
SEE_MASK_FLAG_NO_UI = 0x00000400

INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
FILE_ATTRIBUTE_DIRECTORY = 0x00000010
#: Characters a full path holds at most (the \\?\ form), plus its terminating NUL.
MAX_FULL_PATH = 32768

ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_GEN_FAILURE = 31
ERROR_INVALID_NAME = 123
ERROR_BAD_PATHNAME = 161
ERROR_NO_ASSOCIATION = 1155
ERROR_CANCELLED = 1223
ERROR_INVALID_WINDOW_HANDLE = 1400

COINIT_MULTITHREADED = 0x0
COINIT_APARTMENTTHREADED = 0x2
COINIT_DISABLE_OLE1DDE = 0x4

#: Marks every event this process injects (``dwExtraInfo``), so that an input hook can tell the
#: assistant's input from the human's.
HAYATE_INPUT_TAG = 0x48415954  # "HAYT"

#: Window class of the classic pop-up menus (menu bar menus, context menus, the system menu).
MENU_WINDOW_CLASS = "#32768"

#: Window classes of the shell itself and of the invisible half of UWP windows.
SHELL_WINDOW_CLASSES = frozenset(
    {"Windows.UI.Core.CoreWindow", "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
)

#: ShellExecute errors that mean "there is no such file": worth trying the name as an application.
NOT_FOUND_ERRORS = frozenset({ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND, ERROR_INVALID_NAME, ERROR_BAD_PATHNAME})

#: Prints the Start-menu applications as Base64 of UTF-8 JSON. Windows PowerShell writes to a
#: pipe in the OEM code page, which cannot represent every display name; Base64 is plain ASCII.
START_APPS_COMMAND = (
    "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((Get-StartApps | ConvertTo-Json -Compress)))"
)


# -------------------------------------------------------------------------- structures
class POINT(ctypes.Structure):
    _fields_ = [("x", LONG), ("y", LONG)]


class RECT(ctypes.Structure):
    _fields_ = [("left", LONG), ("top", LONG), ("right", LONG), ("bottom", LONG)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", LONG),
        ("dy", LONG),
        ("mouseData", DWORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", WORD),
        ("wScan", WORD),
        ("dwFlags", DWORD),
        ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """Never sent; it is part of the INPUT union and therefore of its size."""

    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", DWORD), ("u", _INPUT_UNION)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", DWORD),
        ("szDevice", WCHAR * 32),
    ]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD),
        ("flags", DWORD),
        ("hwndActive", HANDLE),
        ("hwndFocus", HANDLE),
        ("hwndCapture", HANDLE),
        ("hwndMenuOwner", HANDLE),
        ("hwndMoveSize", HANDLE),
        ("hwndCaret", HANDLE),
        ("rcCaret", RECT),
    ]


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", DWORD),
        ("fMask", DWORD),
        ("hwnd", HANDLE),
        ("lpVerb", LPWSTR),
        ("lpFile", LPWSTR),
        ("lpParameters", LPWSTR),
        ("lpDirectory", LPWSTR),
        ("nShow", INT),
        ("hInstApp", HANDLE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", LPWSTR),
        ("hkeyClass", HANDLE),
        ("dwHotKey", DWORD),
        ("hIconOrMonitor", HANDLE),
        ("hProcess", HANDLE),
    ]


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", DWORD)]


_FUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)  # stdcall on 32-bit Windows
WNDENUMPROC = _FUNCTYPE(BOOL, HANDLE, LPARAM)
MONITORENUMPROC = _FUNCTYPE(BOOL, HANDLE, HANDLE, ctypes.POINTER(RECT), LPARAM)


# ------------------------------------------------------------------------------- mouse
def mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    """A mouse event for ``SendInput``, tagged as ours."""
    event = INPUT(type=INPUT_MOUSE)
    event.mi = MOUSEINPUT(dx, dy, data, flags, 0, HAYATE_INPUT_TAG)
    return event


def normalize_absolute(x: int, origin: int, extent: int) -> int:
    """The 0..65535 coordinate that Windows maps back onto pixel ``x``.

    ``origin``/``extent`` describe the virtual screen along one axis. Windows computes
    ``pixel = origin + value * extent // 65536``; the ``+ 1`` keeps the truncation from landing
    one pixel short (the rounding AutoHotkey ships). Positions outside the screen are clamped.
    """
    if extent <= 0:
        raise ValueError("extent must be positive")
    offset = min(max(x - origin, 0), extent - 1)
    return min(offset * 65536 // extent + 1, 65535)


_BUTTON_FLAGS: dict[str, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def button_flags(button: str, swapped: bool) -> tuple[int, int]:
    """(down, up) event flags for a logical button.

    ``swapped`` is SM_SWAPBUTTON: Windows swaps injected buttons like physical ones, so the
    opposite button is sent to keep "left" meaning the primary action.
    """
    if button not in _BUTTON_FLAGS:
        raise BackendError(f"Unknown mouse button {button!r}.")
    if swapped and button != "middle":
        button = "right" if button == "left" else "left"
    return _BUTTON_FLAGS[button]


def scroll_events(dx: int, dy: int) -> list[tuple[int, int]]:
    """(flags, mouseData) of the wheel events that scroll by ``dx``/``dy`` notches.

    A positive wheel value scrolls up, the opposite of ``dy``. ``mouseData`` is a DWORD that
    holds a signed amount, hence the masking.
    """
    events: list[tuple[int, int]] = []
    if dy:
        events.append((MOUSEEVENTF_WHEEL, (-dy * WHEEL_DELTA) & 0xFFFFFFFF))
    if dx:
        events.append((MOUSEEVENTF_HWHEEL, (dx * WHEEL_DELTA) & 0xFFFFFFFF))
    return events


# ---------------------------------------------------------------------------- keyboard
#: Canonical key name -> (virtual-key code, extended-key flag). The flag follows Microsoft's
#: list of extended keys; the media keys carry it too because their scan codes have the E0
#: prefix (without it the scan code of VK_VOLUME_UP is the letter B).
KEY_TABLE: dict[str, tuple[int, bool]] = {
    "enter": (VK_RETURN, False),
    "esc": (VK_ESCAPE, False),
    "tab": (VK_TAB, False),
    "space": (VK_SPACE, False),
    "backspace": (VK_BACK, False),
    "delete": (VK_DELETE, True),
    "insert": (VK_INSERT, True),
    "home": (VK_HOME, True),
    "end": (VK_END, True),
    "pageup": (VK_PRIOR, True),
    "pagedown": (VK_NEXT, True),
    "up": (VK_UP, True),
    "down": (VK_DOWN, True),
    "left": (VK_LEFT, True),
    "right": (VK_RIGHT, True),
    "ctrl": (VK_CONTROL, False),
    "shift": (VK_SHIFT, False),
    "alt": (VK_MENU, False),
    "win": (VK_LWIN, True),
    "printscreen": (VK_SNAPSHOT, True),
    "capslock": (VK_CAPITAL, False),
    "numlock": (VK_NUMLOCK, True),
    "scrolllock": (VK_SCROLL, False),
    "pause": (VK_PAUSE, False),
    "menu": (VK_APPS, True),
    "volumeup": (VK_VOLUME_UP, True),
    "volumedown": (VK_VOLUME_DOWN, True),
    "volumemute": (VK_VOLUME_MUTE, True),
    "medianext": (VK_MEDIA_NEXT_TRACK, True),
    "mediaprev": (VK_MEDIA_PREV_TRACK, True),
    "mediaplaypause": (VK_MEDIA_PLAY_PAUSE, True),
    "hankaku_zenkaku": (VK_KANJI, False),
    "henkan": (VK_CONVERT, False),
    "muhenkan": (VK_NONCONVERT, False),
    "kana": (VK_KANA, False),
    **{f"f{number}": (VK_F1 + number - 1, False) for number in range(1, 25)},
}

#: Scan codes MapVirtualKey gets wrong: it answers SysRq (0x54) for PrintScreen and has no
#: single code for Pause. These are the codes the keyboard driver reports for the plain keys.
SCAN_OVERRIDES: dict[int, int] = {VK_SNAPSHOT: 0x37, VK_PAUSE: 0x45}

#: Modifier name -> virtual keys whose state shows that somebody holds it.
MODIFIER_VKS: dict[str, tuple[int, ...]] = {
    "ctrl": (VK_CONTROL,),
    "shift": (VK_SHIFT,),
    "alt": (VK_MENU,),
    "win": (VK_LWIN, VK_RWIN),
}


def fixed_key(key: str) -> tuple[int, bool] | None:
    """(virtual key, extended) for keys that do not depend on the keyboard layout.

    Named keys come from ``KEY_TABLE``; letters and digits use their fixed codes because
    shortcuts are virtual-key based. None means the layout decides (punctuation).
    """
    named = KEY_TABLE.get(key)
    if named is not None:
        return named
    if len(key) == 1 and key.isascii() and key.isalnum():
        return (ord(key.upper()), False)
    return None


def split_vk_scan(result: int) -> tuple[int, int] | None:
    """(virtual key, shift state) from VkKeyScanEx, or None when the layout lacks the character."""
    if result == -1:
        return None
    return (result & 0xFF, (result >> 8) & 0xFF)


def key_input(vk: int, scan: int, flags: int) -> INPUT:
    """A keyboard event for ``SendInput``, tagged as ours."""
    event = INPUT(type=INPUT_KEYBOARD)
    event.ki = KEYBDINPUT(vk, scan, flags, 0, HAYATE_INPUT_TAG)
    return event


TextEvent = tuple[str, int]  # ("unicode", UTF-16 code unit) or ("vk", virtual-key code)


def text_to_events(text: str) -> list[TextEvent]:
    """Split literal text into the key presses that type it.

    Every UTF-16 code unit is one ("unicode", unit) step, so a character outside the BMP is
    two steps, high surrogate first. "\\n" and "\\t" are the Enter and Tab keys. "\\r" is
    dropped, which makes "\\r\\n" a single Enter. The other control characters are dropped
    too: delivered as characters they are commands to classic edit controls (0x16 pastes).
    """
    events: list[TextEvent] = []
    for char in text:
        if char == "\n":
            events.append(("vk", VK_RETURN))
        elif char == "\t":
            events.append(("vk", VK_TAB))
        elif unicodedata.category(char) != "Cc":
            units = char.encode("utf-16-le", "surrogatepass")
            events.extend(("unicode", int.from_bytes(units[i : i + 2], "little")) for i in range(0, len(units), 2))
    return events


def starts_pair(step: TextEvent) -> bool:
    """Whether ``step`` is the first half of a character outside the BMP."""
    kind, value = step
    return kind == "unicode" and 0xD800 <= value <= 0xDBFF


def batch_text_events(events: Sequence[TextEvent], limit: int) -> Iterator[list[TextEvent]]:
    """Consecutive chunks of at most ``limit`` steps, each for one ``SendInput`` call.

    A surrogate pair is never separated, and in its chunk it only ever follows other pairs.
    Qt applications take in such a character at once while the keys sent before it still
    wait in their queue, so the sender has to pause before a chunk that starts with a pair.
    """
    chunk: list[TextEvent] = []
    pairs_only = True  # the chunk holds nothing but surrogate pairs so far
    for event in events:
        pair = starts_pair(event)
        if chunk and (len(chunk) + (2 if pair else 1) > limit or (pair and not pairs_only)):
            yield chunk
            chunk, pairs_only = [], True
        chunk.append(event)
        pairs_only = pairs_only and event[0] == "unicode" and 0xD800 <= event[1] <= 0xDFFF
    if chunk:
        yield chunk


# --------------------------------------------------------------------------- clipboard
def keeps_clipboard_format(clipboard_format: int, name: str) -> bool:
    """Whether a copy of the clipboard keeps this format (``name``: "" for a standard format).

    Kept is data in a block of memory that means the same without the program that copied
    it: text, DIB and PNG pictures, HTML, RTF, copied files. Not kept are handles, the private
    and GDI ranges (their handles are not the clipboard's to copy) and OLE's references.
    """
    if clipboard_format in HANDLE_CLIPBOARD_FORMATS or CF_PRIVATEFIRST <= clipboard_format <= CF_GDIOBJLAST:
        return False
    return name not in OLE_CLIPBOARD_FORMATS


# ----------------------------------------------------------------------------- strings
def utf16_until_nul(data: bytes) -> str:
    """Text of a UTF-16 buffer up to its first NUL (WCHAR arrays, CF_UNICODETEXT blocks).

    Unpaired surrogates become U+FFFD so the result can always be encoded again.
    """
    text = data[: len(data) // 2 * 2].decode("utf-16-le", "replace")
    return text.split("\0", 1)[0]


def pointer_value(value: int) -> int:
    """``value`` as an unsigned pointer-sized integer, for handles such as ``(HANDLE)-4``."""
    return value & ((1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1)


# ----------------------------------------------------------------------------- windows
def is_app_window(*, visible: bool, owned: bool, ex_style: int, cloaked: bool, class_name: str) -> bool:
    """Whether a top-level window is an application window the user can switch to.

    The Alt+Tab rules: visible, unowned, not a tool window (unless it insists on the taskbar),
    not cloaked (other virtual desktop, suspended UWP app) and not part of the shell.
    """
    if not visible or owned or cloaked:
        return False
    if ex_style & WS_EX_TOOLWINDOW and not ex_style & WS_EX_APPWINDOW:
        return False
    return class_name not in SHELL_WINDOW_CLASSES


def layered_window_translucent(attributes: tuple[int, int] | None) -> bool:
    """Whether a layered window (WS_EX_LAYERED) lets what is behind it show through.

    ``attributes`` is (alpha, flags) as GetLayeredWindowAttributes reports them, None when that
    call failed, as it does for a window drawn with UpdateLayeredWindow (alpha per pixel). Only
    a window set to full opacity (LWA_ALPHA with alpha 255) without a colour key is opaque.
    Every doubt counts as translucent: such a window never hides a protected one behind it,
    so a wrong answer only blanks out more of the screen.
    """
    if attributes is None:
        return True
    alpha, flags = attributes
    return not (flags & LWA_ALPHA and alpha == 255 and not flags & LWA_COLORKEY)


#: Classes of windows that may let what is behind them show through without being layered, and
#: whose current opacity nothing outside their process reports, so they always count as
#: translucent. Windows Terminal draws its content through DirectComposition into a window
#: without a redirection bitmap (WS_EX_NOREDIRECTIONBITMAP, for its "opacity" setting); the
#: opacity is a setting of each profile and changes while it runs (Ctrl+Shift+wheel). The style
#: bit itself proves nothing: Chromium sets it on every window it makes on Windows 11 22H2 and
#: later, UWP and WinUI 3 windows have it too, and those are opaque.
SEE_THROUGH_WINDOW_CLASSES = frozenset({"CASCADIA_HOSTING_WINDOW_CLASS"})


# ---------------------------------------------------------------------------- opening
#: A URI scheme of two characters or more ("https:", "ms-settings:"): a letter and a colon is a drive.
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{1,31}:")
_DRIVE = re.compile(r"[A-Za-z]:")


def unquote_target(target: str) -> str:
    """A target of ``open_target`` without the blanks and quotes around it, as the safety policy
    reads it: a pair of double or single quotes around it is removed, as often as there is one
    ('"C:\\My Documents\\a.docx"' is C:\\My Documents\\a.docx). The shell removes one pair of
    double quotes around lpFile itself. Quotes inside stay."""
    text = target.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def target_kind(target: str) -> str:
    """How ``open_target`` treats a target (already stripped): "uri", "path" or "name".

    A URI starts with a scheme of two characters or more ("https:", "mailto:", "ms-settings:",
    "shell:", "file:"), so that a drive letter is never taken for one. A path starts with a
    drive letter or "~", or holds a separator anywhere: "C:\\x", "docs/a.txt", "\\\\server\\share",
    "//host/share", "~\\Downloads". Anything else is a name for the shell and the Start menu to
    look up ("notepad", "電卓", "report.docx").
    """
    if _SCHEME.match(target):
        return "uri"
    if _DRIVE.match(target) or target.startswith("~") or "\\" in target or "/" in target:
        return "path"
    return "name"


def has_extension(path: str) -> bool:
    """Whether the shell sees an extension at the end of ``path``, as PathFindExtension does: a
    dot in the last part with no white space after it ("2024.12.16 旅行" has none).

    The shell completes a path without one: it tries it with .pif, .com, .exe, .bat, .lnk and
    .cmd added before the path itself, and runs what it finds.
    """
    name = re.split(r"[\\/]", path)[-1]
    dot = name.rfind(".")
    return dot >= 0 and not any(char.isspace() for char in name[dot:])


def shell_error_message(target: str, code: int) -> str:
    """Why ShellExecute could not open ``target`` (a Win32 error code), for the model."""
    if code == ERROR_NO_ASSOCIATION:
        return f"No program is associated with {target!r}."
    if code == ERROR_ACCESS_DENIED:
        return f"Windows denied access to {target!r}."
    if code == ERROR_CANCELLED:
        return f"Opening {target!r} was cancelled."
    return f"Windows could not open {target!r} (error {code})."


def _fold(name: str) -> str:
    """Comparison key: case and full-width/half-width forms do not matter."""
    return unicodedata.normalize("NFKC", name).casefold().strip()


def match_apps(query: str, entries: Iterable[tuple[str, str]], *, exact: bool = False) -> list[tuple[str, str]]:
    """Best matches for an application name among (display name, target) entries.

    An exact name wins; otherwise the names starting with the query; otherwise the names
    containing it (``exact`` stops after the first rule). One entry per distinct name, the
    first one given. Callers open the result only if it is unique.
    """
    wanted = _fold(query)
    if not wanted:
        return []
    by_name: dict[str, tuple[str, str]] = {}
    for name, target in entries:
        by_name.setdefault(_fold(name), (name, target))
    if wanted in by_name:
        return [by_name[wanted]]
    if exact:
        return []
    for matches in (str.startswith, str.__contains__):
        found = [entry for name, entry in by_name.items() if matches(name, wanted)]
        if found:
            return found
    return []


def shortcut_entries(paths: Iterable[str]) -> list[tuple[str, str]]:
    """(display name, path) for Start-menu shortcut files: the name is the file stem."""
    return [(PureWindowsPath(path).stem, path) for path in paths]


def parse_start_apps(output: bytes) -> list[tuple[str, str]]:
    """(display name, AppID) pairs from what ``START_APPS_COMMAND`` printed; [] if unusable."""
    try:
        listed = json.loads(base64.b64decode(b"".join(output.split())).decode("utf-8"))
    except ValueError:  # not Base64, not UTF-8 or not JSON: PowerShell failed
        return []
    if isinstance(listed, dict):  # ConvertTo-Json does not wrap a single application in a list
        listed = listed.get("value", [listed])
    if not isinstance(listed, list):
        return []
    apps: list[tuple[str, str]] = []
    for item in listed:
        if isinstance(item, dict):
            name, app_id = item.get("Name"), item.get("AppID")
            if isinstance(name, str) and isinstance(app_id, str) and name and app_id:
                apps.append((name, app_id))
    return apps


# --------------------------------------------------------------------------- libraries
#: DLL -> function -> (restype, argtypes). Only these functions can be called: a function used
#: without a prototype would truncate 64-bit handles to ``int``.
PROTOTYPES: dict[str, dict[str, tuple[Any, tuple[Any, ...]]]] = {
    "user32": {
        # input
        "SendInput": (UINT, (UINT, ctypes.POINTER(INPUT), INT)),
        "GetCursorPos": (BOOL, (ctypes.POINTER(POINT),)),
        "SetCursorPos": (BOOL, (INT, INT)),
        "GetSystemMetrics": (INT, (INT,)),
        "GetDoubleClickTime": (UINT, ()),
        "GetAsyncKeyState": (SHORT, (INT,)),
        "MapVirtualKeyExW": (UINT, (UINT, UINT, HANDLE)),
        "VkKeyScanExW": (SHORT, (WCHAR, HANDLE)),
        "GetKeyboardLayout": (HANDLE, (DWORD,)),
        "GetGUIThreadInfo": (BOOL, (DWORD, ctypes.POINTER(GUITHREADINFO))),
        "SendMessageTimeoutW": (LRESULT, (HANDLE, UINT, WPARAM, LPARAM, UINT, UINT, ctypes.POINTER(ULONG_PTR))),
        # windows
        "EnumWindows": (BOOL, (WNDENUMPROC, LPARAM)),
        "GetForegroundWindow": (HANDLE, ()),
        "SetForegroundWindow": (BOOL, (HANDLE,)),
        "BringWindowToTop": (BOOL, (HANDLE,)),
        "AttachThreadInput": (BOOL, (DWORD, DWORD, BOOL)),
        "ShowWindowAsync": (BOOL, (HANDLE, INT)),
        "WindowFromPoint": (HANDLE, (POINT,)),
        "GetWindowThreadProcessId": (DWORD, (HANDLE, ctypes.POINTER(DWORD))),
        "GetAncestor": (HANDLE, (HANDLE, UINT)),
        "GetWindow": (HANDLE, (HANDLE, UINT)),
        "FindWindowExW": (HANDLE, (HANDLE, HANDLE, LPWSTR, LPWSTR)),
        "IsWindow": (BOOL, (HANDLE,)),
        "IsWindowVisible": (BOOL, (HANDLE,)),
        "IsIconic": (BOOL, (HANDLE,)),
        "IsZoomed": (BOOL, (HANDLE,)),
        "GetWindowLongW": (LONG, (HANDLE, INT)),
        "GetLayeredWindowAttributes": (BOOL, (HANDLE, ctypes.POINTER(DWORD), ctypes.POINTER(BYTE), ctypes.POINTER(DWORD))),
        "GetClassNameW": (INT, (HANDLE, LPWSTR, INT)),
        "InternalGetWindowText": (INT, (HANDLE, LPWSTR, INT)),
        "GetWindowRect": (BOOL, (HANDLE, ctypes.POINTER(RECT))),
        # monitors and DPI
        "EnumDisplayMonitors": (BOOL, (HANDLE, ctypes.POINTER(RECT), MONITORENUMPROC, LPARAM)),
        "GetMonitorInfoW": (BOOL, (HANDLE, ctypes.POINTER(MONITORINFOEXW))),
        "SetProcessDpiAwarenessContext": (BOOL, (HANDLE,)),
        "SetThreadDpiAwarenessContext": (HANDLE, (HANDLE,)),
        "GetThreadDpiAwarenessContext": (HANDLE, ()),
        "AreDpiAwarenessContextsEqual": (BOOL, (HANDLE, HANDLE)),
        "GetAwarenessFromDpiAwarenessContext": (INT, (HANDLE,)),
        "SetProcessDPIAware": (BOOL, ()),
        "IsProcessDPIAware": (BOOL, ()),
        # clipboard
        "OpenClipboard": (BOOL, (HANDLE,)),
        "CloseClipboard": (BOOL, ()),
        "EmptyClipboard": (BOOL, ()),
        "IsClipboardFormatAvailable": (BOOL, (UINT,)),
        "EnumClipboardFormats": (UINT, (UINT,)),
        "GetClipboardFormatNameW": (INT, (UINT, LPWSTR, INT)),
        "GetClipboardOwner": (HANDLE, ()),
        "GetClipboardSequenceNumber": (DWORD, ()),
        "GetClipboardData": (HANDLE, (UINT,)),
        "SetClipboardData": (HANDLE, (UINT, HANDLE)),
        "RegisterClipboardFormatW": (UINT, (LPWSTR,)),
        # input desktop
        "OpenInputDesktop": (HANDLE, (DWORD, BOOL, DWORD)),
        "CloseDesktop": (BOOL, (HANDLE,)),
        "GetUserObjectInformationW": (BOOL, (HANDLE, INT, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD))),
    },
    "kernel32": {
        "GetCurrentThreadId": (DWORD, ()),
        "GetCurrentProcess": (HANDLE, ()),
        "OpenProcess": (HANDLE, (DWORD, BOOL, DWORD)),
        "CloseHandle": (BOOL, (HANDLE,)),
        "QueryFullProcessImageNameW": (BOOL, (HANDLE, DWORD, LPWSTR, ctypes.POINTER(DWORD))),
        "GlobalAlloc": (HANDLE, (UINT, SIZE_T)),
        "GlobalLock": (ctypes.c_void_p, (HANDLE,)),
        "GlobalUnlock": (BOOL, (HANDLE,)),
        "GlobalFree": (HANDLE, (HANDLE,)),
        "GlobalSize": (SIZE_T, (HANDLE,)),
        "GetFullPathNameW": (DWORD, (LPWSTR, DWORD, LPWSTR, ctypes.c_void_p)),
        "GetFileAttributesW": (DWORD, (LPWSTR,)),
    },
    "advapi32": {
        "OpenProcessToken": (BOOL, (HANDLE, DWORD, ctypes.POINTER(HANDLE))),
        "GetTokenInformation": (BOOL, (HANDLE, INT, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD))),
    },
    "shell32": {
        "ShellExecuteExW": (BOOL, (ctypes.POINTER(SHELLEXECUTEINFOW),)),
        "ILCreateFromPathW": (ctypes.c_void_p, (LPWSTR,)),
        "ILFree": (None, (ctypes.c_void_p,)),
    },
    "shcore": {
        "SetProcessDpiAwareness": (HRESULT, (INT,)),
        "GetProcessDpiAwareness": (HRESULT, (HANDLE, ctypes.POINTER(INT))),
        "GetDpiForMonitor": (HRESULT, (HANDLE, INT, ctypes.POINTER(UINT), ctypes.POINTER(UINT))),
    },
    "dwmapi": {
        "DwmGetWindowAttribute": (HRESULT, (HANDLE, DWORD, ctypes.c_void_p, DWORD)),
    },
    "imm32": {
        "ImmGetDefaultIMEWnd": (HANDLE, (HANDLE,)),
    },
    "ole32": {
        "CoInitializeEx": (HRESULT, (ctypes.c_void_p, DWORD)),
        "CoUninitialize": (None, ()),
    },
}

_libraries: dict[str, Any] = {}
_libraries_lock = threading.Lock()


def _library(name: str) -> Any:
    """The named DLL with its declared prototypes applied; loaded once, from any thread.

    A function this Windows version does not export is simply missing from the result, so
    callers of optional functions (the DPI family) catch ``AttributeError``.
    """
    library = _libraries.get(name)
    if library is not None:
        return library
    with _libraries_lock:
        library = _libraries.get(name)
        if library is None:
            loader = getattr(ctypes, "WinDLL", None)
            if loader is None:
                raise BackendError("The Windows backend only runs on Windows.")
            dll = loader(name, use_last_error=True)
            library = SimpleNamespace()
            for function_name, (restype, argtypes) in PROTOTYPES[name].items():
                function = getattr(dll, function_name, None)
                if function is not None:
                    function.restype = restype
                    function.argtypes = argtypes
                    setattr(library, function_name, function)
            _libraries[name] = library
    return library


def user32() -> Any:
    return _library("user32")


def kernel32() -> Any:
    return _library("kernel32")


def advapi32() -> Any:
    return _library("advapi32")


def shell32() -> Any:
    return _library("shell32")


def shcore() -> Any:
    return _library("shcore")


def dwmapi() -> Any:
    return _library("dwmapi")


def imm32() -> Any:
    return _library("imm32")


def ole32() -> Any:
    return _library("ole32")


# --------------------------------------------------------------------------------- DPI
_DPI_AWARENESS_NAMES = {0: "unaware", 1: "system", 2: "per_monitor"}

#: The awareness names under which coordinates are physical pixels on every monitor.
PER_MONITOR_AWARENESS = frozenset({"per_monitor_v2", "per_monitor"})


def ensure_dpi_awareness() -> str:
    """Make the process per-monitor DPI aware and report what it ended up as.

    Returns "per_monitor_v2", "per_monitor", "system" or "unaware", as the calling thread has
    it. Without per-monitor awareness Windows virtualises coordinates on scaled monitors and
    every click is off, so callers must not go on with anything else as it is: they make their
    own thread per-monitor aware (``raise_thread_dpi_awareness``) or refuse. The awareness can
    be set once per process and before any window exists, and a compatibility setting of the
    program can force it; later calls only report. Never raises.
    """
    if sys.platform != "win32":
        return "unaware"
    try:
        if _dpi_awareness() != "per_monitor_v2":
            _raise_dpi_awareness()
        return _dpi_awareness()
    except Exception:  # start-up code calls this first thing: it must not be what stops the app
        return "unaware"


def _raise_dpi_awareness() -> None:
    """Try the awareness APIs from newest to oldest; each fails harmlessly once one is set."""
    context = pointer_value(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    try:
        if user32().SetProcessDpiAwarenessContext(context):
            return
    except AttributeError:  # before Windows 10 1703
        pass
    try:
        if shcore().SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE) >= 0:
            return
    except (OSError, AttributeError):  # before Windows 8.1
        pass
    user32().SetProcessDPIAware()


def raise_thread_dpi_awareness() -> str:
    """Make the calling thread per-monitor DPI aware for itself and report what it is then.

    For a process that is not per-monitor aware and cannot be made so any more (see
    ``ensure_dpi_awareness``). Since Windows 10 1607 a thread can have an awareness of its own
    (SetThreadDpiAwarenessContext), and the coordinates of the APIs it calls (pointer position,
    window and monitor rectangles, screen metrics) are scaled, or not, by that one. Version 2
    is tried first, then version 1, which is all that Windows 10 before 1703 knows. Returns
    the awareness as ``ensure_dpi_awareness`` names it; never raises.
    """
    if sys.platform != "win32":
        return "unaware"
    try:
        _make_thread_per_monitor()
        return _dpi_awareness()
    except Exception:  # like ensure_dpi_awareness: the caller decides what an unaware thread means
        return "unaware"


def _make_thread_per_monitor() -> int | None:
    """Give the calling thread per-monitor awareness version 2, else version 1. Returns the context
    it had before, or None where Windows refused both or knows no thread awareness at all (before
    Windows 10 1607, where a thread has the awareness of its process)."""
    try:
        set_context = user32().SetThreadDpiAwarenessContext
    except AttributeError:
        return None
    for value in (DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE):
        previous = set_context(pointer_value(value))  # NULL for a context it refuses
        if previous:
            return previous
    return None


@contextmanager
def physical_pixels() -> Iterator[None]:
    """Make the calling thread per-monitor DPI aware for the time of the block, unless it is so
    already, and give it its own awareness back afterwards: the coordinates it reads meanwhile
    (window and monitor rectangles, the pointer) are physical pixels, as the backend's are.

    For a thread that keeps the process's awareness where the backend's thread had to correct
    its own (``WindowsBackend._correct_dpi_awareness``): the UI thread, measuring the app's own
    windows. DWM's extended frame bounds are physical on any thread, but a window that is not
    shown yet has none, and GetWindowRect, the fallback, is scaled on a thread below per-monitor
    awareness. Keep the block to reading: a window created inside it would stay per-monitor
    aware, unlike the app's others. Nothing changes off Windows, nor where a thread can have no
    awareness of its own (before Windows 10 1607; the backend refuses to start in such a process
    when it is not per-monitor aware). Raises nothing of its own.
    """
    previous = None
    if sys.platform == "win32":
        try:
            if _dpi_awareness() not in PER_MONITOR_AWARENESS:
                previous = _make_thread_per_monitor()
        except Exception:  # the reading in the block is then what it would have been anyway
            previous = None
    try:
        yield
    finally:
        if previous:
            user32().SetThreadDpiAwarenessContext(previous)


def thread_dpi_context() -> int | None:
    """The DPI awareness context of the calling thread, to give another thread the same one with
    SetThreadDpiAwarenessContext; None before Windows 10 1607, which has no such contexts."""
    if sys.platform != "win32":
        return None
    try:
        return user32().GetThreadDpiAwarenessContext()
    except Exception:
        return None


@contextmanager
def borrowed_dpi_awareness(context: int | None) -> Iterator[None]:
    """Give the calling thread the DPI awareness context ``context`` (another thread's
    ``thread_dpi_context``) for the time of the block, and its own back afterwards.

    A thread's awareness decides whether the coordinates it gets are scaled. A thread can be
    per-monitor aware in a process that is not (``raise_thread_dpi_awareness``), and the
    threads that it hands work to, or that call into its objects, start with the process's.
    Nothing changes where the two already agree, nor for None (Windows before 10 1607).
    """
    if context is None or user32().AreDpiAwarenessContextsEqual(user32().GetThreadDpiAwarenessContext(), context):
        yield
        return
    previous = user32().SetThreadDpiAwarenessContext(context)
    try:
        yield
    finally:
        if previous:
            user32().SetThreadDpiAwarenessContext(previous)


def _dpi_awareness() -> str:
    """The awareness coordinates on this thread are reported in."""
    context_v2 = pointer_value(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    try:
        context = user32().GetThreadDpiAwarenessContext()
        if user32().AreDpiAwarenessContextsEqual(context, context_v2):
            return "per_monitor_v2"
        return _DPI_AWARENESS_NAMES.get(user32().GetAwarenessFromDpiAwarenessContext(context), "unaware")
    except AttributeError:  # before Windows 10 1607
        pass
    try:
        awareness = INT(0)
        if shcore().GetProcessDpiAwareness(None, ctypes.byref(awareness)) >= 0:
            return _DPI_AWARENESS_NAMES.get(awareness.value, "unaware")
    except (OSError, AttributeError):  # before Windows 8.1
        pass
    return "system" if user32().IsProcessDPIAware() else "unaware"
