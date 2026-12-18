"""The floating panel: one small window with a full view and a slim bar view.

The panel never covers the work: it is capped to a fraction of the screen, shrinks to a
bar while the agent operates the PC, moves away when the agent needs the spot it is on
and never takes keyboard focus while a request runs (see the focus rules in the UI
contract). It talks to the agent only through ``PanelActions`` and ``handle_event``.
"""

from __future__ import annotations

import ctypes
import sys
import time
from typing import TYPE_CHECKING, Callable, Protocol

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QColor, QContextMenuEvent, QGuiApplication, QKeyEvent, QPainter, QPainterPath, QPen, QRegion, QScreen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLayout, QMenu, QScrollArea, QVBoxLayout, QWidget

from ..config import SettingsStore
from ..events import (
    AssistantDelta, AssistantText, ConfirmRequested, Notice, Phase, PhaseChanged, QuestionAsked, RequestClosed,
    SessionReady, StepFinished, StepStarted, TaskFinished, TaskStarted, UsageChanged,
)
from . import coords, icons, native, strings as S, theme
from .feed import FeedModel, FeedView, first_line
from .hotkeys import HotkeyError, parse_hotkey
from .widgets import (
    Card, ConfirmCard, DragArea, ElidedLabel, ErrorCard, IconButton, IconView, MicButton, NoticeBanner,
    QuestionCard, RequestBox, RequestEdit, SignInCard, StatusDot, StatusLine, VoicePrompt, WelcomeCard, button,
    join_text, refresh_layout,
)

if TYPE_CHECKING:
    from ..voice.controller import VoiceInput


class PanelActions(Protocol):
    """What the panel asks of the agent side; ``AgentController`` satisfies it. All calls return at once."""

    def submit(self, text: str) -> None: ...
    def stop(self) -> None: ...
    def answer_confirm(self, request_id: int, approved: bool) -> None: ...
    def answer_question(self, request_id: int, text: str | None) -> None: ...  # None = dismiss (stops the task)
    def new_conversation(self) -> None: ...
    def open_login(self) -> None: ...
    def recheck_login(self) -> None: ...  # also the "retry" action in the error state


BUSY_PHASES = (Phase.THINKING, Phase.ACTING, Phase.CONFIRMING, Phase.STOPPING)
_UNAVAILABLE = {
    Phase.STARTING: S.PLACEHOLDER_STARTING,
    Phase.NEEDS_LOGIN: S.PLACEHOLDER_LOGIN,
    Phase.ERROR: S.PLACEHOLDER_ERROR,
}
#: dot colour and pulse per phase
_DOT = {
    Phase.STARTING: ("muted", "slow"),
    Phase.NEEDS_LOGIN: ("warn", ""),
    Phase.IDLE: ("ok", ""),
    Phase.THINKING: ("accent", "slow"),
    Phase.ACTING: ("accent", "fast"),
    Phase.CONFIRMING: ("warn", ""),
    Phase.STOPPING: ("muted", ""),
    Phase.ERROR: ("danger", ""),
}
_VOICE_SIGNALS = ("state_changed", "level", "partial", "final", "error", "progress")
_VOICE_TOO_SHORT = 2  # a recognised text of at most this many characters is never sent by itself
_FEED_MIN_HEIGHT = 26  # one row; a feed with less room than this is not shown
_CARD_MIN_HEIGHT = 48  # what is left of the card area on a screen too small for the card
_OVERHANG = theme.PAD - 2  # scroll bars of the feed and the card area sit in the right padding
_WIDGET_MAX = 16777215  # QWIDGETSIZE_MAX
_DRAG_SETTLE_MS = 300  # a window dragged by the window system counts as dropped after resting this long
_DRAG_SETTLE_RETRIES = 20  # ... unless a button is still held; then it is asked again, this many times
_DRAG_WATCH_S = 3.0  # after such a drop, a move we did not make means the drag was only resting
_PUT_BACK_TRIES = 3  # times per showing that the panel returns to its place after the window system moved it


def _mouse_button_down() -> bool:
    """Is a mouse button held right now?

    Windows is asked directly: while the window system runs a drag, Qt does not see the
    button. Elsewhere Qt's own idea of the buttons has to do.
    """
    if sys.platform == "win32":
        try:
            state = ctypes.windll.user32.GetAsyncKeyState
            return bool((state(0x01) | state(0x02)) & 0x8000)  # VK_LBUTTON, VK_RBUTTON (swapped buttons)
        except (AttributeError, OSError):
            pass
    return bool(QGuiApplication.mouseButtons() & (Qt.MouseButton.LeftButton | Qt.MouseButton.RightButton))


def _foreground_window() -> int:
    """The window in front when it belongs to another program (Windows), else 0."""
    try:
        return int(native.foreground_handle() or 0)
    except (AttributeError, OSError, ValueError):
        return 0


def _give_focus_to(hwnd: int) -> bool:
    """Bring a window of another program back to the front: best effort, Windows only.

    The foreground owner may hand the foreground on with SetForegroundWindow; the panel
    is that owner right after the user answered in it by keyboard.
    """
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        from ctypes import wintypes

        set_foreground = ctypes.WinDLL("user32", use_last_error=True).SetForegroundWindow
        set_foreground.restype = wintypes.BOOL
        set_foreground.argtypes = [wintypes.HWND]
        return bool(set_foreground(wintypes.HWND(hwnd)))
    except (AttributeError, OSError):
        return False


def _hotkey_label(combo: str) -> str:
    """"ctrl+alt+space" -> "Ctrl+Alt+Space"; "" for a combination that is not valid."""
    try:
        return parse_hotkey(combo).label
    except HotkeyError:
        return ""


class _Header(DragArea):
    """Title row of the full view; the window is dragged by it."""

    menu_requested = Signal(QPoint)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedHeight(theme.HEADER_HEIGHT)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(theme.PAD, 0, 6, 0)
        layout.setSpacing(theme.GAP)
        self.dot = StatusDot()
        self.status = ElidedLabel(tone="muted", point_size=theme.SMALL_PT)
        self.new = IconButton("new", S.TIP_NEW)
        self.settings = IconButton("settings", S.TIP_SETTINGS)
        self.collapse = IconButton("collapse", S.TIP_COLLAPSE)
        layout.addWidget(self.dot)
        layout.addWidget(self.status, 1)
        buttons = QHBoxLayout()
        buttons.setSpacing(2)
        for item in (self.new, self.settings, self.collapse):
            buttons.addWidget(item)
        layout.addLayout(buttons)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.menu_requested.emit(event.globalPos())


class _Bar(DragArea):
    """The slim view shown while the agent works: status, one line of text, Stop, expand.

    A notice that arrives meanwhile is shown here (its mark and first line) until it is
    closed or the bar is clicked, which opens the full view.
    """

    menu_requested = Signal(QPoint)
    hovered = Signal(bool)  # the pointer is on the bar (a notice shown in it is being read)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(theme.PAD + 4, 0, (theme.BAR_HEIGHT - theme.ICON_BUTTON) // 2, 0)  # the ends are round
        layout.setSpacing(theme.GAP)
        self.dot = StatusDot()
        self.mark = IconView("warning", "warn", 14)
        self.mark.hide()
        self.text = ElidedLabel()
        self.stop = button(S.STOP, "danger", focusable=False)
        self._stop_icon_colour = ""
        self._paint_stop_icon()
        self.stop.setFixedHeight(theme.ICON_BUTTON)
        self.stop.setProperty("shape", "pill")
        self.expand = IconButton("expand", S.TIP_EXPAND)
        layout.addWidget(self.dot)
        layout.addWidget(self.mark)
        layout.addWidget(self.text, 1)
        layout.addWidget(self.stop)
        layout.addWidget(self.expand)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        self.menu_requested.emit(event.globalPos())

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.PaletteChange) and hasattr(self, "stop"):
            self._paint_stop_icon()  # the theme changed (a high-contrast theme's fill is not always dark)

    def _paint_stop_icon(self) -> None:
        """The icon in the colour of the button's text (white on our red, the theme's own in high contrast)."""
        colour = theme.palette().on_fill
        if colour != self._stop_icon_colour:
            self._stop_icon_colour = colour
            self.stop.setIcon(icons.icon("stop", colour, 12))

    def enterEvent(self, event: object) -> None:
        super().enterEvent(event)
        self.hovered.emit(True)

    def leaveEvent(self, event: object) -> None:
        super().leaveEvent(event)
        self.hovered.emit(False)


class _CardArea(QScrollArea):
    """Holds the card. It is exactly as tall as the card; only on a screen too small for
    even the shortest form of the card is it shorter, and then the card scrolls instead
    of being cut off."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Always on (its handle is invisible while there is nothing to scroll): the card keeps its width.
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        content = QWidget()
        self.slot = QVBoxLayout(content)
        self.slot.setContentsMargins(0, 0, _OVERHANG - theme.SCROLLBAR, 0)
        self.slot.setSpacing(0)
        self.slot.addStretch(1)
        self.setWidget(content)
        content.setAutoFillBackground(False)  # setWidget() switched it on
        self.viewport().setAutoFillBackground(False)
        self.hide()


class Panel(QWidget):
    settings_requested = Signal()  # gear button
    quit_requested = Signal()  # "終了" in the header menu
    #: Name the hot keys in the empty request field. They exist on Windows only; the app
    #: may set this from its hot key manager.
    hotkeys_shown = sys.platform == "win32"

    def __init__(
        self, store: SettingsStore, actions: PanelActions, *, voice: "VoiceInput | None" = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._store = store
        self._actions = actions
        self._voice: "VoiceInput | None" = None
        self._phase = Phase.STARTING
        self._phase_detail = ""
        self._task: int | None = None  # the request that is running, as far as the UI knows
        self._view = "full"
        self._user_view: str | None = None  # the view the user chose by hand during this request
        self._return_to_bar = False  # a card opened the full view; go back to the bar when it closes
        self._show_result = False  # the request ended; open the full view once the agent is idle
        self._editing = False  # the user clicked the request field while a request ran
        self._card: Card | None = None
        self._outcome_line = ""  # how the last request ended, for the bar
        self._interim = ""  # speech recognised so far while listening
        self._anchor = "br"
        self._corner = (0, 0)  # logical position of the anchor corner
        self._displaced = False  # moved out of the agent's way; goes home when the request ends
        self._collapsed_to_avoid = False  # avoid() shrank the full view to the bar for this request
        self._drag_offset: QPoint | None = None  # not None: a drag is going on
        self._system_drag = False  # ... and the window system is running it
        self._drag_origin = QPoint()
        self._drag_retries = 0
        self._drag_watch_until = 0.0
        self._placed: tuple[int, int] | None = None  # the top-left corner this class last put the window at
        self._put_back_left = 0
        self._in_relayout = False
        self._relayout_again = False
        self._menu: QMenu | None = None
        self._talk_held = False  # a key held to talk is down (see start_talk)
        self._talk_bar = False  # the bar shows only because a key held to talk brought up the hidden panel
        self._refusal_told = False  # the field said why it takes no typing while speech is shown
        self._keyboard_answer = False  # summoned to answer a question or confirmation by keyboard
        self._return_focus = 0  # ... and this window had the keyboard before (Windows handle, 0 = unknown)
        #: Optional, set by the app: is this hot key ("hotkey_summon", "hotkey_talk") registered
        #: right now? Then the empty field names only the keys that work.
        self.hotkey_in_use: Callable[[str], bool] | None = None

        # Opaque tool window that is never activated by being shown, moved or resized.
        self.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle(S.APP_TITLE)
        self.setWindowIcon(icons.app_icon())

        self._build()
        self._connect()

        self._relayout_timer = QTimer(self)  # streamed text arrives many times a second: resize at most 25x
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(40)
        self._relayout_timer.timeout.connect(self._relayout)
        self._drag_timer = QTimer(self)  # notices the end of a drag the window system runs for us
        self._drag_timer.setSingleShot(True)
        self._drag_timer.setInterval(_DRAG_SETTLE_MS)
        self._drag_timer.timeout.connect(self._drag_idle)

        app = QGuiApplication.instance()
        app.screenAdded.connect(self._watch_screen)
        app.screenAdded.connect(self._screens_changed)
        app.screenRemoved.connect(self._screens_changed)
        app.primaryScreenChanged.connect(self._screens_changed)
        for screen in app.screens():
            self._watch_screen(screen)

        # The native window exists from now on, so the no-activate flag can be set before the first show.
        self.winId()
        self._load_home()
        self.set_voice(voice)

    # ================================================================== building
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(1, 1, 1, 1)  # the border
        root.setSpacing(0)
        # The window gets its size from _apply_layout() and from nowhere else: the layout must not
        # give it a minimum size of its own (see also hasHeightForWidth()).
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._full = QWidget()
        self._bar = _Bar()
        self._bar.hide()
        root.addWidget(self._full)
        root.addWidget(self._bar)

        full = QVBoxLayout(self._full)
        full.setContentsMargins(0, 0, 0, 0)
        full.setSpacing(0)
        self._header = _Header()
        full.addWidget(self._header)

        self._body = QWidget()
        body = QVBoxLayout(self._body)
        body.setContentsMargins(theme.PAD, theme.GAP + 2, theme.PAD - _OVERHANG, theme.GAP)
        body.setSpacing(theme.GAP)
        self._notice = NoticeBanner()
        notice_row = QHBoxLayout()  # the feed and the card area reach into the right padding, the banner does not
        notice_row.setContentsMargins(0, 0, _OVERHANG, 0)
        notice_row.addWidget(self._notice)
        body.addLayout(notice_row)
        self._feed_model = FeedModel(self)
        self._feed = FeedView(self._feed_model)
        self._feed.hide()
        body.addWidget(self._feed)
        self._card_area = _CardArea()
        self._card_slot = self._card_area.slot
        body.addWidget(self._card_area)
        full.addWidget(self._body)

        footer = QVBoxLayout()
        footer.setContentsMargins(theme.PAD, theme.GAP + 2, theme.PAD, theme.GAP)
        footer.setSpacing(6)
        self._voice_prompt = VoicePrompt()
        footer.addWidget(self._voice_prompt)
        row = QHBoxLayout()
        row.setSpacing(6)
        self._box = RequestBox()
        self._edit = self._box.edit
        self._mic = MicButton()
        self._send = IconButton("send", S.TIP_SEND, size=32, fill="accent")
        row.addWidget(self._box, 1)
        row.addWidget(self._mic, 0, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(self._send, 0, Qt.AlignmentFlag.AlignBottom)
        footer.addLayout(row)
        self._status_line = StatusLine()
        footer.addWidget(self._status_line)
        full.addLayout(footer)

        QWidget.setTabOrder(self._edit, self._mic)
        QWidget.setTabOrder(self._mic, self._send)
        QWidget.setTabOrder(self._send, self._header.new)

    def _connect(self) -> None:
        header, bar = self._header, self._bar
        header.new.clicked.connect(self.new_conversation)
        header.settings.clicked.connect(self.settings_requested)
        header.collapse.clicked.connect(lambda: self._choose_view("bar"))
        bar.expand.clicked.connect(lambda: self._choose_view("full"))
        bar.clicked.connect(lambda: self._choose_view("full"))
        bar.stop.clicked.connect(self._stop)
        bar.hovered.connect(self._notice.set_hovered_elsewhere)
        for area in (header, bar):
            area.drag_started.connect(self._drag_started)
            area.drag_moved.connect(self._drag_moved)
            area.drag_finished.connect(self._drag_released)
            area.menu_requested.connect(self._show_menu)
        self._edit.submitted.connect(self._send_editor)
        self._edit.pressed.connect(self._editor_pressed)
        self._edit.textChanged.connect(self._sync_input)
        self._edit.height_changed.connect(self._relayout)
        self._edit.refused_input.connect(self._input_refused)
        self._send.clicked.connect(self._send_clicked)
        self._mic.clicked.connect(self._mic_clicked)
        self._notice.changed.connect(self._notice_changed)
        self._voice_prompt.closed.connect(self._close_voice_prompt)
        self._voice_prompt.download_requested.connect(self._download_voice_model)
        self._voice_prompt.cancel_requested.connect(self._cancel_voice_download)

    # ================================================================ public API
    @property
    def busy(self) -> bool:
        """A request is running (THINKING / ACTING / CONFIRMING / STOPPING)."""
        return self._task is not None or self._phase in BUSY_PHASES

    def handle_event(self, event: object) -> None:
        """Apply one agent event (GUI thread). Unknown events are ignored."""
        handler = _HANDLERS.get(type(event))
        if handler is not None:
            handler(self, event)

    def summon(self) -> None:
        """Show the full view; when idle, activate it and focus the request field.

        While a request runs the panel takes no focus, except when a question or a
        confirmation waits: then the keyboard goes to its answers (and back to the window
        that had it once they are answered).
        """
        if self.busy:
            self._user_view = "full"  # a deliberate act: stay open until the request ends
        self._set_view("full")
        self._refresh()
        self.show()
        self.raise_()
        card = self._waiting_card()
        if card is not None:
            self._answer_by_keyboard(card)
        elif not self.busy:
            self.activateWindow()
            self._edit.setFocus(Qt.FocusReason.ShortcutFocusReason)

    @property
    def in_front(self) -> bool:
        """Visible, the active window and idle: what a tap of the summon key hides.

        While a request runs the panel is never hidden: there must always be a visible Stop.
        """
        return self.isVisible() and self.isActiveWindow() and not self.busy

    def toggle(self) -> None:
        """A tap of the summon hot key: hide when ``in_front``, otherwise ``summon()``."""
        if self.in_front:
            self.hide()
        else:
            self.summon()

    def can_talk(self) -> bool:
        """Does holding the summon key talk? Only once voice input is set up and switched on.

        Before its speech model is on the PC a long press only shows the panel: someone who
        never set up voice input and holds the key a moment longer is not told about the
        model each time. (Loading, an error, a decode still running: ``start_talk`` says so.)
        """
        voice = self._voice
        return (
            voice is not None and self._store.get().voice_enabled
            and voice.state not in ("off", "needs_model", "downloading")
        )

    def avoid(self, points: list[tuple[int, int]]) -> bool:
        """Move away if one of these physical-pixel points is under (or close to) the panel."""
        boxes = coords.screen_boxes()
        if not self.isVisible() or not points or not boxes or self._drag_offset is not None:
            return False  # (while the user drags the panel it stays in the user's hand)
        frame = self.frameGeometry()
        box = coords.box_for_logical(boxes, frame.center().x(), frame.center().y())
        if not self._blocked(box, frame.x(), frame.y(), frame.width(), frame.height(), points):
            return False
        spots = self._escape_spots(box, frame.x(), frame.y(), frame.width(), frame.height())
        spot = next((s for s in spots if not self._blocked(box, *s, frame.width(), frame.height(), points)), None)
        if spot is None and self._view == "full":
            # No free place for the full view (e.g. a drag across the middle of the screen): the bar fits.
            self._collapsed_to_avoid = True
            self._set_view("bar")
            frame = self.frameGeometry()
            if not self._blocked(box, frame.x(), frame.y(), frame.width(), frame.height(), points):
                return True
            spots = self._escape_spots(box, frame.x(), frame.y(), frame.width(), frame.height())
            spot = next((s for s in spots if not self._blocked(box, *s, frame.width(), frame.height(), points)), None)
        if spot is None:  # nothing is free: take the place that covers the fewest points
            spot = min(spots, key=lambda s: self._blocked(box, *s, frame.width(), frame.height(), points))
        x, y = spot
        self._anchor = coords.quadrant(x + frame.width() / 2, y + frame.height() / 2, box.available)
        self._corner = coords.anchor_point(x, y, frame.width(), frame.height(), self._anchor)
        self._displaced = True
        self._relayout()
        return True

    def set_voice(self, voice: "VoiceInput | None") -> None:
        """Attach or replace the voice input (None: the microphone button is hidden)."""
        old = self._voice
        if old is not None:
            for name in _VOICE_SIGNALS:
                try:
                    getattr(old, name).disconnect(getattr(self, f"_voice_{name}"))
                except (RuntimeError, TypeError):
                    pass  # already gone
        self._voice = voice
        if voice is not None:
            for name in _VOICE_SIGNALS:
                getattr(voice, name).connect(getattr(self, f"_voice_{name}"))
        # Whatever the old voice input offered (a download and its progress) went with it.
        self._voice_prompt.set_downloading(False)
        self._voice_prompt.hide()
        self._voice_state_changed(voice.state if voice is not None else "off")

    def start_talk(self) -> None:
        """A key held to talk went down (the summon key held long, or the extra talk key)."""
        voice = self._voice
        if voice is None or not self._store.get().voice_enabled:
            self._tell(S.VOICE_UNAVAILABLE)
            return
        state = voice.state
        if state == "ready":
            self._talk_held = True
            if not self.isVisible():
                self._set_view("bar")  # something shows that it listens, without covering the work
                self._talk_bar = True
                self._show_passive()
            voice.start()
        elif state != "listening":
            self._tell(S.VOICE_NOT_READY.get(state, S.VOICE_UNAVAILABLE))

    def end_talk(self) -> None:
        """The key held to talk came up."""
        self._talk_held = False
        if self._voice is not None and self._voice.state == "listening":
            self._voice.stop()

    def new_conversation(self) -> None:
        """Start over (the "+" button, the panel menu and the tray): tell the agent and empty the feed.

        Events that still arrive for the requests shown so far are ignored from now on.
        """
        self._actions.new_conversation()
        self._feed_model.clear()
        self._outcome_line = ""
        self._refresh()

    def refresh_settings(self) -> None:
        """Settings changed: voice button, compact mode, welcome card, saved position."""
        if not self._displaced and self._drag_offset is None:
            self._load_home()
        if self._task is not None and self._user_view is None and self._card is None and self._store.get().compact_while_working:
            self._set_view("bar")
        self._refresh()

    # ==================================================================== events
    def _on_phase(self, event: PhaseChanged) -> None:
        self._phase, self._phase_detail = event.phase, event.detail
        if event.phase not in BUSY_PHASES:
            self._editing = False
            if self._task is not None:  # the request ended without a TaskFinished
                self._feed_model.end_task(self._task)
                self._task = None
                self._request_over()
                self._show_result = True
            if self._show_result:
                self._show_result = False
                if self._store.get().compact_while_working:
                    self._set_view("full")  # show the result
            if event.phase != Phase.IDLE:
                self._outcome_line = ""
        self._refresh()

    def _on_session(self, event: SessionReady) -> None:
        self._status_line.set_session(event.model, event.plan_login, event.plan)
        self._relayout()

    def _on_usage(self, event: UsageChanged) -> None:
        self._status_line.set_usage(event.status, event.limit_type, event.utilization, event.resets_at, event.using_overage)
        self._relayout()

    def _on_notice(self, event: Notice) -> None:
        self._post_notice(event.level, event.message, show_hidden=False)

    def _on_task_started(self, event: TaskStarted) -> None:
        self._task = event.task_id
        self._user_view = None
        self._return_to_bar = False
        self._show_result = False
        self._editing = False
        self._outcome_line = ""
        self._drop_request_card()
        self._feed_model.start_task(event.task_id, event.text)
        compact = self._store.get().compact_while_working
        if not self.isVisible():
            # Started without the panel: while the agent works there is always a visible Stop.
            self._set_view("bar" if compact else "full")
            self._show_passive()
        elif compact:
            self._set_view("bar")
        elif self._talk_bar:
            self._set_view("full")  # the bar only showed the listening: without compact mode the work shows in full
        self._talk_bar = False
        self._refresh()

    def _on_task_finished(self, event: TaskFinished) -> None:
        shown = self._feed_model.knows(event.task_id)
        self._feed_model.finish(event.task_id, event.outcome, event.summary, event.duration_s, event.steps)
        if event.task_id != self._task:
            if shown:
                self._refresh()
            return
        self._task = None
        if shown:
            self._outcome_line = first_line(S.strip_marks(event.summary)) or S.OUTCOME_LABEL.get(event.outcome, "")
        self._request_over()
        if self._phase in BUSY_PHASES:
            # The phase change follows. Waiting for it keeps the bar in place when another
            # request replaces this one (then a TaskStarted comes instead of "idle").
            self._show_result = True
        elif self._store.get().compact_while_working:
            self._set_view("full")  # show the result
        self._refresh()

    def _on_delta(self, event: AssistantDelta) -> None:
        if self._feed_model.knows(event.task_id):
            self._feed_model.delta(event.task_id, event.text)
            self._sync_status()
            if not self._relayout_timer.isActive():
                self._relayout_timer.start()

    def _on_text(self, event: AssistantText) -> None:
        if self._feed_model.knows(event.task_id):
            self._feed_model.assistant_text(event.task_id, event.text)
            self._refresh()

    def _on_step_started(self, event: StepStarted) -> None:
        if self._feed_model.knows(event.task_id):
            self._feed_model.step_started(event.task_id, event.step_id, event.kind, event.title, event.detail)
            self._refresh()

    def _on_step_finished(self, event: StepFinished) -> None:
        if self._feed_model.knows(event.task_id):
            self._feed_model.step_finished(event.task_id, event.step_id, event.ok, event.note)
            self._refresh()

    def _on_confirm(self, event: ConfirmRequested) -> None:
        self._drop_notes()
        # The model writes the title of its own confirmations; every detail is written by the
        # agent's code and quotes exactly what will be typed, opened or pasted (approve what you see).
        title = S.strip_marks(event.title) if event.source == "model" else event.title
        card = ConfirmCard(event.request_id, title, event.detail, event.source)
        card.answered.connect(self._actions.answer_confirm)
        card.answered.connect(self._end_keyboard_answer)
        self._open_request_card(card)

    def _on_question(self, event: QuestionAsked) -> None:
        self._drop_notes()
        card = QuestionCard(event.request_id, S.strip_marks(event.question), event.options)
        card.answered.connect(self._actions.answer_question)
        card.answered.connect(self._end_keyboard_answer)
        self._open_request_card(card)
        if self.isActiveWindow():
            card.field.setFocus(Qt.FocusReason.OtherFocusReason)

    def _on_request_closed(self, event: RequestClosed) -> None:
        card = self._card
        if not isinstance(card, (ConfirmCard, QuestionCard)) or card.request_id != event.request_id:
            return
        self._set_card(None)
        if self._task is not None and self._return_to_bar and self._user_view != "full":
            self._set_view("bar")
        self._return_to_bar = False
        self._refresh()

    # ============================================================== request flow
    def _request_over(self) -> None:
        """The running request ended: forget what only applied to it and go back home."""
        self._user_view = None
        self._return_to_bar = False
        self._drop_request_card()
        if self._collapsed_to_avoid:
            self._collapsed_to_avoid = False
            self._set_view("full")
        if self._displaced:
            self._load_home()

    def _drop_notes(self) -> None:
        """A card follows the model's text: that text was a working note, not the answer."""
        if self._task is not None:
            self._feed_model.drop_notes(self._task)

    def _open_request_card(self, card: Card) -> None:
        """A card that needs the user is always shown in the full view."""
        self._set_card(card)
        if self._view == "bar":
            self._return_to_bar = True
            self._set_view("full")
        self._refresh()

    def _drop_request_card(self) -> None:
        if isinstance(self._card, (ConfirmCard, QuestionCard)):
            self._set_card(None)

    def _set_card(self, card: Card | None) -> None:
        old, self._card = self._card, card
        if isinstance(old, (ConfirmCard, QuestionCard)):
            self._end_keyboard_answer()
        if old is not None:
            self._card_slot.removeWidget(old)
            old.hide()
            old.deleteLater()
        if card is not None:
            self._card_slot.insertWidget(0, card)
            card.show()  # at once: the panel is sized right after this

    def _sync_phase_card(self, first_run_done: bool) -> None:
        """Sign-in, error and welcome cards follow the phase; a request card has priority."""
        card = self._card
        if isinstance(card, (ConfirmCard, QuestionCard)):
            return
        if self._phase == Phase.NEEDS_LOGIN:
            if isinstance(card, SignInCard):
                card.set_detail(self._phase_detail)
            else:
                card = SignInCard(self._phase_detail)
                card.login_requested.connect(self._actions.open_login)
                card.recheck_requested.connect(self._actions.recheck_login)
                self._set_card(card)
        elif self._phase == Phase.ERROR:
            if isinstance(card, ErrorCard):
                card.set_detail(self._phase_detail)
            else:
                card = ErrorCard(self._phase_detail)
                card.retry_requested.connect(self._actions.recheck_login)
                self._set_card(card)
        elif self._phase == Phase.IDLE and not first_run_done:
            if not isinstance(card, WelcomeCard):
                card = WelcomeCard()
                card.started.connect(self._finish_welcome)
                self._set_card(card)
        elif card is not None:
            self._set_card(None)

    def _finish_welcome(self) -> None:
        self._store.update(first_run_done=True)
        self._refresh()
        if self.isActiveWindow():
            self._edit.setFocus(Qt.FocusReason.OtherFocusReason)

    def _send_clicked(self) -> None:
        if self._stop_shown():
            self._stop()
        else:
            self._send_editor()

    def _send_editor(self) -> None:
        if self._submit(self._edit.text()):
            self._edit.set_text("")

    def _submit(self, text: str) -> bool:
        """Send a request (typed or spoken); with an open question card it is the answer."""
        text = text.strip()
        if not text or self._phase in _UNAVAILABLE:
            return False
        card = self._card
        if isinstance(card, QuestionCard) and card.field.isEnabled():
            card.set_answered()
            self._actions.answer_question(card.request_id, text)
            self._end_keyboard_answer()
            return True
        if isinstance(card, WelcomeCard):
            self._store.update(first_run_done=True)  # whoever sends a request has got started
        self._edit.remember(text)
        self._actions.submit(text)
        return True

    def _stop(self) -> None:
        self._actions.stop()

    def _stop_shown(self) -> bool:
        """The send button is the Stop button while a request runs (except when answering a question)."""
        answering = isinstance(self._card, QuestionCard) and self._edit.has_text()
        return self.busy and not answering

    def _editor_pressed(self) -> None:
        """Clicking the field while the agent works means "I want to change the instruction"."""
        if not self.busy or self._editing or isinstance(self._card, QuestionCard):
            return
        self._editing = True
        self._actions.stop()
        self._sync_focus_mode()
        self.activateWindow()
        self._edit.setFocus(Qt.FocusReason.MouseFocusReason)
        self._sync_input()

    # ===================================================================== voice
    def _voice_usable(self, voice_enabled: bool) -> bool:
        return self._voice is not None and voice_enabled

    def _mic_clicked(self) -> None:
        voice = self._voice
        if voice is None:
            return
        self._talk_held = False  # a click session, whatever the hold-to-talk key did before
        state = voice.state
        if state == "listening":
            voice.stop()
        elif state in ("ready", "error"):  # after an error a new start may recover (or reports again)
            voice.start(auto_stop=True)
        elif state == "off":
            voice.prepare()
        if voice.state in ("off", "needs_model", "downloading"):
            self._voice_prompt.set_downloading(voice.state == "downloading")
            self._voice_prompt.show()
            self._relayout()

    def _download_voice_model(self) -> None:
        if self._voice is not None:
            self._voice.download_model()

    def _cancel_voice_download(self) -> None:
        if self._voice is not None:
            self._voice.cancel_download()

    def _close_voice_prompt(self) -> None:
        self._voice_prompt.hide()
        self._relayout()

    def _voice_state_changed(self, state: str) -> None:
        self._mic.set_state(state)
        prompt = self._voice_prompt
        if state == "downloading":
            prompt.set_downloading(True)
            prompt.show()
        elif prompt.downloading:
            prompt.set_downloading(False)  # finished, cancelled or failed
            prompt.setVisible(state in ("off", "needs_model", "error"))
        elif state in ("loading", "ready", "listening", "transcribing"):
            prompt.hide()
        if state not in ("listening", "transcribing"):
            self._clear_interim()
        self._refresh()

    def _voice_level(self, level: float) -> None:
        self._mic.set_level(level)

    def _voice_partial(self, text: str) -> None:
        self._interim = text
        self._edit.set_interim(text)
        self._sync_status()

    def _voice_final(self, text: str) -> None:
        self._clear_interim()
        text = text.strip()
        settings = self._store.get()
        typed = self._edit.text()
        card = self._card
        answer = card.field.text() if isinstance(card, QuestionCard) and card.waiting else ""
        if not text:
            self._tell(S.VOICE_NOT_HEARD, level="info")
        elif (
            answer.strip() or isinstance(card, ConfirmCard) or not settings.voice_auto_send
            or len(text) <= _VOICE_TOO_SHORT or typed.strip() or self._talk_held or not self._submit(text)
        ):
            # The words wait in the field instead of being sent: a confirmation is never answered
            # by voice; one or two characters are what the recogniser makes of a noise (はい, あっ);
            # what the user typed is kept, with the words after it, and both go with Enter (an
            # answer typed in the question card's own field, with its button); and while the talk
            # key is still held (listening was cut at its time limit) nothing is sent.
            field: QWidget
            if answer.strip() and isinstance(card, QuestionCard):
                card.field.setText(join_text(answer, text))
                field = card.field
            else:
                self._edit.set_text(join_text(typed, text))
                field = self._edit
            if self._view != "full":
                self._choose_view("full")
            if not self.isVisible():
                self._show_passive()
            if self.isActiveWindow():
                field.setFocus(Qt.FocusReason.OtherFocusReason)
        self._refresh()

    def _voice_error(self, message: str) -> None:
        self._tell(message)

    def _voice_progress(self, fraction: float) -> None:
        if self._voice_prompt.downloading:
            self._voice_prompt.set_progress(fraction)

    def _clear_interim(self) -> None:
        self._interim = ""
        self._refusal_told = False
        self._edit.clear_interim()

    def _input_refused(self) -> None:
        """Keys were typed into the field while it showed speech: say once why they did not go in."""
        if not self._refusal_told:
            self._refusal_told = True
            self._tell(S.VOICE_TYPING_WAIT, level="info")

    # =================================================================== notices
    def _tell(self, message: str, level: str = "warn") -> None:
        """A notice from the panel itself; shown even when the panel was hidden."""
        self._post_notice(level, message, show_hidden=True)

    def _post_notice(self, level: str, message: str, *, show_hidden: bool) -> None:
        """Every notice comes through here, so that it is seen whatever view the panel is in.

        Hidden: the panel's own notices bring it up (without the focus); the agent's wait
        until the panel is shown next. Idle in the bar: the full view opens. While Claude
        works, the bar shows the notice (its mark and first line) until it is closed or the
        bar is clicked, and the full view shows it once the request has ended. An info
        notice's time only runs while it is on screen (see ``NoticeBanner``).
        """
        self._notice.show_notice(level, message)
        if show_hidden and not self.isVisible():
            self._set_view("bar" if self.busy else "full")
            self._show_passive()
        self._refresh()

    def _notice_changed(self) -> None:
        self._place_notice()
        self._sync_status()
        self._relayout()

    def _place_notice(self) -> None:
        """A notice that has not been seen yet, the bar showing and Claude idle: open the full view."""
        if self._notice.isHidden() or not self._notice.unseen or not self.isVisible():
            return
        if self._view == "bar" and not self.busy:
            self._set_view("full")

    def _bar_notice(self) -> tuple[str, str] | None:
        """(level, first line) of the notice the bar shows instead of the activity, if any."""
        banner = self._notice
        if banner.isHidden() or not banner.unseen or not self.busy:
            return None
        if self._voice_state() in ("listening", "transcribing"):
            return None  # the user is speaking: the bar shows what it hears
        return banner.level, first_line(banner.message())

    # =========================================================== keyboard answer
    def _waiting_card(self) -> ConfirmCard | QuestionCard | None:
        card = self._card
        return card if isinstance(card, (ConfirmCard, QuestionCard)) and card.waiting else None

    def _answer_by_keyboard(self, card: ConfirmCard | QuestionCard) -> None:
        """Summoned while a question or confirmation waits: the keyboard goes to its answers."""
        if not self._keyboard_answer:
            self._keyboard_answer = True
            self._return_focus = _foreground_window()  # the window in front before the panel took the keyboard
        self._sync_focus_mode()
        self.activateWindow()
        card.focus_answer()

    def _end_keyboard_answer(self, *_args: object) -> None:
        """Answered (or the card went): give the keyboard back to the window that had it, then take no focus again."""
        if not self._keyboard_answer:
            return
        self._keyboard_answer = False
        target, self._return_focus = self._return_focus, 0
        if target and self.isActiveWindow():
            _give_focus_to(target)
        self._sync_focus_mode()

    # ============================================================ derived state
    def _refresh(self) -> None:
        """Bring everything derived from the state up to date (cheap and idempotent)."""
        settings = self._store.get()
        self._sync_phase_card(settings.first_run_done)
        self._mic.setVisible(self._voice_usable(settings.voice_enabled))
        self._place_notice()
        self._sync_status()
        self._sync_input()
        self._sync_focus_mode()
        self._relayout()

    def _sync_status(self) -> None:
        tone, pulse = _DOT[self._phase]
        self._header.dot.set_state(tone, pulse)
        self._header.status.setText(S.PHASE_TEXT[self._phase])
        bar = self._bar
        bar.dot.set_state(tone, pulse)
        notice = self._bar_notice()
        if notice is not None:
            bar.mark.set_icon(*NoticeBanner.icon_for(notice[0]))
        bar.mark.setVisible(notice is not None)
        bar.text.setText(self._bar_text())
        bar.stop.setVisible(self.busy)
        self._notice.set_shown_elsewhere(notice is not None and self._view == "bar" and self.isVisible())

    def _voice_state(self) -> str:
        return self._voice.state if self._voice is not None else "off"

    def _bar_text(self) -> str:
        voice = self._voice_state()
        if voice == "listening":
            return self._interim or S.VOICE_LISTENING
        if voice == "transcribing":
            return S.VOICE_TRANSCRIBING
        notice = self._bar_notice()
        if notice is not None:
            return notice[1]
        phase_text = S.PHASE_TEXT[self._phase]
        if self.busy:
            if self._phase in (Phase.STOPPING, Phase.CONFIRMING) or self._task is None:
                return phase_text
            # Never the model's text (it may be a working note): the running step, else "thinking".
            return self._feed_model.activity(self._task) or S.PHASE_TEXT[Phase.THINKING]
        return self._outcome_line or phase_text

    def _sync_input(self) -> None:
        available = self._phase not in _UNAVAILABLE
        self._edit.setEnabled(available)
        self._mic.setEnabled(available)
        voice = self._voice_state()
        if not available:
            hints = [_UNAVAILABLE[self._phase]]
        elif voice == "listening":
            hints = [S.PLACEHOLDER_LISTENING]
        elif voice == "transcribing":
            hints = [S.PLACEHOLDER_TRANSCRIBING]
        elif isinstance(self._card, QuestionCard):
            hints = [S.PLACEHOLDER_QUESTION, *S.PLACEHOLDER_QUESTION_SHORTER]
        elif self.busy and not self._editing:
            hints = [S.PLACEHOLDER_BUSY, *S.PLACEHOLDER_BUSY_SHORTER]
        else:
            hints = self._idle_hints()
        self._edit.set_placeholder(*hints)  # the field shows the first form that fits whole
        if self._stop_shown():
            self._send.set_icon("stop", "danger")
            self._send.set_tip(S.TIP_STOP)
            self._send.setEnabled(True)
        else:
            self._send.set_icon("send", "accent")
            self._send.set_tip(S.TIP_SEND)
            self._send.setEnabled(available and self._edit.has_text())

    def _idle_hints(self) -> list[str]:
        """The empty field's hint, then shorter forms of it for a narrow or crowded panel.

        The hint names the hot keys (the user's own; holding the summon key to talk only
        while that works, an extra talk key only while voice input is on), one per line:
        joined on one line they are too long for the field and would break in the middle of
        a word. The field shows the first form that fits whole, so where the room is short
        "（Enterで送信）" goes first, then the hot key lines from the last one up; a hot key is
        never shown without its keys, nor the long press without the key it belongs to.
        """
        keys: list[str] = []
        if self.hotkeys_shown:
            settings = self._store.get()
            in_use = self.hotkey_in_use

            def named(field: str) -> str:
                label = _hotkey_label(getattr(settings, field))
                return label if label and (in_use is None or in_use(field)) else ""

            summon = named("hotkey_summon")
            if summon:
                keys.append(S.HOTKEY_HINT_SUMMON.format(keys=summon))
                if self.can_talk():
                    keys.append(S.HOTKEY_HINT_HOLD)
            talk = named("hotkey_talk") if self._voice_usable(settings.voice_enabled) else ""
            if talk:
                keys.append(S.HOTKEY_HINT_TALK.format(keys=talk))
        return [
            "\n".join([first, *keys[:count]])
            for count in range(len(keys), -1, -1)
            for first in (S.PLACEHOLDER, S.PLACEHOLDER_SHORT)
        ]

    def _sync_focus_mode(self) -> None:
        """No-activate mode while the agent works, so that a click on Stop never changes the active window."""
        handle = self.windowHandle()
        if handle is None:
            return
        no_activate = (
            self.busy and not self._editing and not isinstance(self._card, QuestionCard) and not self._keyboard_answer
        )
        if bool(handle.flags() & Qt.WindowType.WindowDoesNotAcceptFocus) != no_activate:
            handle.setFlag(Qt.WindowType.WindowDoesNotAcceptFocus, no_activate)

    # ===================================================================== views
    def _choose_view(self, view: str) -> None:
        """The user expanded or collapsed by hand; during a request that choice is kept."""
        if self.busy:
            self._user_view = view
            self._return_to_bar = False
        self._collapsed_to_avoid = False
        self._set_view(view)

    def _set_view(self, view: str) -> None:
        if view == "full":
            self._talk_bar = False
        if view == self._view:
            return
        self._view = view
        self.setUpdatesEnabled(False)
        # The old view goes first: a part of the new one that sizes itself as it is shown
        # (the request field) lays the window out, and must not find both views in it.
        old, new = (self._bar, self._full) if view == "full" else (self._full, self._bar)
        old.setVisible(False)
        new.setVisible(True)
        self._sync_status()  # what the bar shows depends on the view (a notice seen in the full view)
        self._relayout()
        self._cut_shape()
        self.setUpdatesEnabled(True)

    def _show_passive(self) -> None:
        """Show without taking the keyboard away from the application in front."""
        self._sync_focus_mode()
        self.show()

    def _hide_requested(self) -> None:
        if self.busy:
            self._choose_view("bar")  # never out of sight while the agent works
        else:
            self.hide()

    def _show_menu(self, global_pos: QPoint) -> None:
        if self._menu is not None:
            self._menu.deleteLater()  # one menu at a time, not one more per right click for as long as the app runs
        self._menu = self._build_menu()
        self._menu.popup(global_pos)

    def _build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction(S.MENU_NEW, self.new_conversation)
        menu.addAction(S.MENU_SETTINGS, self.settings_requested.emit)
        menu.addSeparator()
        menu.addAction(S.MENU_HIDE, self._hide_requested)
        menu.addAction(S.MENU_QUIT, self.quit_requested.emit)
        return menu

    # ============================================================ size & position
    def _home_box(self, boxes: list[coords.ScreenBox]) -> coords.ScreenBox:
        """The screen the anchor corner is on."""
        return coords.box_for_logical(boxes, *coords.inside_corner(self._corner, self._anchor))

    @staticmethod
    def size_limits(box: coords.ScreenBox) -> tuple[int, int]:
        """Largest width and height the panel may have on a screen (the "never covers the screen" rule)."""
        width = max(theme.PANEL_MIN_WIDTH, min(theme.PANEL_WIDTH, int(box.width * theme.PANEL_MAX_WIDTH_RATIO)))
        height = min(theme.PANEL_MAX_HEIGHT, int(box.available[3] * theme.PANEL_MAX_HEIGHT_RATIO))
        return width, height

    def _relayout(self) -> None:
        """Size the window for its content within the screen limits, keeping the anchor corner in place."""
        if self._in_relayout:
            self._relayout_again = True  # a child changed height while we were at it
            return
        self._in_relayout = True
        try:
            for _ in range(3):
                self._relayout_again = False
                self._apply_layout()
                if not self._relayout_again:
                    break
        finally:
            self._in_relayout = False

    def _apply_layout(self) -> None:
        boxes = coords.screen_boxes()
        if not boxes:
            return
        box = self._home_box(boxes)
        max_width, max_height = self.size_limits(box)
        if self._view == "bar":
            width, height = min(theme.BAR_WIDTH, max_width), theme.BAR_HEIGHT
        else:
            width, height = max_width, self._fit_full(max_width, max_height)
        frame = self.geometry()
        if self._drag_offset is not None:
            x, y = frame.x(), frame.y()  # the user is holding the window: only its size may change
        else:
            x, y = coords.top_left_for(self._corner, width, height, self._anchor)
            x, y = coords.clamp_into(x, y, width, height, box.available)
            self._placed = (x, y)
        if (frame.x(), frame.y(), frame.width(), frame.height()) != (x, y, width, height):
            # One move-and-resize instead of two steps, so the anchored corner never jumps.
            refresh_layout(self.layout())  # the new size meets a layout that knows the new content
            self.setMinimumSize(0, 0)
            self.setMaximumSize(_WIDGET_MAX, _WIDGET_MAX)
            self.setGeometry(x, y, width, height)
        self.setFixedSize(width, height)

    def _fit_full(self, width: int, max_height: int) -> int:
        """Give every part of the full view its height and return the height of the window.

        When the limit is hit an empty request field shows a shorter form of its hint first, then
        the feed gives way (it scrolls, and goes when not even one row of it would be left);
        cards and the request field with text in it keep their size. Only when that is
        not enough, on a small screen with much open at once, the others follow one after the
        other: the notice shows fewer lines, then the request field does, and only then the
        text of the card (the question or confirmation is what the user must read). At the
        very last the card scrolls as a whole (its buttons may then be out of sight, which is
        why it comes last).
        """
        inner = width - 2 - 2 * theme.PAD  # width of cards, banners and feed rows
        self._edit.set_line_limit(RequestEdit.MAX_LINES)
        notice_height = self._notice.fit(inner) if not self._notice.isHidden() else 0
        if not self._voice_prompt.isHidden():
            self._voice_prompt.fit(inner)
        self._status_line.setVisible(not self._status_line.is_empty())
        card = self._card
        card_height = card.fit(inner) if card is not None else 0
        self._card_area.setVisible(card is not None)
        self._card_area.setFixedHeight(card_height)
        feed_height = min(self._feed.content_height(inner + _OVERHANG), theme.FEED_MAX_HEIGHT)
        self._feed.setVisible(feed_height > 0)
        self._feed.setFixedHeight(feed_height)
        has_body = feed_height > 0 or card is not None or notice_height > 0
        self._body.setVisible(has_body)

        over = self._full_height() - max_height
        lines = self._edit.shown_lines()
        while over > 0 and lines > 1 and not self._edit.toPlainText():
            # An empty field only shows its hint (with the hot keys): that goes before anything with
            # content. The field then shows a shorter form of the hint, never one cut off.
            lines -= 1
            self._edit.set_line_limit(lines)
            over = self._full_height() - max_height
        if over > 0 and feed_height > 0:
            if feed_height - over >= _FEED_MIN_HEIGHT:
                self._feed.setFixedHeight(feed_height - over)
            else:
                self._feed.hide()
                has_body = card is not None or notice_height > 0
                self._body.setVisible(has_body)
            over = self._full_height() - max_height
        if over > 0 and notice_height > 0:
            self._notice.fit(inner, notice_height - over)
            over = self._full_height() - max_height
        lines = self._edit.shown_lines() if over > 0 else 1
        while over > 0 and lines > 1:
            lines -= 1
            self._edit.set_line_limit(lines)
            over = self._full_height() - max_height
        if over > 0 and card is not None:
            card_height = card.fit(inner, max(card_height - over, 0), min_lines=1)
            self._card_area.setFixedHeight(card_height)
            over = self._full_height() - max_height
        if over > 0 and card is not None:
            self._card_area.setFixedHeight(max(_CARD_MIN_HEIGHT, card_height - over))
        return min(self._full_height(), max_height)

    def _full_height(self) -> int:
        """Height the full view needs now (its layout is measured anew: see ``refresh_layout``)."""
        layout = self._full.layout()
        refresh_layout(layout)
        return layout.totalSizeHint().height() + 2  # plus the border

    def _load_home(self) -> None:
        """Take the anchor corner from the settings (default: bottom right, above the task bar)."""
        boxes = coords.screen_boxes()
        if not boxes:
            return
        settings = self._store.get()
        anchor = settings.panel_anchor
        if settings.panel_pos is not None:
            px, py = settings.panel_pos
            box = coords.box_for_native(boxes, *coords.inside_corner((px, py), anchor))
            lx, ly = coords.to_logical(box, px, py)
            corner = (round(lx), round(ly))
        else:
            corner = coords.corner_of(coords.primary_box(boxes).available, anchor, theme.SCREEN_INSET)
        self._anchor, self._corner, self._displaced = anchor, corner, False
        self._relayout()

    def _blocked(self, box: coords.ScreenBox, x: int, y: int, width: int, height: int, points: list[tuple[int, int]]) -> int:
        """How many of the physical points a panel at this logical place would be on or too close to."""
        m = theme.AVOID_MARGIN
        rect = coords.rect_to_native(box, x - m, y - m, width + 2 * m, height + 2 * m)
        return sum(1 for px, py in points if rect.contains(px, py))

    @staticmethod
    def _escape_spots(box: coords.ScreenBox, x: int, y: int, width: int, height: int) -> list[tuple[int, int]]:
        """Places to move to, in order: the other vertical half of the screen, then the screen corners."""
        area = box.available
        mirrored = area[1] + (area[1] + area[3] - (y + height))  # same distance from the opposite edge
        spots = [coords.clamp_into(x, mirrored, width, height, area)]
        for anchor in ("br", "bl", "tr", "tl"):
            corner = coords.corner_of(area, anchor, theme.SCREEN_INSET)
            spot = coords.clamp_into(*coords.top_left_for(corner, width, height, anchor), width, height, area)
            if spot not in spots:
                spots.append(spot)
        return spots

    def _watch_screen(self, screen: QScreen) -> None:
        screen.geometryChanged.connect(self._screens_changed)
        screen.availableGeometryChanged.connect(self._screens_changed)

    def _screens_changed(self, *_args: object) -> None:
        """Screens were added, removed or resized: the panel must still be fully on one of them."""
        if self._drag_offset is not None:
            return
        if self._displaced:
            self._relayout()
        else:
            self._load_home()

    # ================================================================== dragging
    def _begin_system_move(self) -> bool:
        """Let the window system drag the window (snapping, smooth on every platform); False if it cannot."""
        handle = self.windowHandle()
        return handle is not None and handle.startSystemMove()

    def _drag_started(self, press: QPoint) -> None:
        self._drag_offset = press - self.frameGeometry().topLeft()
        self._drag_origin = self.pos()
        self._drag_watch_until = 0.0
        self._system_drag = self._begin_system_move()
        if self._system_drag:
            self._drag_retries = 0
            self._drag_timer.start()

    def _drag_moved(self, pos: QPoint) -> None:
        if self._drag_offset is not None and not self._system_drag:
            self.move(pos - self._drag_offset)

    def _drag_released(self) -> None:
        """Qt reports the button up. Some window systems (X11) say so the moment they take
        the drag over, before anything has moved: then only the idle check can tell the end."""
        if self._system_drag and self.pos() == self._drag_origin:
            self._drag_timer.start()
        else:
            self._settle()

    def _drag_idle(self) -> None:
        """The window system drags the window and does not say when it is done: the window
        has rested for a moment, so unless a button is still held this is the end."""
        if _mouse_button_down() and self._drag_retries < _DRAG_SETTLE_RETRIES:
            self._drag_retries += 1
            self._drag_timer.start()
            return
        self._settle()
        if self._drag_watch_until == 0.0:
            self._drag_watch_until = time.monotonic() + _DRAG_WATCH_S

    def _settle(self) -> None:
        """A drag ended: stay fully on the screen, and remember the nearest corner as the anchor."""
        if self._drag_offset is None:
            return
        self._drag_timer.stop()
        self._drag_offset, self._system_drag = None, False
        boxes = coords.screen_boxes()
        if not boxes:
            return
        frame = self.frameGeometry()
        box = coords.box_for_logical(boxes, frame.center().x(), frame.center().y())
        x, y = coords.clamp_into(frame.x(), frame.y(), frame.width(), frame.height(), box.available)
        anchor = coords.quadrant(x + frame.width() / 2, y + frame.height() / 2, box.available)
        corner = coords.anchor_point(x, y, frame.width(), frame.height(), anchor)
        self._anchor, self._corner, self._displaced = anchor, corner, False
        self._store.update(panel_anchor=anchor, panel_pos=list(coords.to_native(box, *corner)))
        self._relayout()

    # ================================================================= Qt events
    def hasHeightForWidth(self) -> bool:
        """Always False, although the layout wraps text.

        On Windows, Qt passes every new size of a top-level window that says True here
        through ``QLayout.closestAcceptableSize()`` and uses the answer instead. That answer
        comes from sizes the layout has cached, which lag behind the content when the panel
        sizes itself (the window then stays too tall, or grows past its height limit).
        The panel works out its own height.
        """
        return False

    def moveEvent(self, event: object) -> None:
        super().moveEvent(event)
        if self._system_drag:
            self._drag_retries = 0
            self._drag_timer.start()
        elif self._drag_offset is None and self._placed is not None and (self.x(), self.y()) != self._placed:
            if time.monotonic() < self._drag_watch_until:
                # Moved again, and not by us: the drag only rested (where Qt cannot see the button).
                self._drag_offset, self._system_drag = QPoint(), True
                self._drag_retries = 0
                self._drag_timer.start()
            elif self._put_back_left > 0:
                # The window system put the panel somewhere else (X11 window managers sometimes
                # do when a window is first shown): back to its place, but without a fight.
                self._put_back_left -= 1
                self._relayout_timer.start()

    def showEvent(self, event: object) -> None:
        super().showEvent(event)
        self._put_back_left = _PUT_BACK_TRIES
        self._sync_focus_mode()
        self._place_notice()  # shown to bring a notice into sight (by the app, too): in the full view when idle
        self._sync_status()
        self._relayout()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() != Qt.Key.Key_Escape:
            return super().keyPressEvent(event)
        if self._voice_state() == "listening":
            self._voice.cancel()
        elif not self.busy:
            self.hide()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.busy:
            event.ignore()
            self._choose_view("bar")
        else:
            super().closeEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        blown_up = Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen
        if event.type() == QEvent.Type.WindowStateChange and self.windowState() & blown_up:
            self.setWindowState(Qt.WindowState.WindowNoState)  # the panel never covers the screen
            self._relayout_timer.start()

    def _corner_radius(self) -> float:
        """The bar is a capsule; the full view has well rounded corners."""
        return self.height() / 2 if self._view == "bar" else min(theme.WINDOW_RADIUS, self.height() / 2)

    def _outline(self, inset: float) -> QPainterPath:
        path = QPainterPath()
        radius = max(self._corner_radius() - inset, 0.0)
        path.addRoundedRect(QRectF(self.rect()).adjusted(inset, inset, -inset, -inset), radius, radius)
        return path

    def _cut_shape(self) -> None:
        # The window stays opaque (capture exclusion needs that), so its shape is cut out as a
        # region; the border painted just inside softens the region's hard edge.
        self.setMask(QRegion(self._outline(0.0).toFillPolygon().toPolygon()))

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)
        self._cut_shape()

    def paintEvent(self, _event: object) -> None:
        p = theme.palette()
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(p.border))  # under the region's edge: the border's colour
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(p.border), 1.0))
        painter.setBrush(QColor(p.bg))
        painter.drawPath(self._outline(0.5))


_HANDLERS = {
    PhaseChanged: Panel._on_phase,
    SessionReady: Panel._on_session,
    UsageChanged: Panel._on_usage,
    Notice: Panel._on_notice,
    TaskStarted: Panel._on_task_started,
    TaskFinished: Panel._on_task_finished,
    AssistantDelta: Panel._on_delta,
    AssistantText: Panel._on_text,
    StepStarted: Panel._on_step_started,
    StepFinished: Panel._on_step_finished,
    ConfirmRequested: Panel._on_confirm,
    QuestionAsked: Panel._on_question,
    RequestClosed: Panel._on_request_closed,
}
