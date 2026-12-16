"""Start Hayate when the user signs in to Windows (per-user ``Run`` registry value).

No administrator rights are needed and nothing is installed: one value under
``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``. Windows keeps its own switch for
that value (設定 → アプリ → スタートアップ, Task Manager's スタートアップ tab) under
``...\\Explorer\\StartupApproved\\Run``, and the switch wins: a value it has switched off does
not run. Off Windows every function here is a no-op.
"""

from __future__ import annotations

import logging
import ntpath
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("hayate.autostart")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
VALUE_NAME = "Hayate"
MAX_COMMAND = 260  # Windows ignores longer Run commands
#: First byte of a StartupApproved value (REG_BINARY, 12 bytes; the rest is when it was switched
#: off): 0x02 or 0x06 is on, 0x03 or 0x07 is off. A missing value is on.
_SWITCHED_OFF = frozenset({0x03, 0x07})


class CommandTooLong(ValueError):
    """The start command would be longer than Windows takes (Hayate's folder is too deep)."""


def supported() -> bool:
    """Is there a Windows sign-in to start with? (Off Windows the settings show the box disabled.)"""
    return sys.platform == "win32"


def _registry() -> Any:
    """The ``winreg`` module (Windows only). Tests put a stand-in here."""
    import winreg

    return winreg


def command_line(executable: str | None = None) -> str:
    """The command that starts the app hidden and without a console window.

    Prefers the ``hayatew.exe`` launcher next to the interpreter (created by the
    installer's ``uv sync``); otherwise ``pythonw.exe -m hayate``. ``--hidden`` keeps
    the panel away until the hot key or the tray icon is used. Raises ``CommandTooLong``
    when Windows would not run it.
    """
    folder = Path(executable or sys.executable).parent
    launcher = folder / "hayatew.exe"
    if launcher.is_file():
        command = f'"{launcher}" --hidden'
    else:
        command = f'"{folder / "pythonw.exe"}" -m hayate --hidden'
    if len(command) > MAX_COMMAND:
        raise CommandTooLong(f"the start command is longer than {MAX_COMMAND} characters")
    return command


def command_program(command: str) -> str:
    """The program of a command line: the quoted first part, or everything up to the first space.

    Read as the installer reads it (``Get-CommandProgram`` in scripts/install.ps1).
    """
    text = command.strip()
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 0 else text[1:]
    return text.split(" ", 1)[0]


def _read(path: str, name: str) -> Any:
    """A value under HKEY_CURRENT_USER, or None when it (or its key) is not there."""
    winreg = _registry()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            value, _kind = winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None
    return value


def _stored_command() -> str:
    value = _read(RUN_KEY, VALUE_NAME)
    return value.strip() if isinstance(value, str) else ""


def _starts_this_copy(command: str, executable: str | None = None) -> bool:
    """Does the command start a program that exists, in the folder of this Hayate's interpreter?

    After an update into a new folder the value may still name the old copy's launcher, which
    is gone once that folder is deleted, or which would start the old copy. Compared the way
    Windows compares paths (case-insensitive, either slash).
    """
    program = command_program(command)
    if not program:
        return False
    here = ntpath.normcase(ntpath.normpath(str(Path(executable or sys.executable).parent)))
    folder = ntpath.normcase(ntpath.normpath(ntpath.dirname(program)))
    return folder == here and Path(program).is_file()


def _switch_is_off() -> bool:
    value = _read(APPROVED_KEY, VALUE_NAME)
    return isinstance(value, (bytes, bytearray)) and len(value) > 0 and value[0] in _SWITCHED_OFF


def switched_off_in_windows() -> bool:
    """Is Hayate's autostart switched off in Windows' own list of startup apps?

    Windows lists (and switches) only a Run value that is there, so without one this is False.
    """
    if not supported():
        return False
    try:
        return bool(_stored_command()) and _switch_is_off()
    except OSError:
        return False


def is_enabled() -> bool:
    """Does Windows start this copy of Hayate at sign-in? What the settings' checkbox shows.

    Only when the Run value starts a program of this folder that exists, and Windows' own
    switch for it is not off.
    """
    if not supported():
        return False
    try:
        command = _stored_command()
        return bool(command) and _starts_this_copy(command) and not _switch_is_off()
    except OSError:
        return False


def set_enabled(on: bool) -> None:
    """Add or remove the autostart entry. Raises ``OSError`` / ``CommandTooLong`` when it cannot.

    Turning it on also takes back a "switched off" of Windows' own switch: otherwise ticking
    the box would change nothing at the next sign-in. (Turning it off leaves the switch alone:
    without the Run value it has nothing to start, and turning on here clears it again.)
    """
    if not supported():
        return
    winreg = _registry()
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command_line())
        else:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
    if on and switched_off_in_windows():
        # A missing StartupApproved value means "on"; Windows writes it again when the user
        # switches Hayate off there next time.
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as key:
            try:
                winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass


def refresh() -> bool:
    """At start: autostart is on, but it would start a program that is gone or another copy's.

    That happens after an update into a new folder (the browser's ZIP extracted as
    「taiga-main (1)」): the Run value still names the old folder's launcher. The copy that runs
    now takes it over. Windows' own switch is left as the user set it. True when the value
    was rewritten; never raises (a failure is logged and changes nothing).
    """
    if not supported():
        return False
    try:
        command = _stored_command()
        if not command or _starts_this_copy(command):
            return False  # off, or already this copy
        new = command_line()
        winreg = _registry()
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, new)
    except (OSError, ValueError) as e:
        log.warning("autostart could not be pointed at this copy (%s)", type(e).__name__)
        return False
    log.info("autostart now starts this copy of Hayate (it named a program that is gone or in another folder)")
    return True
