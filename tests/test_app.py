"""The app shell wired with fakes: no Claude, no real desktop (hayate/app.py, hayate/__main__.py)."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QWidget

import hayate.__main__ as cli
from hayate import __version__, logsetup
from hayate import app as app_module
from hayate.app import HayateApp, Parts, instance_lock
from hayate.config import SettingsStore
from hayate.desktop.fake import FakeBackend
from hayate.events import (
    AssistantText,
    Notice,
    Phase,
    PhaseChanged,
    PointerFeedback,
    SessionReady,
    TaskFinished,
    TaskStarted,
)
from hayate.ui import native
from hayate.ui import settings_dialog as sd
from hayate.ui import shell_strings as T
from hayate.ui.bridge import ExclusionProbe
from hayate.ui.hotkeys import HotkeyManager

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

    def handle_event(self, event):
        self.events.append(event)

    def summon(self):
        self.calls.append("summon")
        self.show()

    def toggle(self):
        self.calls.append("toggle")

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
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args: self.calls.append((name, *args) if args else name)


class FakeSystem:
    def __init__(self):
        self.registered: dict[int, tuple[int, int]] = {}
        self.refuse_all = False

    def register(self, hotkey_id, modifiers, vk):
        if self.refuse_all or (modifiers, vk) in self.registered.values():
            return False
        self.registered[hotkey_id] = (modifiers, vk)
        return True

    def unregister(self, hotkey_id):
        self.registered.pop(hotkey_id, None)

    def key_is_down(self, vk):
        return False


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
        self.shells: list[HayateApp] = []

    def parts(self) -> Parts:
        return Parts(
            panel=self.parts_panel, effects=lambda store: self.effects_class(store), border=self.parts_border,
            voice=self._voice, controller=FakeController, backend=lambda: self.backend,
            hotkeys=lambda parent: HotkeyManager(parent, system=self.system),
            foreground=lambda: self.foreground, open_path=self._open,
        )

    def _voice(self, store, parent):
        if self.voice_mode == "missing":
            raise ImportError("No module named 'sounddevice'")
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
        for shell in self.shells:
            shell.shutdown()
            shell.panel.deleteLater()
            for window in shell.border.windows():  # the real border's strips have no parent
                window.deleteLater()
            if shell.settings_dialog is not None:
                shell.settings_dialog.deleteLater()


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
    assert shell.hotkeys.registered("talk") == "ctrl+alt+v"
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
def test_hot_keys_drive_the_panel(world):
    shell = world.started()
    summon_id, talk_id = sorted(world.system.registered)
    shell.hotkeys.dispatch(summon_id)
    assert shell.panel.calls[-1] == "toggle"
    shell.hotkeys.dispatch(talk_id)
    assert shell.panel.calls[-1] == "start_talk"
    shell.hotkeys.released.emit("talk")
    assert shell.panel.calls[-1] == "end_talk"
    shell.hotkeys.released.emit("summon")  # nothing to do on release
    assert shell.panel.calls[-1] == "end_talk"


def test_a_taken_hot_key_is_announced_once_at_start(world):
    world.system.refuse_all = True
    shell = world.started()
    (notice,) = notices(shell.panel)
    assert notice.level == "warn"
    assert "Ctrl+Alt+Space" in notice.message and "Ctrl+Alt+V" in notice.message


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
    assert shell.set_hotkey("panel_pos", "ctrl+alt+p") is False  # not a hot key setting
    assert world.store.get().hotkey_talk == "ctrl+alt+v"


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
    shell = world.started()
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


def test_voice_is_not_created_when_switched_off(world):
    shell = world.started(voice_enabled=False)
    assert world.voices == [] and shell.voice is None
    assert shell.hotkeys.registered("talk") is None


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


def test_settings_open_from_the_panel_and_the_tray(world):
    shell = world.started()
    shell.bridge(SessionReady("claude-sonnet-5-5", True, "2.1.350", "Claude Max"))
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

    def fake_run(*, gui=None, hotkeys_active=None, store=None, input_test=False, start_audio=True):
        seen.update(
            gui=gui, hotkeys_active=hotkeys_active, store=store, thread=threading.get_ident(), start_audio=start_audio,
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


def test_main_refuses_a_second_instance(main_world):
    held = instance_lock()
    assert held is not None
    try:
        assert app_module.main([]) == 0
    finally:
        held.unlock()
    assert main_world.made == []  # nothing was built
    assert main_world.messages == [(T.ALREADY_RUNNING, T.ALREADY_RUNNING_HINT)]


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


@pytest.mark.parametrize("name", ["install", "uninstall"])
def test_double_click_wrappers_run_their_script_the_same_way(name):
    text = (SCRIPTS / f"{name}.bat").read_bytes().decode("utf-8")  # keeps the CRLF line ends
    # This process only may run the script; quoted, so spaces and non-ASCII user names survive.
    assert f'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0{name}.ps1"' in text
    assert "\r\npause\r\n" in text  # the window stays open until the result has been read
    assert "exit /b %HAYATE_RESULT%" in text
    assert (SCRIPTS / f"{name}.ps1").exists()
