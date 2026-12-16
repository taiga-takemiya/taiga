"""The app shell: builds every part of Hayate on the GUI thread and wires them together.

``HayateApp`` owns the panel, the pointer effects, the tray icon, the hot keys, the
settings window and the agent controller, and is the only place where they meet. Each
part is created through ``Parts``, so tests build the whole app with fakes and never
start Claude.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QLockFile, QObject, QRect, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMessageBox

from . import APP_NAME, __version__
from .config import SettingsStore, app_dir
from .desktop.base import DesktopBackend
from .events import Notice, PhaseChanged, SessionReady
from .logsetup import close_logging, log_path, setup_logging
from .ui import autostart, native
from .ui import shell_strings as T
from .ui.bridge import EventBridge, ExclusionProbe, GuiCalls, OwnWindows, QtUiBridge
from .ui.gcguard import collect_on_gui_thread
from .ui.hotkeys import HotkeyError, HotkeyManager, parse_hotkey
from .ui.tray import Tray
from .voice import VoiceUnavailable

log = logging.getLogger("hayate.app")

APP_ID = "Hayate.Assistant"  # groups the app's windows and notifications on the task bar
LOCK_NAME = "hayate.lock"
SUMMON_MESSAGE, SUMMON_ANSWER = b"show", b"ok"  # a second start asks the running one for its panel
SUMMON_TIMEOUT_MS = 3000
#: How long a second start keeps trying while the other Hayate holds the lock: building the
#: app takes a few seconds (longer on a slow PC at sign-in), and so does closing it.
SUMMON_WAIT = 15.0
SUMMON_RETRY = 0.2  # s between tries while nothing listens yet
LOW_DISK_BYTES = 1 << 20  # less free space than this: a write that failed did so for a full disk
FOCUS_POLL_MS = 300
SUMMON, TALK = "summon", "talk"  # hot key names
_HOTKEY_NAMES = {"hotkey_summon": SUMMON, "hotkey_talk": TALK}
#: The summon key held down at least this long talks (voice input until it comes up) instead of
#: showing or hiding the panel. A quick press of the three keys is over well before it, and
#: listening that starts later than this would feel slow to someone who holds the key to speak.
LONG_PRESS_MS = 400
#: Settings that only the UI reads; a change to any other field is passed on to the agent.
UI_ONLY_FIELDS = frozenset({
    "show_pointer_effects", "show_screen_border", "hotkey_summon", "hotkey_talk", "voice_enabled",
    "voice_auto_send", "voice_device", "compact_while_working", "panel_anchor", "panel_pos", "first_run_done",
})


# ======================================================================== parts
def _make_panel(store: SettingsStore, actions: Any, voice: Any) -> Any:
    from .ui.panel import Panel

    return Panel(store, actions, voice=voice)


def _make_effects(store: SettingsStore) -> Any:
    from .ui.effects import PointerEffects

    return PointerEffects(store)


def _make_border(store: SettingsStore) -> Any:
    from .ui.effects import ScreenBorder

    return ScreenBorder(store)


def _make_voice(store: SettingsStore, parent: QObject) -> Any:
    from .voice.controller import create_voice  # ImportError here means: no voice input

    return create_voice(store, parent)


def _make_controller(store: SettingsStore, emit: Callable[[Any], None], **wiring: Any) -> Any:
    from .agent.session import AgentController

    return AgentController(store, emit, **wiring)


def _make_backend() -> DesktopBackend:
    from .desktop.factory import create_backend

    return create_backend()


def _make_tray(parent: QObject, panel_visible: Callable[[], bool]) -> Tray:
    return Tray(parent, panel_visible=panel_visible)


def _open_path(path: Path) -> bool:
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def _refresh_autostart() -> bool:
    return autostart.refresh()


def _process_elevated(backend: DesktopBackend) -> bool:
    """Does Hayate run with raised rights? The backend knows (it read its token); else Windows is asked."""
    hook = getattr(backend, "is_elevated", None)
    if callable(hook):
        return bool(hook())
    return native.is_elevated()


@dataclass
class Parts:
    """How each piece is built. The defaults are the real ones; tests replace them."""

    panel: Callable[[SettingsStore, Any, Any], Any] = _make_panel  # (store, actions, voice)
    effects: Callable[[SettingsStore], Any] = _make_effects
    border: Callable[[SettingsStore], Any] = _make_border
    voice: Callable[[SettingsStore, QObject], Any] = _make_voice  # may return None or raise ImportError
    controller: Callable[..., Any] = _make_controller  # (store, emit, backend_factory=, bridge=, own_rects=)
    backend: Callable[[], DesktopBackend] = _make_backend  # called on the desktop worker thread
    hotkeys: Callable[[QObject], HotkeyManager] = HotkeyManager
    tray: Callable[[QObject, Callable[[], bool]], Tray] = _make_tray
    foreground: Callable[[], int | None] = native.foreground_handle
    open_path: Callable[[Path], bool] = _open_path
    elevated: Callable[[DesktopBackend], bool] = _process_elevated  # called on the desktop worker thread
    # Asked when elevated, on that thread too: does every program of the account have those rights?
    always_elevated: Callable[[], bool] = native.always_elevated
    autostart: Callable[[], Any] = _refresh_autostart  # at start: the sign-in start points at this copy


def default_parts() -> Parts:
    return Parts()


# ====================================================================== actions
class _Actions:
    """The panel's ``PanelActions``.

    The panel needs the controller and the controller's bridge needs the panel, so the
    panel gets this object first and it forwards to the controller once that exists.
    """

    def __init__(self) -> None:
        self.controller: Any = None

    def _forward(self, name: str, *args: Any) -> None:
        controller = self.controller
        if controller is None:
            log.warning("%s ignored: the agent does not exist yet", name)
            return
        getattr(controller, name)(*args)

    def submit(self, text: str) -> None:
        self._forward("submit", text)

    def stop(self) -> None:
        self._forward("stop")

    def answer_confirm(self, request_id: int, approved: bool) -> None:
        self._forward("answer_confirm", request_id, approved)

    def answer_question(self, request_id: int, text: str | None) -> None:
        self._forward("answer_question", request_id, text)

    def new_conversation(self) -> None:
        self._forward("new_conversation")

    def open_login(self) -> None:
        self._forward("open_login")

    def recheck_login(self) -> None:
        self._forward("recheck_login")


def _hotkey_label(combo: str) -> str:
    try:
        return parse_hotkey(combo).label
    except HotkeyError:
        return combo


def _same_hotkey(first: str, second: str) -> bool:
    try:
        return parse_hotkey(first).text == parse_hotkey(second).text
    except HotkeyError:
        return False


# ========================================================================== app
class HayateApp(QObject):
    """Everything of one running Hayate. Create it, call ``start()``; ``shutdown()`` undoes both."""

    _selftest_done = Signal(str)
    _exclusion_known = Signal()  # emitted on the desktop worker thread once the probe has decided
    # Emitted on the desktop worker thread: Hayate runs with raised rights (True: so does every
    # program of the account, and starting it again would not help).
    _elevated_found = Signal(bool)

    def __init__(
        self,
        app: QApplication,
        store: SettingsStore,
        *,
        parts: Parts | None = None,
        hidden: bool = False,
    ):
        super().__init__()
        # Before any thread of ours starts: a Qt object freed by the collector on another
        # thread can deadlock the GUI thread (see gcguard).
        collect_on_gui_thread(app)
        self._app = app
        self.store = store
        self._parts = parts or default_parts()
        self._hidden = hidden
        self._started = False
        self._closed = False
        self._backend: DesktopBackend | None = None  # set on the desktop worker thread
        self._last_phase: PhaseChanged | None = None
        self._last_session: SessionReady | None = None
        self._selftest_thread: threading.Thread | None = None
        self._voice_problem: Exception | None = None  # why voice input could not be created although wanted
        self._talk_release_pending = False  # the talk key came up during the decode of a cut recording
        self._hide_on_tap = False  # the panel was in front when the summon key went down: a tap hides it
        self._summon_talking = False  # the summon key, held long, started listening: its release ends it
        self._summon_pending = False  # started a second time before this one had started
        self._elevation_told = False  # the warning about raised rights is given once a run
        self._keys_down: set[str] = set()  # our hot keys held now: the agent's input waits meanwhile
        self.settings_dialog: Any = None  # created when first opened

        settings = store.get()
        self.bridge = EventBridge(self)
        self.calls = GuiCalls(self)
        self.own = OwnWindows(self)
        self.own.install(app)  # before any window shows: each one must be excluded from capture
        self.voice: Any = self._create_voice() if settings.voice_enabled else None
        self._actions = _Actions()
        self.panel = self._parts.panel(store, self._actions, self.voice)
        self.effects = self._parts.effects(store)
        self.border = self._parts.border(store)
        self.tray = self._parts.tray(self, self._panel_visible)
        self.hotkeys = self._parts.hotkeys(self)
        # The empty request field names only the hot keys that really reach the app.
        self.panel.hotkey_in_use = self.hotkey_registered
        self.ui_bridge = QtUiBridge(self.calls, self.panel, self.effects, self.own)
        self.controller = self._parts.controller(
            store, self.bridge,
            backend_factory=self._create_backend, bridge=self.ui_bridge, own_rects=self.own.own_rects,
        )
        self._actions.controller = self.controller

        self.bridge.event.connect(self._on_event)
        self.own.exclusion_failed.connect(self._on_exclusion_failed)
        self.hotkeys.pressed.connect(self._on_hotkey_pressed)
        self.hotkeys.released.connect(self._on_hotkey_released)
        self.hotkeys.main_pressed.connect(self._on_main_key_pressed)
        self.hotkeys.main_released.connect(self._on_main_key_released)
        self.tray.toggle_requested.connect(self.toggle_panel)
        self.tray.new_conversation_requested.connect(self.new_conversation)
        self.tray.settings_requested.connect(self.open_settings)
        self.tray.selftest_requested.connect(self.open_selftest)
        self.tray.open_log_requested.connect(self.open_log)
        self.tray.quit_requested.connect(self.quit)
        self.tray.message_clicked.connect(self._on_message_clicked)
        self.tray.menu.aboutToShow.connect(self._update_tray_menu)
        self.panel.settings_requested.connect(self.open_settings)
        self.panel.quit_requested.connect(self.quit)
        self._selftest_done.connect(self._on_selftest_done)
        self._exclusion_known.connect(self._on_exclusion_changed)  # queued: emitted on the worker thread
        self._elevated_found.connect(self._warn_elevated)  # queued as well
        self._app.aboutToQuit.connect(self.shutdown)
        self._focus_timer = QTimer(self)
        self._focus_timer.setInterval(FOCUS_POLL_MS)
        self._focus_timer.timeout.connect(self._sample_foreground)
        self._hold_timer = QTimer(self)  # runs while the summon key is down: a tap or a long press
        self._hold_timer.setSingleShot(True)
        self._hold_timer.setInterval(LONG_PRESS_MS)
        self._hold_timer.timeout.connect(self._summon_held)

    # ============================================================ life cycle
    def start(self) -> None:
        """Register the hot keys, start the agent and show the panel."""
        if self._started or self._closed:
            return
        self._started = True
        failed = self._register_hotkeys()
        try:
            # Updated into a new folder, the sign-in start may still name the old copy.
            self._parts.autostart()
        except Exception:
            log.exception("the autostart entry could not be checked")
        self.controller.start()
        self._focus_timer.start()
        settings = self.store.get()
        reachable = self.tray.available or self.hotkeys.registered(SUMMON) is not None
        if self._summon_pending:
            self.panel.summon()  # started again while this one was starting: the user wants the panel
        elif self._hidden and reachable and settings.first_run_done:
            pass  # started with Windows: stay out of the way until called
        elif self._hidden or settings.first_run_done:
            self.panel.show()  # without activating: the user's own work keeps the keyboard
        else:
            self.panel.summon()
        # Told once the panel is (or is not) on screen: a hidden start gets a tray balloon instead.
        self._announce_hotkeys(failed)
        if self.voice is not None:
            self.voice.prepare()
        elif self._voice_problem is not None:  # wanted and installed, but it does not load
            self._notify("warn", T.VOICE_UNAVAILABLE_NOTICE)
        log.info("Hayate %s started (hidden=%s, tray=%s)", __version__, self._hidden, self.tray.available)

    def quit(self) -> None:
        """Shut everything down and leave the event loop."""
        self.shutdown()
        self._app.quit()

    def summon(self) -> bool:
        """Hayate was started a second time: bring the panel forward instead.

        While this one is still starting, the panel comes once it has started. False when it
        is closing: the second start then waits and takes over.
        """
        if self._closed:
            return False
        if self._started:
            self.panel.summon()
        else:
            self._summon_pending = True
        return True

    def shutdown(self) -> None:
        """Stop the agent and release everything. Safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        log.info("shutting down")
        # First of all, without waiting: a running request must not go on clicking and typing
        # while the panel is gone and the voice input takes its time to shut down.
        self._guarded("agent stop", self.controller.stop)
        try:
            self._app.aboutToQuit.disconnect(self.shutdown)
        except (RuntimeError, TypeError):
            pass
        self._focus_timer.stop()
        self._hold_timer.stop()
        self._guarded("hot keys", self.hotkeys.unregister_all)
        # Everything visible goes first: stopping the agent can take a few seconds.
        if self.settings_dialog is not None:
            self._guarded("settings window", self.settings_dialog.hide)
        self._guarded("effects", self.effects.hide_now)
        self._guarded("border", self.border.hide_now)
        self._guarded("panel", self.panel.hide)
        self._guarded("tray", self.tray.close)
        voice, self.voice = self.voice, None
        if voice is not None:
            self._guarded("voice", voice.shutdown)
        # The agent's threads may be waiting for the GUI thread, which is about to wait
        # for them: let those calls return first, and drop events nobody will show.
        self.calls.close()
        self.bridge.close()
        self._guarded("agent", self.controller.shutdown)
        self.own.uninstall()

    @staticmethod
    def _guarded(what: str, step: Callable[[], Any]) -> None:
        try:
            step()
        except Exception:
            log.exception("shutdown: %s failed", what)

    # ================================================================ events
    def _on_event(self, event: object) -> None:
        """Every agent event, on the GUI thread."""
        if self._closed:
            return
        if isinstance(event, PhaseChanged):
            self._last_phase = event
        elif isinstance(event, SessionReady):
            self._last_session = event
        for target in (self.panel, self.effects, self.border, self.tray, self.settings_dialog):
            if target is None:
                continue
            try:
                if target is self.border and not self.border_available():
                    target.hide_now()  # the frame would be in every screenshot sent to Claude
                else:
                    target.handle_event(event)
            except Exception:  # one broken view must not starve the others
                log.exception("%s could not handle %s", type(target).__name__, type(event).__name__)
        if isinstance(event, Notice) and event.level != "info":
            self._bring_into_sight(event.level, event.message)

    def _notify(self, level: str, message: str) -> None:
        """Show a message from the shell where the agent's notices appear (the panel)."""
        self._on_event(Notice(level, message))  # type: ignore[arg-type]

    def _bring_into_sight(self, level: str, message: str) -> None:
        """A warning went into the panel while it is hidden: show it as a tray balloon, else show the panel.

        Without this a hidden start (with Windows) keeps every warning to itself until the
        user happens to open the panel.
        """
        try:
            if self._closed or self._panel_visible() or self.tray.show_message(level, message):
                return
            self.panel.show()  # without activating: the user's own work keeps the keyboard
        except Exception:
            log.exception("a notice could not be brought into sight")

    def _on_message_clicked(self) -> None:
        """The user clicked one of our tray balloons: open the panel, where the notice waits."""
        if not self._closed and not self.panel.isVisible():
            self.panel.summon()

    def _update_tray_menu(self) -> None:
        """The tray menu is about to open."""
        try:
            self.tray.set_busy(bool(self.panel.busy))
        except Exception:
            log.exception("the tray menu could not be updated")

    # ============================================================== hot keys
    def _on_hotkey_pressed(self, name: str) -> None:
        """One of our hot keys went down (just before its main key is reported: ``_on_main_key_pressed``)."""
        if self._closed:
            return
        self._hold_agent(name)

    def _on_hotkey_released(self, name: str) -> None:
        """One of our hot keys is up, its Ctrl and Alt too (at most MODIFIER_RELEASE_WAIT_MS after its main key)."""
        self._release_agent(name)  # also after shutdown: unregistering a held key reports it up

    def _on_main_key_pressed(self, name: str) -> None:
        """The main key of one of our hot keys went down; again while its Ctrl+Alt stayed down is a press of its own."""
        if self._closed:
            return
        if name == SUMMON:
            self._summon_pressed()
        elif name == TALK:
            self.panel.start_talk()

    def _on_main_key_released(self, name: str) -> None:
        """The main key came up. A tap or a long press is told by it, and talking ends with it: Ctrl and
        Alt let go of a moment later (or held for the next press) must not turn a tap into a long
        press or keep the microphone open. They hold only the agent (``_on_hotkey_released``)."""
        if name == SUMMON:
            self._summon_released()
        elif name == TALK and not self._closed:
            self._talk_released()

    def _hold_agent(self, name: str) -> None:
        """One of our keys went down: the agent's input waits until it is up again.

        Held, its Ctrl+Alt would join whatever the agent sends meanwhile: a click would arrive
        as Ctrl+Alt+click, letters as Ctrl+Alt letters (AltGr characters on many layouts).
        Holding the summon key is how the user talks, for as long as the sentence takes.
        """
        first = not self._keys_down
        self._keys_down.add(name)
        if first:
            self._guarded("agent hold", self.controller.hold_for_user)

    def _release_agent(self, name: str) -> None:
        if name not in self._keys_down:
            return
        self._keys_down.discard(name)
        if not self._keys_down:  # (both keys may be down at once: the last one up lets go)
            self._guarded("agent hold", self.controller.release_user_hold)

    def _summon_pressed(self) -> None:
        """The summon key went down. Tapped, it shows or hides the panel; held long, it talks.

        The panel comes at once, not when the key comes up: Windows lets a program take the
        foreground while it handles its hot key, and the key coming up goes to the window in
        front, after which the panel might no longer get the keyboard. Only hiding waits for
        the release, because holding the key over a panel in front talks instead.
        """
        self._summon_talking = False
        self._hide_on_tap = bool(self.panel.in_front)
        if not self._hide_on_tap:
            self.panel.summon()
        self._hold_timer.start()

    def _summon_held(self) -> None:
        """The summon key has been down for ``LONG_PRESS_MS``: it talks while it stays down.

        Without voice input that can listen (switched off, not installed, its model not
        downloaded yet) a long press only shows the panel.
        """
        self._hide_on_tap = False
        if self._closed or not self.panel.can_talk():
            return
        self._summon_talking = True
        self.panel.start_talk()

    def _summon_released(self) -> None:
        tapped = self._hold_timer.isActive()
        self._hold_timer.stop()
        hide, self._hide_on_tap = self._hide_on_tap, False
        talking, self._summon_talking = self._summon_talking, False
        if self._closed:
            return
        if tapped and hide:
            self.panel.toggle()  # hides it (unless it has stopped being in front meanwhile)
        elif talking:
            self._talk_released()

    def _talk_released(self) -> None:
        """A key held to talk came up: the listening ends and the words go where the settings say."""
        voice = self.voice
        if voice is not None and voice.state == "transcribing" and getattr(voice, "cut_short", False):
            # Listening was cut (time limit, silent microphone) while the key was still down, and
            # the user, who does not know that yet, lets go during the decode. The key coming up
            # ends nothing now: the panel hears of it once the words are in the field, so that
            # they wait there for Enter instead of being sent without the rest of the sentence.
            self._end_talk_once_decoded(voice)
        else:
            self.panel.end_talk()

    def _end_talk_once_decoded(self, voice: Any) -> None:
        if self._talk_release_pending:
            return
        self._talk_release_pending = True

        def state_changed(state: str) -> None:
            if state == "transcribing":
                return
            try:
                voice.state_changed.disconnect(state_changed)
            except (RuntimeError, TypeError):
                pass
            self._talk_release_pending = False
            if not self._closed:
                self.panel.end_talk()  # after the final text (and before the reason why it was cut)

        voice.state_changed.connect(state_changed)

    def _register_hotkeys(self) -> dict[str, str]:
        """Register the keys the app needs now; returns the ones that failed (name: combination)."""
        settings = self.store.get()
        failed: dict[str, str] = {}
        if not self.hotkeys.register(SUMMON, settings.hotkey_summon):
            failed[SUMMON] = settings.hotkey_summon
        if self.voice is None or not settings.hotkey_talk:
            # Nothing to talk to, or no extra talk key (the summon key, held, talks): leave
            # the keys to other programs.
            self.hotkeys.unregister(TALK)
        elif not self.hotkeys.register(TALK, settings.hotkey_talk):
            failed[TALK] = settings.hotkey_talk
        return failed

    def _announce_hotkeys(self, failed: dict[str, str]) -> None:
        if failed and self.hotkeys.supported:
            self._notify("warn", T.HOTKEY_FAILED.format(keys="、".join(_hotkey_label(combo) for combo in failed.values())))

    # ============================================================ tray, panel
    def _panel_visible(self) -> bool:
        return bool(self.panel.isVisible())

    def toggle_panel(self) -> None:
        """Tray click. (Not ``panel.toggle()``: clicking the tray has already deactivated the panel.)"""
        if not self.panel.isVisible():
            self.panel.summon()
        elif self.panel.busy:
            # Stop must stay in sight while the agent works: ask like a window close does,
            # and the panel shrinks to its slim bar instead of going away.
            self.panel.close()
        else:
            self.panel.hide()

    def new_conversation(self) -> None:
        """Tray: start over. The panel's own handler also empties its feed, so prefer it."""
        clear = getattr(self.panel, "new_conversation", None)
        if callable(clear):
            clear()  # tells the agent through its actions
        else:  # a panel without it: at least the agent forgets
            self.controller.new_conversation()

    def open_settings(self) -> None:
        self._show_settings(None)

    def open_selftest(self) -> None:
        dialog = self._show_settings(_about_tab())
        if dialog is not None:
            dialog.start_selftest()

    def _show_settings(self, tab: int | None) -> Any:
        if self._closed:
            return None
        if self.panel.busy:  # no window of ours may open on top of the work
            self._notify("info", T.SETTINGS_WHILE_BUSY)
            return None
        if self.settings_dialog is None:
            from .ui.settings_dialog import SettingsDialog

            dialog = SettingsDialog(self.store, self)
            for event in (self._last_phase, self._last_session):
                if event is not None:
                    dialog.handle_event(event)
            self.settings_dialog = dialog
        self.settings_dialog.open_at(self._panel_rect(), tab=tab)
        return self.settings_dialog

    def _panel_rect(self) -> QRect | None:
        return self.panel.frameGeometry() if self.panel.isVisible() else None

    def _sample_foreground(self) -> None:
        handle = self._parts.foreground()
        if handle:
            self.controller.set_focus_hint(handle)

    # ========================================== settings window (SettingsHost)
    def apply_settings(self, **changes: Any) -> None:
        """Store the changes and pass them on to whoever uses them."""
        if not changes:
            return
        before = self.store.get()
        after = self.store.update(**changes)
        changed = {name for name in changes if getattr(before, name) != getattr(after, name)}
        if not changed:
            return
        log.info("settings changed: %s", ", ".join(sorted(changed)))  # names only, never values
        if changed - UI_ONLY_FIELDS:
            self.controller.apply_settings()
        if "voice_enabled" in changed:
            self._sync_voice()
        self.panel.refresh_settings()

    def set_hotkey(self, field: str, combo: str) -> bool:
        """Switch a hot key to ``combo`` and store it; False (nothing changed) when it cannot be used.

        An empty ``combo`` removes the extra talk key (the summon key, held, still talks);
        the summon key cannot be removed.
        """
        name = _HOTKEY_NAMES.get(field)
        if name is None:
            return False
        if name == TALK and not combo.strip():
            self.hotkeys.unregister(TALK)
            self.store.update(hotkey_talk="")
            self.panel.refresh_settings()
            return True
        settings = self.store.get()
        if any(_same_hotkey(combo, getattr(settings, other)) for other in _HOTKEY_NAMES if other != field):
            return False  # the two keys must differ, also while one of them is not registered
        if not self.hotkeys.register(name, combo):
            return False
        if name == TALK and self.voice is None:
            self.hotkeys.unregister(TALK)  # proven usable; it is taken again once voice input is on
        self.store.update(**{field: combo})
        self.panel.refresh_settings()
        return True

    def hotkeys_supported(self) -> bool:
        return self.hotkeys.supported

    def hotkey_registered(self, field: str) -> bool:
        """Does the app hold this hot key right now? (Then pressing it reaches the app, not a field.)"""
        name = _HOTKEY_NAMES.get(field)
        return name is not None and self.hotkeys.registered(name) is not None

    def voice_problem(self) -> str:
        """Why the voice input is missing although it is switched on and installed ("" if not known)."""
        problem = self._voice_problem
        if self.voice is not None or not self.store.get().voice_enabled or not isinstance(problem, VoiceUnavailable):
            return ""
        return T.VOICE_CANNOT_LOAD_PACKAGE.format(package=problem.package)

    def border_available(self) -> bool:
        """Can the screen border be shown? Only while our windows are proven missing from screenshots.

        The border strips are click-through, so the agent does not paint them out of a
        screenshot; without capture exclusion Claude would see the frame.
        """
        return bool(self.ui_bridge.capture_excluded)

    def open_login(self) -> None:
        self.controller.open_login()

    def recheck_login(self) -> None:
        self.controller.recheck_login()

    def current_voice(self) -> Any:
        return self.voice

    def run_selftest(self) -> None:
        """Run the self-test in the background; the report goes to the settings window."""
        if self._selftest_thread is not None and self._selftest_thread.is_alive():
            return
        active = {field: self.hotkeys.registered(name) is not None for field, name in _HOTKEY_NAMES.items()}
        if self.voice is None or not self.store.get().hotkey_talk:
            # Not held by us: the self-test tries it for real (and passes over an empty one).
            del active["hotkey_talk"]
        if not self.hotkeys.supported:
            active = {}
        self._selftest_thread = threading.Thread(
            target=self._selftest_work, args=(active,), name="hayate-selftest", daemon=True,
        )
        self._selftest_thread.start()

    def open_log(self) -> None:
        path = log_path()
        try:
            opened = path.exists() and self._parts.open_path(path)
        except Exception:
            log.exception("could not open the log")
            opened = False
        if not opened:
            self._notify("warn", T.LOG_OPEN_FAILED.format(path=path))

    def _selftest_work(self, hotkeys_active: dict[str, bool]) -> None:
        from . import selftest

        try:
            # start_audio=False: this short-lived thread must not be the one that starts the
            # sound system (PortAudio ties its COM set-up to that thread); the voice input does.
            # in_app: the report is read in the settings window, where no command-line flag helps.
            checks = selftest.run_selftest(
                gui=self.calls, hotkeys_active=hotkeys_active, store=self.store, start_audio=False, in_app=True,
            )
            report = selftest.format_report(checks)
        except Exception as e:
            log.exception("the self-test could not run")
            report = T.SELFTEST_CRASHED.format(error=type(e).__name__)
        try:
            self._selftest_done.emit(report)
        except RuntimeError:  # the app went away meanwhile
            pass

    def _on_selftest_done(self, report: str) -> None:
        if self.settings_dialog is not None and not self._closed:
            self.settings_dialog.show_selftest_report(report)

    # ================================================================= voice
    def _create_voice(self) -> Any:
        self._voice_problem = None
        try:
            return self._parts.voice(self.store, self)
        except VoiceUnavailable as e:  # installed, but it does not load on this PC (logged where it failed)
            self._voice_problem = e
        except ImportError:
            log.info("voice input is not available (optional packages are not installed)")
        except Exception as e:
            log.exception("voice input could not be created")
            self._voice_problem = e
        return None

    def _sync_voice(self) -> None:
        """Create or shut down the voice input after ``voice_enabled`` changed."""
        turned_on = False
        if self.store.get().voice_enabled:
            if self.voice is None:
                self.voice = self._create_voice()
                if self.voice is not None:
                    turned_on = True
                    self.panel.set_voice(self.voice)
                    self.voice.prepare()
        elif self.voice is not None:
            voice, self.voice = self.voice, None
            self.panel.set_voice(None)
            self._guarded("voice", voice.shutdown)
            delete_later = getattr(voice, "deleteLater", None)
            if callable(delete_later):
                delete_later()
        failed = self._register_hotkeys()
        if turned_on and TALK in failed:  # (a taken summon key was told at start)
            self._announce_hotkeys({TALK: failed[TALK]})

    # ============================================================== backend
    def _create_backend(self) -> DesktopBackend:
        """The controller's backend factory. Runs on the desktop worker thread.

        Decides, once, whether the app's windows are really missing from screenshots.
        If that cannot be proven, the agent side paints them out of every screenshot,
        the click ripple is hidden before each capture and the screen border stays off.
        """
        backend = self._parts.backend()
        # Known before the probe: a window that Windows refuses meanwhile (the GUI thread
        # handles that in _on_exclusion_failed) must be able to switch this backend off.
        self._backend = backend
        self._check_elevation(backend)
        excluded = bool(backend.supports_capture_exclusion) and native.is_windows() and self.own.excluded_ok
        if excluded:
            excluded = ExclusionProbe(self.calls, near=self._panel_rect).run(backend.capture)
            if not excluded:
                log.warning("capture exclusion is not reliable here: own windows will be painted out of screenshots")
        self.ui_bridge.capture_excluded = excluded
        # Read after the write: a refusal before this line is seen here, one after it runs
        # _on_exclusion_failed, which overwrites both flags. Either way they end up off.
        if not self.own.excluded_ok:
            self.ui_bridge.capture_excluded = excluded = False
        if not excluded:
            backend.supports_capture_exclusion = False
        log.info("desktop backend %s ready (capture exclusion %s)", type(backend).__name__, "on" if excluded else "off")
        try:
            self._exclusion_known.emit()
        except RuntimeError:  # the app went away meanwhile
            pass
        return backend

    def _check_elevation(self, backend: DesktopBackend) -> None:
        """Worker thread: started with raised rights (「管理者として実行」)? Then the user is told.

        Nothing then keeps the agent's input out of programs that run as administrator, and
        every program it opens gets those rights too, without the UAC prompt. Hayate works
        as before: the warning says how to start it normally, or, where every program of the
        account has those rights (UAC off), that UAC decides it.
        """
        try:
            elevated = bool(self._parts.elevated(backend))
        except Exception:
            log.exception("could not tell whether Hayate runs with raised rights")
            return
        if not elevated:
            return
        try:
            always = bool(self._parts.always_elevated())
        except Exception:  # then the usual advice: a normal start
            log.exception("could not tell whether every program here runs with raised rights")
            always = False
        if always:
            log.warning("Hayate runs with raised rights, as every program of this account does (UAC off)")
        else:
            log.warning("Hayate runs with raised rights (elevated): the user is asked to start it normally")
        try:
            self._elevated_found.emit(always)
        except RuntimeError:  # the app went away meanwhile
            pass

    def _warn_elevated(self, always: bool = False) -> None:
        """GUI thread: the warning goes where notices appear (a tray balloon while the panel is hidden)."""
        if self._closed or self._elevation_told:
            return
        self._elevation_told = True  # the agent may make a new backend later in the run: once is enough
        self._notify("warn", T.ELEVATED_ALWAYS_NOTICE if always else T.ELEVATED_NOTICE)

    def _on_exclusion_failed(self) -> None:
        """Windows refused to exclude one of our windows: stop relying on exclusion."""
        self.ui_bridge.capture_excluded = False
        backend = self._backend
        if backend is not None:
            backend.supports_capture_exclusion = False
        log.warning("capture exclusion switched off for this run")
        self._on_exclusion_changed()

    def _on_exclusion_changed(self) -> None:
        """GUI thread: whether our windows are kept out of screenshots was decided or changed."""
        if self._closed:
            return
        try:
            if not self.border_available():
                self.border.hide_now()
            if self.settings_dialog is not None:
                self.settings_dialog.refresh_border()
        except Exception:
            log.exception("the windows could not follow the capture exclusion change")


def _about_tab() -> int:
    from .ui.settings_dialog import TAB_ABOUT

    return TAB_ABOUT


# ========================================================================= main
class InstanceLockError(Exception):
    """The single-instance lock could not be written (a full disk, no permission): not another Hayate.

    ``kind``: "denied" (no permission to write there), "full" (the disk is full) or "other".
    """

    def __init__(self, folder: Path, reason: str, kind: str = "other"):
        super().__init__(f"{reason} in {folder}")
        self.folder = folder
        self.reason = reason
        self.kind = kind


_DENIED_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})
_FULL_ERRNOS = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)})


def _disk_full(folder: Path) -> bool:
    """Is the disk that holds ``folder`` (or its nearest existing parent) as good as full?"""
    for place in (folder, *folder.parents):
        try:
            if place.exists():
                return shutil.disk_usage(place).free < LOW_DISK_BYTES
        except OSError:
            return False
    return False


def instance_lock(path: Path | None = None) -> QLockFile | None:
    """Take the single-instance lock; None when another Hayate holds it.

    Raises ``InstanceLockError`` when the lock cannot be taken for another reason, such as
    a full disk or a folder that cannot be written.
    """
    if path is None:
        try:
            path = app_dir() / LOCK_NAME
        except OSError as e:
            folder = Path(e.filename or "")
            kind = "denied" if e.errno in _DENIED_ERRNOS else "full" if e.errno in _FULL_ERRNOS or _disk_full(folder) else "other"
            raise InstanceLockError(folder, e.strerror or type(e).__name__, kind) from e
    lock = QLockFile(str(path))
    lock.setStaleLockTime(0)  # only a lock whose process is gone counts as stale
    if lock.tryLock(0):
        return lock
    error = lock.error()
    if error == QLockFile.LockError.LockFailedError:
        return None
    # Qt tells "no permission" apart; a full disk is one of its unknown errors.
    kind = "denied" if error == QLockFile.LockError.PermissionError else "full" if _disk_full(path.parent) else "other"
    raise InstanceLockError(path.parent, error.name, kind)


def instance_name() -> str:
    """Name of the channel a second start uses to reach the running Hayate (one per user and app folder)."""
    folder = os.path.normcase(str(app_dir().resolve()))
    return f"{APP_NAME}-{hashlib.sha256(folder.encode('utf-8')).hexdigest()[:16]}"


class InstanceServer(QObject):
    """Listens, in the running Hayate, for a second start of the same user and passes it to ``serve``'s handler.

    It listens from before the app is built: a second start in the seconds that takes is
    answered once the event loop runs, and the panel comes when the app has started.
    """

    def __init__(self, name: str, parent: QObject | None = None):
        super().__init__(parent)
        self._handler: Callable[[], bool] | None = None
        self._waiting = False  # a second start came before there was a handler
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)  # this user only
        self._server.newConnection.connect(self._accept)
        self.listening = self._server.listen(name)
        if not self.listening:
            # Left behind by a Hayate that crashed (on Linux the channel is a file). We hold
            # the single-instance lock, so no live Hayate owns it.
            QLocalServer.removeServer(name)
            self.listening = self._server.listen(name)
        if not self.listening:
            log.warning("a second start cannot reach this one: %s", self._server.errorString())

    def serve(self, handler: Callable[[], bool]) -> None:
        """From now on a second start calls ``handler`` (False: this Hayate is closing); one that came earlier does now."""
        self._handler = handler
        if self._waiting:
            self._waiting = False
            handler()

    def close(self) -> None:
        self._server.close()

    def _accept(self) -> None:
        while (socket := self._server.nextPendingConnection()) is not None:
            socket.readyRead.connect(lambda socket=socket: self._read(socket))
            socket.disconnected.connect(socket.deleteLater)

    def _read(self, socket: QLocalSocket) -> None:
        if not socket.canReadLine():
            if socket.bytesAvailable() > 64:  # not one of ours
                socket.abort()
            return
        if bytes(socket.readLine().data()).strip() == SUMMON_MESSAGE and self._take_request():
            socket.write(SUMMON_ANSWER + b"\n")
            socket.flush()
            log.info("started again: showing the panel")
        socket.disconnectFromServer()  # without an answer, the second start waits and takes over

    def _take_request(self) -> bool:
        handler = self._handler
        if handler is None:
            self._waiting = True
            return True
        return bool(handler())


def summon_running_instance(name: str, timeout_ms: int = SUMMON_TIMEOUT_MS) -> bool:
    """Ask the Hayate that already runs to show its panel; True once it has answered.

    False at once when nothing listens (yet), and when it hangs up without an answer.
    """
    socket = QLocalSocket()
    try:
        socket.connectToServer(name)
        if not socket.waitForConnected(timeout_ms):
            return False
        native.allow_set_foreground()  # the user just started us: let the running one come to the front
        socket.write(SUMMON_MESSAGE + b"\n")
        socket.flush()
        deadline = time.monotonic() + timeout_ms / 1000
        while not socket.canReadLine():
            left = int((deadline - time.monotonic()) * 1000)
            if left <= 0 or not socket.waitForReadyRead(left):
                return False
        return bytes(socket.readLine().data()).strip() == SUMMON_ANSWER
    finally:
        socket.abort()


def _message_box(text: str, detail: str = "") -> None:
    """A small message for the moments when there is no panel to show it in."""
    box = QMessageBox(QMessageBox.Icon.Information, T.APP_TITLE, text)
    if detail:
        box.setInformativeText(detail)
    box.exec()


def _prepare_application() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        # Qt makes the process per-monitor DPI aware here; no DPI call of our own.
        app = QApplication([APP_NAME])
    app.setQuitOnLastWindowClosed(False)  # the panel hides; the app lives on in the tray
    app.setApplicationName(APP_NAME)  # no display name: Qt would append it to every window title
    try:
        from .ui.icons import app_icon
        from .ui.theme import apply_theme

        app.setWindowIcon(app_icon())
        apply_theme(app)
    except Exception:
        log.exception("the theme could not be applied")
    return app


def main(argv: list[str] | None = None) -> int:
    """Run the app until the user quits. ``argv``: the flags without the program name."""
    parser = argparse.ArgumentParser(prog=APP_NAME.lower(), add_help=False)
    parser.add_argument("--hidden", action="store_true")
    args, _unknown = parser.parse_known_args(argv or [])

    # The lock comes first: until this process holds it, the log file belongs to the
    # running Hayate (a second start must not write to it, let alone rotate it).
    try:
        lock = instance_lock()
    except InstanceLockError as e:
        return _lock_failed(e)
    if lock is None:
        lock = _started_again(hidden=args.hidden)
        if lock is None:
            return 0

    shell: HayateApp | None = None
    server: InstanceServer | None = None
    path: Path | str = "hayate.log"
    try:
        path = setup_logging()
        native.set_app_id(APP_ID)
        app = _prepare_application()
        # Listening before the app is built (that takes a few seconds): a second start meanwhile
        # waits for this one's answer instead of being told that Hayate is already running.
        server = InstanceServer(instance_name())
        shell = HayateApp(app, SettingsStore(), parts=default_parts(), hidden=args.hidden)
        server.serve(shell.summon)
        shell.start()
        return int(app.exec())
    except Exception:
        log.exception("Hayate stopped because of an error")
        if QApplication.instance() is not None:
            _message_box(T.START_FAILED, T.START_FAILED_HINT.format(path=path))
        return 1
    finally:
        try:
            if server is not None:
                server.close()
            if shell is not None:
                shell.shutdown()
                shell.deleteLater()
            lock.unlock()
        except Exception:
            log.exception("clean-up failed")
        try:
            close_logging()
        except Exception:  # e.g. a full disk refuses the last write: the app has ended anyway
            pass


def _lock_failed(error: InstanceLockError) -> int:
    """The lock file cannot be written: say so (it is not another Hayate). No log file here either."""
    log.error("cannot start: the single-instance lock failed (%s, %s)", error, error.kind)
    hint = {"denied": T.LOCK_FAILED_DENIED, "full": T.LOCK_FAILED_FULL}.get(error.kind, T.LOCK_FAILED_HINT)
    try:
        native.set_app_id(APP_ID)
        _prepare_application()
        _message_box(T.START_FAILED, hint.format(path=error.folder))
    except Exception:
        log.exception("the message could not be shown")
    return 1


def _started_again(*, hidden: bool) -> QLockFile | None:
    """Another Hayate of this user holds the lock: ask it to show its panel.

    It may still be starting or already closing, so this keeps trying for up to
    ``SUMMON_WAIT`` seconds. Returns the lock when the other one has ended meanwhile (this
    one then starts in its place); a box only if it never answers.
    """
    if hidden:
        return None  # started with Windows while Hayate already runs: nothing to show
    try:
        native.set_app_id(APP_ID)
        _prepare_application()
        name = instance_name()
        deadline = time.monotonic() + SUMMON_WAIT
        while True:
            try:
                lock = instance_lock()
            except InstanceLockError:
                lock = None
            if lock is not None:
                return lock
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if summon_running_instance(name, timeout_ms=max(1, int(left * 1000))):
                return None
            time.sleep(max(0.0, min(SUMMON_RETRY, deadline - time.monotonic())))
        key = _hotkey_label(SettingsStore().get().hotkey_summon)
        _message_box(T.ALREADY_RUNNING, T.ALREADY_RUNNING_HINT.format(key=key))
    except Exception:
        log.exception("the running Hayate could not be reached")
    return None
