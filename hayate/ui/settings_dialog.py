"""The settings window: a small normal window with tabs; every change applies at once.

The window never talks to the agent, the hot keys or the voice engine directly: it asks
its ``SettingsHost`` (the app shell), which stores the change and passes it on.
"""

from __future__ import annotations

import importlib.util
import sys
from typing import TYPE_CHECKING, Any, Callable, Protocol

from PySide6.QtCore import QEvent, QMargins, QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFocusEvent, QGuiApplication, QKeyEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..config import Settings, SettingsStore
from ..desktop.keys import KeyParseError, parse_combo
from ..events import Phase, PhaseChanged, SessionReady, TaskStarted
from ..selftest import VOICE_PACKAGES
from . import autostart
from . import shell_strings as T
from . import strings as S
from .hotkeys import HotkeyError, parse_hotkey

if TYPE_CHECKING:
    from ..voice.controller import VoiceInput

WINDOW_SIZE = QSize(468, 460)  # logical px; fixed, so the window can never be maximised
TAB_ABOUT = 5
TEXT_APPLY_DELAY_MS = 700  # after the last keystroke in a free-text setting
GAP_TO_PANEL = 12
FRAME_GUESS = QMargins(8, 32, 8, 8)  # title bar and borders, until the window system reports the real ones
_FALLBACK_COLORS = {"ok": "#18794E", "warn": "#AD5700", "muted": "#687076"}  # when no theme is loaded
_HOTKEY_FIELDS = (
    ("hotkey_summon", T.HOTKEY_SUMMON, T.HOTKEY_SUMMON_NOTE),
    ("hotkey_talk", T.HOTKEY_TALK, T.HOTKEY_TALK_NOTE),  # optional: "" = none
)


_MODIFIER_KEYS = frozenset(
    int(key.value) for key in (
        Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Shift, Qt.Key.Key_Meta, Qt.Key.Key_AltGr,
        Qt.Key.Key_Super_L, Qt.Key.Key_Super_R, Qt.Key.Key_CapsLock, Qt.Key.Key_NumLock, Qt.Key.Key_ScrollLock,
        Qt.Key.Key_unknown,
    )
)
_QT_KEY_NAMES = {
    int(key.value): name for key, name in (
        (Qt.Key.Key_Space, "space"), (Qt.Key.Key_Return, "enter"), (Qt.Key.Key_Enter, "enter"),
        (Qt.Key.Key_Tab, "tab"), (Qt.Key.Key_Backtab, "tab"), (Qt.Key.Key_Backspace, "backspace"),
        (Qt.Key.Key_Delete, "delete"), (Qt.Key.Key_Insert, "insert"), (Qt.Key.Key_Home, "home"),
        (Qt.Key.Key_End, "end"), (Qt.Key.Key_PageUp, "pageup"), (Qt.Key.Key_PageDown, "pagedown"),
        (Qt.Key.Key_Up, "up"), (Qt.Key.Key_Down, "down"), (Qt.Key.Key_Left, "left"), (Qt.Key.Key_Right, "right"),
        (Qt.Key.Key_Escape, "esc"), (Qt.Key.Key_Print, "printscreen"), (Qt.Key.Key_Pause, "pause"),
        (Qt.Key.Key_Menu, "menu"), (Qt.Key.Key_Zenkaku_Hankaku, "hankaku_zenkaku"), (Qt.Key.Key_Henkan, "henkan"),
        (Qt.Key.Key_Muhenkan, "muhenkan"), (Qt.Key.Key_Hiragana_Katakana, "kana"),
    )
}
#: Windows virtual-key codes of the named keys (what the key is, whatever the keyboard layout makes of it)
_VK_NAMES = {
    0x20: "space", 0x0D: "enter", 0x09: "tab", 0x08: "backspace", 0x2E: "delete", 0x2D: "insert", 0x24: "home",
    0x23: "end", 0x21: "pageup", 0x22: "pagedown", 0x26: "up", 0x28: "down", 0x25: "left", 0x27: "right",
    0x1B: "esc", 0x2C: "printscreen", 0x13: "pause", 0x5D: "menu", 0xF3: "hankaku_zenkaku", 0xF4: "hankaku_zenkaku",
    0x19: "hankaku_zenkaku", 0x1C: "henkan", 0x1D: "muhenkan", 0x15: "kana",
}


def _key_name(event: QKeyEvent) -> str | None:
    """The name of the main key of a key press ("k", "f5", "space"), or None for a modifier alone."""
    key = event.key()
    if key in _MODIFIER_KEYS:
        return None
    if sys.platform == "win32":  # Shift+1 is "!" to Qt; the virtual key is still the 1 key
        vk = event.nativeVirtualKey()
        if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
            return chr(vk).lower()
        if 0x70 <= vk <= 0x87:
            return f"f{vk - 0x6F}"
        if vk in _VK_NAMES:
            return _VK_NAMES[vk]
    if int(Qt.Key.Key_A.value) <= key <= int(Qt.Key.Key_Z.value) or int(Qt.Key.Key_0.value) <= key <= int(Qt.Key.Key_9.value):
        return chr(key).lower()
    if int(Qt.Key.Key_F1.value) <= key <= int(Qt.Key.Key_F24.value):
        return f"f{key - int(Qt.Key.Key_F1.value) + 1}"
    return _QT_KEY_NAMES.get(key)


def pressed_combo(event: QKeyEvent) -> str | None:
    """"ctrl+alt+k" for a key pressed together with Ctrl, Alt or Win; None for anything else."""
    held = event.modifiers()
    modifiers = [
        name for flag, name in (
            (Qt.KeyboardModifier.ControlModifier, "ctrl"), (Qt.KeyboardModifier.AltModifier, "alt"),
            (Qt.KeyboardModifier.ShiftModifier, "shift"), (Qt.KeyboardModifier.MetaModifier, "win"),
        ) if held & flag
    ]
    if not any(name != "shift" for name in modifiers):
        return None  # plain typing (the name of a key, for those who prefer to type it)
    key = _key_name(event)
    return "+".join([*modifiers, key]) if key else None


def capturable(combo: str) -> bool:
    """Can a pressed combination become a hot key? Only with Ctrl and Alt together, or with Win.

    Ctrl or Alt alone (with Shift or not) makes a shortcut that programs use every day:
    Ctrl+Backspace, Ctrl+Enter, Ctrl+W, Alt+Space ... Pressed in this field out of habit, it
    would at once stop doing its job in every program. (A combination typed by name and
    confirmed with Enter is a deliberate choice and is not limited like this.)
    """
    held = combo.split("+")[:-1]
    return "win" in held or ("ctrl" in held and "alt" in held)


def _combo_label(combo: str) -> str:
    """"ctrl+shift+left" -> "Ctrl+Shift+Left", also for a combination that cannot be a hot key."""
    try:
        return parse_combo(combo).display()
    except KeyParseError:
        return combo


class HotkeyField(QLineEdit):
    """A hot key is set by pressing it; typing its name and pressing Enter works as well."""

    captured = Signal()  # a combination was pressed: it is the text now
    refused = Signal(str)  # a combination was pressed that cannot become a hot key this way (see capturable)
    capture_started = Signal()  # the field has the keyboard and waits for a combination
    capture_ended = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None, *, empty: str = S.HOTKEY_CAPTURE):
        super().__init__(text, parent)
        # Key names are typed in Latin letters: with the Japanese input method on they
        # would come out full-width or as kana.
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, False)
        self._empty = empty  # what an empty field says while it does not wait for a key ("なし")
        self.setPlaceholderText(empty)
        self.capturing = False  # the field has the keyboard and waits for a combination

    def show_key(self, label: str) -> None:
        """Show the name of a key.

        While the field waits for a key the name is selected: what is pressed or typed next
        replaces it instead of being added to it.
        """
        self.setText(label)
        if self.capturing:
            self.selectAll()

    def focusInEvent(self, event: QFocusEvent) -> None:
        super().focusInEvent(event)
        self.capturing = True
        self.setPlaceholderText(S.HOTKEY_CAPTURE)
        self.clear()  # "キーを押してください" shows; leaving without a key brings the old one back
        self.capture_started.emit()

    def focusOutEvent(self, event: QFocusEvent) -> None:
        super().focusOutEvent(event)
        self.capturing = False
        self.setPlaceholderText(self._empty)
        self.capture_ended.emit()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        combo = pressed_combo(event)
        if combo is None:
            super().keyPressEvent(event)
            return
        if capturable(combo):
            event.accept()
            self.setText(combo)
            self.captured.emit()
            return
        # Ctrl or Alt alone: what the keys do in any text field (Ctrl+Backspace deletes, Ctrl+V
        # pastes, Ctrl+Enter is Enter), but never a character typed (Alt+W would type "w").
        # A combination the field has no use for is taken and answered with a note (it does
        # not go on to the window: Alt+Space would open the window menu).
        bare = QKeyEvent(
            event.type(), event.key(), event.modifiers(), event.nativeScanCode(), event.nativeVirtualKey(),
            event.nativeModifiers(), "", event.isAutoRepeat(), event.count(),
        )
        super().keyPressEvent(bare)
        event.setAccepted(bare.isAccepted())
        if not bare.isAccepted() and event.key() not in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self.refused.emit(combo)


class SettingsHost(Protocol):
    """What the settings window needs from the app shell."""

    def apply_settings(self, **changes: Any) -> None:
        """Store the changes and pass them on (agent, panel, voice)."""

    def set_hotkey(self, field: str, combo: str) -> bool:
        """Re-register a hot key and store it; False (nothing changed) when it cannot be used.

        An empty ``combo`` for "hotkey_talk" removes the extra talk key."""

    def hotkeys_supported(self) -> bool: ...

    # Optional (looked up with getattr): ``hotkey_registered(field) -> bool``, is that hot key
    # held by the app right now; ``voice_problem() -> str``, why the voice input could not be
    # created although its packages are installed.

    def border_available(self) -> bool:
        """Can the screen border be shown? (Only when it stays out of Claude's screenshots.)"""

    def open_login(self) -> None: ...

    def recheck_login(self) -> None: ...

    def current_voice(self) -> "VoiceInput | None": ...

    def run_selftest(self) -> None:
        """Start the self-test; the report arrives through ``show_selftest_report``."""

    def open_log(self) -> None: ...


def missing_voice_packages() -> list[str]:
    """Names of the optional speech packages that are not installed."""
    return [name for name in VOICE_PACKAGES if importlib.util.find_spec(name) is None]


def _model_installed() -> bool:
    """Is the speech model on disk? False when that cannot be told."""
    try:
        from ..voice import models

        return bool(models.is_installed())
    except Exception:
        return False


def _tone_color(tone: str) -> QColor:
    try:
        from .theme import palette

        return QColor(getattr(palette(), tone))
    except Exception:  # this window also works without the panel's theme
        return QColor(_FALLBACK_COLORS[tone])


class _StateDot(QWidget):
    """A small filled circle in a signal colour, in front of a state text."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._tone = "muted"
        self.setFixedSize(12, 20)

    def set_tone(self, tone: str) -> None:
        if tone != self._tone:
            self._tone = tone
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 (Qt name)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_tone_color(self._tone))
        painter.drawEllipse(1, 5, 10, 10)
        painter.end()


def _set_tone(label: QLabel, tone: str) -> None:
    """Switch a label's colour through the theme's ``tone`` property."""
    if label.property("tone") != tone:
        label.setProperty("tone", tone)
        label.style().unpolish(label)
        label.style().polish(label)


def _note(text: str = "") -> QLabel:
    """Small explanatory text under a control."""
    label = QLabel(text)
    label.setWordWrap(True)
    label.setProperty("tone", "muted")
    font = label.font()
    font.setPointSizeF(max(font.pointSizeF() - 1.0, 8.5))
    label.setFont(font)
    return label


def _combo(choices: tuple[tuple[str, str], ...] | list[tuple[str, str]], current: str) -> QComboBox:
    box = QComboBox()
    box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    _fill_combo(box, choices, current)
    return box


def _fill_combo(box: QComboBox, choices: tuple[tuple[str, str], ...] | list[tuple[str, str]], current: str) -> None:
    box.blockSignals(True)
    box.clear()
    for value, text in choices:
        box.addItem(text, value)
    box.setCurrentIndex(max(box.findData(current), 0))
    box.blockSignals(False)


def _button(text: str, on_click: Callable[[], Any]) -> QPushButton:
    button = QPushButton(text)
    button.clicked.connect(lambda _checked=False: on_click())
    return button


def _page() -> tuple[QWidget, QVBoxLayout]:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(8)
    return page, layout


def _form() -> QFormLayout:
    form = QFormLayout()
    form.setHorizontalSpacing(12)
    form.setVerticalSpacing(8)
    form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
    return form


class SettingsDialog(QWidget):
    """A plain top-level window (not a ``QDialog``: Enter must never press a default button)."""

    WINDOW_FLAGS = (
        Qt.WindowType.Window | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint
        | Qt.WindowType.WindowCloseButtonHint
    )

    def __init__(self, store: SettingsStore, host: SettingsHost, parent: QWidget | None = None):
        super().__init__(parent, self.WINDOW_FLAGS)
        self._store = store
        self._host = host
        self._voice: "VoiceInput | None" = None
        self._voice_percent = 0
        self._voice_note: tuple[str, str] | None = None  # (text, tone) shown under the model row
        self._phase = PhaseChanged(Phase.STARTING)
        self._session: SessionReady | None = None
        self._text_timer = QTimer(self)
        self._text_timer.setSingleShot(True)
        self._text_timer.setInterval(TEXT_APPLY_DELAY_MS)
        self._text_timer.timeout.connect(self._apply_blocked_windows)

        self.setWindowTitle(T.SETTINGS_TITLE)
        self.setFixedSize(WINDOW_SIZE)
        settings = store.get()
        self.tabs = QTabWidget(self)
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._account_tab(settings), T.TAB_ACCOUNT)
        self.tabs.addTab(self._behavior_tab(settings), T.TAB_BEHAVIOR)
        self.tabs.addTab(self._screen_tab(settings), T.TAB_SCREEN)
        self.tabs.addTab(self._controls_tab(settings), T.TAB_CONTROLS)
        self.tabs.addTab(self._voice_tab(settings), T.TAB_VOICE)
        self.tabs.addTab(self._about_tab(), T.TAB_ABOUT)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 6, 0, 0)
        outer.addWidget(self.tabs)
        self._refresh_account()
        self.refresh_border()
        self.refresh_voice()

    # ================================================================ public
    def handle_event(self, event: object) -> None:
        """Agent events (GUI thread): keeps the account tab current; hides when work starts."""
        if isinstance(event, PhaseChanged):
            self._phase = event
            self._refresh_account()
        elif isinstance(event, SessionReady):
            self._session = event
            self._refresh_account()
        elif isinstance(event, TaskStarted):
            self.hide()  # the agent is about to operate the screen: nothing of ours may sit on it

    def open_at(self, avoid: QRect | None = None, *, tab: int | None = None) -> None:
        """Show and activate the window, beside ``avoid`` (the panel) rather than under it."""
        if tab is not None:
            self.tabs.setCurrentIndex(tab)
        if not self.isVisible():
            _fill_combo(self.target_monitor, self._monitor_choices(), self._store.get().target_monitor)
            self.refresh_border()
            self.refresh_voice()
            self.refresh_autostart()
            self.move(self._position(avoid))
            # The real frame is known only once the window is up: correct a guess that was too small.
            # (With the window as context: deleted meanwhile, at quit, the calls are dropped.)
            QTimer.singleShot(0, self, self._keep_on_screen)
            QTimer.singleShot(250, self, self._keep_on_screen)
        self.show()
        self.raise_()
        self.activateWindow()

    def start_selftest(self) -> None:
        if not self.selftest_button.isEnabled():
            return  # one is running already
        self.tabs.setCurrentIndex(TAB_ABOUT)
        self.selftest_button.setEnabled(False)
        self.selftest_button.setText(T.ABOUT_SELFTEST_RUNNING)
        self._host.run_selftest()

    def show_selftest_report(self, report: str) -> None:
        self.selftest_button.setEnabled(True)
        self.selftest_button.setText(T.ABOUT_SELFTEST)
        self.report_view.setPlainText(report)
        self.report_view.setVisible(True)
        self.copy_button.setVisible(True)
        self.about_notes.setVisible(False)  # the report needs the room

    def refresh_border(self) -> None:
        """Offer the screen border only where it stays out of Claude's screenshots.

        Elsewhere the box shows off and says why; the stored choice is kept for a run in
        which capture exclusion works.
        """
        available = bool(self._host.border_available())
        self.show_border.blockSignals(True)  # showing it off here is not the user's choice
        self.show_border.setChecked(available and self._store.get().show_screen_border)
        self.show_border.blockSignals(False)
        self.show_border.setEnabled(available)
        self.border_note.setVisible(not available)

    def refresh_autostart(self) -> None:
        """Show what Windows will do at the next sign-in, as it is now.

        The box is clear also when Hayate is switched off in Windows' own list of startup apps,
        or when the entry starts another (or a deleted) copy. That switch changes outside Hayate
        (Task Manager, 設定 → スタートアップ アプリ) and the app keeps one window per run, so this
        is read again each time the window opens or comes back to the front. A note left by a
        write that failed goes with it: the box shows the state that resulted.
        """
        on_windows = autostart.supported()
        self.autostart.setEnabled(on_windows)
        self.autostart.setChecked(on_windows and autostart.is_enabled())  # (no clicked signal: not the user's choice)
        if not on_windows:
            note = T.AUTOSTART_WINDOWS_ONLY
        else:
            note = T.AUTOSTART_OFF_IN_WINDOWS if autostart.switched_off_in_windows() else ""
        self.autostart_note.setText(note)
        _set_tone(self.autostart_note, "muted")
        self.autostart_note.setVisible(bool(note))

    def refresh_voice(self) -> None:
        """Bring the voice tab in line with the settings and the host's current ``VoiceInput``."""
        voice = self._host.current_voice()
        if voice is not self._voice:
            if self._voice is not None:
                for signal, slot in self._voice_connections(self._voice):
                    try:
                        signal.disconnect(slot)
                    except (RuntimeError, TypeError):  # the old object is already gone
                        pass
            self._voice = voice
            self._voice_note = None
            if voice is not None:
                for signal, slot in self._voice_connections(voice):
                    signal.connect(slot)
        settings = self._store.get()
        missing = missing_voice_packages()
        self.voice_missing.setVisible(bool(missing))
        self.voice_command.setVisible(bool(missing) and bool(self.voice_command.text()))
        problem = self._voice_problem(settings.voice_enabled, missing)
        self.voice_problem.setText(problem)
        self.voice_problem.setVisible(bool(problem))
        self.voice_enabled.setEnabled(not missing)
        self.voice_enabled.setChecked(settings.voice_enabled and not missing)
        self.voice_auto_send.setEnabled(voice is not None)
        self.voice_device.setEnabled(voice is not None)
        devices = voice.devices() if voice is not None else []
        _fill_combo(self.voice_device, devices or [("", T.VOICE_DEFAULT_DEVICE)], settings.voice_device)
        self._refresh_voice_model()

    # ============================================================== account
    def _account_tab(self, settings: Settings) -> QWidget:
        page, layout = _page()
        row = QHBoxLayout()
        row.setSpacing(8)
        self.account_dot = _StateDot()
        self.account_state = QLabel()
        self.account_state.setWordWrap(True)
        row.addWidget(self.account_dot, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(self.account_state, 1)
        layout.addLayout(row)
        self.account_details = _note()
        layout.addWidget(self.account_details)
        layout.addSpacing(2)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.relogin_button = _button(T.ACCOUNT_RELOGIN, self._host.open_login)
        self.recheck_button = _button(T.ACCOUNT_RECHECK, self._host.recheck_login)
        buttons.addWidget(self.relogin_button)
        buttons.addWidget(self.recheck_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addSpacing(12)

        self.plan_only = QCheckBox(T.PLAN_ONLY)
        self.plan_only.setChecked(settings.plan_only)
        self.plan_only.toggled.connect(lambda on: self._host.apply_settings(plan_only=bool(on)))
        layout.addWidget(self.plan_only)
        layout.addWidget(_note(T.PLAN_ONLY_NOTE))
        layout.addSpacing(6)
        layout.addWidget(_note(T.PLAN_SHARED_NOTE))
        layout.addStretch(1)
        return page

    def _refresh_account(self) -> None:
        phase, session = self._phase, self._session
        details = ""
        if phase.phase == Phase.NEEDS_LOGIN:
            tone, text = "warn", phase.detail or T.ACCOUNT_NEEDS_LOGIN
        elif phase.phase == Phase.ERROR:
            tone, text = "warn", phase.detail or T.ACCOUNT_ERROR
        elif phase.phase == Phase.STARTING or session is None:
            tone, text = "muted", T.ACCOUNT_STARTING
        else:
            if session.plan_login:
                tone = "ok"
                text = f"{T.ACCOUNT_PLAN_OK}（{session.plan}）" if session.plan else T.ACCOUNT_PLAN_OK
            else:
                tone, text = "warn", T.ACCOUNT_NOT_PLAN
            template = T.ACCOUNT_DETAILS_CLI if session.cli_version else T.ACCOUNT_DETAILS
            details = template.format(model=S.model_name(session.model), version=session.cli_version)
        self.account_dot.set_tone(tone)
        self.account_state.setText(text)
        _set_tone(self.account_state, "warn" if tone == "warn" else "")
        self.account_details.setText(details)
        self.account_details.setVisible(bool(details))

    # ============================================================= behaviour
    def _behavior_tab(self, settings: Settings) -> QWidget:
        page, layout = _page()
        form = _form()
        self.model = _combo(T.MODEL_CHOICES, settings.model)
        self.model.activated.connect(lambda _index: self._host.apply_settings(model=self.model.currentData()))
        form.addRow(T.MODEL, self.model)
        form.addRow("", _note(T.MODEL_NOTE))

        self.confirm_mode = _combo(T.CONFIRM_CHOICES, settings.confirm_mode)
        self.confirm_mode.activated.connect(
            lambda _index: self._host.apply_settings(confirm_mode=self.confirm_mode.currentData())
        )
        form.addRow(T.CONFIRM_MODE, self.confirm_mode)

        self.max_steps = self._spin(5, 300, settings.max_steps, T.MAX_STEPS_SUFFIX, "max_steps", step=5)
        form.addRow(T.MAX_STEPS, self.max_steps)
        self.keep_context = self._spin(0, 120, settings.keep_context_minutes, T.KEEP_CONTEXT_SUFFIX, "keep_context_minutes")
        form.addRow(T.KEEP_CONTEXT, self.keep_context)
        form.addRow("", _note(T.KEEP_CONTEXT_NOTE))

        heading = QLabel(T.ADVANCED)
        heading.setProperty("tone", "muted")
        heading.setContentsMargins(0, 10, 0, 0)
        form.addRow(heading)
        self.effort = _combo(T.EFFORT_CHOICES, settings.effort)
        self.effort.activated.connect(lambda _index: self._host.apply_settings(effort=self.effort.currentData()))
        form.addRow(T.EFFORT, self.effort)
        layout.addLayout(form)
        layout.addStretch(1)
        return page

    def _spin(self, low: int, high: int, value: int, suffix: str, field: str, *, step: int = 1) -> QSpinBox:
        box = QSpinBox()
        box.setRange(low, high)
        box.setSingleStep(step)
        box.setSuffix(suffix)
        box.setKeyboardTracking(False)  # apply a typed number once, not after every digit
        box.setValue(value)
        box.setMinimumWidth(96)
        box.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        box.valueChanged.connect(lambda number: self._host.apply_settings(**{field: int(number)}))
        return box

    # ================================================================ screen
    def _screen_tab(self, settings: Settings) -> QWidget:
        page, layout = _page()
        form = _form()
        self.target_monitor = _combo(self._monitor_choices(), settings.target_monitor)
        self.target_monitor.activated.connect(
            lambda _index: self._host.apply_settings(target_monitor=self.target_monitor.currentData())
        )
        form.addRow(T.TARGET_MONITOR, self.target_monitor)
        self.image_quality = _combo(T.QUALITY_CHOICES, settings.image_quality)
        self.image_quality.activated.connect(
            lambda _index: self._host.apply_settings(image_quality=self.image_quality.currentData())
        )
        form.addRow(T.IMAGE_QUALITY, self.image_quality)
        layout.addLayout(form)
        layout.addSpacing(4)

        self.show_pointer = self._check(T.SHOW_POINTER, settings.show_pointer_effects, "show_pointer_effects")
        self.show_border = self._check(T.SHOW_BORDER, settings.show_screen_border, "show_screen_border")
        self.border_note = _note(T.SHOW_BORDER_UNAVAILABLE)
        self.border_note.setContentsMargins(24, 0, 0, 0)  # under the box's text, not under the box
        self.compact = self._check(T.COMPACT, settings.compact_while_working, "compact_while_working")
        self.stop_on_mouse = self._check(T.STOP_ON_MOUSE, settings.stop_on_mouse, "stop_on_mouse")
        self.stop_on_mouse_note = _note(T.STOP_ON_MOUSE_NOTE)
        self.stop_on_mouse_note.setContentsMargins(24, 0, 0, 0)
        for widget in (self.show_pointer, self.show_border, self.border_note, self.compact, self.stop_on_mouse,
                       self.stop_on_mouse_note):
            layout.addWidget(widget)
        layout.addSpacing(6)

        layout.addWidget(QLabel(T.BLOCKED_WINDOWS))
        self.blocked_windows = QPlainTextEdit()
        self.blocked_windows.setPlainText("\n".join(settings.blocked_windows))
        self.blocked_windows.setTabChangesFocus(True)
        self.blocked_windows.setMinimumHeight(84)
        self.blocked_windows.textChanged.connect(self._text_timer.start)
        layout.addWidget(self.blocked_windows, 1)
        layout.addWidget(_note(T.BLOCKED_WINDOWS_NOTE))
        return page

    def _check(self, text: str, checked: bool, field: str) -> QCheckBox:
        box = QCheckBox(text)
        box.setChecked(checked)
        box.toggled.connect(lambda on: self._host.apply_settings(**{field: bool(on)}))
        return box

    def _monitor_choices(self) -> list[tuple[str, str]]:
        """"auto" plus one entry per screen, numbered the way the desktop backend numbers them."""
        current = self._store.get().target_monitor
        primary = QGuiApplication.primaryScreen()
        screens = sorted(
            QGuiApplication.screens(),
            key=lambda s: (s is not primary, s.geometry().left(), s.geometry().top()),
        )
        choices = [("auto", T.MONITOR_AUTO)]
        for index, screen in enumerate(screens):
            size = screen.size() * screen.devicePixelRatio()
            template = T.MONITOR_ITEM_PRIMARY if screen is primary else T.MONITOR_ITEM
            choices.append((str(index), template.format(number=index + 1, width=round(size.width()), height=round(size.height()))))
        if current.isdigit() and int(current) >= len(screens):
            choices.append((current, T.MONITOR_ITEM_MISSING.format(number=int(current) + 1)))
        return choices

    def _apply_blocked_windows(self) -> None:
        self._text_timer.stop()
        entries = [line.strip() for line in self.blocked_windows.toPlainText().splitlines() if line.strip()]
        if entries != self._store.get().blocked_windows:
            self._host.apply_settings(blocked_windows=entries)

    # ============================================================== controls
    def _controls_tab(self, settings: Settings) -> QWidget:
        page, layout = _page()
        supported = self._host.hotkeys_supported()
        self.hotkey_edits: dict[str, HotkeyField] = {}
        self.hotkey_notes: dict[str, QLabel] = {}
        self._hotkey_note_texts: dict[str, str] = {}
        self._capture_notes: dict[str, str] = {}  # the note shown while a field waits for a key
        for field, title, note in _HOTKEY_FIELDS:
            optional = field == "hotkey_talk"
            layout.addWidget(QLabel(title))
            row = QHBoxLayout()
            row.setSpacing(8)
            edit = HotkeyField(self._hotkey_label(getattr(settings, field)), empty=T.HOTKEY_NONE if optional else S.HOTKEY_CAPTURE)
            edit.setEnabled(supported)
            edit.returnPressed.connect(lambda field=field: self._apply_hotkey(field))
            edit.captured.connect(lambda field=field: self._apply_hotkey(field))
            edit.refused.connect(lambda combo, field=field: self._capture_refused(field, combo))
            edit.capture_started.connect(lambda field=field: self._capture_started(field))
            edit.capture_ended.connect(lambda field=field: self._capture_ended(field))
            button = _button(T.HOTKEY_APPLY, lambda field=field: self._apply_hotkey(field))
            button.setEnabled(supported)
            row.addWidget(edit, 1)
            row.addWidget(button)
            if optional:  # the extra talk key can go again: holding the summon key talks anyway
                self.hotkey_clear = _button(T.HOTKEY_CLEAR, self._clear_talk_key)
                self.hotkey_clear.setEnabled(supported and bool(settings.hotkey_talk))
                row.addWidget(self.hotkey_clear)
            layout.addLayout(row)
            self.hotkey_edits[field] = edit
            self.hotkey_notes[field] = _note(note)
            self._hotkey_note_texts[field] = note
            layout.addWidget(self.hotkey_notes[field])
            layout.addSpacing(4)
        if not supported:
            layout.addWidget(_note(T.HOTKEY_WINDOWS_ONLY))
        layout.addSpacing(6)

        self.autostart = QCheckBox(T.AUTOSTART)
        self.autostart.clicked.connect(self._apply_autostart)  # the user's clicks only, not refresh_autostart
        layout.addWidget(self.autostart)
        self.autostart_note = _note()
        layout.addWidget(self.autostart_note)
        self.refresh_autostart()
        layout.addStretch(1)
        layout.addWidget(_note(T.STOP_HINT))
        return page

    @staticmethod
    def _hotkey_label(combo: str) -> str:
        try:
            return parse_hotkey(combo).label
        except HotkeyError:
            return combo

    @staticmethod
    def _canonical(combo: str) -> str:
        try:
            return parse_hotkey(combo).text
        except HotkeyError:
            return ""

    def _hotkey_registered(self, field: str) -> bool:
        """Is this hot key held by the app now? Then pressing it reaches the app, not the field."""
        ask = getattr(self._host, "hotkey_registered", None)
        if callable(ask):
            return bool(ask(field))
        if not self._host.hotkeys_supported() or not getattr(self._store.get(), field):
            return False
        return field != "hotkey_talk" or self._host.current_voice() is not None

    def _capture_note(self, field: str, text: str, tone: str = "") -> None:
        """A note that only holds while the field waits for a key (it goes when the field is left)."""
        note = self.hotkey_notes[field]
        note.setText(text)
        _set_tone(note, tone)
        self._capture_notes[field] = text

    def _capture_started(self, field: str) -> None:
        if self._hotkey_registered(field):
            label = self._hotkey_label(getattr(self._store.get(), field))
            self._capture_note(field, S.HOTKEY_CAPTURE_REGISTERED.format(keys=label))
        else:
            self._capture_note(field, S.HOTKEY_CAPTURE_NOTE)

    def _capture_refused(self, field: str, combo: str) -> None:
        """A combination was pressed that would take an everyday shortcut away: say what works instead."""
        self._capture_note(field, S.HOTKEY_CAPTURE_COMMON.format(keys=_combo_label(combo)), "warn")

    def _capture_ended(self, field: str) -> None:
        edit, note = self.hotkey_edits[field], self.hotkey_notes[field]
        if not edit.text().strip():
            edit.setText(self._hotkey_label(getattr(self._store.get(), field)))  # left without a key: unchanged
        if note.text() == self._capture_notes.pop(field, None):
            note.setText(self._hotkey_note_texts[field])
            _set_tone(note, "")

    def _apply_hotkey(self, field: str) -> None:
        edit, note = self.hotkey_edits[field], self.hotkey_notes[field]
        settings = self._store.get()
        stored = getattr(settings, field)
        typed = edit.text().strip()
        if not typed and edit.capturing:
            edit.show_key(self._hotkey_label(stored))  # Enter before any key: nothing was tried, the key stays
            return
        if not typed:
            # 変更 next to an empty field (no extra talk key yet): it waits for the keys.
            edit.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        reason = T.HOTKEY_UNUSABLE_TAKEN
        try:
            hotkey = parse_hotkey(typed)
        except HotkeyError as e:
            hotkey = None
            reason = T.HOTKEY_UNUSABLE_RESERVED if e.reserved else T.HOTKEY_UNUSABLE_FORMAT
        if hotkey is not None and hotkey.text == stored:
            edit.show_key(hotkey.label)
            return
        usable = hotkey is not None
        if usable and any(self._canonical(getattr(settings, other)) == hotkey.text for other, _, _ in _HOTKEY_FIELDS if other != field):
            usable, reason = False, T.HOTKEY_UNUSABLE_SAME
        if usable and self._host.set_hotkey(field, hotkey.text):
            edit.show_key(hotkey.label)
            note.setText(T.HOTKEY_OK)
            _set_tone(note, "ok")
            if field == "hotkey_talk":
                self.hotkey_clear.setEnabled(True)
            return
        # Not usable: say why, and show the combination that is still in force.
        attempted = hotkey.label if hotkey is not None else typed
        note.setText(f"{attempted}: {reason}" if attempted else reason)
        _set_tone(note, "warn")
        edit.show_key(self._hotkey_label(stored))

    def _clear_talk_key(self) -> None:
        """なしにする: no extra talk key any more (holding the summon key still talks)."""
        edit, note = self.hotkey_edits["hotkey_talk"], self.hotkey_notes["hotkey_talk"]
        if not self._host.set_hotkey("hotkey_talk", ""):
            return
        edit.show_key("")
        note.setText(T.HOTKEY_CLEARED)
        _set_tone(note, "ok")
        self.hotkey_clear.setEnabled(False)

    def _apply_autostart(self, on: bool) -> None:
        try:
            autostart.set_enabled(bool(on))
        except (OSError, ValueError) as e:
            # Windows' own message (in the PC's language) for an OSError; ours for a folder too deep.
            too_long = isinstance(e, autostart.CommandTooLong)
            self.autostart_note.setText(T.AUTOSTART_PATH_TOO_LONG if too_long else T.AUTOSTART_FAILED.format(message=e))
            _set_tone(self.autostart_note, "warn")
            self.autostart_note.setVisible(True)
            self.autostart.setChecked(not on)
            return
        self.autostart_note.setVisible(False)

    # ================================================================= voice
    def _voice_tab(self, settings: Settings) -> QWidget:
        page, layout = _page()
        self.voice_missing = _note(T.VOICE_MISSING)
        self.voice_command = QLineEdit(getattr(T, "VOICE_INSTALL_COMMAND", ""))
        self.voice_command.setReadOnly(True)  # selectable, so the command can be copied
        layout.addWidget(self.voice_missing)
        layout.addWidget(self.voice_command)
        self.voice_problem = _note()  # installed, but it would not load
        _set_tone(self.voice_problem, "warn")
        layout.addWidget(self.voice_problem)

        self.voice_enabled = QCheckBox(T.VOICE_ENABLED)
        self.voice_enabled.clicked.connect(self._apply_voice_enabled)
        layout.addWidget(self.voice_enabled)
        self.voice_auto_send = self._check(T.VOICE_AUTO_SEND, settings.voice_auto_send, "voice_auto_send")
        layout.addWidget(self.voice_auto_send)
        layout.addSpacing(4)

        form = _form()
        self.voice_device = _combo([("", T.VOICE_DEFAULT_DEVICE)], "")
        self.voice_device.activated.connect(
            lambda _index: self._host.apply_settings(voice_device=self.voice_device.currentData() or "")
        )
        form.addRow(T.VOICE_DEVICE, self.voice_device)

        model_row = QHBoxLayout()
        model_row.setSpacing(8)
        self.voice_state = QLabel()
        self.voice_state.setWordWrap(True)  # "未ダウンロード（通信量 …）" is longer than the row
        self.voice_download = _button(T.VOICE_DOWNLOAD, self._download_voice_model)
        self.voice_download.setProperty("kind", "primary")
        self.voice_cancel = _button(T.VOICE_CANCEL, self._cancel_voice_download)
        self.voice_delete = _button(T.VOICE_DELETE, self._delete_voice_model)
        model_row.addWidget(self.voice_state, 1)
        for button in (self.voice_download, self.voice_cancel, self.voice_delete):
            model_row.addWidget(button)
        form.addRow(T.VOICE_MODEL, model_row)
        layout.addLayout(form)

        self.voice_progress = QProgressBar()
        self.voice_progress.setRange(0, 100)
        self.voice_progress.setTextVisible(False)
        self.voice_progress.setFixedHeight(4)
        layout.addWidget(self.voice_progress)
        self.voice_message = _note()
        layout.addWidget(self.voice_message)
        layout.addStretch(1)
        layout.addWidget(_note(T.VOICE_PRIVACY))
        return page

    def _voice_problem(self, enabled: bool, missing: list[str]) -> str:
        """Plain words for voice input that is switched on and installed, but could not be started."""
        if not enabled or missing or self._voice is not None:
            return ""
        ask = getattr(self._host, "voice_problem", None)
        reason = ask() if callable(ask) else ""
        return reason or S.VOICE_CANNOT_LOAD

    def _voice_connections(self, voice: "VoiceInput") -> list[tuple[Any, Callable[..., None]]]:
        return [
            (voice.state_changed, self._on_voice_state),
            (voice.progress, self._on_voice_progress),
            (voice.error, self._on_voice_error),
        ]

    def _apply_voice_enabled(self, on: bool) -> None:
        self._host.apply_settings(voice_enabled=bool(on))
        self.refresh_voice()  # the host has created or shut down the voice input

    def _download_voice_model(self) -> None:
        if self._voice is not None:
            self._voice_percent = 0
            self._voice.download_model()

    def _cancel_voice_download(self) -> None:
        if self._voice is not None:
            self._voice.cancel_download()

    def _delete_voice_model(self) -> None:
        try:
            from ..voice import models

            models.remove()
        except Exception as e:
            self._voice_note = (T.VOICE_DELETE_FAILED.format(message=e), "warn")
        else:
            self._voice_note = (T.VOICE_DELETED, "muted")
            if self._voice is not None:
                self._voice.prepare()  # lets it notice that the files are gone
        self._refresh_voice_model()

    def _on_voice_state(self, state: str) -> None:
        if state in ("downloading", "loading", "listening"):
            self._voice_note = None  # things moved on: the old message no longer applies
        self._refresh_voice_model()

    def _on_voice_progress(self, fraction: float) -> None:
        self._voice_percent = max(0, min(100, round(float(fraction) * 100)))
        self._refresh_voice_model()

    def _on_voice_error(self, message: str) -> None:
        self._voice_note = (message, "warn")
        self._refresh_voice_model()

    def _refresh_voice_model(self) -> None:
        voice = self._voice
        state = voice.state if voice is not None else "off"
        if voice is None:
            enabled = self._store.get().voice_enabled and not missing_voice_packages()
            self.voice_state.setText(S.VOICE_NOT_LOADED if enabled else T.VOICE_OFF_NOTE)
        else:
            self.voice_state.setText(T.VOICE_STATE.get(state, state).format(percent=self._voice_percent))
        self.voice_state.setEnabled(voice is not None)
        installed = _model_installed()
        downloading = state == "downloading"
        self.voice_download.setVisible(voice is not None and state in ("needs_model", "error") and not installed)
        self.voice_cancel.setVisible(downloading)
        self.voice_delete.setVisible(voice is not None and state in ("ready", "error") and installed)
        self.voice_progress.setVisible(downloading)
        self.voice_progress.setValue(self._voice_percent if downloading else 0)
        text, tone = self._voice_note or ("", "muted")
        self.voice_message.setText(text)
        _set_tone(self.voice_message, tone)
        self.voice_message.setVisible(bool(text))

    # ================================================================= about
    def _about_tab(self) -> QWidget:
        page, layout = _page()
        title = QLabel(T.ABOUT_VERSION.format(version=__version__))
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        layout.addSpacing(4)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.selftest_button = _button(T.ABOUT_SELFTEST, self.start_selftest)
        self.log_button = _button(T.ABOUT_LOG, self._host.open_log)
        self.copy_button = _button(T.ABOUT_COPY, lambda: QApplication.clipboard().setText(self.report_view.toPlainText()))
        self.copy_button.setVisible(False)
        buttons.addWidget(self.selftest_button)
        buttons.addWidget(self.log_button)
        buttons.addStretch(1)
        buttons.addWidget(self.copy_button)
        layout.addLayout(buttons)

        self.report_view = QPlainTextEdit()
        self.report_view.setReadOnly(True)
        self.report_view.setVisible(False)
        layout.addWidget(self.report_view, 1)

        self.about_notes = QWidget()
        notes = QVBoxLayout(self.about_notes)
        notes.setContentsMargins(0, 0, 0, 0)
        notes.setSpacing(8)
        notes.addWidget(_note(T.ABOUT_SELFTEST_INTRO))
        notes.addSpacing(8)
        notes.addWidget(_note(T.ABOUT_PRIVACY))
        notes.addStretch(1)
        layout.addWidget(self.about_notes, 1)
        return page

    # ============================================================== plumbing
    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 (Qt name)
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 (Qt name)
        if self._text_timer.isActive():
            self._apply_blocked_windows()  # do not lose text typed just before closing
        super().hideEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isVisible() and self.isActiveWindow():
            # Back from Task Manager or Windows' settings, where the note sends the user.
            self.refresh_autostart()

    def _frame_margins(self) -> QMargins:
        handle = self.windowHandle()
        margins = handle.frameMargins() if handle is not None else QMargins()
        return margins if not margins.isNull() else FRAME_GUESS

    def _position(self, avoid: QRect | None) -> QPoint:
        """Top-left of the window frame: beside ``avoid`` when there is room, else centred on its screen."""
        screen = (QGuiApplication.screenAt(avoid.center()) if avoid is not None else None) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        margins = self._frame_margins()
        width = self.width() + margins.left() + margins.right()
        height = self.height() + margins.top() + margins.bottom()
        if avoid is not None:
            lowest = area.bottom() + 1 - height
            top = max(area.top(), min(avoid.bottom() + 1 - height, lowest))
            for left in (avoid.left() - width - GAP_TO_PANEL, avoid.right() + 1 + GAP_TO_PANEL):
                if area.left() <= left and left + width <= area.right() + 1:
                    return QPoint(left, top)
        centred = QRect(0, 0, width, height)
        centred.moveCenter(area.center())
        return QPoint(max(area.left(), centred.left()), max(area.top(), centred.top()))

    def _keep_on_screen(self) -> None:
        """Pull the window back when its frame hangs over the edge of the screen's work area."""
        if not self.isVisible():
            return
        frame = self.frameGeometry()
        screen = QGuiApplication.screenAt(frame.center()) or self.screen() or QGuiApplication.primaryScreen()
        area = screen.availableGeometry()
        x = max(area.left(), min(frame.left(), area.right() + 1 - frame.width()))
        y = max(area.top(), min(frame.top(), area.bottom() + 1 - frame.height()))
        if (x, y) != (frame.left(), frame.top()):
            self.move(x, y)
