"""Start Hayate when the user signs in to Windows (per-user ``Run`` registry value).

No administrator rights are needed and nothing is installed: one value under
``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``. Off Windows these are no-ops.
"""

from __future__ import annotations

import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Hayate"
MAX_COMMAND = 260  # Windows ignores longer Run commands


def command_line(executable: str | None = None) -> str:
    """The command that starts the app hidden and without a console window.

    Prefers the ``hayatew.exe`` launcher next to the interpreter (created by the
    installer's ``uv sync``); otherwise ``pythonw.exe -m hayate``. ``--hidden`` keeps
    the panel away until the hot key or the tray icon is used.
    """
    folder = Path(executable or sys.executable).parent
    launcher = folder / "hayatew.exe"
    if launcher.is_file():
        command = f'"{launcher}" --hidden'
    else:
        command = f'"{folder / "pythonw.exe"}" -m hayate --hidden'
    if len(command) > MAX_COMMAND:
        raise ValueError(f"the start command is longer than {MAX_COMMAND} characters")
    return command


def is_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, VALUE_NAME)
    except OSError:
        return False
    return bool(str(value).strip())


def set_enabled(on: bool) -> None:
    """Add or remove the autostart entry. Raises ``OSError`` / ``ValueError`` when it cannot."""
    if sys.platform != "win32":
        return
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command_line())
        else:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
