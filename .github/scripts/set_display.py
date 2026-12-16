"""Change the resolution and the display scaling of the Windows machine a job runs on.

usage: set_display.py [WIDTHxHEIGHT [SCALE_PERCENT]]

GitHub's Windows machines start at 1024x768 and 100 %. Most real PCs run at a higher
resolution with 125 % or 150 % scaling, which is exactly where screen coordinates go wrong,
so one of the jobs switches to such a setup before the tests run. It never fails the job:
when the machine refuses, the tests simply run at the default.
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes

SCALES = (100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500)
ENUM_CURRENT_SETTINGS = -1
DM_PELSWIDTH, DM_PELSHEIGHT = 0x00080000, 0x00100000
CDS_UPDATEREGISTRY = 0x01
SPI_GETLOGICALDPIOVERRIDE, SPI_SETLOGICALDPIOVERRIDE = 0x009E, 0x009F


class DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD), ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD), ("dmFields", wintypes.DWORD),
        ("dmPositionX", wintypes.LONG), ("dmPositionY", wintypes.LONG), ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD), ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short), ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * 32), ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD), ("dmDisplayFlags", wintypes.DWORD),
        ("dmDisplayFrequency", wintypes.DWORD), ("dmICMMethod", wintypes.DWORD), ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD), ("dmDitherType", wintypes.DWORD), ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD), ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD),
    ]


def main(argv: list[str]) -> int:
    if sys.platform != "win32":
        print("set_display.py only knows about Windows.")
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    if not argv:
        print(f"display left as it is: {user32.GetSystemMetrics(0)}x{user32.GetSystemMetrics(1)}")
        return 0
    width, height = (int(v) for v in argv[0].lower().split("x"))
    scale = int(argv[1]) if len(argv) > 1 else None
    user32.EnumDisplaySettingsW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DEVMODEW)]
    user32.ChangeDisplaySettingsExW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(DEVMODEW), wintypes.HWND, wintypes.DWORD, ctypes.c_void_p]
    user32.ChangeDisplaySettingsExW.restype = wintypes.LONG
    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    user32.SystemParametersInfoW.restype = wintypes.BOOL

    modes = set()
    mode = DEVMODEW()
    mode.dmSize = ctypes.sizeof(DEVMODEW)
    index = 0
    while user32.EnumDisplaySettingsW(None, index, ctypes.byref(mode)):
        modes.add((mode.dmPelsWidth, mode.dmPelsHeight))
        index += 1
    print(f"available resolutions: {sorted(modes)}")

    current = DEVMODEW()
    current.dmSize = ctypes.sizeof(DEVMODEW)
    user32.EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, ctypes.byref(current))
    current.dmPelsWidth, current.dmPelsHeight = width, height
    current.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT
    result = user32.ChangeDisplaySettingsExW(None, ctypes.byref(current), None, CDS_UPDATEREGISTRY, None)
    time.sleep(2.0)
    print(f"resolution {width}x{height}: {'changed' if result == 0 else f'refused (code {result})'}; "
          f"screen is now {user32.GetSystemMetrics(0)}x{user32.GetSystemMetrics(1)}")

    if scale is not None:
        relative = ctypes.c_int(0)
        if not user32.SystemParametersInfoW(SPI_GETLOGICALDPIOVERRIDE, 0, ctypes.byref(relative), 0):
            print(f"scaling: cannot read the current setting (error {ctypes.get_last_error()})")
            return 0
        dpi = user32.GetDpiForSystem()
        now = round(dpi * 100 / 96)
        if now not in SCALES or scale not in SCALES:
            print(f"scaling: unexpected value (now {now} %, wanted {scale} %)")
            return 0
        recommended = SCALES.index(now) - relative.value
        ok = user32.SystemParametersInfoW(SPI_SETLOGICALDPIOVERRIDE, ctypes.c_uint(SCALES.index(scale) - recommended).value, None, 1)
        time.sleep(3.0)
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user32.MonitorFromPoint.restype = wintypes.HANDLE
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
        dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
        shcore.GetDpiForMonitor(user32.MonitorFromPoint(wintypes.POINT(0, 0), 1), 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
        print(f"scaling {scale} %: {'requested' if ok else f'refused (error {ctypes.get_last_error()})'}; was {now} % "
              f"(recommended {SCALES[recommended] if 0 <= recommended < len(SCALES) else '?'} %), "
              f"the screen now reports {round(dpi_x.value * 100 / 96)} %")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as e:  # never fail the job over this
        print(f"set_display.py failed: {type(e).__name__}: {e}")
        sys.exit(0)
