"""Deleting what a test's ``HayateApp`` made (TQ-05).

``shutdown()`` hides and stops everything but deletes nothing. The panel, the pointer effects,
the screen border's strips, the settings window and the tray menu have no parent (top-level
windows, and a tray icon's menu must not have one), and the app object itself has none either.
Left alone they pile up over a test run and keep their timers and connections alive.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QObject


def parentless(shell: Any) -> list[QObject]:
    """What an app made that nothing else deletes: its windows, the tray menu, the app itself."""
    made = [shell.panel, shell.effects, *shell.effects.windows(), shell.border, *shell.border.windows(), shell.tray.menu]
    if shell.settings_dialog is not None:
        made.append(shell.settings_dialog)
    # Last: with the app go its own children (bridges, timers, hot keys, tray icon, voice input).
    return [part for part in made if isinstance(part, QObject)] + [shell]


def delete_app(shell: Any) -> None:
    """Shut the app down (again is fine) and have Qt delete it and everything it made."""
    shell.shutdown()
    for part in parentless(shell):
        part.deleteLater()
