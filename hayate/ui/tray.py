"""The notification-area icon: the way back to the panel once it is hidden."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from ..events import Phase, PhaseChanged
from . import shell_strings as T

MESSAGE_MS = 10_000  # how long a balloon stays (Windows may show it as a notification instead)


class Tray(QObject):
    """Tray icon with the app menu. Without a system tray it does nothing (the signals stay usable)."""

    toggle_requested = Signal()  # left click, and the show / hide menu entry
    new_conversation_requested = Signal()
    settings_requested = Signal()
    selftest_requested = Signal()
    open_log_requested = Signal()
    quit_requested = Signal()
    message_clicked = Signal()  # the user clicked a balloon shown by show_message()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        icon: QIcon | None = None,
        panel_visible: Callable[[], bool] | None = None,
    ):
        super().__init__(parent)
        self._panel_visible = panel_visible
        self._phase = Phase.STARTING

        self.menu = QMenu()
        self.toggle_action = self._add(T.TRAY_SHOW, self.toggle_requested)
        self.new_action = self._add(T.TRAY_NEW, self.new_conversation_requested)
        self.menu.addSeparator()
        self.settings_action = self._add(T.TRAY_SETTINGS, self.settings_requested)
        self.selftest_action = self._add(T.TRAY_SELFTEST, self.selftest_requested)
        self.log_action = self._add(T.TRAY_LOG, self.open_log_requested)
        self.menu.addSeparator()
        self.quit_action = self._add(T.TRAY_QUIT, self.quit_requested)
        self.menu.aboutToShow.connect(self._update_toggle_label)

        self._icon: QSystemTrayIcon | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            if icon is None:
                from .icons import app_icon

                icon = app_icon()
            self._icon = QSystemTrayIcon(icon, self)
            self._icon.setContextMenu(self.menu)
            self._icon.activated.connect(self._on_activated)
            self._icon.messageClicked.connect(self.message_clicked)
            self._icon.setToolTip(self.tooltip())
            self._icon.show()

    @property
    def available(self) -> bool:
        """Is there an icon the user can click? (False on desktops without a system tray.)"""
        return self._icon is not None

    def tooltip(self) -> str:
        return T.TRAY_TOOLTIP.format(phase=T.PHASE_TEXT.get(self._phase, ""))

    def show_message(self, level: str, text: str) -> bool:
        """Show ``text`` in a balloon at the icon; False when this desktop cannot show one."""
        icon = self._icon
        if icon is None or not QSystemTrayIcon.supportsMessages():
            return False
        kind = QSystemTrayIcon.MessageIcon.Information if level == "info" else QSystemTrayIcon.MessageIcon.Warning
        icon.showMessage(T.APP_TITLE, text, kind, MESSAGE_MS)
        return True

    def set_busy(self, busy: bool) -> None:
        """While a request runs, the settings window cannot open: say so in the menu instead of failing quietly."""
        for action, idle_text, busy_text in (
            (self.settings_action, T.TRAY_SETTINGS, T.TRAY_SETTINGS_BUSY),
            (self.selftest_action, T.TRAY_SELFTEST, T.TRAY_SELFTEST_BUSY),
        ):
            action.setEnabled(not busy)
            action.setText(busy_text if busy else idle_text)

    def handle_event(self, event: object) -> None:
        if isinstance(event, PhaseChanged) and event.phase != self._phase:
            self._phase = event.phase
            if self._icon is not None:
                self._icon.setToolTip(self.tooltip())

    def close(self) -> None:
        """Remove the icon at once (Windows otherwise leaves a ghost icon until the mouse passes it)."""
        if self._icon is not None:
            self._icon.hide()
            self._icon = None
        self.menu.close()

    # ------------------------------------------------------------ internals
    def _add(self, text: str, signal) -> QAction:
        action = self.menu.addAction(text)
        action.triggered.connect(lambda _checked=False: signal.emit())
        return action

    def _update_toggle_label(self) -> None:
        visible = bool(self._panel_visible()) if self._panel_visible is not None else False
        self.toggle_action.setText(T.TRAY_HIDE if visible else T.TRAY_SHOW)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_requested.emit()
