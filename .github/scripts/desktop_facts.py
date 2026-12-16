"""Describe the Windows desktop a job runs on, and try the things Hayate relies on.

usage: desktop_facts.py [SCREENSHOT.png]

Hayate needs a few things from Windows: a screen it can capture, windows it can keep out of
that capture, synthetic input that reaches other windows, a system-wide hotkey and UI
Automation. This prints one line per fact so that a failing test can be told apart from a
machine that simply cannot do something. It never fails the job.
"""

from __future__ import annotations

import ctypes
import os
import platform
import sys
import time
import traceback
from ctypes import wintypes

FACTS: list[str] = []


def fact(name: str, value: object) -> None:
    line = f"{name}: {value}"
    FACTS.append(line)
    print(line, flush=True)


def attempt(name: str, fn) -> None:
    try:
        fn()
    except Exception as e:  # a missing capability is a fact too
        fact(name, f"FAILED {type(e).__name__}: {e}")
        traceback.print_exc(limit=2, file=sys.stdout)


if sys.platform != "win32":
    print("desktop_facts.py only knows about Windows.")
    sys.exit(0)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.restype = wintypes.BOOL
user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
user32.OpenInputDesktop.restype = wintypes.HANDLE
user32.GetProcessWindowStation.restype = wintypes.HANDLE
user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
user32.GetUserObjectInformationW.restype = wintypes.BOOL
user32.CloseDesktop.argtypes = [wintypes.HANDLE]
user32.GetKeyboardLayoutList.argtypes = [ctypes.c_int, ctypes.c_void_p]
kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x0001, 0x8000, 0x4000
VK_CONTROL, VK_MENU, VK_F9 = 0x11, 0x12, 0x78
WM_HOTKEY = 0x0312


def send(inputs: list[INPUT]) -> int:
    array = (INPUT * len(inputs))(*inputs)
    return user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))


def key(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))


def object_name(handle) -> str:
    buf = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    if not user32.GetUserObjectInformationW(handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
        return f"? (error {ctypes.get_last_error()})"
    return buf.value


def system_facts() -> None:
    fact("windows", platform.platform())
    fact("python", sys.version.split()[0])
    session = wintypes.DWORD()
    kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(session))
    fact("session", f"{session.value} (console session {kernel32.WTSGetActiveConsoleSessionId()}, name {os.environ.get('SESSIONNAME', '-')})")
    fact("window station", object_name(user32.GetProcessWindowStation()))
    desk = user32.OpenInputDesktop(0, False, 0x0001)
    fact("input desktop", object_name(desk) if desk else f"cannot open (error {ctypes.get_last_error()})")
    if desk:
        user32.CloseDesktop(desk)
    fact("elevated", bool(ctypes.windll.shell32.IsUserAnAdmin()))
    count = user32.GetKeyboardLayoutList(0, None)
    layouts = (wintypes.HANDLE * max(count, 1))()
    user32.GetKeyboardLayoutList(count, layouts)
    fact("keyboard layouts", ", ".join(f"{(h or 0) & 0xFFFF:04x}" for h in layouts[:count]))


def screen_facts() -> None:
    ok = user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    fact("per-monitor DPI awareness", "set" if ok else f"not set (error {ctypes.get_last_error()})")
    fact("primary screen", f"{user32.GetSystemMetrics(0)}x{user32.GetSystemMetrics(1)}")
    fact("virtual screen", f"origin ({user32.GetSystemMetrics(76)},{user32.GetSystemMetrics(77)}) size {user32.GetSystemMetrics(78)}x{user32.GetSystemMetrics(79)}")
    fact("monitors", user32.GetSystemMetrics(80))
    fact("system DPI", user32.GetDpiForSystem())
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HANDLE
    dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
    shcore = ctypes.WinDLL("shcore")
    shcore.GetDpiForMonitor.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
    shcore.GetDpiForMonitor(user32.MonitorFromPoint(wintypes.POINT(0, 0), 1), 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
    fact("primary monitor DPI", f"{dpi_x.value} ({round(dpi_x.value * 100 / 96)} %)")
    enabled = wintypes.BOOL()
    ctypes.WinDLL("dwmapi").DwmIsCompositionEnabled(ctypes.byref(enabled))
    fact("desktop composition", bool(enabled.value))
    hwnd = user32.GetForegroundWindow()
    title = ctypes.create_unicode_buffer(200)
    user32.GetWindowTextW(hwnd, title, 200)
    fact("foreground window", f"{hwnd} {title.value!r}")


def grab():
    import mss
    from PIL import Image

    with (getattr(mss, "MSS", None) or mss.mss)() as sct:
        shot = sct.grab(sct.monitors[1])
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def capture_facts(path: str | None) -> None:
    image = grab()
    colours = image.resize((64, 48)).getcolors(64 * 48) or []
    top = sorted(colours, reverse=True)[:3]
    fact("capture", f"{image.size[0]}x{image.size[1]}, most common colours {[c for _, c in top]}")
    if path:
        image.save(path)


def is_magenta(pixel) -> bool:
    r, g, b = pixel[:3]
    return r > 200 and g < 60 and b > 200


def qt_facts(path: str | None) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication, QLineEdit, QWidget

    app = QApplication.instance() or QApplication([])

    def pump(seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.01)

    # 1. a small always-on-top window, with and without capture exclusion
    box = QWidget(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
    box.setAttribute(Qt.WA_ShowWithoutActivating, True)
    palette = box.palette()
    palette.setColor(QPalette.Window, QColor(255, 0, 255))
    box.setPalette(palette)
    box.setAutoFillBackground(True)
    box.setGeometry(60, 60, 240, 120)
    box.show()
    pump(0.6)
    ratio = box.devicePixelRatioF()
    fact("Qt device pixel ratio", ratio)
    cx, cy = int((60 + 120) * ratio), int((60 + 60) * ratio)
    seen = grab().getpixel((cx, cy))
    fact("a plain window shows up in the capture", f"{is_magenta(seen)} (pixel {seen})")
    hwnd = int(box.winId())
    ok = user32.SetWindowDisplayAffinity(hwnd, 0x11)
    error = ctypes.get_last_error()
    pump(0.5)
    affinity = wintypes.DWORD()
    user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity))
    hidden = grab().getpixel((cx, cy))
    fact("exclude-from-capture", f"call {'succeeded' if ok else f'failed (error {error})'}, affinity now 0x{affinity.value:02x}, "
                                 f"window gone from the capture: {not is_magenta(hidden)} (pixel {hidden})")
    if path:
        grab().save(path)  # the screenshot shows what the model would see: no magenta box
    user32.SetWindowDisplayAffinity(hwnd, 0)
    box.hide()
    pump(0.1)

    # 2. synthetic input: typed text and a pointer move
    field = QLineEdit()
    field.setWindowTitle("Hayate input check")
    field.setGeometry(80, 240, 320, 40)
    field.show()
    field.activateWindow()
    field.setFocus()
    pump(0.6)
    user32.SetForegroundWindow(int(field.winId()))
    pump(0.3)
    fact("our window became the foreground window", user32.GetForegroundWindow() == int(field.winId()))
    text = "abc あ"
    events = []
    for ch in text:
        code = ord(ch)
        events += [key(scan=code, flags=KEYEVENTF_UNICODE), key(scan=code, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)]
    sent = send(events)
    pump(0.6)
    fact("typed text arrives", f"{field.text() == text} (sent {sent}/{len(events)} events, field holds {field.text()!r})")
    field.hide()
    pump(0.1)

    width, height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    target = (width // 3, height // 3)
    move = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(
        dx=int(target[0] * 65535 / max(width - 1, 1)), dy=int(target[1] * 65535 / max(height - 1, 1)),
        dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE))
    sent = send([move])
    time.sleep(0.2)
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    near = abs(point.x - target[0]) <= 2 and abs(point.y - target[1]) <= 2
    fact("pointer move arrives", f"{near} (asked {target}, pointer at ({point.x},{point.y}), sent {sent})")


def hotkey_facts() -> None:
    mods = 0x0001 | 0x0002 | 0x4000  # alt + ctrl, no auto-repeat
    if not user32.RegisterHotKey(None, 77, mods, VK_F9):
        fact("system-wide hotkey", f"could not register (error {ctypes.get_last_error()})")
        return
    try:
        send([key(VK_CONTROL), key(VK_MENU), key(VK_F9),
              key(VK_F9, flags=KEYEVENTF_KEYUP), key(VK_MENU, flags=KEYEVENTF_KEYUP), key(VK_CONTROL, flags=KEYEVENTF_KEYUP)])
        msg = wintypes.MSG()
        end = time.monotonic() + 1.5
        got = False
        while time.monotonic() < end and not got:
            got = bool(user32.PeekMessageW(ctypes.byref(msg), None, WM_HOTKEY, WM_HOTKEY, 1))
            time.sleep(0.01)
        fact("system-wide hotkey", f"registered, pressed with synthetic keys, notification arrived: {got}")
    finally:
        user32.UnregisterHotKey(None, 77)


def automation_facts() -> None:
    import comtypes.client

    comtypes.client.GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as uia

    automation = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    root = automation.GetRootElement()
    fact("UI Automation", f"root element {root.CurrentName!r}, control type {root.CurrentControlType}")
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    element = automation.ElementFromPoint(uia.tagPOINT(point.x, point.y))
    fact("UI Automation at the pointer", f"{element.CurrentName!r} ({element.CurrentLocalizedControlType}, class {element.CurrentClassName!r})")


def audio_facts() -> None:
    import sounddevice as sd

    devices = sd.query_devices()
    inputs = [d["name"] for d in devices if d.get("max_input_channels", 0) > 0]
    fact("microphones", f"{len(inputs)} {inputs[:3]}")


def voice_facts() -> None:
    import sherpa_onnx

    fact("speech recognition library", getattr(sherpa_onnx, "__version__", "imported"))


def main(argv: list[str]) -> int:
    path = argv[0] if argv else None
    attempt("system", system_facts)
    attempt("screen", screen_facts)
    attempt("capture", lambda: capture_facts(path))
    attempt("windows and input", lambda: qt_facts(path))
    attempt("system-wide hotkey", hotkey_facts)
    attempt("UI Automation", automation_facts)
    attempt("microphones", audio_facts)
    attempt("speech recognition library", voice_facts)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
