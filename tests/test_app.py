"""The app shell wired with fakes: no Claude, no real desktop (hayate/app.py, hayate/__main__.py)."""

from __future__ import annotations

import errno
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QLockFile, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QWidget

import hayate.__main__ as cli
from hayate import __version__, logsetup
from hayate import app as app_module
from hayate.agent.session import AgentController
from hayate.app import HayateApp, Parts, instance_lock
from hayate.config import Settings, SettingsStore
from hayate.desktop.fake import FakeBackend
from hayate.events import (
    AssistantText,
    ConfirmRequested,
    Notice,
    Phase,
    PhaseChanged,
    PointerFeedback,
    QuestionAsked,
    RequestClosed,
    SessionReady,
    TaskFinished,
    TaskStarted,
    UsageChanged,
)
from hayate.ui import autostart, native
from hayate.ui import settings_dialog as sd
from hayate.ui import shell_strings as T
from hayate.ui import strings as S
from hayate.ui.bridge import ExclusionProbe
from hayate.ui.effects import PointerEffects, ScreenBorder
from hayate.ui.hotkeys import HotkeyManager, parse_hotkey
from hayate.ui.panel import Panel, PanelActions
from hayate.ui.widgets import ConfirmCard, ErrorCard, QuestionCard, SignInCard
from hayate.voice.controller import VoiceInput
from support.cleanup import delete_app, parentless
from support.standins import assert_satisfies, assert_stands_in_for, differences

on_windows = sys.platform == "win32"


# ======================================================================= fakes
class FakePanel(QWidget):
    settings_requested = Signal()
    quit_requested = Signal()

    def __init__(self, store, actions, voice):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setGeometry(40, 40, 200, 120)
        self.store, self.actions, self.voice = store, actions, voice
        self.events: list[object] = []
        self.calls: list[object] = []
        self.is_busy = False
        self.front = False  # what in_front says (offscreen, no window is really active)

    def handle_event(self, event):
        self.events.append(event)

    def summon(self):
        self.calls.append("summon")
        self.show()

    def toggle(self):
        self.calls.append("toggle")

    @property
    def in_front(self):
        return self.front

    def can_talk(self):  # as the real panel decides it
        voice = self.voice
        return (
            voice is not None and self.store.get().voice_enabled
            and voice.state not in ("off", "needs_model", "downloading")
        )

    def avoid(self, points):
        self.calls.append(("avoid", list(points)))
        return False

    def set_voice(self, voice):
        self.calls.append(("set_voice", voice))
        self.voice = voice

    def start_talk(self):
        self.calls.append("start_talk")

    def end_talk(self):
        self.calls.append("end_talk")

    def refresh_settings(self):
        self.calls.append("refresh_settings")

    @property
    def busy(self):
        return self.is_busy

    def closeEvent(self, event):  # like the real panel: never out of sight while a request runs
        self.calls.append("close")
        if self.is_busy:
            event.ignore()
        else:
            super().closeEvent(event)


class FakeEffects:
    def __init__(self, store):
        self.events: list[object] = []
        self.hidden = 0

    def handle_event(self, event):
        self.events.append(event)

    def hide_now(self):
        self.hidden += 1
        return False

    def windows(self):
        return []


class BrokenEffects(FakeEffects):
    def handle_event(self, event):
        raise RuntimeError("effects are broken")


class FakeVoice(QObject):
    state_changed = Signal(str)
    level = Signal(float)
    partial = Signal(str)
    final = Signal(str)
    error = Signal(str)
    progress = Signal(float)

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.state = "ready"
        self.calls: list[str] = []

    def prepare(self):
        self.calls.append("prepare")

    def shutdown(self):
        self.calls.append("shutdown")

    def devices(self):
        return [("", "既定のマイク")]


class FakeController:
    def __init__(self, store, emit, *, backend_factory, bridge, own_rects):
        self.store, self.emit = store, emit
        self.backend_factory, self.bridge, self.own_rects = backend_factory, bridge, own_rects
        self.calls: list[object] = []
        self.on_start = None

    def start(self):
        self.calls.append("start")
        if self.on_start is not None:
            self.on_start()

    def __getattr__(self, name):
        # Only the methods AgentController has, taking what it takes (M1): a call the real
        # controller would refuse fails the test instead of being recorded.
        real = None if name.startswith("_") else inspect.getattr_static(AgentController, name, None)
        if not callable(real):
            raise AttributeError(f"AgentController has no method {name!r}")
        signature = inspect.signature(real)

        def call(*args, **kwargs):
            signature.bind(self, *args, **kwargs)  # TypeError, as from the real method
            self.calls.append((name, *args, *([kwargs] if kwargs else [])) if args or kwargs else name)

        return call


class FakeSystem:
    def __init__(self):
        self.registered: dict[int, tuple[int, int]] = {}
        self.refuse_all = False
        self.held: set[int] = set()  # virtual keys the user holds down

    def register(self, hotkey_id, modifiers, vk):
        if self.refuse_all or (modifiers, vk) in self.registered.values():
            return False
        self.registered[hotkey_id] = (modifiers, vk)
        return True

    def unregister(self, hotkey_id):
        self.registered.pop(hotkey_id, None)

    def key_is_down(self, vk):
        return vk in self.held


class World:
    """Builds ``HayateApp`` instances from fakes and remembers them for clean-up."""

    def __init__(self, home):
        self.home = home
        self.store = SettingsStore(home / "settings.json")
        self.system = FakeSystem()
        self.backend = FakeBackend()
        self.voice_mode = "installed"  # or "missing" (ImportError) / "none" (create_voice gives None)
        self.voices: list[FakeVoice] = []
        self.foreground: int | None = None
        self.opened: list[object] = []
        self.open_ok = True
        self.effects_class = FakeEffects
        self.parts_panel = FakePanel  # app_module._make_panel for the real one
        self.parts_border = FakeEffects  # app_module._make_border for the real one
        self.elevated = False  # as if started 「管理者として実行」 (the CI runners are, for real)
        self.always_elevated = False  # as if UAC were off (so it is on the CI runners: never asked of Windows here)
        self.autostart_checks = 0  # never the real registry: a developer's own autostart stays as it is
        self.shells: list[HayateApp] = []

    def parts(self) -> Parts:
        return Parts(
            panel=self.parts_panel, effects=lambda store: self.effects_class(store), border=self.parts_border,
            voice=self._voice, controller=FakeController, backend=lambda: self.backend,
            hotkeys=lambda parent: HotkeyManager(parent, system=self.system),
            foreground=lambda: self.foreground, open_path=self._open, elevated=lambda backend: self.elevated,
            always_elevated=lambda: self.always_elevated, autostart=self._autostart,
        )

    def _autostart(self) -> bool:
        self.autostart_checks += 1
        return False

    def _voice(self, store, parent):
        if self.voice_mode == "missing":
            raise ImportError("No module named 'sounddevice'")
        if self.voice_mode == "broken":  # installed, but a DLL of it does not load on this PC
            from hayate.voice import VoiceUnavailable

            raise VoiceUnavailable("sherpa_onnx", "ImportError")
        if self.voice_mode == "none":
            return None
        self.voices.append(FakeVoice(store, parent))
        return self.voices[-1]

    def _open(self, path):
        self.opened.append(path)
        return self.open_ok

    def build(self, *, hidden: bool = False, **settings) -> HayateApp:
        if settings:
            self.store.update(**settings)
        shell = HayateApp(QApplication.instance(), self.store, parts=self.parts(), hidden=hidden)
        self.shells.append(shell)
        return shell

    def started(self, **kwargs) -> HayateApp:
        shell = self.build(**kwargs)
        shell.start()
        return shell

    def close(self) -> None:
        """Shut each app down and delete what it made (TQ-05): nothing piles up for the next tests."""
        for shell in self.shells:
            delete_app(shell)


@pytest.fixture
def world(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("HAYATE_HOME", str(tmp_path))
    monkeypatch.setattr(sd, "missing_voice_packages", lambda: [])
    monkeypatch.setattr(sd, "_model_installed", lambda: True)
    made = World(tmp_path)
    yield made
    made.close()


def notices(panel: FakePanel) -> list[Notice]:
    return [event for event in panel.events if isinstance(event, Notice)]


# =================================================================== stand-ins
def test_the_stand_ins_are_shaped_like_the_real_parts():
    """TQ-01: a method renamed in Panel, VoiceInput or AgentController fails here, not only in use."""
    assert_stands_in_for(FakePanel, Panel, base=QWidget)
    assert_stands_in_for(FakeVoice, VoiceInput, base=QObject)
    assert_stands_in_for(FakeController, AgentController)
    for effects in (PointerEffects, ScreenBorder):
        assert_stands_in_for(FakeEffects, effects)
    # What the panel calls reaches the controller under the same names.
    assert_satisfies(app_module._Actions, PanelActions)
    assert_satisfies(AgentController, PanelActions)


def test_the_app_builds_its_controller_the_way_agent_controller_takes_it(world):
    built = []

    def controller(*args, **kwargs):
        built.append((args, kwargs))
        return FakeController(*args, **kwargs)

    parts = world.parts()
    parts.controller = controller
    world.shells.append(HayateApp(QApplication.instance(), world.store, parts=parts))
    ((args, kwargs),) = built
    inspect.signature(AgentController).bind(*args, **kwargs)  # TypeError if the real one would refuse it


def test_what_the_app_sets_on_the_panel_is_what_the_real_panel_reads(world, qtbot):
    """Setting an attribute never fails, so the name is checked on the real panel."""
    fresh = Panel(world.store, app_module._Actions())
    qtbot.addWidget(fresh)
    assert "hotkey_in_use" in vars(fresh)  # declared (None) by the panel, read for its hot key hints
    world.parts_panel = app_module._make_panel
    shell = world.build(first_run_done=True)
    assert shell.panel.hotkey_in_use == shell.hotkey_registered


def test_closing_the_world_deletes_what_its_apps_made(qapp, tmp_path, monkeypatch):
    """TQ-05: the apps of a test (real panel, border and settings window included) go with it."""
    import shiboken6

    monkeypatch.setenv("HAYATE_HOME", str(tmp_path))
    monkeypatch.setattr(sd, "missing_voice_packages", lambda: [])
    monkeypatch.setattr(sd, "_model_installed", lambda: True)
    made = World(tmp_path)
    made.parts_panel, made.parts_border = app_module._make_panel, app_module._make_border
    shell = made.started(first_run_done=True, show_screen_border=True)
    shell.open_settings()
    objects = parentless(shell) + [shell.hotkeys, shell.tray, shell.bridge]
    assert shell.settings_dialog in objects and shell.tray.menu in objects and shell.panel in objects
    made.close()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert [o for o in objects if shiboken6.isValid(o)] == []


def test_the_fake_controller_refuses_what_agent_controller_has_not(world):
    """M1: the stand-in records only calls the real controller would take."""
    controller = world.started().controller
    controller.answer_confirm(7, True)
    assert controller.calls[-1] == ("answer_confirm", 7, True)
    with pytest.raises(AttributeError, match="no method 'confirm'"):
        controller.confirm(7, True)  # as if answer_confirm had been renamed
    with pytest.raises(AttributeError):
        controller.phase()  # a property of the real one, not a method
    with pytest.raises(TypeError):
        controller.submit()  # the text is missing
    with pytest.raises(TypeError):
        controller.shutdown(timeout=1.0, force=True)
    controller.shutdown(timeout=1.0)
    assert controller.calls[-1] == ("shutdown", {"timeout": 1.0})


def test_a_renamed_or_changed_member_is_found():
    """The checker itself: each kind of drift is named."""
    class Real(QObject):
        said = Signal(str)

        def start(self, *, auto_stop: bool = False) -> None: ...

        @property
        def state(self) -> str:
            return ""

    class Renamed(QObject):
        def begin(self) -> None: ...

    class OtherSignal(QObject):
        said = Signal(float)

    class OtherCall(QObject):
        def start(self, auto_stop: bool = False) -> None: ...  # not keyword-only

    class MethodForProperty(QObject):
        def state(self) -> str:
            return ""

    class Helper(QObject):
        def set(self, state: str) -> None: ...  # the stand-in's own control

    assert differences(Renamed, Real, base=QObject) == ["begin: Real has no such member"]
    assert differences(OtherSignal, Real, base=QObject) == ["signal said(double): Real has said(QString)"]
    (problem,) = differences(OtherCall, Real, base=QObject)
    assert problem.startswith("start(self, auto_stop") and "Real has start(self, *, auto_stop" in problem
    assert differences(MethodForProperty, Real, base=QObject) == ["state: a method here, not in Real"]
    assert differences(Helper, Real, base=QObject, helpers=["set"]) == []
    with pytest.raises(AssertionError, match="no longer stands in for Real"):
        assert_stands_in_for(Renamed, Real, base=QObject)


def take_hotkey(system: FakeSystem, combo: str) -> None:
    """Another program holds ``combo``."""
    hotkey = parse_hotkey(combo)
    system.registered[1000 + len(system.registered)] = (hotkey.modifiers, hotkey.vk)


def press(world: World, shell: HayateApp, name: str) -> None:
    """The user presses the hot key registered as ``name`` and keeps it down (Windows posts WM_HOTKEY)."""
    hotkey = parse_hotkey(shell.hotkeys.registered(name))
    world.system.held.add(hotkey.vk)
    (hotkey_id,) = [i for i, keys in world.system.registered.items() if keys == (hotkey.modifiers, hotkey.vk)]
    assert shell.hotkeys.dispatch(hotkey_id)


def let_go(world: World, qtbot, shell: HayateApp, name: str) -> None:
    """The key comes up: the hot key manager finds it so by polling, as on Windows."""
    hotkey = parse_hotkey(shell.hotkeys.registered(name))
    with qtbot.waitSignal(shell.hotkeys.released, timeout=2000, check_params_cb=lambda released: released == name):
        world.system.held.discard(hotkey.vk)


def key_down(shell: HayateApp, name: str) -> None:
    """What the hot key manager reports for a key pressed, without registering it (as for the talk key)."""
    shell.hotkeys.pressed.emit(name)
    shell.hotkeys.main_pressed.emit(name)


def key_up(shell: HayateApp, name: str) -> None:
    """... and for it let go of, Ctrl and Alt included."""
    shell.hotkeys.main_released.emit(name)
    shell.hotkeys.released.emit(name)


def hold_long(qtbot, shell: HayateApp) -> None:
    """The summon key stays down past LONG_PRESS_MS."""
    assert shell._hold_timer.isActive() and shell._hold_timer.interval() == app_module.LONG_PRESS_MS == 400
    qtbot.waitUntil(lambda: not shell._hold_timer.isActive(), timeout=2000)


class FakeTrayIcon:
    """Stands in for the QSystemTrayIcon of a desktop with a notification area: records the balloons."""

    def __init__(self):
        self.messages: list[tuple[str, str, object]] = []

    def showMessage(self, title, text, icon, msecs):  # noqa: N802 (Qt name)
        self.messages.append((title, text, icon))

    def setToolTip(self, text):  # noqa: N802 (Qt name)
        pass

    def hide(self):
        pass


def with_tray_icon(shell: HayateApp, monkeypatch) -> FakeTrayIcon:
    icon = FakeTrayIcon()
    shell.tray._icon = icon
    monkeypatch.setattr(QSystemTrayIcon, "supportsMessages", staticmethod(lambda: True))
    return icon


def in_background(qtbot, fn):
    result = {}

    def run():
        try:
            result["value"] = fn()
        except BaseException as e:
            result["error"] = e

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    qtbot.waitUntil(lambda: not thread.is_alive(), timeout=5000)
    assert "error" not in result, result.get("error")
    return result.get("value")


# ====================================================================== wiring
def test_the_panel_names_only_hot_keys_the_app_holds(world):
    shell = world.started()
    # The hint in the empty request field asks the app which hot keys really reach it.
    assert shell.panel.hotkey_in_use == shell.hotkey_registered


def test_start_wires_the_agent_and_shows_the_panel_on_first_run(world):
    shell = world.started()
    controller = shell.controller
    assert controller.calls == ["start"]
    assert controller.emit is shell.bridge  # events go through the queued bridge
    assert controller.bridge is shell.ui_bridge
    assert controller.own_rects == shell.own.own_rects
    assert shell.panel.calls == ["summon"]  # first run: come forward
    assert shell.panel.voice is world.voices[0]
    assert world.voices[0].calls == ["prepare"]
    assert shell.hotkeys.registered("summon") == "ctrl+alt+space"
    assert shell.hotkeys.registered("talk") is None  # no extra talk key: the summon key is held to talk
    assert shell._focus_timer.isActive() and shell._focus_timer.interval() == 300
    shell.start()  # a second call changes nothing
    assert controller.calls == ["start"]


def test_later_runs_show_the_panel_without_taking_focus(world):
    shell = world.started(first_run_done=True)
    assert shell.panel.isVisible()
    assert "summon" not in shell.panel.calls


def test_hidden_start_keeps_the_panel_away(world):
    shell = world.started(hidden=True, first_run_done=True)
    assert not shell.panel.isVisible()  # reachable through the hot key
    assert shell.controller.calls == ["start"]


def test_hidden_start_still_shows_the_panel_when_nothing_else_reaches_it(world):
    world.system.refuse_all = True
    shell = world.started(hidden=True, first_run_done=True)
    if shell.tray.available:
        pytest.skip("this desktop has a system tray: the tray icon is the way in")
    assert shell.panel.isVisible()
    assert "summon" not in shell.panel.calls  # shown, but without grabbing the keyboard


def test_first_run_started_hidden_shows_the_welcome_without_focus(world):
    shell = world.started(hidden=True)
    assert shell.panel.isVisible() and "summon" not in shell.panel.calls


def test_events_reach_every_view(world, qtbot):
    shell = world.started()
    shell.ui_bridge.capture_excluded = True  # as after a passing probe on Windows
    events = [PhaseChanged(Phase.IDLE), TaskStarted(1, "x"), PointerFeedback(10, 20), TaskFinished(1, "done")]
    for event in events:
        shell.bridge(event)
    assert shell.panel.events == events
    assert shell.effects.events == events and shell.border.events == events
    assert shell.tray.tooltip() == "ハヤテ — 準備OK"


def test_the_border_gets_no_events_without_capture_exclusion(world):
    shell = world.started()
    assert shell.border_available() is False  # nothing proven yet (and never off Windows)
    shell.bridge(TaskStarted(1, "x"))
    shell.bridge(PointerFeedback(10, 20))
    assert shell.border.events == [] and shell.border.hidden == 2  # kept hidden instead
    assert len(shell.effects.events) == 2


def test_the_real_border_never_shows_in_screenshots(world, qtbot):
    """With the real ScreenBorder: the frame appears only while capture exclusion is active."""
    world.parts_border = app_module._make_border
    shell = world.started(show_screen_border=True)
    border = shell.border

    def visible():
        return [strip for strip in border.windows() if strip.isVisible()]

    shell.bridge(TaskStarted(1, "x"))
    shell.bridge(PointerFeedback(10, 20))
    assert visible() == []  # capture exclusion is off: Claude would see the frame
    shell.ui_bridge.before_capture()  # and nothing that only the effects would hide is left
    assert visible() == []

    shell.ui_bridge.capture_excluded = True  # what a passing probe sets
    shell.bridge(TaskStarted(2, "y"))
    assert len(visible()) == 4

    shell.own.excluded_ok = False
    shell.own.exclusion_failed.emit()  # Windows refused one of our windows mid-task
    assert visible() == []
    shell.bridge(PointerFeedback(30, 40))
    assert visible() == []  # it does not come back with the next event


def test_events_from_the_agent_thread_arrive_on_the_gui_thread(world, qtbot):
    shell = world.started()
    seen = []
    shell.panel.handle_event = lambda event: seen.append((event, threading.get_ident()))
    in_background(qtbot, lambda: shell.controller.emit(AssistantText(1, "こんにちは")))
    qtbot.waitUntil(lambda: len(seen) == 1)
    assert seen == [(AssistantText(1, "こんにちは"), threading.get_ident())]


def test_one_broken_view_does_not_starve_the_others(world, caplog):
    world.effects_class = BrokenEffects
    shell = world.started()
    shell.bridge(PhaseChanged(Phase.IDLE))
    assert shell.panel.events == [PhaseChanged(Phase.IDLE)]
    assert shell.tray.tooltip() == "ハヤテ — 準備OK"
    assert "BrokenEffects could not handle PhaseChanged" in caplog.text


def test_panel_actions_reach_the_controller(world):
    shell = world.started()
    actions = shell.panel.actions
    actions.submit("メモ帳を開いて")
    actions.stop()
    actions.answer_confirm(3, True)
    actions.answer_question(4, None)
    actions.new_conversation()
    actions.open_login()
    actions.recheck_login()
    assert shell.controller.calls[1:] == [
        ("submit", "メモ帳を開いて"), "stop", ("answer_confirm", 3, True), ("answer_question", 4, None),
        "new_conversation", "open_login", "recheck_login",
    ]


def test_actions_before_the_controller_exists_are_dropped(caplog):
    actions = app_module._Actions()
    actions.submit("too early")  # must not raise
    assert "ignored" in caplog.text
    assert "too early" not in caplog.text  # request text never goes to the log


# ==================================================================== hot keys
def test_a_tap_of_the_summon_key_brings_the_panel_at_once(world, qtbot):
    """wi-11: the panel comes when the key goes down; Windows lets the app take the foreground only then."""
    shell = world.started(first_run_done=True)
    panel = shell.panel
    press(world, shell, "summon")
    assert panel.calls[-1] == "summon"
    let_go(world, qtbot, shell, "summon")  # a tap
    assert panel.calls[-1] == "summon" and not shell._hold_timer.isActive()
    qtbot.wait(app_module.LONG_PRESS_MS + 100)
    assert "start_talk" not in panel.calls and "toggle" not in panel.calls


def test_a_tap_of_the_summon_key_hides_the_panel_in_front(world, qtbot):
    shell = world.started(first_run_done=True)
    panel = shell.panel
    panel.front = True
    before = len(panel.calls)
    press(world, shell, "summon")
    assert len(panel.calls) == before  # not yet: a long press over the panel talks instead
    let_go(world, qtbot, shell, "summon")
    assert panel.calls[before:] == ["toggle"]  # the panel's own rule: hidden (never while a request runs)


def test_holding_the_summon_key_talks_until_it_comes_up(world, qtbot):
    """wi-11: held for 0.4 s it listens; letting go ends the listening as the talk key did."""
    shell = world.started(first_run_done=True)
    panel = shell.panel
    press(world, shell, "summon")
    assert panel.calls[-1] == "summon"
    hold_long(qtbot, shell)
    assert panel.calls[-1] == "start_talk"
    let_go(world, qtbot, shell, "summon")
    assert panel.calls[-1] == "end_talk" and "toggle" not in panel.calls


def test_holding_the_summon_key_over_the_panel_in_front_talks_instead_of_hiding_it(world, qtbot):
    shell = world.started(first_run_done=True)
    panel = shell.panel
    panel.front = True
    before = len(panel.calls)
    press(world, shell, "summon")
    hold_long(qtbot, shell)
    let_go(world, qtbot, shell, "summon")
    assert panel.calls[before:] == ["start_talk", "end_talk"]


VK_SPACE, VK_CONTROL, VK_MENU = 0x20, 0x11, 0x12


def tap_with_ctrl_alt(world: World, qtbot, shell: HayateApp, *, main_ms: int = 100, ctrl_alt_ms: int = 500) -> None:
    """Ctrl+Alt go down, Space is tapped for ``main_ms``, and Ctrl+Alt come up ``ctrl_alt_ms`` after it:
    together longer than LONG_PRESS_MS, as when the user lets go of Ctrl+Alt at leisure."""
    world.system.held |= {VK_CONTROL, VK_MENU}
    press(world, shell, "summon")
    qtbot.wait(main_ms)
    world.system.held.discard(VK_SPACE)
    qtbot.wait(ctrl_alt_ms)
    assert shell.hotkeys._entries["summon"].down  # still down for the agent: Ctrl+Alt are
    world.system.held -= {VK_CONTROL, VK_MENU}
    qtbot.waitUntil(lambda: not shell.hotkeys._entries["summon"].down, timeout=2000)


@pytest.mark.parametrize("case", ["panel in front", "panel elsewhere", "panel in front, voice off"])
def test_a_tap_is_told_by_space_alone_while_ctrl_alt_come_up_late(world, qtbot, case):
    """APP-1: Space up within LONG_PRESS_MS is a tap, however long Ctrl+Alt stay down after it."""
    shell = world.started(first_run_done=True, voice_enabled=case != "panel in front, voice off")
    panel = shell.panel
    panel.front = case != "panel elsewhere"
    before = len(panel.calls)
    tap_with_ctrl_alt(world, qtbot, shell)
    assert panel.calls[before:] == (["summon"] if case == "panel elsewhere" else ["toggle"])
    assert holds(shell) == ["hold_for_user", "release_user_hold"]


def test_talking_ends_when_space_comes_up_and_the_agent_waits_for_ctrl_alt(world, qtbot):
    """APP-1: a long press listens until Space is up; Ctrl+Alt still down hold the agent only."""
    shell = world.started(first_run_done=True)
    panel = shell.panel
    world.system.held |= {VK_CONTROL, VK_MENU}
    press(world, shell, "summon")
    hold_long(qtbot, shell)
    assert panel.calls[-1] == "start_talk"
    world.system.held.discard(VK_SPACE)
    qtbot.waitUntil(lambda: panel.calls[-1] == "end_talk", timeout=900)
    assert shell.hotkeys._entries["summon"].down  # ended with Space, not when Ctrl+Alt are up
    assert holds(shell) == ["hold_for_user"]  # the agent still waits: Ctrl+Alt would join its input
    world.system.held -= {VK_CONTROL, VK_MENU}
    qtbot.waitUntil(lambda: holds(shell) == ["hold_for_user", "release_user_hold"], timeout=2000)
    assert panel.calls.count("start_talk") == panel.calls.count("end_talk") == 1


def test_space_tapped_twice_while_ctrl_alt_stay_down_is_two_taps(world, qtbot):
    """APP-1: the second Space (a WM_HOTKEY of its own) is a press of its own: hide, then show again."""
    shell = world.started(first_run_done=True)
    panel = shell.panel
    panel.front = True
    before = len(panel.calls)
    world.system.held |= {VK_CONTROL, VK_MENU}
    press(world, shell, "summon")
    qtbot.wait(100)
    world.system.held.discard(VK_SPACE)
    qtbot.waitUntil(lambda: panel.calls[before:] == ["toggle"], timeout=900)
    assert shell.hotkeys._entries["summon"].down  # hidden on Space up, Ctrl+Alt still down
    panel.front = False  # the panel hid
    qtbot.wait(150)
    press(world, shell, "summon")  # Space again, Ctrl+Alt never came up
    assert panel.calls[before:] == ["toggle", "summon"]
    qtbot.wait(100)
    world.system.held.discard(VK_SPACE)
    qtbot.wait(app_module.LONG_PRESS_MS)  # (well past the long press of the first one)
    world.system.held -= {VK_CONTROL, VK_MENU}
    qtbot.waitUntil(lambda: not shell.hotkeys._entries["summon"].down, timeout=2000)
    assert panel.calls[before:] == ["toggle", "summon"]  # no talking: each Space was a tap
    assert holds(shell) == ["hold_for_user", "release_user_hold"]  # one hold for the whole chord


@pytest.mark.parametrize("voice", ["missing", "switched off", "no model yet", "downloading the model"])
def test_without_voice_input_that_listens_a_long_press_only_shows_the_panel(world, qtbot, voice):
    if voice == "missing":
        world.voice_mode = "missing"
    shell = world.started(first_run_done=True, voice_enabled=voice != "switched off")
    if voice in ("no model yet", "downloading the model"):
        shell.voice.state = "needs_model" if voice == "no model yet" else "downloading"
    panel = shell.panel
    press(world, shell, "summon")
    hold_long(qtbot, shell)
    let_go(world, qtbot, shell, "summon")
    assert panel.calls[-1] == "summon"  # shown, and nothing else: no nagging about the speech model
    assert not {"start_talk", "end_talk", "toggle"} & {call for call in panel.calls if isinstance(call, str)}

    panel.front = True  # in front: a long press leaves it there (it is not hidden either)
    before = len(panel.calls)
    press(world, shell, "summon")
    hold_long(qtbot, shell)
    let_go(world, qtbot, shell, "summon")
    assert panel.calls[before:] == []


def test_an_extra_talk_key_still_talks_while_it_is_held(world, qtbot):
    """A talk key of one's own stays possible (empty by default)."""
    shell = world.started(first_run_done=True, hotkey_talk="ctrl+alt+v")
    assert shell.hotkeys.registered("talk") == "ctrl+alt+v"
    panel = shell.panel
    press(world, shell, "talk")
    assert panel.calls[-1] == "start_talk"  # at once: this key does nothing else
    let_go(world, qtbot, shell, "talk")
    assert panel.calls[-1] == "end_talk" and "summon" not in panel.calls


def test_a_held_summon_key_at_shutdown_ends_quietly(world, qtbot):
    shell = world.started(first_run_done=True)
    press(world, shell, "summon")
    hold_long(qtbot, shell)
    assert shell.panel.calls[-1] == "start_talk"
    shell.shutdown()  # releases the hot keys: the manager reports the key as up
    assert not shell._hold_timer.isActive()
    assert "end_talk" not in shell.panel.calls  # the app is closing: nothing more goes to the panel

    other = world.started(first_run_done=True)
    press(world, other, "summon")
    other.shutdown()  # before the long press: the timer must not fire into a closed app
    assert not other._hold_timer.isActive()
    qtbot.wait(app_module.LONG_PRESS_MS + 100)
    assert "start_talk" not in other.panel.calls


def holds(shell: HayateApp) -> list[str]:
    return [call for call in shell.controller.calls if call in ("hold_for_user", "release_user_hold")]


@pytest.mark.parametrize("long", [False, True], ids=["tap", "long press"])
def test_the_agents_input_waits_while_the_summon_key_is_down(world, qtbot, long):
    """Its Ctrl+Alt would join the agent's clicks and keys: they wait until the key is up."""
    shell = world.started(first_run_done=True)
    press(world, shell, "summon")
    assert holds(shell) == ["hold_for_user"]
    if long:
        hold_long(qtbot, shell)  # talking meanwhile
    let_go(world, qtbot, shell, "summon")
    assert holds(shell) == ["hold_for_user", "release_user_hold"]


def test_with_both_keys_down_the_last_one_up_lets_the_agent_go_on(world, qtbot):
    shell = world.started(first_run_done=True, hotkey_talk="ctrl+alt+v")
    press(world, shell, "summon")
    press(world, shell, "talk")
    assert holds(shell) == ["hold_for_user"]
    let_go(world, qtbot, shell, "summon")
    assert holds(shell) == ["hold_for_user"]  # the talk key is still down
    let_go(world, qtbot, shell, "talk")
    assert holds(shell) == ["hold_for_user", "release_user_hold"]


def test_a_key_held_at_shutdown_lets_the_agent_go_and_none_holds_it_after(world, qtbot):
    shell = world.started(first_run_done=True)
    press(world, shell, "summon")
    shell.shutdown()  # the manager reports the key as up: the agent's shutdown is not kept waiting
    assert holds(shell) == ["hold_for_user", "release_user_hold"]
    key_down(shell, "summon")  # (a late WM_HOTKEY)
    assert holds(shell) == ["hold_for_user", "release_user_hold"]


def test_a_taken_hot_key_is_announced_once_at_start(world):
    world.system.refuse_all = True
    shell = world.started()
    (notice,) = notices(shell.panel)
    assert notice.level == "warn"
    assert "Ctrl+Alt+Space" in notice.message and "Ctrl+Alt+V" not in notice.message  # no talk key by default


def test_a_taken_extra_talk_key_is_announced_with_the_summon_key(world):
    world.system.refuse_all = True
    shell = world.started(hotkey_talk="ctrl+alt+t")
    (notice,) = notices(shell.panel)
    assert "Ctrl+Alt+Space" in notice.message and "Ctrl+Alt+T" in notice.message


def test_a_taken_hot_key_at_a_hidden_start_is_told_by_the_tray(world, monkeypatch):
    """Started with Windows (--hidden): the panel stays away, so the warning comes as a tray balloon."""
    world.system.refuse_all = True
    shell = world.build(hidden=True, first_run_done=True)
    icon = with_tray_icon(shell, monkeypatch)
    shell.start()
    assert not shell.panel.isVisible()  # the tray icon is the way in
    ((title, text, kind),) = icon.messages
    assert title == T.APP_TITLE and kind == QSystemTrayIcon.MessageIcon.Warning
    assert "Ctrl+Alt+Space" in text
    assert [n.message for n in notices(shell.panel)] == [text]  # it also waits in the panel
    shell.tray.message_clicked.emit()  # a click on the balloon opens the panel
    assert shell.panel.isVisible() and shell.panel.calls[-1] == "summon"


def test_no_balloon_while_the_panel_is_in_sight(world, monkeypatch):
    world.system.refuse_all = True
    shell = world.build(first_run_done=True)
    icon = with_tray_icon(shell, monkeypatch)
    shell.start()
    assert shell.panel.isVisible()
    assert icon.messages == [] and len(notices(shell.panel)) == 1


def test_agent_warnings_reach_the_user_while_the_panel_is_hidden(world, monkeypatch):
    shell = world.build(hidden=True, first_run_done=True)
    icon = with_tray_icon(shell, monkeypatch)
    shell.start()
    shell.bridge(Notice("info", "サインイン画面を開きました。"))
    assert icon.messages == []  # information can wait in the panel
    shell.bridge(Notice("warn", "サインインの有効期限まであと2日です。"))
    assert [text for _title, text, _kind in icon.messages] == ["サインインの有効期限まであと2日です。"]
    assert not shell.panel.isVisible()


def test_without_a_tray_a_warning_shows_the_hidden_panel(world, monkeypatch):
    take_hotkey(world.system, "ctrl+alt+v")  # the summon key works, so the panel starts hidden
    shell = world.build(hidden=True, first_run_done=True, hotkey_talk="ctrl+alt+v")
    monkeypatch.setattr(shell.tray, "_icon", None)  # a desktop without a notification area
    shell.start()
    assert shell.hotkeys.registered("summon") is not None and shell.hotkeys.registered("talk") is None
    (notice,) = notices(shell.panel)
    assert "Ctrl+Alt+V" in notice.message
    assert shell.panel.isVisible()  # shown so that the warning is seen ...
    assert "summon" not in shell.panel.calls  # ... without taking the keyboard


def test_turning_voice_on_without_an_extra_talk_key_takes_no_key(world):
    shell = world.started(voice_enabled=False, first_run_done=True)
    shell.apply_settings(voice_enabled=True)
    assert shell.voice is not None and shell.hotkeys.registered("talk") is None
    assert notices(shell.panel) == []


def test_turning_voice_on_tells_when_the_talk_key_is_taken(world):
    shell = world.started(voice_enabled=False, first_run_done=True, hotkey_talk="ctrl+alt+v")
    shell.apply_settings(voice_enabled=True)
    assert shell.hotkeys.registered("talk") == "ctrl+alt+v"
    assert notices(shell.panel) == []  # free: nothing to say
    shell.apply_settings(voice_enabled=False)

    take_hotkey(world.system, "ctrl+alt+v")
    shell.apply_settings(voice_enabled=True)
    assert shell.voice is not None and shell.hotkeys.registered("talk") is None
    (notice,) = notices(shell.panel)
    assert notice.level == "warn"
    assert "Ctrl+Alt+V" in notice.message and "Ctrl+Alt+Space" not in notice.message


def test_changing_a_hot_key_registers_and_stores_it(world):
    shell = world.started()
    assert shell.hotkeys_supported()
    assert shell.set_hotkey("hotkey_summon", "alt+space") is True
    assert world.store.get().hotkey_summon == "alt+space"
    assert shell.hotkeys.registered("summon") == "alt+space"
    assert shell.panel.calls[-1] == "refresh_settings"

    world.system.refuse_all = True  # Windows says: taken
    assert shell.set_hotkey("hotkey_summon", "ctrl+shift+k") is False
    assert world.store.get().hotkey_summon == "alt+space"
    assert shell.hotkeys.registered("summon") == "alt+space"
    world.system.refuse_all = False

    assert shell.set_hotkey("hotkey_talk", "Alt+Space") is False  # same as the other key
    assert shell.set_hotkey("hotkey_summon", "space") is False  # not a hot key
    assert shell.set_hotkey("hotkey_summon", "") is False  # the summon key cannot go
    assert shell.set_hotkey("panel_pos", "ctrl+alt+p") is False  # not a hot key setting
    assert world.store.get().hotkey_talk == ""
    assert world.store.get().hotkey_summon == "alt+space"


def test_an_extra_talk_key_can_be_set_and_removed_again(world):
    shell = world.started()
    assert shell.set_hotkey("hotkey_talk", "ctrl+alt+t") is True
    assert world.store.get().hotkey_talk == "ctrl+alt+t" and shell.hotkeys.registered("talk") == "ctrl+alt+t"
    assert shell.hotkey_registered("hotkey_talk")
    shell.panel.calls.clear()
    assert shell.set_hotkey("hotkey_talk", "") is True  # なしにする
    assert world.store.get().hotkey_talk == "" and shell.hotkeys.registered("talk") is None
    assert not shell.hotkey_registered("hotkey_talk")  # the panel's hint stops naming it
    assert shell.panel.calls == ["refresh_settings"]
    assert shell.set_hotkey("hotkey_talk", "") is True  # none already: still fine
    shell.apply_settings(voice_enabled=False)
    shell.apply_settings(voice_enabled=True)
    assert shell.hotkeys.registered("talk") is None  # voice on again: still no extra key


def test_talk_key_is_left_alone_without_voice_input(world):
    world.voice_mode = "missing"
    shell = world.started()
    assert shell.voice is None
    assert shell.hotkeys.registered("talk") is None  # other programs keep the combination
    assert notices(shell.panel) == []

    assert shell.set_hotkey("hotkey_talk", "ctrl+alt+t") is True  # checked, stored ...
    assert world.store.get().hotkey_talk == "ctrl+alt+t"
    assert shell.hotkeys.registered("talk") is None  # ... and released again
    assert shell.set_hotkey("hotkey_summon", "ctrl+alt+t") is False  # still must differ


# ==================================================================== settings
def test_agent_settings_are_stored_and_passed_on(world):
    shell = world.started()
    shell.apply_settings(model="opus")
    assert world.store.get().model == "opus"
    assert shell.controller.calls[1:] == ["apply_settings"]
    assert shell.panel.calls[-1] == "refresh_settings"

    shell.apply_settings(blocked_windows=["銀行"], max_steps=80)
    assert shell.controller.calls[1:] == ["apply_settings", "apply_settings"]


def test_ui_only_settings_do_not_disturb_the_agent(world):
    shell = world.started()
    shell.apply_settings(compact_while_working=False, show_pointer_effects=False)
    assert world.store.get().compact_while_working is False
    assert shell.controller.calls == ["start"]
    assert shell.panel.calls[-1] == "refresh_settings"


def test_unchanged_settings_do_nothing(world):
    shell = world.started()
    before = list(shell.panel.calls)
    shell.apply_settings(model=world.store.get().model)
    shell.apply_settings()
    assert shell.controller.calls == ["start"] and shell.panel.calls == before


def test_voice_can_be_switched_off_and_on(world):
    shell = world.started(hotkey_talk="ctrl+alt+v")
    first = world.voices[0]
    shell.apply_settings(voice_enabled=False)
    assert shell.voice is None and shell.current_voice() is None
    assert first.calls == ["prepare", "shutdown"]
    assert ("set_voice", None) in shell.panel.calls
    assert shell.hotkeys.registered("talk") is None
    assert shell.controller.calls == ["start"]  # the agent does not care

    shell.apply_settings(voice_enabled=True)
    second = world.voices[1]
    assert shell.voice is second and second.calls == ["prepare"]
    assert ("set_voice", second) in shell.panel.calls
    assert shell.hotkeys.registered("talk") == "ctrl+alt+v"


def test_the_app_works_without_the_voice_packages(world):
    world.voice_mode = "missing"
    shell = world.started()
    assert shell.voice is None and shell.panel.voice is None
    shell.apply_settings(voice_enabled=False)
    shell.apply_settings(voice_enabled=True)  # still not installed: stays off, no crash
    assert shell.voice is None

    world.voice_mode = "none"
    other = world.started()
    assert other.voice is None


def test_without_the_voice_packages_nothing_is_announced(world):
    """Installed without voice on purpose: no warning at every start (the voice tab says how to add it)."""
    world.voice_mode = "missing"
    shell = world.started(first_run_done=True)
    assert notices(shell.panel) == [] and shell.voice_problem() == ""


def test_voice_that_is_installed_but_does_not_load_is_told(world):
    """SVRV-M1: voice input is on and installed, but a part of it does not load: say so once, and why in the settings."""
    world.voice_mode = "broken"
    world.parts_panel = FakePanel
    shell = world.started(first_run_done=True)
    assert shell.voice is None and shell.hotkeys.registered("talk") is None
    assert [(n.level, n.message) for n in notices(shell.panel)] == [("warn", T.VOICE_UNAVAILABLE_NOTICE)]
    problem = shell.voice_problem()
    assert "sherpa_onnx" in problem and "install.bat" in problem
    assert "ImportError" not in problem  # plain words in the settings; the self-test has the details

    shell.open_settings()  # the voice tab shows it instead of the bare "オフです"
    dialog = shell.settings_dialog
    assert dialog.voice_problem.text() == problem and not dialog.voice_problem.isHidden()

    shell.apply_settings(voice_enabled=False)  # switched off: nothing is wrong any more
    assert shell.voice_problem() == ""
    shell.apply_settings(voice_enabled=True)  # on again: still broken, told in the open settings
    assert shell.voice_problem() == problem
    assert len(notices(shell.panel)) == 1  # the panel notice was given once, at start


def test_the_settings_window_can_ask_which_hot_keys_are_held(world):
    shell = world.started()
    assert shell.hotkey_registered("hotkey_summon") and not shell.hotkey_registered("hotkey_talk")  # none set
    shell.set_hotkey("hotkey_talk", "ctrl+alt+v")
    assert shell.hotkey_registered("hotkey_summon") and shell.hotkey_registered("hotkey_talk")
    shell.apply_settings(voice_enabled=False)
    assert shell.hotkey_registered("hotkey_summon") and not shell.hotkey_registered("hotkey_talk")
    assert not shell.hotkey_registered("model")
    world.system.refuse_all = True
    shell.hotkeys.unregister_all()
    assert not shell.hotkey_registered("hotkey_summon")


class TalkMic:
    """A microphone that has heard 0.4 s of speech."""

    def __init__(self, device):
        np = pytest.importorskip("numpy")
        t = np.arange(int(0.4 * 16000)) / 16000
        self.audio = (0.14 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
        self.level = 0.3
        self.seconds_since_block = 0.0

    def start(self):
        pass

    def snapshot(self):
        return self.audio, 16000

    def stop(self):
        return self.snapshot()

    def close(self):
        pass


class SaysDelete:
    def transcribe(self, samples, rate):
        return "フォルダーの古いファイルを全部削除して"


class ModelThere:
    @staticmethod
    def is_installed():
        return True


class SlowlySaysDelete(SaysDelete):
    """Decoding 30 s of speech takes about a second on a usual PC."""

    def transcribe(self, samples, rate):
        time.sleep(0.8)
        return super().transcribe(samples, rate)


def talking_shell(world, monkeypatch, recognizer, *, limit: float | None = None) -> HayateApp:
    """The real panel and voice input, signed in and idle: a spoken request can really be sent."""
    from hayate.voice import endpoint
    from hayate.voice.controller import VoiceInput

    if limit is not None:
        monkeypatch.setattr(endpoint, "MAX_SECONDS", limit)  # instead of 30 s
    world.parts_panel = app_module._make_panel
    world._voice = lambda store, parent: VoiceInput(
        store, parent, recorder_factory=TalkMic, recognizer_factory=recognizer, model_files=ModelThere(),
    )
    shell = world.started(first_run_done=True)
    shell._on_event(PhaseChanged(Phase.IDLE))
    return shell


def submitted(shell: HayateApp) -> list[str]:
    return [call[1] for call in shell.controller.calls if isinstance(call, tuple) and call[0] == "submit"]


def test_a_spoken_request_is_sent_when_the_talk_key_comes_up(world, qtbot, monkeypatch):
    """The control for the tests below: in this set-up, 'nothing was sent' is not for want of trying."""
    shell = talking_shell(world, monkeypatch, SaysDelete)
    qtbot.waitUntil(lambda: shell.voice.state == "ready", timeout=5000)
    key_down(shell, "talk")
    qtbot.wait(100)
    key_up(shell, "talk")
    qtbot.waitUntil(lambda: submitted(shell) == ["フォルダーの古いファイルを全部削除して"], timeout=5000)


def test_holding_the_talk_key_past_the_limit_sends_nothing(world, qtbot, monkeypatch):
    """SVR-03: cut at the time limit while the key is held, the words wait in the field."""
    from hayate.voice.controller import MSG_CUT

    shell = talking_shell(world, monkeypatch, SaysDelete, limit=0.3)
    voice, panel = shell.voice, shell.panel
    qtbot.waitUntil(lambda: voice.state == "ready", timeout=5000)
    key_down(shell, "talk")
    assert voice.state == "listening"
    qtbot.waitUntil(lambda: panel._notice.message() == MSG_CUT.format(seconds="0.3"), timeout=5000)
    assert panel._edit.text() == "フォルダーの古いファイルを全部削除して"  # in the field ...
    assert submitted(shell) == []  # ... not sent
    key_up(shell, "talk")  # the key comes up later: still nothing is sent
    qtbot.wait(100)
    assert submitted(shell) == [] and panel._edit.text() == "フォルダーの古いファイルを全部削除して"


def test_letting_go_of_the_talk_key_while_a_cut_recording_is_decoded_sends_nothing(world, qtbot, monkeypatch):
    """V-SVR03-RACE: not knowing of the cut, the user lets go while it is decoded (about 1 s for 30 s)."""
    from hayate.voice.controller import MSG_CUT

    shell = talking_shell(world, monkeypatch, SlowlySaysDelete, limit=0.3)
    voice, panel = shell.voice, shell.panel
    qtbot.waitUntil(lambda: voice.state == "ready", timeout=5000)
    key_down(shell, "talk")
    qtbot.waitUntil(lambda: voice.state == "transcribing", timeout=5000)  # cut at the limit, decoding
    qtbot.wait(150)
    key_up(shell, "talk")
    qtbot.waitUntil(lambda: panel._notice.message() == MSG_CUT.format(seconds="0.3"), timeout=5000)
    qtbot.wait(100)
    assert submitted(shell) == []  # the sentence was cut: it waits for the user
    assert panel._edit.text() == "フォルダーの古いファイルを全部削除して"
    assert voice.state == "ready"
    key_down(shell, "talk")  # the key works as before
    assert voice.state == "listening"
    key_up(shell, "talk")
    assert voice.state == "transcribing"


def test_holding_the_summon_key_sends_a_spoken_request_when_it_comes_up(world, qtbot, monkeypatch):
    """wi-11 with the real panel and voice input: Ctrl+Alt+Space held is what the talk key was."""
    shell = talking_shell(world, monkeypatch, SaysDelete)
    voice, panel = shell.voice, shell.panel
    qtbot.waitUntil(lambda: voice.state == "ready", timeout=5000)
    assert panel.can_talk()
    press(world, shell, "summon")
    assert panel.isVisible() and voice.state == "ready"  # shown at once; not listening yet
    hold_long(qtbot, shell)
    assert voice.state == "listening"
    qtbot.wait(100)
    let_go(world, qtbot, shell, "summon")
    qtbot.waitUntil(lambda: submitted(shell) == ["フォルダーの古いファイルを全部削除して"], timeout=5000)
    assert panel.isVisible()


def test_a_tap_of_the_summon_key_never_listens(world, qtbot, monkeypatch):
    shell = talking_shell(world, monkeypatch, SaysDelete)
    voice = shell.voice
    qtbot.waitUntil(lambda: voice.state == "ready", timeout=5000)
    press(world, shell, "summon")
    let_go(world, qtbot, shell, "summon")
    qtbot.wait(app_module.LONG_PRESS_MS + 100)
    assert voice.state == "ready" and submitted(shell) == []


def test_with_auto_send_off_a_long_press_leaves_the_words_in_the_field(world, qtbot, monkeypatch):
    world.store.update(voice_auto_send=False)
    shell = talking_shell(world, monkeypatch, SaysDelete)
    voice, panel = shell.voice, shell.panel
    qtbot.waitUntil(lambda: voice.state == "ready", timeout=5000)
    press(world, shell, "summon")
    hold_long(qtbot, shell)
    qtbot.wait(100)
    let_go(world, qtbot, shell, "summon")
    qtbot.waitUntil(lambda: panel._edit.text() == "フォルダーの古いファイルを全部削除して", timeout=5000)
    assert submitted(shell) == []  # it waits for Enter, as with the talk key


def test_letting_go_of_the_summon_key_while_a_cut_recording_is_decoded_sends_nothing(world, qtbot, monkeypatch):
    """V-SVR03-RACE for the long press: the release during the decode of a cut recording ends nothing."""
    from hayate.voice.controller import MSG_CUT

    shell = talking_shell(world, monkeypatch, SlowlySaysDelete, limit=0.3)
    voice, panel = shell.voice, shell.panel
    qtbot.waitUntil(lambda: voice.state == "ready", timeout=5000)
    press(world, shell, "summon")
    hold_long(qtbot, shell)
    qtbot.waitUntil(lambda: voice.state == "transcribing", timeout=5000)  # cut at the limit, decoding
    qtbot.wait(150)
    let_go(world, qtbot, shell, "summon")
    qtbot.waitUntil(lambda: panel._notice.message() == MSG_CUT.format(seconds="0.3"), timeout=5000)
    qtbot.wait(100)
    assert submitted(shell) == []  # the sentence was cut: it waits for the user
    assert panel._edit.text() == "フォルダーの古いファイルを全部削除して"


class EndlessDownload:
    """A speech model download that goes on until it is cancelled."""

    def __init__(self):
        self.started = threading.Event()
        self.ended: list[str] = []

    @staticmethod
    def is_installed():
        return False

    def download(self, progress, cancelled, retrying=None):
        from hayate.voice.models import ModelError

        self.started.set()
        deadline = time.monotonic() + 10.0
        while not cancelled():
            if time.monotonic() > deadline:
                self.ended.append("ran on")
                return
            time.sleep(0.01)
        self.ended.append("cancelled")
        raise ModelError("cancelled", "キャンセルしました")


class DownloadThatStartsOver:
    """A model download whose connection drops each time: it starts over after both pauses, then gives up."""

    @staticmethod
    def is_installed():
        return False

    def download(self, progress, cancelled, retrying=None):
        from hayate.voice.models import MSG_INTERRUPTED, RETRY_PAUSES, ModelError

        for pause in RETRY_PAUSES:  # what models.download reports, without the waiting
            progress(0.4)
            progress(0.0)
            retrying(pause)
        raise ModelError("network", MSG_INTERRUPTED)


def test_a_download_that_starts_over_twice_leaves_one_notice_about_it(world, qtbot):
    """V-DL-PAUSE: the panel keeps a warning until it is closed, so one notice per pause
    would pile up behind the final message (and come back, out of date, when it is closed)."""
    from hayate.voice import models
    from hayate.voice.controller import VoiceInput

    world.parts_panel = app_module._make_panel
    world._voice = lambda store, parent: VoiceInput(
        store, parent, recorder_factory=TalkMic, recognizer_factory=SaysDelete, model_files=DownloadThatStartsOver(),
    )
    shell = world.started(first_run_done=True)
    shell.voice.download_model()
    qtbot.waitUntil(lambda: shell.voice.state == "error", timeout=5000)
    assert shell.panel._notice.messages() == [("warn", models.MSG_RETRY), ("warn", models.MSG_INTERRUPTED)]


def test_turning_voice_off_cancels_a_model_download(world, qtbot):
    """SVR-14: the 700 MB download must not go on in the background once the user has switched voice off."""
    from hayate.voice.controller import VoiceInput

    files = EndlessDownload()
    world._voice = lambda store, parent: VoiceInput(
        store, parent, recorder_factory=TalkMic, recognizer_factory=SaysDelete, model_files=files,
    )
    shell = world.started(first_run_done=True)
    voice = shell.voice
    assert voice.state == "needs_model"
    voice.download_model()
    assert files.started.wait(5.0) and voice.state == "downloading"
    shell.apply_settings(voice_enabled=False)
    assert shell.voice is None and voice.state == "off"
    assert files.ended == ["cancelled"]  # stopped by the time the switch returns


def test_voice_is_not_created_when_switched_off(world):
    shell = world.started(voice_enabled=False)
    assert world.voices == [] and shell.voice is None
    assert shell.hotkeys.registered("talk") is None


# ============================================================== settings file
def write_settings(path: Path, **raw) -> None:
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")


def test_wrong_types_in_the_settings_file_fall_back_field_by_field(tmp_path, caplog):
    """A hand edit or another version wrote values of the wrong type: each such field gets its default."""
    path = tmp_path / "settings.json"
    write_settings(
        path, model="opus", max_steps="80", keep_context_minutes=True, voice_enabled="yes", blocked_windows="銀行",
        panel_pos=[True, 5], hotkey_summon=7, compact_while_working=None,
    )
    with caplog.at_level(logging.INFO, logger="hayate.config"):
        settings = SettingsStore(path).get()
    assert settings.model == "opus"  # what is valid stays
    defaults = Settings()
    for name in ("max_steps", "keep_context_minutes", "voice_enabled", "blocked_windows", "panel_pos", "hotkey_summon",
                 "compact_while_working"):
        assert getattr(settings, name) == getattr(defaults, name), name
        assert name in caplog.text, name  # each fallback is logged by name ...
    assert "銀行" not in caplog.text and "yes" not in caplog.text  # ... never with the value
    assert "model" not in caplog.text


@pytest.mark.parametrize(("stored", "loaded"), [
    ("ctrl+alt+v", ""), ("Ctrl+Alt+V", ""), ("alt + ctrl + v", ""),  # the old default, however it was written
    ("ctrl+alt+t", "ctrl+alt+t"), ("ctrl+shift+v", "ctrl+shift+v"), ("", ""),  # the user's own choice stays
])
def test_settings_from_before_the_long_press_lose_the_old_default_talk_key(tmp_path, caplog, stored, loaded):
    """wi-11: version 1 files held Ctrl+Alt+V as the talk key by default; now holding the summon key talks."""
    path = tmp_path / "settings.json"
    write_settings(path, hotkey_talk=stored, hotkey_summon="ctrl+alt+h", first_run_done=True)  # no settings_version
    with caplog.at_level(logging.INFO, logger="hayate.config"):
        store = SettingsStore(path)
    settings = store.get()
    assert settings.hotkey_talk == loaded and settings.settings_version == 2
    assert (settings.hotkey_summon, settings.first_run_done) == ("ctrl+alt+h", True)  # nothing else changes
    assert ("talk key" in caplog.text) is (loaded != stored)
    store.update(model="opus")  # the next change stores the new version with it
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["settings_version"] == 2 and raw["hotkey_talk"] == loaded


def test_ctrl_alt_v_chosen_again_after_the_change_is_kept(tmp_path):
    path = tmp_path / "settings.json"
    write_settings(path, hotkey_talk="ctrl+alt+v", settings_version=2)
    assert SettingsStore(path).get().hotkey_talk == "ctrl+alt+v"
    write_settings(path, hotkey_talk="ctrl+alt+v", settings_version=3)  # a newer Hayate's file: left as it is
    settings = SettingsStore(path).get()
    assert (settings.hotkey_talk, settings.settings_version) == ("ctrl+alt+v", 3)
    for broken in ("2", True, 0, None):  # not a version: treated as an old file
        write_settings(path, hotkey_talk="ctrl+alt+v", settings_version=broken)
        settings = SettingsStore(path).get()
        assert (settings.hotkey_talk, settings.settings_version) == ("", 2), broken


def test_a_new_settings_file_has_no_talk_key_and_the_current_version(tmp_path):
    settings = SettingsStore(tmp_path / "settings.json").get()
    assert settings.hotkey_summon == "ctrl+alt+space" and settings.hotkey_talk == ""
    assert settings.settings_version == 2


@pytest.mark.parametrize(("stored", "loaded"), [
    (1, "1"), (0, "0"), ("2", "2"), ("02", "2"), ("auto", "auto"),
    (-1, "auto"), (True, "auto"), (1.0, "auto"), ("²", "auto"), ("１", "auto"), ("x", "auto"), ([1], "auto"), (None, "auto"),
])
def test_the_monitor_setting_is_always_auto_or_a_plain_number(tmp_path, stored, loaded):
    path = tmp_path / "settings.json"
    write_settings(path, target_monitor=stored)
    assert SettingsStore(path).get().target_monitor == loaded


def test_the_settings_window_opens_with_a_number_as_the_monitor(world):
    write_settings(world.store.path, target_monitor=1, first_run_done=True)  # e.g. edited by hand
    world.store = SettingsStore(world.store.path)
    shell = world.started()
    shell.open_settings()
    dialog = shell.settings_dialog
    assert dialog is not None and dialog.isVisible()
    assert dialog.target_monitor.currentData() == "1"


# ========================================================== tray, panel, windows
def test_tray_click_shows_and_hides_the_panel(world):
    shell = world.started(first_run_done=True)
    assert shell.panel.isVisible()
    shell.tray.toggle_requested.emit()
    assert not shell.panel.isVisible()
    shell.tray.toggle_requested.emit()
    assert shell.panel.isVisible() and shell.panel.calls[-1] == "summon"
    shell.tray.menu.aboutToShow.emit()
    assert shell.tray.toggle_action.text() == "隠す"


def test_tray_click_never_hides_the_panel_while_a_request_runs(world):
    shell = world.started(first_run_done=True)
    shell.panel.is_busy = True
    shell.tray.toggle_requested.emit()
    assert shell.panel.isVisible()  # Stop stays in sight
    assert shell.panel.calls[-1] == "close"  # the panel was asked, and decided itself


def test_new_conversation_from_the_tray(world):
    shell = world.started()
    shell.tray.new_conversation_requested.emit()
    assert shell.controller.calls[-1] == "new_conversation"

    cleared = []
    shell.panel.new_conversation = lambda: cleared.append(1)  # a panel that clears its own feed
    shell.tray.new_conversation_requested.emit()
    assert cleared == [1]
    assert shell.controller.calls.count("new_conversation") == 1  # the panel tells the agent itself


def test_new_conversation_never_uses_the_panels_private_handler(world):
    shell = world.started()
    private = []
    shell.panel._new_conversation = lambda: private.append(1)  # not part of the contract
    shell.tray.new_conversation_requested.emit()
    assert private == []
    assert shell.controller.calls[-1] == "new_conversation"


# The shell relies on two things of the real panel that the UI contract does not spell
# out; these tests make a change on either side fail here instead of in the user's hands.
def test_the_real_panel_stays_in_sight_on_a_tray_click_while_busy(world):
    world.parts_panel = app_module._make_panel
    shell = world.started(first_run_done=True, voice_enabled=False)
    panel = shell.panel
    assert panel.isVisible()
    shell.bridge(TaskStarted(1, "メモ帳を開いて"))
    shell.bridge(PhaseChanged(Phase.THINKING))
    assert panel.busy
    shell.tray.toggle_requested.emit()
    assert panel.isVisible()  # Stop stays in sight: Panel.closeEvent turns the close into the slim bar

    shell.bridge(TaskFinished(1, "done", "終わりました。"))
    shell.bridge(PhaseChanged(Phase.IDLE))
    assert not panel.busy
    shell.tray.toggle_requested.emit()
    assert not panel.isVisible()


def test_the_real_panel_starts_a_new_conversation_exactly_once(world):
    world.parts_panel = app_module._make_panel
    shell = world.started(first_run_done=True, voice_enabled=False)
    shell.tray.new_conversation_requested.emit()
    # Through Panel.new_conversation() once the panel has it, directly before that; never twice.
    assert shell.controller.calls.count("new_conversation") == 1


def real_panel_app(world: World) -> HayateApp:
    """The app with the real panel, signed in with a plan and ready."""
    world.parts_panel = app_module._make_panel
    shell = world.started(first_run_done=True, voice_enabled=False)
    shell.bridge(SessionReady("example-sonnet-model", True, "2.1.350", "Claude Max"))
    shell.bridge(PhaseChanged(Phase.IDLE))
    return shell


def test_the_real_panels_sign_in_buttons_reach_the_agent(world):
    """TQ-02: サインインする on the real panel's card opens the sign-in at the controller, through the app."""
    shell = real_panel_app(world)
    shell.bridge(PhaseChanged(Phase.NEEDS_LOGIN, "サインインが必要です。"))
    card = shell.panel._card
    assert isinstance(card, SignInCard) and card.login.text() == "サインインする"
    card.login.click()
    assert shell.controller.calls[-1] == "open_login"
    card.recheck.click()
    assert shell.controller.calls[-1] == "recheck_login"
    shell.bridge(PhaseChanged(Phase.ERROR, "Claude に接続できませんでした。"))
    card = shell.panel._card
    assert isinstance(card, ErrorCard)
    card.retry.click()  # the error card's retry checks again
    assert shell.controller.calls[-1] == "recheck_login"


def test_a_step_denied_on_the_real_panel_is_refused_at_the_agent(world):
    """TQ-11: 「許可しない」 answers the agent's question with no."""
    shell = real_panel_app(world)
    shell.bridge(TaskStarted(1, "通知の履歴を消して"))
    shell.bridge(ConfirmRequested(7, "すべて削除", "1. クリック 「すべて削除」", "model"))
    shell.bridge(PhaseChanged(Phase.CONFIRMING))
    card = shell.panel._card
    assert isinstance(card, ConfirmCard) and shell.panel._view == "full"
    card.deny.click()
    assert shell.controller.calls[-1] == ("answer_confirm", 7, False)
    assert not card.approve.isEnabled()  # one answer only


def test_a_question_answered_on_the_real_panel_reaches_the_agent(world):
    """TQ-11: a typed answer and a chosen option go to the agent with the question's number."""
    shell = real_panel_app(world)
    shell.bridge(TaskStarted(2, "メールを送って"))
    shell.bridge(QuestionAsked(9, "宛先を教えてください", ("田中さん", "佐藤さん")))
    card = shell.panel._card
    assert isinstance(card, QuestionCard)
    card.field.setText("  総務の鈴木さん ")
    card.send.click()
    assert shell.controller.calls[-1] == ("answer_question", 9, "総務の鈴木さん")
    shell.bridge(RequestClosed(9))
    shell.bridge(QuestionAsked(10, "件名はどうしますか？", ("打ち合わせの件", "ご相談")))
    shell.panel._card.option_buttons[1].click()
    assert shell.controller.calls[-1] == ("answer_question", 10, "ご相談")


def test_the_real_panel_shows_a_plan_limit_and_paid_extra_usage(world):
    """TQ-11: the status line says when the plan's limit is reached and when extra usage is paid for."""
    shell = real_panel_app(world)
    line = shell.panel._status_line
    assert line.plan.text() == "プラン内で動作中（Claude Max）・Sonnet"
    resets = int(time.time()) + 3600
    shell.bridge(UsageChanged("rejected", "five_hour", None, resets))
    assert line.usage.text() == "5時間枠 上限に到達" and line.usage.property("tone") == "danger"
    assert line.usage.toolTip() == S.reset_tip(resets) and "にリセットされます" in line.usage.toolTip()
    shell.bridge(UsageChanged("allowed_warning", "overage", 0.2, None, True))
    assert line.plan.text() == "追加利用（課金）で動作中・Sonnet"  # never "プラン内" while it costs money
    assert line.plan.toolTip() == S.OVERAGE_TIP and line.usage.text() == ""
    shell.bridge(UsageChanged("allowed", "five_hour", 0.1, None, False))
    assert line.plan.text() == "プラン内で動作中（Claude Max）・Sonnet" and line.usage.text() == "5時間枠 10%"


def test_settings_open_from_the_panel_and_the_tray(world):
    shell = world.started()
    shell.bridge(SessionReady("example-sonnet-model", True, "2.1.350", "Claude Max"))
    shell.bridge(PhaseChanged(Phase.IDLE))
    assert shell.settings_dialog is None  # not built until asked for

    shell.panel.settings_requested.emit()
    dialog = shell.settings_dialog
    assert dialog.isVisible()
    assert "Claude Max" in dialog.account_state.text()  # it learned what happened before it existed
    assert not dialog.frameGeometry().intersects(shell.panel.frameGeometry())

    dialog.hide()
    shell.tray.settings_requested.emit()
    assert shell.settings_dialog is dialog and dialog.isVisible()

    shell.bridge(PhaseChanged(Phase.NEEDS_LOGIN, "サインインが必要です。"))
    assert dialog.account_state.text() == "サインインが必要です。"
    shell.bridge(TaskStarted(2, "x"))
    assert not dialog.isVisible()  # nothing of ours sits on the work


def test_settings_stay_closed_while_a_request_runs(world):
    shell = world.started()
    shell.panel.is_busy = True
    shell.open_settings()
    shell.open_selftest()
    assert shell.settings_dialog is None
    assert [n.message for n in notices(shell.panel)] == [T.SETTINGS_WHILE_BUSY] * 2


def test_the_tray_menu_says_why_settings_cannot_open_during_a_request(world):
    """The answer appears where the user clicked: the tray items are greyed out with the reason."""
    shell = world.started(first_run_done=True)
    tray = shell.tray
    shell.panel.is_busy = True
    tray.menu.aboutToShow.emit()
    assert not tray.settings_action.isEnabled() and not tray.selftest_action.isEnabled()
    assert tray.settings_action.text() == T.TRAY_SETTINGS_BUSY
    assert tray.selftest_action.text() == T.TRAY_SELFTEST_BUSY
    assert tray.quit_action.isEnabled() and tray.toggle_action.isEnabled()

    shell.panel.is_busy = False
    tray.menu.aboutToShow.emit()
    assert tray.settings_action.isEnabled() and tray.settings_action.text() == T.TRAY_SETTINGS
    assert tray.selftest_action.isEnabled() and tray.selftest_action.text() == T.TRAY_SELFTEST


def test_the_settings_window_changes_things_through_the_app(world):
    shell = world.started()
    shell.open_settings()
    dialog = shell.settings_dialog
    dialog.plan_only.click()
    assert world.store.get().plan_only is False
    assert shell.controller.calls[-1] == "apply_settings"
    dialog.relogin_button.click()
    dialog.recheck_button.click()
    assert shell.controller.calls[-2:] == ["open_login", "recheck_login"]

    edit = dialog.hotkey_edits["hotkey_summon"]
    edit.setText("alt+space")
    edit.returnPressed.emit()
    assert shell.hotkeys.registered("summon") == "alt+space"

    dialog.voice_enabled.click()  # off
    assert shell.voice is None and not dialog.voice_device.isEnabled()


def test_self_test_from_the_tray_shows_the_report(world, qtbot, monkeypatch):
    from hayate import selftest

    seen = {}

    def fake_run(*, gui=None, hotkeys_active=None, store=None, input_test=False, start_audio=True, in_app=False):
        seen.update(
            gui=gui, hotkeys_active=hotkeys_active, store=store, thread=threading.get_ident(), start_audio=start_audio,
            input_test=input_test, in_app=in_app,
        )
        return [selftest.Check("OS", "ok", "Windows"), selftest.Check("マイク", "warn", "見つかりません", "接続してください")]

    monkeypatch.setattr(selftest, "run_selftest", fake_run)
    shell = world.started()
    shell.tray.selftest_requested.emit()
    dialog = shell.settings_dialog
    assert dialog.isVisible() and dialog.tabs.currentIndex() == sd.TAB_ABOUT
    qtbot.waitUntil(lambda: not dialog.report_view.isHidden(), timeout=5000)
    report = dialog.report_view.toPlainText()
    assert "✓ OS: Windows" in report and "! マイク: 見つかりません" in report
    assert dialog.selftest_button.isEnabled()
    assert seen["gui"] is shell.calls and seen["store"] is world.store
    assert seen["thread"] != threading.get_ident()  # not on the GUI thread
    assert seen["start_audio"] is False  # that short-lived thread never starts the sound system
    assert seen["hotkeys_active"] == {"hotkey_summon": True}  # no extra talk key: nothing to check for it
    # UX-10: the report is worded for the settings window (no command-line flags), and it never moves the pointer.
    assert seen["in_app"] is True and seen["input_test"] is False

    seen.clear()
    shell.set_hotkey("hotkey_talk", "ctrl+alt+v")
    qtbot.waitUntil(lambda: not shell._selftest_thread.is_alive(), timeout=5000)
    shell.run_selftest()
    qtbot.waitUntil(lambda: "hotkeys_active" in seen, timeout=5000)
    assert seen["hotkeys_active"] == {"hotkey_summon": True, "hotkey_talk": True}


def test_a_crashing_self_test_still_reports(world, qtbot, monkeypatch):
    from hayate import selftest

    def crash(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(selftest, "run_selftest", crash)
    shell = world.started()
    shell.open_selftest()
    dialog = shell.settings_dialog
    qtbot.waitUntil(lambda: not dialog.report_view.isHidden(), timeout=5000)
    assert "RuntimeError" in dialog.report_view.toPlainText()


def test_open_log(world):
    shell = world.started()
    shell.open_log()  # no log file yet
    assert world.opened == []
    assert T.LOG_OPEN_FAILED.split("{")[0] in notices(shell.panel)[-1].message

    path = logsetup.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    shell.tray.open_log_requested.emit()
    assert world.opened == [path]
    assert len(notices(shell.panel)) == 1

    world.open_ok = False  # nothing on this system opens .log files
    shell.open_log()
    assert len(notices(shell.panel)) == 2


def test_the_window_in_front_is_reported_to_the_agent(world):
    shell = world.started()
    shell._sample_foreground()  # nothing of another program in front (or not Windows)
    assert shell.controller.calls == ["start"]
    world.foreground = 0x1234
    shell._sample_foreground()
    assert shell.controller.calls[-1] == ("set_focus_hint", 0x1234)


# ===================================================================== backend
def test_backend_factory_without_capture_exclusion(world, qtbot):
    if on_windows:
        pytest.skip("off Windows only: there the probe decides")
    shell = world.started()
    assert world.backend.supports_capture_exclusion  # what the fake claims
    backend = in_background(qtbot, shell.controller.backend_factory)
    assert backend is world.backend
    assert backend.supports_capture_exclusion is False  # the agent paints our windows out itself
    assert shell.ui_bridge.capture_excluded is False  # and effects hide before each screenshot


@pytest.fixture
def as_windows(monkeypatch):
    """Pretend to be Windows for the wiring only (every native call stays harmless)."""
    if not on_windows:
        monkeypatch.setattr(native, "_api", lambda: None)
        monkeypatch.setattr(native, "is_windows", lambda: True)
    monkeypatch.setattr(native, "exclude_from_capture", lambda hwnd: True)
    monkeypatch.setattr(native, "round_corners", lambda hwnd: None)


def test_backend_factory_trusts_exclusion_only_after_the_probe(world, qtbot, monkeypatch, as_windows):
    probes = []

    def passing(self, capture):
        probes.append((capture, threading.get_ident()))
        return True

    monkeypatch.setattr(ExclusionProbe, "run", passing)
    shell = world.started()
    backend = in_background(qtbot, shell.controller.backend_factory)
    assert backend.supports_capture_exclusion is True
    assert shell.ui_bridge.capture_excluded is True
    assert len(probes) == 1 and probes[0][0] == backend.capture
    assert probes[0][1] != threading.get_ident()  # on the worker thread that owns the backend

    shell.own.exclusion_failed.emit()  # later, Windows refuses one of our windows
    assert shell.ui_bridge.capture_excluded is False
    assert backend.supports_capture_exclusion is False


def test_the_border_option_follows_the_probe(world, qtbot, monkeypatch, as_windows):
    monkeypatch.setattr(ExclusionProbe, "run", lambda self, capture: True)
    shell = world.started()
    shell.open_settings()  # opened before the probe has decided
    box, note = shell.settings_dialog.show_border, shell.settings_dialog.border_note
    assert not box.isEnabled() and not note.isHidden()

    in_background(qtbot, shell.controller.backend_factory)
    qtbot.waitUntil(box.isEnabled, timeout=2000)  # told from the worker thread, applied on the GUI thread
    assert note.isHidden()

    shell.own.excluded_ok = False
    shell.own.exclusion_failed.emit()
    assert not box.isEnabled() and not note.isHidden()


def test_a_window_refused_during_the_probe_switches_exclusion_off(world, qtbot, monkeypatch, as_windows):
    """Windows refuses one of our windows while the start-up probe runs (e.g. the user opens one then)."""
    refuse = threading.Event()
    monkeypatch.setattr(native, "exclude_from_capture", lambda hwnd: not refuse.is_set())
    shell = world.started()
    late: list[QWidget] = []

    def probe(self, capture):
        refuse.set()  # from now on SetWindowDisplayAffinity fails

        def open_a_window():
            window = QWidget()
            window.setGeometry(40, 40, 200, 120)
            window.show()
            late.append(window)

        shell.calls.call(open_a_window, timeout=2.0)
        return True  # the probe's own windows were excluded before that

    monkeypatch.setattr(ExclusionProbe, "run", probe)
    try:
        backend = in_background(qtbot, shell.controller.backend_factory)
        assert shell.own.excluded_ok is False
        assert shell.ui_bridge.capture_excluded is False
        assert backend.supports_capture_exclusion is False  # so the observer paints our windows out
        assert shell.border_available() is False
    finally:
        for window in late:
            window.close()
            window.deleteLater()


def test_backend_factory_falls_back_when_the_probe_fails(world, qtbot, monkeypatch, as_windows, caplog):
    monkeypatch.setattr(ExclusionProbe, "run", lambda self, capture: False)
    shell = world.started()
    backend = in_background(qtbot, shell.controller.backend_factory)
    assert backend.supports_capture_exclusion is False
    assert shell.ui_bridge.capture_excluded is False
    assert "capture exclusion is not reliable" in caplog.text


def test_backend_factory_skips_the_probe_for_backends_without_exclusion(world, qtbot, monkeypatch, as_windows):
    monkeypatch.setattr(ExclusionProbe, "run", lambda self, capture: pytest.fail("no probe expected"))
    world.backend.supports_capture_exclusion = False
    shell = world.started()
    in_background(qtbot, shell.controller.backend_factory)
    assert shell.ui_bridge.capture_excluded is False


def test_the_executor_bridge_moves_the_panel_out_of_the_way(world, qtbot):
    shell = world.started()
    in_background(qtbot, lambda: shell.controller.bridge.clear_points([(50, 60)]))
    assert ("avoid", [(50, 60)]) in shell.panel.calls


# ============================================================ raised rights
def elevation_notices(panel) -> list[Notice]:
    return [n for n in notices(panel) if n.message == T.ELEVATED_NOTICE]


def test_a_start_with_raised_rights_is_warned_once(world, qtbot):
    """wi-10: started 「管理者として実行」, what Hayate opens gets those rights too: say so, and what to do."""
    world.elevated = True
    shell = world.started(first_run_done=True)
    assert elevation_notices(shell.panel) == []  # known once the agent has made its desktop backend
    seen = []
    shell._parts.elevated = lambda backend: seen.append((backend, threading.get_ident())) or True
    backend = in_background(qtbot, shell.controller.backend_factory)
    qtbot.waitUntil(lambda: len(elevation_notices(shell.panel)) == 1, timeout=2000)
    (notice,) = elevation_notices(shell.panel)
    assert notice.level == "warn"  # stays until closed
    assert "管理者として実行" in notice.message and "起動し直してください" in notice.message
    assert seen == [(backend, seen[0][1])] and seen[0][1] != threading.get_ident()  # asked on the worker thread
    in_background(qtbot, shell.controller.backend_factory)  # a new backend later in the run
    qtbot.wait(50)
    assert len(elevation_notices(shell.panel)) == 1  # said once


def test_no_warning_without_raised_rights(world, qtbot):
    shell = world.started(first_run_done=True)
    in_background(qtbot, shell.controller.backend_factory)
    qtbot.wait(50)
    assert elevation_notices(shell.panel) == [] and notices(shell.panel) == []


def test_the_raised_rights_warning_reaches_a_hidden_start_by_the_tray(world, qtbot, monkeypatch):
    world.elevated = True
    shell = world.build(hidden=True, first_run_done=True)
    icon = with_tray_icon(shell, monkeypatch)
    shell.start()
    in_background(qtbot, shell.controller.backend_factory)
    qtbot.waitUntil(lambda: icon.messages != [], timeout=2000)
    ((_title, text, kind),) = icon.messages
    assert text == T.ELEVATED_NOTICE and kind == QSystemTrayIcon.MessageIcon.Warning
    assert not shell.panel.isVisible()


def test_a_failing_elevation_check_never_stops_the_backend(world, qtbot, caplog):
    shell = world.started(first_run_done=True)

    def broken(backend):
        raise OSError("token unreadable")

    shell._parts.elevated = broken
    assert in_background(qtbot, shell.controller.backend_factory) is world.backend
    assert "raised rights" in caplog.text and notices(shell.panel) == []


def test_the_warning_after_shutdown_is_dropped(world, qtbot):
    world.elevated = True
    shell = world.started(first_run_done=True)
    shell.shutdown()
    shell._warn_elevated()
    assert elevation_notices(shell.panel) == []


def test_where_every_program_has_raised_rights_the_warning_names_uac(world, qtbot):
    """ELEVATED-UAC-OFF: with UAC off a normal start is elevated too; the notice must not send the user round."""
    world.elevated = world.always_elevated = True
    shell = world.started(first_run_done=True)
    asked = []
    shell._parts.always_elevated = lambda: asked.append(threading.get_ident()) or True
    in_background(qtbot, shell.controller.backend_factory)
    qtbot.waitUntil(lambda: any(n.message == T.ELEVATED_ALWAYS_NOTICE for n in notices(shell.panel)), timeout=2000)
    (notice,) = notices(shell.panel)
    assert notice.level == "warn" and elevation_notices(shell.panel) == []  # not the one that says to start again
    assert "UAC" in notice.message and "オンにしてください" in notice.message  # what helps
    assert "起動し直してください" not in notice.message and "起動し直しても変わりません" in notice.message
    assert asked and asked[0] != threading.get_ident()  # on the worker thread, as the elevation itself
    in_background(qtbot, shell.controller.backend_factory)
    qtbot.wait(50)
    assert len(notices(shell.panel)) == 1  # said once a run


def test_without_raised_rights_nobody_asks_whether_every_program_has_them(world, qtbot):
    shell = world.started(first_run_done=True)
    shell._parts.always_elevated = lambda: pytest.fail("not elevated: nothing to tell apart")
    in_background(qtbot, shell.controller.backend_factory)
    qtbot.wait(50)
    assert notices(shell.panel) == []


def test_a_failing_uac_check_gives_the_usual_warning(world, qtbot, caplog):
    world.elevated = True
    shell = world.started(first_run_done=True)

    def broken():
        raise OSError("token unreadable")

    shell._parts.always_elevated = broken
    assert in_background(qtbot, shell.controller.backend_factory) is world.backend
    qtbot.waitUntil(lambda: len(elevation_notices(shell.panel)) == 1, timeout=2000)
    assert "every program" in caplog.text


def test_the_uac_warning_reaches_a_hidden_start_by_the_tray(world, qtbot, monkeypatch):
    world.elevated = world.always_elevated = True  # autostart at sign-in on a PC with UAC off
    shell = world.build(hidden=True, first_run_done=True)
    icon = with_tray_icon(shell, monkeypatch)
    shell.start()
    in_background(qtbot, shell.controller.backend_factory)
    qtbot.waitUntil(lambda: icon.messages != [], timeout=2000)
    ((_title, text, _kind),) = icon.messages
    assert text == T.ELEVATED_ALWAYS_NOTICE


def test_elevation_is_read_from_the_backend_and_else_asked_of_windows(monkeypatch):
    assert Parts().elevated is app_module._process_elevated
    assert Parts().always_elevated is native.always_elevated

    class Elevated(FakeBackend):
        def is_elevated(self):
            return True

    monkeypatch.setattr(native, "is_elevated", lambda: pytest.fail("the backend knows"))
    assert app_module._process_elevated(Elevated()) is True
    assert app_module._process_elevated(FakeBackend()) is False  # the base class: not elevated
    monkeypatch.setattr(native, "is_elevated", lambda: True)
    assert app_module._process_elevated(SimpleNamespace()) is True  # a backend without the hook: Windows is asked


# =================================================================== autostart
def test_each_start_points_the_sign_in_start_at_this_copy(world):
    """wi-01: updated into a new folder, Windows would still start the old copy (or nothing)."""
    shell = world.build(first_run_done=True)
    assert world.autostart_checks == 0
    shell.start()
    assert world.autostart_checks == 1
    shell.start()  # started already: not again
    assert world.autostart_checks == 1


def test_a_failing_autostart_check_never_stops_a_start(world, caplog):
    def broken():
        raise RuntimeError("registry trouble")

    shell = world.build(first_run_done=True)
    shell._parts.autostart = broken
    shell.start()
    assert shell.controller.calls == ["start"] and shell.panel.isVisible()
    assert "autostart entry could not be checked" in caplog.text


def test_the_start_check_is_autostarts_own(monkeypatch):
    assert Parts().autostart is app_module._refresh_autostart
    monkeypatch.setattr(autostart, "refresh", lambda: True)
    assert app_module._refresh_autostart() is True


# ======================================================================== quit
def test_quit_shuts_everything_down(world, qtbot, monkeypatch):
    quits = []
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: quits.append(1), raising=False)
    shell = world.started()
    shell.open_settings()
    voice = world.voices[0]
    shell.tray.quit_requested.emit()

    assert quits == [1]
    assert shell.controller.calls[-1] == "shutdown"
    assert voice.calls[-1] == "shutdown"
    assert world.system.registered == {}  # hot keys given back
    assert not shell.panel.isVisible() and not shell.settings_dialog.isVisible()
    assert not shell._focus_timer.isActive()
    assert shell.calls.call(lambda: "ran", default="closed") == "closed"  # no GUI call can block the agent now

    before = list(shell.panel.events)
    shell.bridge(PhaseChanged(Phase.IDLE))  # a late event from the agent
    qtbot.wait(20)
    assert shell.panel.events == before

    shell.shutdown()  # again: nothing happens
    shell.quit()
    assert shell.controller.calls.count("shutdown") == 1
    shell.open_settings()  # and nothing can be opened any more
    assert not shell.settings_dialog.isVisible()


def test_quitting_stops_the_agent_before_anything_else(world, monkeypatch):
    """The agent must not go on clicking while the panel is gone and the voice input still shuts down."""
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: None, raising=False)
    shell = world.started()
    timeline: list[str] = []
    shell.controller.stop = lambda: timeline.append("agent stopped")
    shell.controller.shutdown = lambda: timeline.append("agent joined")
    world.voices[0].shutdown = lambda: timeline.append("voice shut down")
    shell.panel.hide = lambda: timeline.append("panel hidden")
    shell.tray.quit_requested.emit()
    assert timeline == ["agent stopped", "panel hidden", "voice shut down", "agent joined"]


def test_panel_quit_request_and_application_exit_both_shut_down(world, monkeypatch):
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: None, raising=False)
    first = world.started()
    first.panel.quit_requested.emit()
    assert first.controller.calls[-1] == "shutdown"

    second = world.started()
    QApplication.instance().aboutToQuit.emit()  # the session ends / the app is closed from outside
    assert second.controller.calls[-1] == "shutdown"


def test_shutdown_survives_a_part_that_fails(world, caplog):
    shell = world.started()

    def broken():
        raise RuntimeError("voice is stuck")

    world.voices[0].shutdown = broken
    shell.shutdown()
    assert shell.controller.calls[-1] == "shutdown"  # the agent is still stopped
    assert "shutdown: voice failed" in caplog.text


# ============================================================= single instance
def test_a_second_instance_is_refused(tmp_path):
    path = tmp_path / "hayate.lock"
    first = instance_lock(path)
    assert first is not None
    assert instance_lock(path) is None
    first.unlock()
    again = instance_lock(path)
    assert again is not None
    again.unlock()


@pytest.fixture
def main_world(world, monkeypatch, qapp):
    """Lets the real ``main()`` run with fake parts and without changing the shared QApplication."""
    monkeypatch.setattr(app_module, "default_parts", world.parts)
    monkeypatch.setattr(app_module, "_prepare_application", lambda: qapp)
    world.messages = []
    monkeypatch.setattr(app_module, "_message_box", lambda text, detail="": world.messages.append((text, detail)))
    world.made = []
    real = app_module.HayateApp

    class Recorded(real):
        def start(self):
            world.made.append(self)
            self.controller.on_start = lambda: QTimer.singleShot(0, self.quit)  # quit once the loop runs
            super().start()

    monkeypatch.setattr(app_module, "HayateApp", Recorded)
    return world


def test_main_runs_and_can_run_again(main_world):
    handlers = list(logging.getLogger().handlers)
    hook = sys.excepthook
    for hidden in ([], ["--hidden"]):
        assert app_module.main(hidden) == 0
    first, second = main_world.made
    for shell in (first, second):
        assert shell.controller.calls[0] == "start" and shell.controller.calls[-1] == "shutdown"
    assert first._hidden is False and second._hidden is True
    assert main_world.messages == []
    # Nothing is left behind: the lock is free, logging and hooks are as before.
    lock = instance_lock()
    assert lock is not None
    lock.unlock()
    assert logging.getLogger().handlers == handlers and sys.excepthook is hook
    log_text = (main_world.home / "logs" / "hayate.log").read_text(encoding="utf-8")
    assert log_text.count("started") == 2 and "shutting down" in log_text


def nearly_full_log(home: Path) -> Path:
    """The running Hayate's log, one record away from being rotated."""
    path = home / "logs" / "hayate.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * (logsetup.MAX_BYTES - 10), encoding="utf-8")
    return path


ROOT = Path(__file__).resolve().parent.parent
#: A second start of Hayate in its own process, as from the Start menu. It prints what it does:
#: a message box (BOX), each try to reach the running one (TRIED True/False), the moment it got
#: through (CONNECTED), and STARTED when it starts in the place of one that has ended.
SECOND_START = (
    "import sys\n"
    "from hayate import app\n"
    "from hayate.ui import native\n"
    "app._message_box = lambda text, detail='': print('BOX', text, detail, flush=True)\n"
    "native.allow_set_foreground = lambda: print('CONNECTED', flush=True)\n"
    "tried = app.summon_running_instance\n"
    "def summon(*args, **kwargs):\n"
    "    answered = tried(*args, **kwargs)\n"
    "    print('TRIED', answered, flush=True)\n"
    "    return answered\n"
    "app.summon_running_instance = summon\n"
    "class Started:  # the whole app, when this start takes over\n"
    "    def __init__(self, qapp, store, **kwargs):\n"
    "        self.qapp = qapp\n"
    "        print('STARTED', flush=True)\n"
    "    def summon(self):\n"
    "        return True\n"
    "    def start(self):\n"
    "        from PySide6.QtCore import QTimer\n"
    "        QTimer.singleShot(0, self.qapp.quit)\n"
    "    def shutdown(self):\n"
    "        pass\n"
    "    def deleteLater(self):\n"
    "        pass\n"
    "app.HayateApp = Started\n"
    "sys.exit(app.main(sys.argv[1:]))\n"
)


def start_again(home: Path, *args: str) -> subprocess.Popen:
    env = {**os.environ, "HAYATE_HOME": str(home), "QT_QPA_PLATFORM": "offscreen"}
    return subprocess.Popen(
        [sys.executable, "-c", SECOND_START, *args], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )


class SecondStart:
    """``start_again`` whose output is read while it runs."""

    def __init__(self, home: Path, *args: str):
        self.process = start_again(home, *args)
        self.lines: list[str] = []
        self.errors: list[str] = []
        self._readers = [
            threading.Thread(target=self._read, args=(self.process.stdout, self.lines), daemon=True),
            threading.Thread(target=self._read, args=(self.process.stderr, self.errors), daemon=True),
        ]
        for reader in self._readers:
            reader.start()

    @staticmethod
    def _read(stream, into: list[str]) -> None:
        for line in stream:
            into.append(line.rstrip("\n"))

    def said(self, text: str) -> bool:
        return any(line.startswith(text) for line in self.lines)

    def wait_for(self, qtbot, text: str) -> None:
        qtbot.waitUntil(lambda: self.said(text), timeout=60000)

    def finish(self, qtbot) -> int:
        qtbot.waitUntil(lambda: self.process.poll() is not None, timeout=60000)
        for reader in self._readers:
            reader.join(5)
        return self.process.returncode


def test_a_second_start_brings_the_running_panel_forward(world, qtbot):
    """Started again (Start menu, desktop icon) while Hayate runs in the tray: its panel comes forward, no box."""
    held = instance_lock()  # the running Hayate ...
    server = app_module.InstanceServer(app_module.instance_name())  # ... and its summon channel
    summoned = []
    server.serve(lambda: summoned.append(threading.get_ident()) or True)
    log_file = nearly_full_log(world.home)
    try:
        assert server.listening
        child = start_again(world.home)
        qtbot.waitUntil(lambda: child.poll() is not None, timeout=60000)
    finally:
        server.close()
        held.unlock()
    out, err = child.communicate()
    assert child.returncode == 0, err
    assert "BOX" not in out  # no box
    assert summoned == [threading.get_ident()]  # handled on the running one's GUI thread
    # The second process never touched the running one's log: not rotated, nothing written, no crash file.
    assert sorted(path.name for path in log_file.parent.iterdir()) == ["hayate.log"]
    assert log_file.read_text(encoding="utf-8") == "x" * (logsetup.MAX_BYTES - 10)


def test_a_second_start_explains_itself_when_the_running_one_does_not_answer(main_world, monkeypatch):
    monkeypatch.setattr(app_module, "SUMMON_WAIT", 0.5)  # instead of waiting 15 s for it
    held = instance_lock()  # e.g. a Hayate of an older version, without the summon channel
    log_file = nearly_full_log(main_world.home)
    try:
        assert app_module.main(["--hidden"]) == 0  # started with Windows while it runs: nothing to say
        assert main_world.messages == []
        assert app_module.main([]) == 0
    finally:
        held.unlock()
    assert main_world.made == []
    ((text, detail),) = main_world.messages
    assert text == T.ALREADY_RUNNING
    assert "Ctrl+Alt+Space" in detail and "^" in detail  # the summon key, and where Windows 11 hides the icon
    assert sorted(path.name for path in log_file.parent.iterdir()) == ["hayate.log"]


def test_the_running_app_answers_a_second_start(main_world, monkeypatch):
    """End to end: main() listens for a second start and brings its panel forward."""
    main_world.store.update(first_run_done=True)  # so that start() itself does not summon
    children: list[subprocess.Popen] = []
    # Started (the channel is open by then): start Hayate again, and keep running until that one has ended.
    monkeypatch.setattr(FakeController, "start", lambda self: children.append(start_again(main_world.home)))
    started = time.monotonic()

    def check():
        if children and (children[0].poll() is not None or time.monotonic() - started > 60):
            main_world.made[0].quit()

    poll = QTimer()
    poll.setInterval(20)
    poll.timeout.connect(check)
    poll.start()
    try:
        assert app_module.main([]) == 0
    finally:
        poll.stop()
    assert time.monotonic() - started < 60
    out, err = children[0].communicate()
    assert children[0].returncode == 0, err
    assert "BOX" not in out
    (shell,) = main_world.made
    assert shell.panel.calls.count("summon") == 1


def test_a_second_start_while_the_first_is_still_starting_waits_for_it(world, qtbot):
    """V-SVR10-WINDOW: a double click, or the Start menu while Hayate starts with Windows. The first
    one holds the lock but does not listen yet: the second waits for it instead of showing a box."""
    held = instance_lock()  # the first Hayate, still building its windows
    server = None
    summoned: list[int] = []
    try:
        child = SecondStart(world.home)
        child.wait_for(qtbot, "TRIED False")  # nothing listens yet
        server = app_module.InstanceServer(app_module.instance_name())
        server.serve(lambda: summoned.append(1) or True)
        code = child.finish(qtbot)
    finally:
        if server is not None:
            server.close()
        held.unlock()
    assert code == 0, child.errors
    assert not child.said("BOX") and child.said("TRIED True") and summoned == [1]


def test_a_second_start_takes_over_from_a_hayate_that_is_closing(world, qtbot):
    """Quit from the tray, then started again at once: the first one, still closing, holds the lock
    and answers no more. The second waits until the lock is free and starts in its place."""
    held = instance_lock()
    server = app_module.InstanceServer(app_module.instance_name())
    server.serve(lambda: False)  # closing: no panel to show
    try:
        child = SecondStart(world.home)
        child.wait_for(qtbot, "TRIED False")  # asked, and not answered
    finally:
        server.close()
        held.unlock()  # it has closed
    code = child.finish(qtbot)
    assert code == 0, child.errors
    assert child.said("STARTED") and not child.said("BOX")


def test_a_second_start_during_the_build_is_answered_once_the_app_runs(main_world, monkeypatch, qtbot):
    """The channel opens before the slow part of a start (importing the agent): a second start gets
    through then, and has its answer and the panel as soon as the app runs."""
    main_world.store.update(first_run_done=True)  # so that start() itself does not summon
    children: list[SecondStart] = []
    during_build: list[bool] = []
    real_init = FakeController.__init__

    def slow_build(self, *args, **kwargs):  # blocks the GUI thread, like the real import
        real_init(self, *args, **kwargs)
        child = SecondStart(main_world.home)
        children.append(child)
        deadline = time.monotonic() + 10
        while not child.said("CONNECTED") and time.monotonic() < deadline:
            time.sleep(0.02)
        during_build.append(child.said("CONNECTED"))

    monkeypatch.setattr(FakeController, "__init__", slow_build)
    monkeypatch.setattr(FakeController, "start", lambda self: None)  # runs until the second start has ended
    poll = QTimer()
    poll.setInterval(20)
    poll.timeout.connect(lambda: children and children[0].process.poll() is not None and main_world.made[0].quit())
    poll.start()
    try:
        assert app_module.main([]) == 0
    finally:
        poll.stop()
    (child,) = children
    assert child.finish(qtbot) == 0, child.errors
    assert during_build == [True]  # it got through while the app was still being built ...
    assert child.said("TRIED True") and not child.said("BOX")  # ... and was answered, without a box
    (shell,) = main_world.made
    assert shell.panel.calls.count("summon") == 1


def test_started_again_before_it_has_started_the_panel_comes_once_it_has(world):
    shell = world.build(first_run_done=True, hidden=True)  # started with Windows: it would stay hidden
    assert shell.summon() is True
    assert "summon" not in shell.panel.calls  # not yet: it is still being built
    shell.start()
    assert shell.panel.calls.count("summon") == 1 and shell.panel.isVisible()
    shell.shutdown()
    assert shell.summon() is False  # closing: the second start must wait and take over


def test_a_lock_that_cannot_be_written_is_not_called_already_running(main_world, monkeypatch):
    """A full disk or a folder without write permission: say what it is, and leave cleanly."""
    blocker = main_world.home / "blocker"
    blocker.write_text("a file where a folder should be", encoding="utf-8")
    monkeypatch.setattr(app_module, "LOCK_NAME", "blocker/hayate.lock")  # writing the lock fails, as on a full disk
    assert app_module.main([]) == 1
    assert main_world.made == []
    ((text, detail),) = main_world.messages
    assert text == T.START_FAILED and detail == T.LOCK_FAILED_HINT.format(path=blocker)
    assert not (main_world.home / "logs").exists()  # nothing was written there either


class RefusedLock:
    """QLockFile as on a folder Hayate may not write to, or on a full disk."""

    LockError = QLockFile.LockError
    reported = QLockFile.LockError.PermissionError

    def __init__(self, path):
        pass

    def setStaleLockTime(self, ms):  # noqa: N802 (Qt name)
        pass

    def tryLock(self, timeout=0):  # noqa: N802 (Qt name)
        return False

    def error(self):
        return self.reported


@pytest.mark.parametrize(("error", "free", "kind", "hint"), [
    (QLockFile.LockError.PermissionError, 10**12, "denied", "LOCK_FAILED_DENIED"),
    (QLockFile.LockError.UnknownError, 4096, "full", "LOCK_FAILED_FULL"),
    (QLockFile.LockError.UnknownError, 10**12, "other", "LOCK_FAILED_HINT"),
])
def test_a_lock_failure_is_told_as_what_it_is(main_world, monkeypatch, error, free, kind, hint):
    """V-LOCK-HINT: a folder without write permission is not called a full disk, nor the other way round."""
    monkeypatch.setattr(RefusedLock, "reported", error)
    monkeypatch.setattr(app_module, "QLockFile", RefusedLock)
    monkeypatch.setattr(app_module.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    with pytest.raises(app_module.InstanceLockError) as failed:
        instance_lock()
    assert failed.value.kind == kind
    assert app_module.main([]) == 1
    ((text, detail),) = main_world.messages
    assert text == T.START_FAILED and detail == getattr(T, hint).format(path=main_world.home)
    assert ("空き容量" in detail) == (kind == "full") and ("許可" in detail) == (kind == "denied")


@pytest.mark.parametrize(("number", "kind"), [
    (errno.EACCES, "denied"), (errno.EROFS, "denied"), (errno.ENOSPC, "full"), (errno.ENOTDIR, "other"),
])
def test_an_app_folder_that_cannot_be_made_is_told_as_what_it_is(monkeypatch, number, kind):
    folder = "/home/taro/.local/share/hayate"

    def refuse():
        raise OSError(number, os.strerror(number), folder)

    monkeypatch.setattr(app_module, "app_dir", refuse)
    monkeypatch.setattr(app_module.shutil, "disk_usage", lambda path: SimpleNamespace(free=10**12))
    with pytest.raises(app_module.InstanceLockError) as failed:
        instance_lock()
    assert failed.value.kind == kind and failed.value.folder == Path(folder)


def test_the_lock_tells_a_running_hayate_from_a_folder_that_cannot_be_written(tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(app_module.InstanceLockError) as failed:
        instance_lock(blocker / "hayate.lock")
    assert failed.value.folder == blocker
    monkeypatch.setenv("HAYATE_HOME", str(blocker / "home"))  # the app folder itself cannot be made
    with pytest.raises(app_module.InstanceLockError):
        instance_lock()


def test_main_leaves_cleanly_when_the_log_cannot_be_closed(main_world, monkeypatch):
    real = app_module.close_logging

    def full_disk():
        real()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(app_module, "close_logging", full_disk)
    assert app_module.main([]) == 0
    lock = instance_lock()
    assert lock is not None
    lock.unlock()


def test_main_reports_a_start_failure(main_world, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("the panel could not be built")

    monkeypatch.setattr(app_module, "HayateApp", broken)
    assert app_module.main([]) == 1
    (text, detail), = main_world.messages
    assert text == T.START_FAILED and "hayate.log" in detail
    log_text = (main_world.home / "logs" / "hayate.log").read_text(encoding="utf-8")
    assert "the panel could not be built" in log_text
    lock = instance_lock()  # the lock was released on the way out
    assert lock is not None
    lock.unlock()


# ================================================================ command line
@pytest.fixture
def entry(monkeypatch):
    from hayate import selftest

    calls = []
    monkeypatch.setattr(app_module, "main", lambda argv=None: calls.append(("app", argv)) or 0)
    monkeypatch.setattr(selftest, "main", lambda argv=None: calls.append(("selftest", argv)) or 1)
    monkeypatch.setattr(cli, "_text_output", lambda: None)
    # --debug writes the variable itself: set it first so that monkeypatch restores the old state.
    monkeypatch.setenv("HAYATE_DEBUG", "0")
    monkeypatch.delenv("HAYATE_DEBUG")
    return calls


def test_version_flag(entry, capsys):
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"Hayate {__version__}"
    assert entry == []


def test_selftest_flag(entry):
    assert cli.main(["--selftest"]) == 1  # the self-test's own exit code
    assert cli.main(["--selftest", "--input-test"]) == 1
    assert entry == [("selftest", []), ("selftest", ["--input-test"])]


def test_plain_start_and_hidden_start(entry):
    import os

    assert cli.main([]) == 0
    assert cli.main(["--hidden"]) == 0
    assert entry == [("app", []), ("app", ["--hidden"])]
    assert "HAYATE_DEBUG" not in os.environ
    assert cli.main(["--debug"]) == 0
    assert os.environ["HAYATE_DEBUG"] == "1"


def test_unknown_flag_is_an_error(entry, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["--no-such-flag"])
    assert stop.value.code == 2
    assert entry == []


def test_make_icon_writes_the_shortcut_icon(qapp, tmp_path):
    from PIL import Image

    target = tmp_path / "Hayate.ico"
    assert cli.main(["--make-icon", str(target)]) == 0  # what scripts/install.ps1 runs
    with Image.open(target) as icon:
        assert icon.format == "ICO"
        assert {(16, 16), (32, 32), (48, 48), (256, 256)} <= set(icon.info["sizes"])


def test_version_does_not_load_the_gui():
    code = (
        "import sys, hayate.__main__ as m\n"
        "assert m.main(['--version']) == 0\n"
        "assert not any(name.startswith('PySide6') for name in sys.modules), 'Qt was imported'\n"
        "assert 'hayate.app' not in sys.modules\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == f"Hayate {__version__}"


# ===================================================================== scripts
SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


@pytest.mark.parametrize("name", ["install.ps1", "uninstall.ps1"])
def test_powershell_scripts_keep_the_encoding_windows_powershell_needs(name):
    data = (SCRIPTS / name).read_bytes()
    # Without the mark, Windows PowerShell 5.1 reads the Japanese messages in the legacy code page.
    assert data.startswith(b"\xef\xbb\xbf")
    assert data.count(b"\n") == data.count(b"\r\n") > 0
    assert "ハヤテ" in data.decode("utf-8-sig")


@pytest.mark.parametrize("name", ["install.bat", "uninstall.bat", "Hayate.bat"])
def test_batch_files_keep_the_encoding_cmd_needs(name):
    data = (SCRIPTS / name).read_bytes()
    assert not data.startswith(b"\xef\xbb\xbf")  # the mark would break the first line
    assert data.count(b"\n") == data.count(b"\r\n") > 0  # cmd loses labels in files with bare line feeds
    lines = data.decode("utf-8").split("\r\n")
    first_japanese = next((index for index, line in enumerate(lines) if not line.isascii()), len(lines))
    # UTF-8 is switched on before it is needed (by the file itself or by the PowerShell script it runs)
    assert any("chcp 65001" in line for line in lines[:first_japanese])


@pytest.mark.parametrize("name", ["install.bat", "uninstall.bat"])
def test_the_wrappers_leave_standard_input_to_their_script(name):
    """INST-1: an answer given on standard input (echo y| uninstall.bat, a file in the CI) is for the
    PowerShell script. A pipe or a file is shared by every program the wrapper runs before it, so chcp,
    which needs no input, reads from NUL (inside FOR /F the redirection is escaped)."""
    lines = (SCRIPTS / name).read_bytes().decode("utf-8").split("\r\n")
    calls = [line for line in lines if re.search(r"\bchcp\b", line, re.I) and not line.lower().startswith("rem ")]
    assert len(calls) == 3  # the code page read, switched to UTF-8, and put back
    for line in calls:
        assert re.search(r"chcp( [^'<>]*)? (\^<nul'|<nul )", line, re.I), line


def check_wrapper(text: str, name: str) -> None:
    """What a double-click wrapper must keep, however it finds Windows PowerShell."""
    lines = text.split("\r\n")
    # This process only may run the script; quoted, so spaces and non-ASCII user names survive.
    call = f'-NoProfile -ExecutionPolicy Bypass -File "%~dp0{name}.ps1"'
    (line,) = [line for line in lines if call in line]
    program = line[: line.index(call)].strip()
    if program.lower() not in ("powershell", "powershell.exe"):  # else found by name
        # A full path (it may hold spaces) is quoted, and it is Windows PowerShell's.
        assert re.fullmatch(r'"[^"]+"', program), program
        variable = re.fullmatch(r'"%(\w+)%"', program)
        targets = re.findall(rf'set "{variable.group(1)}=([^"]+)"', text) if variable else [program.strip('"')]
        assert targets and all(target.lower().endswith("powershell.exe") for target in targets), targets
    assert "\r\npause\r\n" in text  # the window stays open until the result has been read
    assert "exit /b %HAYATE_RESULT%" in text


@pytest.mark.parametrize("name", ["install", "uninstall"])
def test_double_click_wrappers_run_their_script_the_same_way(name):
    check_wrapper((SCRIPTS / f"{name}.bat").read_bytes().decode("utf-8"), name)  # keeps the CRLF line ends
    assert (SCRIPTS / f"{name}.ps1").exists()


def test_the_wrapper_check_takes_powershell_by_name_or_by_quoted_path():
    """The installer team may call PowerShell by its full path; the check must not pin one spelling."""
    head = "@echo off\r\n{call} -NoProfile -ExecutionPolicy Bypass -File \"%~dp0install.ps1\" %*\r\npause\r\nexit /b %HAYATE_RESULT%\r\n"
    check_wrapper(head.format(call="powershell"), "install")
    by_path = (
        'set "HAYATE_PS=%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"\r\n'
        'if not exist "%HAYATE_PS%" set "HAYATE_PS=powershell.exe"\r\n'
    )
    check_wrapper(by_path + head.format(call='"%HAYATE_PS%"'), "install")
    for wrong in ("%HAYATE_PS%", '"%HAYATE_PS%"', "cmd /c"):  # unquoted path, unset variable, another program
        with pytest.raises(AssertionError):
            check_wrapper(head.format(call=wrong), "install")
