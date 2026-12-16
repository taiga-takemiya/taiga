"""The app shell's parts: Win32 helpers, hot keys, tray, autostart, settings window, logging."""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QRect, Qt, Signal
from PySide6.QtWidgets import QDialog, QSystemTrayIcon, QWidget

from hayate import logsetup
from hayate.config import SettingsStore
from hayate.desktop.base import Rect
from hayate.desktop.keys import NAMED_KEYS
from hayate.events import Phase, PhaseChanged, SessionReady, TaskStarted
from hayate.ui import autostart, native
from hayate.ui import settings_dialog as sd
from hayate.ui import shell_strings as T
from hayate.ui.hotkeys import HotkeyError, HotkeyManager, _MessageFilter, parse_hotkey, vk_for
from hayate.ui.settings_dialog import SettingsDialog
from hayate.ui.tray import Tray

on_windows = sys.platform == "win32"
windows_only = [pytest.mark.windows, pytest.mark.skipif(not on_windows, reason="needs a real Windows desktop")]


def real_windows(test):
    for mark in windows_only:
        test = mark(test)
    return test


# ===================================================================== native
@pytest.mark.skipif(on_windows, reason="checks the behaviour off Windows")
def test_native_is_harmless_off_windows():
    assert native.windows_build() == 0
    assert native.exclude_from_capture(1234) is False
    assert native.round_corners(1234) is None
    assert native.window_rect(1234) is None
    assert native.foreground_handle() is None
    assert native.dwm_flush() is None
    assert native.set_app_id("Hayate.Test") is None
    assert native.key_is_down(0x20) is False
    assert native.register_hotkey(1, native.MOD_CONTROL, 0x41) is False
    assert native.unregister_hotkey(1) is None
    assert native.allow_set_foreground() is None


class FakeApi:
    """Stands in for user32 / dwmapi / shell32 so the logic can be tested on any system."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.affinity_ok = True
        self.dwm_bounds: tuple[int, tuple[int, int, int, int]] = (0, (10, 20, 110, 220))  # hresult, l/t/r/b
        self.plain_rect: tuple[int, int, int, int] | None = (5, 15, 115, 225)
        self.foreground: tuple[int | None, int] = (0x5150, 4242)  # handle, process id
        self.keys_down: set[int] = set()
        self.hotkey_ok = True
        self.flush_gate: threading.Event | None = None
        self.user32 = SimpleNamespace(
            SetWindowDisplayAffinity=self._affinity, GetWindowRect=self._get_window_rect,
            GetForegroundWindow=lambda: self.foreground[0], GetWindowThreadProcessId=self._thread_process,
            GetAsyncKeyState=lambda vk: 0x8000 if vk in self.keys_down else 0,
            RegisterHotKey=self._register, UnregisterHotKey=lambda hwnd, hotkey_id: self.calls.append(("unregister", hotkey_id)) or 1,
            AllowSetForegroundWindow=lambda process_id: self.calls.append(("allow_foreground", process_id)) or 1,
        )
        self.dwmapi = SimpleNamespace(
            DwmSetWindowAttribute=self._set_attribute, DwmGetWindowAttribute=self._get_attribute, DwmFlush=self._flush,
        )
        self.shell32 = SimpleNamespace(
            SetCurrentProcessExplicitAppUserModelID=lambda app_id: self.calls.append(("app_id", app_id)) or 0,
        )

    @staticmethod
    def _fill(target, values) -> None:
        rect = target._obj  # what ctypes.byref() points at
        rect.left, rect.top, rect.right, rect.bottom = values

    def _affinity(self, hwnd, affinity):
        self.calls.append(("affinity", hwnd.value, affinity))
        return 1 if self.affinity_ok else 0

    def _get_window_rect(self, hwnd, rect):
        self.calls.append(("plain_rect", hwnd.value))
        if self.plain_rect is None:
            return 0
        self._fill(rect, self.plain_rect)
        return 1

    def _thread_process(self, hwnd, pid):
        pid._obj.value = self.foreground[1]
        return 1

    def _register(self, hwnd, hotkey_id, modifiers, vk):
        self.calls.append(("register", hwnd, hotkey_id, modifiers, vk))
        return 1 if self.hotkey_ok else 0

    def _set_attribute(self, hwnd, attribute, value, size):
        self.calls.append(("set_attribute", hwnd.value, attribute, value._obj.value, size))
        return 0

    def _get_attribute(self, hwnd, attribute, rect, size):
        self.calls.append(("get_attribute", hwnd.value, attribute))
        result, values = self.dwm_bounds
        if result == 0:
            self._fill(rect, values)
        return result

    def _flush(self):
        self.calls.append(("flush",))
        if self.flush_gate is not None:
            self.flush_gate.wait(5.0)
        return 0


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(native, "_api", lambda: fake)
    monkeypatch.setattr(native, "is_windows", lambda: True)
    monkeypatch.setattr(native, "windows_build", lambda: 19045)
    return fake


def test_exclude_from_capture_sets_the_display_affinity(api, monkeypatch):
    assert native.exclude_from_capture(0x1234) is True
    assert api.calls == [("affinity", 0x1234, 0x11)]

    api.affinity_ok = False
    assert native.exclude_from_capture(0x1234) is False

    api.calls.clear()
    api.affinity_ok = True
    assert native.exclude_from_capture(0) is False  # no window yet
    monkeypatch.setattr(native, "windows_build", lambda: 18363)  # Windows 10 1909: would show a black box
    assert native.exclude_from_capture(0x1234) is False
    assert api.calls == []


def test_round_corners_asks_for_rounded_corners(api):
    native.round_corners(0x77)
    assert api.calls == [("set_attribute", 0x77, 33, 2, ctypes.sizeof(ctypes.c_int))]
    native.round_corners(0)
    assert len(api.calls) == 1


def test_window_rect_prefers_the_visible_frame(api):
    assert native.window_rect(0x77) == Rect(10, 20, 100, 200)
    assert ("get_attribute", 0x77, 9) in api.calls and ("plain_rect", 0x77) not in api.calls


def test_window_rect_falls_back_to_the_plain_rectangle(api):
    api.dwm_bounds = (-2147024890, (0, 0, 0, 0))  # E_HANDLE: no composition
    assert native.window_rect(0x77) == Rect(5, 15, 110, 210)

    api.dwm_bounds = (0, (0, 0, 0, 0))  # a window that was never shown: DWM answers with nothing
    assert native.window_rect(0x77) == Rect(5, 15, 110, 210)

    api.plain_rect = None
    assert native.window_rect(0x77) is None
    api.plain_rect = (7, 7, 7, 7)
    assert native.window_rect(0x77) is None  # empty
    assert native.window_rect(0) is None


def test_foreground_handle_ignores_our_own_windows(api):
    assert native.foreground_handle() == 0x5150
    api.foreground = (0x5150, os.getpid())
    assert native.foreground_handle() is None
    api.foreground = (None, 0)  # nothing in front (secure desktop, lock screen)
    assert native.foreground_handle() is None


def test_key_state_and_hot_key_calls(api):
    assert native.key_is_down(0x20) is False
    api.keys_down.add(0x20)
    assert native.key_is_down(0x20) is True

    assert native.register_hotkey(7, native.MOD_CONTROL | native.MOD_ALT, 0x20) is True
    assert api.calls[-1] == ("register", None, 7, 0x0003 | native.MOD_NOREPEAT, 0x20)
    api.hotkey_ok = False
    assert native.register_hotkey(8, native.MOD_ALT, 0x41) is False
    native.unregister_hotkey(7)
    assert api.calls[-1] == ("unregister", 7)

    native.set_app_id("Hayate.Assistant")
    assert api.calls[-1] == ("app_id", "Hayate.Assistant")

    native.allow_set_foreground()  # a second start hands its foreground right to the running Hayate
    assert api.calls[-1] == ("allow_foreground", 0xFFFFFFFF)


def test_dwm_flush_never_blocks_for_long(api):
    api.flush_gate = threading.Event()  # the compositor does not answer (display asleep)
    try:
        started = time.monotonic()
        native.dwm_flush(timeout=0.05)
        assert time.monotonic() - started < 0.5
        started = time.monotonic()
        native.dwm_flush(timeout=5.0)  # the first one is still stuck: do not queue up behind it
        assert time.monotonic() - started < 0.2
        assert api.calls.count(("flush",)) == 1
    finally:
        api.flush_gate.set()
    deadline = time.monotonic() + 2.0
    while not native._flush_busy.acquire(blocking=False):  # the helper thread lets go
        assert time.monotonic() < deadline
        time.sleep(0.01)
    native._flush_busy.release()
    api.flush_gate = None
    native.dwm_flush()
    assert api.calls.count(("flush",)) == 2


@real_windows
def test_native_calls_on_a_real_window(qapp, qtbot):
    widget = QWidget(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
    qtbot.addWidget(widget)
    widget.setGeometry(120, 140, 200, 100)
    widget.show()
    qtbot.waitExposed(widget)
    hwnd = int(widget.winId())

    build = native.windows_build()
    assert build > 7000
    assert native.exclude_from_capture(hwnd) is (build >= native.MIN_BUILD_CAPTURE_EXCLUSION)
    native.round_corners(hwnd)  # a hint: must simply not fail

    rect = native.window_rect(hwnd)
    assert rect is not None
    scale = widget.devicePixelRatioF()
    assert abs(rect.width - 200 * scale) <= 2 and abs(rect.height - 100 * scale) <= 2

    assert native.window_rect(0x7FFFFFF0) is None  # not a window
    front = native.foreground_handle()
    assert front is None or front != hwnd  # never one of our own
    started = time.monotonic()
    native.dwm_flush()
    assert time.monotonic() - started < 0.5
    assert native.key_is_down(0x87) is False  # F24: nobody holds it
    native.set_app_id("Hayate.Test")


@real_windows
def test_real_hot_key_reaches_the_manager(qapp, qtbot):
    manager = HotkeyManager()
    assert manager.supported
    pressed, released = [], []
    manager.pressed.connect(pressed.append)
    manager.released.connect(released.append)
    assert manager.register("probe", "ctrl+alt+shift+f23")
    try:
        other = HotkeyManager()
        assert other.register("clash", "ctrl+alt+shift+f23") is False  # Windows refuses a second owner
        hotkey_id = manager._entries["probe"].hotkey_id
        thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        assert ctypes.windll.user32.PostThreadMessageW(thread_id, native.WM_HOTKEY, hotkey_id, 0)
        qtbot.waitUntil(lambda: pressed == ["probe"], timeout=3000)
        qtbot.waitUntil(lambda: released == ["probe"], timeout=3000)  # the key is not really held
    finally:
        manager.unregister_all()
    assert manager.register("probe", "ctrl+alt+shift+f23")  # free again after unregistering
    manager.unregister_all()


# ==================================================================== hot keys
@pytest.mark.parametrize(
    "text, modifiers, vk, canonical, label",
    [
        ("ctrl+alt+space", native.MOD_CONTROL | native.MOD_ALT, 0x20, "ctrl+alt+space", "Ctrl+Alt+Space"),
        ("Ctrl + Alt + V", native.MOD_CONTROL | native.MOD_ALT, 0x56, "ctrl+alt+v", "Ctrl+Alt+V"),
        ("alt+space", native.MOD_ALT, 0x20, "alt+space", "Alt+Space"),
        ("win+shift+f24", native.MOD_WIN | native.MOD_SHIFT, 0x87, "shift+win+f24", "Shift+Win+F24"),
        ("ctrl+shift+1", native.MOD_CONTROL | native.MOD_SHIFT, 0x31, "ctrl+shift+1", "Ctrl+Shift+1"),
        ("control+f9", native.MOD_CONTROL, 0x78, "ctrl+f9", "Ctrl+F9"),
        # typed with the Japanese input method on: full-width letters, plus signs and spaces
        ("Ｃｔｒｌ＋Ａｌｔ＋Ｖ", native.MOD_CONTROL | native.MOD_ALT, 0x56, "ctrl+alt+v", "Ctrl+Alt+V"),
        ("ｃｔｒｌ　＋　ａｌｔ　＋　ｓｐａｃｅ", native.MOD_CONTROL | native.MOD_ALT, 0x20, "ctrl+alt+space", "Ctrl+Alt+Space"),
        ("ctrl＋alt＋Ｆ１２", native.MOD_CONTROL | native.MOD_ALT, 0x7B, "ctrl+alt+f12", "Ctrl+Alt+F12"),
    ],
)
def test_parse_hotkey(text, modifiers, vk, canonical, label):
    hotkey = parse_hotkey(text)
    assert (hotkey.modifiers, hotkey.vk, hotkey.text, hotkey.label) == (modifiers, vk, canonical, label)


@pytest.mark.parametrize(
    "text",
    ["", "space", "a", "f5", "shift+a", "shift+f5", "ctrl+shift", "ctrl+", "ctrl+;", "ctrl+capslock", "ctrl+alt+nosuchkey", "ctrl+alt+a+b"],
)
def test_unusable_hot_keys_are_refused(text):
    with pytest.raises(HotkeyError) as refused:
        parse_hotkey(text)
    assert not refused.value.reserved


@pytest.mark.parametrize("text", ["ctrl+c", "Ctrl+V", "alt+f4", "alt+tab", "ctrl+alt+del", "ｃｔｒｌ＋ｖ"])
def test_everyday_shortcuts_are_refused_as_hot_keys(text):
    with pytest.raises(HotkeyError) as refused:
        parse_hotkey(text)
    assert refused.value.reserved


def test_virtual_key_table():
    assert [vk_for(c) for c in "az09"] == [0x41, 0x5A, 0x30, 0x39]
    assert [vk_for(f"f{n}") for n in (1, 12, 13, 24)] == [0x70, 0x7B, 0x7C, 0x87]
    assert vk_for("space") == 0x20 and vk_for("enter") == 0x0D and vk_for("esc") == 0x1B
    assert vk_for("home") == 0x24 and vk_for("delete") == 0x2E and vk_for("left") == 0x25
    for modifier_or_lock in ("ctrl", "alt", "shift", "win", "capslock", "numlock", "scrolllock"):
        assert vk_for(modifier_or_lock) is None
    assert vk_for(";") is None and vk_for("é") is None  # depends on the keyboard layout
    usable = [name for name in NAMED_KEYS if vk_for(name) is not None]
    assert len(usable) >= 40  # the named keys are covered
    codes = [vk_for(name) for name in usable]
    assert all(isinstance(code, int) and 0 < code < 256 for code in codes)


class FakeSystem:
    def __init__(self):
        self.registered: dict[int, tuple[int, int]] = {}
        self.taken: set[tuple[int, int]] = set()
        self.down: set[int] = set()
        self.log: list[tuple] = []

    def register(self, hotkey_id, modifiers, vk):
        if (modifiers, vk) in self.taken or (modifiers, vk) in self.registered.values():
            self.log.append(("refused", hotkey_id))
            return False
        self.registered[hotkey_id] = (modifiers, vk)
        self.log.append(("register", hotkey_id))
        return True

    def unregister(self, hotkey_id):
        self.registered.pop(hotkey_id, None)
        self.log.append(("unregister", hotkey_id))

    def key_is_down(self, vk):
        return vk in self.down


@pytest.fixture
def hotkeys(qapp):
    system = FakeSystem()
    manager = HotkeyManager(system=system)
    manager.system = system
    manager.presses, manager.releases = [], []
    manager.pressed.connect(manager.presses.append)
    manager.released.connect(manager.releases.append)
    yield manager
    manager.unregister_all()


def test_manager_registers_and_reports_press_and_release(hotkeys, qtbot):
    assert hotkeys.supported
    assert hotkeys.register("talk", "ctrl+alt+v")
    assert hotkeys.registered("talk") == "ctrl+alt+v"
    (hotkey_id, binding), = hotkeys.system.registered.items()
    assert binding == (native.MOD_CONTROL | native.MOD_ALT, 0x56)

    hotkeys.system.down.add(0x56)
    assert hotkeys.dispatch(hotkey_id) is True
    assert hotkeys.dispatch(hotkey_id) is True  # auto-repeat while held: still one press
    assert hotkeys.presses == ["talk"] and hotkeys.releases == []
    qtbot.wait(100)
    assert hotkeys.releases == []  # still held

    hotkeys.system.down.clear()
    qtbot.waitUntil(lambda: hotkeys.releases == ["talk"], timeout=2000)
    assert not hotkeys._poll.isActive()  # no timer ticking while nothing is held

    assert hotkeys.dispatch(hotkey_id) is True
    assert hotkeys.presses == ["talk", "talk"]
    assert hotkeys.dispatch(999) is False  # somebody else's hot key


def test_manager_keeps_the_old_binding_when_the_new_one_is_taken(hotkeys):
    assert hotkeys.register("summon", "ctrl+alt+space")
    hotkeys.system.taken.add((native.MOD_CONTROL | native.MOD_SHIFT, 0x4B))
    assert hotkeys.register("summon", "ctrl+shift+k") is False
    assert hotkeys.registered("summon") == "ctrl+alt+space"
    assert list(hotkeys.system.registered.values()) == [(native.MOD_CONTROL | native.MOD_ALT, 0x20)]

    assert hotkeys.register("summon", "space") is False  # not a valid hot key at all
    assert hotkeys.registered("summon") == "ctrl+alt+space"
    assert hotkeys.register("talk", "ctrl+alt+space") is False  # our own other key has it
    assert hotkeys.registered("talk") is None


def test_manager_rebinds_and_unregisters(hotkeys):
    assert hotkeys.register("summon", "ctrl+alt+space")
    assert hotkeys.register("summon", "Ctrl+Alt+Space")  # the same keys: nothing to do
    assert hotkeys.system.log == [("register", 1)]

    assert hotkeys.register("summon", "alt+space")
    assert hotkeys.registered("summon") == "alt+space"
    assert hotkeys.system.log == [("register", 1), ("register", 2), ("unregister", 1)]  # new first, then old

    assert hotkeys.register("talk", "ctrl+alt+v")
    hotkeys.unregister("talk")
    hotkeys.unregister("talk")  # twice is fine
    assert hotkeys.registered("talk") is None
    hotkeys.unregister_all()
    assert hotkeys.system.registered == {}
    assert hotkeys.registered("summon") is None


def test_unregistering_a_held_key_reports_the_release(hotkeys):
    assert hotkeys.register("talk", "ctrl+alt+v")
    hotkeys.system.down.add(0x56)
    hotkeys.dispatch(1)
    hotkeys.unregister("talk")  # e.g. voice input switched off while talking
    assert hotkeys.releases == ["talk"]


def test_message_filter_picks_hot_key_messages(hotkeys):
    assert hotkeys.register("summon", "ctrl+alt+space")
    message_filter = _MessageFilter(hotkeys)
    msg = wintypes.MSG()
    msg.message = native.WM_HOTKEY
    msg.wParam = 1
    address = ctypes.addressof(msg)

    assert message_filter.nativeEventFilter(b"windows_generic_MSG", address) == (True, 0)
    assert hotkeys.presses == ["summon"]
    assert message_filter.nativeEventFilter(b"windows_dispatcher_MSG", address) == (True, 0)

    assert message_filter.nativeEventFilter(b"xcb_generic_event_t", address) == (False, 0)
    msg.wParam = 55  # a hot key that is not ours
    assert message_filter.nativeEventFilter(b"windows_generic_MSG", address) == (False, 0)
    msg.message, msg.wParam = 0x0100, 1  # WM_KEYDOWN
    assert message_filter.nativeEventFilter(b"windows_generic_MSG", address) == (False, 0)
    assert hotkeys.presses == ["summon"]


@pytest.mark.skipif(on_windows, reason="checks the behaviour off Windows")
def test_hot_keys_cannot_be_registered_off_windows(qapp):
    manager = HotkeyManager()
    assert not manager.supported
    assert manager.register("summon", "ctrl+alt+space") is False
    assert manager.registered("summon") is None
    manager.unregister_all()


# ======================================================================== tray
def test_tray_menu_and_signals(qapp):
    visible = {"panel": False}
    tray = Tray(panel_visible=lambda: visible["panel"])
    try:
        labels = [action.text() for action in tray.menu.actions() if not action.isSeparator()]
        assert labels == ["表示", "新しい会話", "設定…", "動作チェック…", "ログを開く", "終了"]

        fired = []
        for name in ("toggle", "new_conversation", "settings", "selftest", "open_log", "quit"):
            getattr(tray, f"{name}_requested").connect(lambda name=name: fired.append(name))
        for action in (tray.toggle_action, tray.new_action, tray.settings_action, tray.selftest_action, tray.log_action, tray.quit_action):
            action.trigger()
        assert fired == ["toggle", "new_conversation", "settings", "selftest", "open_log", "quit"]

        tray._on_activated(QSystemTrayIcon.ActivationReason.Trigger)  # left click
        tray._on_activated(QSystemTrayIcon.ActivationReason.Context)  # right click opens the menu only
        assert fired[6:] == ["toggle"]

        visible["panel"] = True
        tray.menu.aboutToShow.emit()
        assert tray.toggle_action.text() == "隠す"
        visible["panel"] = False
        tray.menu.aboutToShow.emit()
        assert tray.toggle_action.text() == "表示"
    finally:
        tray.close()


def test_tray_tooltip_follows_the_phase(qapp):
    tray = Tray()
    try:
        assert tray.available == QSystemTrayIcon.isSystemTrayAvailable()
        assert tray.tooltip() == "ハヤテ — 起動中…"
        tray.handle_event(PhaseChanged(Phase.IDLE))
        assert tray.tooltip() == "ハヤテ — 準備OK"
        tray.handle_event(PhaseChanged(Phase.ACTING))
        assert tray.tooltip() == "ハヤテ — 操作中…"
        tray.handle_event(TaskStarted(1, "anything"))  # other events are ignored
        assert tray.tooltip() == "ハヤテ — 操作中…"
    finally:
        tray.close()
        tray.close()  # closing twice is fine


class BalloonIcon:
    def __init__(self):
        self.shown: list[tuple] = []

    def showMessage(self, *args):  # noqa: N802 (Qt name)
        self.shown.append(args)

    def hide(self):
        pass


def test_tray_balloons(qapp, monkeypatch):
    tray = Tray()
    try:
        tray._icon = None  # no notification area: the caller must find another way
        assert tray.show_message("warn", "x") is False

        icon = BalloonIcon()
        tray._icon = icon
        monkeypatch.setattr(QSystemTrayIcon, "supportsMessages", staticmethod(lambda: False))
        assert tray.show_message("warn", "x") is False and icon.shown == []

        monkeypatch.setattr(QSystemTrayIcon, "supportsMessages", staticmethod(lambda: True))
        assert tray.show_message("warn", "ショートカットキーを登録できませんでした。") is True
        assert tray.show_message("info", "お知らせ") is True
        assert tray.show_message("error", "エラー") is True
        assert [(title, text, kind) for title, text, kind, _ms in icon.shown] == [
            ("ハヤテ", "ショートカットキーを登録できませんでした。", QSystemTrayIcon.MessageIcon.Warning),
            ("ハヤテ", "お知らせ", QSystemTrayIcon.MessageIcon.Information),
            ("ハヤテ", "エラー", QSystemTrayIcon.MessageIcon.Warning),
        ]
        clicked = []
        tray.message_clicked.connect(lambda: clicked.append(1))
        tray.message_clicked.emit()
        assert clicked == [1]
    finally:
        tray.close()


def test_tray_items_that_cannot_work_during_a_request_say_so(qapp):
    tray = Tray()
    try:
        tray.set_busy(True)
        assert [(a.text(), a.isEnabled()) for a in (tray.settings_action, tray.selftest_action)] == [
            ("設定…（操作中は開けません）", False), ("動作チェック…（操作中はできません）", False),
        ]
        assert all(a.isEnabled() for a in (tray.toggle_action, tray.new_action, tray.log_action, tray.quit_action))
        tray.set_busy(False)
        assert [(a.text(), a.isEnabled()) for a in (tray.settings_action, tray.selftest_action)] == [
            ("設定…", True), ("動作チェック…", True),
        ]
    finally:
        tray.close()


# =================================================================== autostart
def test_autostart_command_prefers_the_launcher(tmp_path):
    python = tmp_path / "python.exe"
    command = autostart.command_line(str(python))
    assert command == f'"{tmp_path / "pythonw.exe"}" -m hayate --hidden'

    (tmp_path / "hayatew.exe").write_bytes(b"")
    command = autostart.command_line(str(python))
    assert command == f'"{tmp_path / "hayatew.exe"}" --hidden'
    assert command.startswith('"') and command.count('"') == 2  # the path is quoted (spaces in user names)


def test_autostart_command_must_fit_the_registry_limit(tmp_path):
    deep = tmp_path / ("x" * 120) / ("y" * 120)
    with pytest.raises(ValueError):
        autostart.command_line(str(deep / "python.exe"))
    assert len(autostart.command_line(str(tmp_path / "python.exe"))) <= autostart.MAX_COMMAND


@pytest.mark.skipif(on_windows, reason="checks the behaviour off Windows")
def test_autostart_is_a_no_op_off_windows():
    assert autostart.is_enabled() is False
    autostart.set_enabled(True)
    assert autostart.is_enabled() is False
    autostart.set_enabled(False)


@real_windows
def test_autostart_round_trip_in_the_registry():
    import winreg

    def stored():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart.RUN_KEY) as key:
                return winreg.QueryValueEx(key, autostart.VALUE_NAME)[0]
        except OSError:
            return None

    before = stored()
    try:
        autostart.set_enabled(True)
        assert autostart.is_enabled()
        assert stored() == autostart.command_line()
        assert "--hidden" in stored()
        autostart.set_enabled(False)
        assert not autostart.is_enabled()
        autostart.set_enabled(False)  # removing what is not there is fine
    finally:
        if before is not None:  # leave the machine as it was
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, autostart.RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, autostart.VALUE_NAME, 0, winreg.REG_SZ, before)


# ============================================================= settings window
class FakeVoice(QObject):
    state_changed = Signal(str)
    level = Signal(float)
    partial = Signal(str)
    final = Signal(str)
    error = Signal(str)
    progress = Signal(float)

    def __init__(self, state: str = "ready"):
        super().__init__()
        self._state = state
        self.calls: list[str] = []

    @property
    def state(self) -> str:
        return self._state

    def set_state(self, state: str) -> None:
        self._state = state
        self.state_changed.emit(state)

    def devices(self):
        return [("", "既定のマイク"), ("USB マイク", "USB マイク")]

    def prepare(self):
        self.calls.append("prepare")

    def download_model(self):
        self.calls.append("download_model")

    def cancel_download(self):
        self.calls.append("cancel_download")


class FakeHost:
    def __init__(self, store: SettingsStore):
        self.store = store
        self.applied: list[dict] = []
        self.hotkey_requests: list[tuple[str, str]] = []
        self.hotkeys_usable = True
        self.supported = True
        self.border_ok = True  # capture exclusion works
        self.voice: FakeVoice | None = None
        self.calls: list[str] = []

    def apply_settings(self, **changes):
        self.applied.append(changes)
        self.store.update(**changes)

    def set_hotkey(self, field, combo):
        self.hotkey_requests.append((field, combo))
        if self.hotkeys_usable:
            self.store.update(**{field: combo})
        return self.hotkeys_usable

    def hotkeys_supported(self):
        return self.supported

    def border_available(self):
        return self.border_ok

    def open_login(self):
        self.calls.append("open_login")

    def recheck_login(self):
        self.calls.append("recheck_login")

    def current_voice(self):
        return self.voice

    def run_selftest(self):
        self.calls.append("run_selftest")

    def open_log(self):
        self.calls.append("open_log")


@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


@pytest.fixture
def host(store, monkeypatch):
    monkeypatch.setattr(sd, "missing_voice_packages", lambda: [])
    monkeypatch.setattr(sd, "_model_installed", lambda: False)
    return FakeHost(store)


@pytest.fixture
def dialog(store, host, qtbot):
    window = SettingsDialog(store, host)
    qtbot.addWidget(window)
    return window


def shown(widget: QWidget) -> bool:
    """Would the widget show once its window does? (The window itself stays hidden in most tests.)"""
    return not widget.isHidden()


def choose(combo, data) -> None:
    index = combo.findData(data)
    assert index >= 0, data
    combo.setCurrentIndex(index)
    combo.activated.emit(index)  # what a user's choice emits


def test_settings_window_is_small_and_never_modal(dialog):
    assert not isinstance(dialog, QDialog)  # Enter must never press a default button
    assert dialog.width() <= 480 and dialog.height() <= 520
    assert dialog.minimumSize() == dialog.maximumSize()  # cannot be resized, let alone maximised
    assert not dialog.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint
    assert dialog.windowModality() == Qt.WindowModality.NonModal
    assert [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())] == ["アカウント", "動作", "画面", "操作", "音声", "情報"]
    assert dialog.windowTitle() == "ハヤテの設定"


def test_account_tab_shows_the_sign_in_state(dialog, host):
    assert dialog.account_state.text() == T.ACCOUNT_STARTING

    dialog.handle_event(SessionReady("claude-sonnet-5-5", True, "2.1.350", "Claude Max"))
    dialog.handle_event(PhaseChanged(Phase.IDLE))
    assert dialog.account_state.text() == "プランのサインインで動作しています（Claude Max）"
    # UX-12 (the settings window's team): the model by name, as the panel shows it, not the raw id.
    assert "Sonnet" in dialog.account_details.text() and "2.1.350" in dialog.account_details.text()
    assert "claude-sonnet-5-5" not in dialog.account_details.text()

    dialog.handle_event(SessionReady("claude-sonnet-5-5", False))
    assert dialog.account_state.text() == T.ACCOUNT_NOT_PLAN
    assert dialog.account_state.property("tone") == "warn"

    dialog.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, "サインインが必要です。"))
    assert dialog.account_state.text() == "サインインが必要です。"
    assert not shown(dialog.account_details)
    dialog.handle_event(PhaseChanged(Phase.ERROR))
    assert dialog.account_state.text() == T.ACCOUNT_ERROR

    dialog.relogin_button.click()
    dialog.recheck_button.click()
    assert host.calls == ["open_login", "recheck_login"]


def test_changes_apply_at_once(dialog, host, store):
    assert dialog.plan_only.isChecked()
    dialog.plan_only.click()
    choose(dialog.model, "opus")
    choose(dialog.confirm_mode, "every_step")
    choose(dialog.effort, "high")
    dialog.max_steps.setValue(80)
    dialog.keep_context.setValue(0)
    choose(dialog.image_quality, "max")
    choose(dialog.target_monitor, "0")
    dialog.show_pointer.click()
    dialog.show_border.click()
    dialog.compact.click()
    dialog.voice_auto_send.click()  # disabled without a voice input: nothing happens
    assert host.applied == [
        {"plan_only": False}, {"model": "opus"}, {"confirm_mode": "every_step"}, {"effort": "high"},
        {"max_steps": 80}, {"keep_context_minutes": 0}, {"image_quality": "max"}, {"target_monitor": "0"},
        {"show_pointer_effects": False}, {"show_screen_border": True}, {"compact_while_working": False},
    ]
    settings = store.get()  # every value was one the settings accept
    assert (settings.model, settings.confirm_mode, settings.effort, settings.image_quality) == ("opus", "every_step", "high", "max")
    assert (settings.max_steps, settings.keep_context_minutes, settings.target_monitor) == (80, 0, "0")


def test_the_border_is_offered_only_where_it_stays_out_of_screenshots(store, host, qtbot):
    store.update(show_screen_border=True)  # chosen in a run where capture exclusion worked
    host.border_ok = False
    window = SettingsDialog(store, host)
    qtbot.addWidget(window)
    assert not window.show_border.isEnabled() and not window.show_border.isChecked()
    assert shown(window.border_note) and window.border_note.text() == T.SHOW_BORDER_UNAVAILABLE
    assert host.applied == [] and store.get().show_screen_border is True  # shown off, the choice is kept

    host.border_ok = True  # the start-up probe proved capture exclusion
    window.refresh_border()
    assert window.show_border.isEnabled() and window.show_border.isChecked()
    assert not shown(window.border_note)
    window.show_border.click()
    assert host.applied == [{"show_screen_border": False}]

    host.border_ok = False  # Windows refused to exclude a window later on
    window.refresh_border()
    assert not window.show_border.isEnabled() and shown(window.border_note)
    assert host.applied == [{"show_screen_border": False}]


def test_choices_cover_what_the_settings_accept(dialog):
    from hayate import config

    def offered(combo):
        return {combo.itemData(i) for i in range(combo.count())}

    assert offered(dialog.model) == set(config.MODELS)
    assert offered(dialog.confirm_mode) == set(config.CONFIRM_MODES)
    assert offered(dialog.effort) == set(config.EFFORTS)
    assert offered(dialog.image_quality) == set(config.IMAGE_QUALITIES)
    assert "auto" in offered(dialog.target_monitor) and "0" in offered(dialog.target_monitor)


def test_a_monitor_that_is_gone_stays_selectable(store, host, qtbot):
    store.update(target_monitor="3")
    window = SettingsDialog(store, host)
    qtbot.addWidget(window)
    assert window.target_monitor.currentData() == "3"
    assert "4" in window.target_monitor.currentText()


def test_blocked_windows_are_applied_after_typing_stops(dialog, host, qtbot, monkeypatch):
    dialog._text_timer.setInterval(20)
    dialog.blocked_windows.setPlainText("1Password\n  銀行  \n\n")
    assert host.applied == []  # not on every keystroke
    qtbot.waitUntil(lambda: host.applied == [{"blocked_windows": ["1Password", "銀行"]}], timeout=2000)

    dialog._text_timer.setInterval(60_000)
    dialog.show()
    dialog.blocked_windows.setPlainText("秘密")
    dialog.hide()  # closing right after typing must not lose the text
    assert host.applied[-1] == {"blocked_windows": ["秘密"]}


def test_hot_key_is_changed_through_the_host(dialog, host, store):
    edit, note = dialog.hotkey_edits["hotkey_summon"], dialog.hotkey_notes["hotkey_summon"]
    assert edit.text() == "Ctrl+Alt+Space"
    edit.setText("ctrl + shift + k")
    edit.returnPressed.emit()
    assert host.hotkey_requests == [("hotkey_summon", "ctrl+shift+k")]
    assert edit.text() == "Ctrl+Shift+K"
    assert note.text() == T.HOTKEY_OK
    assert store.get().hotkey_summon == "ctrl+shift+k"

    edit.setText("Ctrl+Shift+K")  # unchanged: nothing to ask
    edit.returnPressed.emit()
    assert len(host.hotkey_requests) == 1


def test_hot_keys_typed_full_width_are_understood(dialog, host, store):
    edit, note = dialog.hotkey_edits["hotkey_talk"], dialog.hotkey_notes["hotkey_talk"]
    # The fields take Latin letters only: the Japanese input method stays off there ...
    assert not any(e.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled) for e in dialog.hotkey_edits.values())
    edit.setText("Ｃｔｒｌ＋Ａｌｔ＋Ｔ")  # ... and full-width text pasted or typed anyway still works
    edit.returnPressed.emit()
    assert host.hotkey_requests == [("hotkey_talk", "ctrl+alt+t")]
    assert edit.text() == "Ctrl+Alt+T" and note.text() == T.HOTKEY_OK
    assert store.get().hotkey_talk == "ctrl+alt+t"


def test_a_refused_hot_key_keeps_the_old_one(dialog, host, store):
    edit, note = dialog.hotkey_edits["hotkey_talk"], dialog.hotkey_notes["hotkey_talk"]
    host.hotkeys_usable = False  # Windows says: taken
    edit.setText("ctrl+alt+x")
    edit.returnPressed.emit()
    assert host.hotkey_requests == [("hotkey_talk", "ctrl+alt+x")]
    assert "この組み合わせは使えません" in note.text() and "Ctrl+Alt+X" in note.text()
    assert note.property("tone") == "warn"
    assert edit.text() == "Ctrl+Alt+V"  # what is still in force
    assert store.get().hotkey_talk == "ctrl+alt+v"


@pytest.mark.parametrize("typed, reason", [("v", T.HOTKEY_UNUSABLE_FORMAT), ("ctrl+v", T.HOTKEY_UNUSABLE_RESERVED), ("", T.HOTKEY_UNUSABLE_FORMAT)])
def test_an_invalid_hot_key_never_reaches_the_host(dialog, host, typed, reason):
    edit, note = dialog.hotkey_edits["hotkey_talk"], dialog.hotkey_notes["hotkey_talk"]
    edit.setText(typed)
    edit.returnPressed.emit()
    assert host.hotkey_requests == []
    assert reason in note.text()
    assert edit.text() == "Ctrl+Alt+V"


def test_the_two_hot_keys_must_differ(dialog, host, store):
    edit, note = dialog.hotkey_edits["hotkey_talk"], dialog.hotkey_notes["hotkey_talk"]
    edit.setText(dialog.hotkey_edits["hotkey_summon"].text().lower())  # the summon key, typed differently
    edit.returnPressed.emit()
    assert host.hotkey_requests == []
    assert T.HOTKEY_UNUSABLE_SAME in note.text()
    assert edit.text() == "Ctrl+Alt+V" and store.get().hotkey_talk == "ctrl+alt+v"


def test_hot_keys_are_explained_where_they_cannot_work(store, host, qtbot):
    host.supported = False
    window = SettingsDialog(store, host)
    qtbot.addWidget(window)
    assert not any(edit.isEnabled() for edit in window.hotkey_edits.values())
    if not on_windows:
        assert not window.autostart.isEnabled()
        assert window.autostart_note.text() == T.AUTOSTART_WINDOWS_ONLY


def test_autostart_failure_is_shown_and_undone(dialog, monkeypatch):
    def refuse(on):
        raise OSError("access denied")

    monkeypatch.setattr(sd.autostart, "set_enabled", refuse)
    dialog.autostart.setEnabled(True)
    dialog.autostart.setChecked(False)
    dialog.autostart.click()
    assert not dialog.autostart.isChecked()
    assert "access denied" in dialog.autostart_note.text()


def test_voice_tab_without_the_optional_packages(store, host, qtbot, monkeypatch):
    monkeypatch.setattr(sd, "missing_voice_packages", lambda: ["sounddevice", "sherpa_onnx"])
    window = SettingsDialog(store, host)
    qtbot.addWidget(window)
    assert shown(window.voice_missing) and window.voice_missing.text() == T.VOICE_MISSING
    # UX-9: where the installer is (to find the folder), not a command to type.
    assert window.voice_command.text() == str(Path(__file__).resolve().parents[1] / "scripts" / "install.bat")
    assert shown(window.voice_command)
    assert not window.voice_enabled.isEnabled() and not window.voice_enabled.isChecked()
    assert not shown(window.voice_download) and not shown(window.voice_delete)


def test_texts_never_ask_the_user_to_type_a_command():
    """UX-9 / UX-10: the user has never opened a terminal, and the installer will not run while Hayate runs."""
    for name in (
        "VOICE_MISSING", "VOICE_CANNOT_LOAD_PACKAGE", "VOICE_UNAVAILABLE_NOTICE", "HINT_CLI", "HINT_VOICE_PACKAGES",
        "HINT_VOICE_PACKAGES_BROKEN", "HINT_VOICE_IMPORT_HUNG", "HINT_HOTKEYS_APP", "DETAIL_INPUT_SKIPPED_APP",
    ):
        text = getattr(T, name)
        for word in ("uv ", "コマンド", "ターミナル", "--", "PowerShell"):
            assert word not in text, (name, word)
    for name in ("VOICE_MISSING", "VOICE_CANNOT_LOAD_PACKAGE", "HINT_CLI", "HINT_VOICE_PACKAGES", "HINT_VOICE_PACKAGES_BROKEN"):
        text = getattr(T, name)
        assert "install.bat" in text and "ハヤテを終了してから" in text, name
    assert T.VOICE_INSTALL_COMMAND.endswith("install.bat") and Path(T.VOICE_INSTALL_COMMAND).is_file()


def test_the_privacy_statement_names_everything_that_goes_out():
    """PRIV-1: window names (minimised ones too), the clipboard and the conversation go to Claude as well."""
    text = T.ABOUT_PRIVACY
    assert "依頼の内容と画面の画像だけ" not in text  # the old statement, which was not true
    for part in (
        "Anthropic", "プラン", "依頼", "画面の画像", "保護されたアプリ", "黒く", "ウィンドウ", "最小化", "クリップボード",
        "会話", "音声", "送信しません", "GitHub",
    ):
        assert part in text, part
    assert "ほかに外部へ送るものはありません" in text


def test_the_privacy_statement_names_what_claude_code_adds_by_itself():
    """V-PRIV-CWD: Claude Code puts an environment block into every conversation: its working
    folder (under C:\\Users\\<name>, so the account name, often a real name), the OS, the shell and
    the date. Seen in the request Claude Code built with Hayate's own options, against a local fake API."""
    (line,) = [line for line in T.ABOUT_PRIVACY.splitlines() if "PCの基本情報" in line]
    for part in ("Windows の種類", "日付", "作業フォルダーの場所", "Windows のユーザー名"):
        assert part in line, part


def _users_clipboard_read_by_the_executor() -> tuple[bool, list[str]]:
    """The real executor reads text the user copied, while every question is declined:
    did the text reach Claude, and which questions were asked?"""
    from hayate.agent.executor import ActionExecutor, Timing
    from hayate.agent.observe import ScreenObserver
    from hayate.desktop.fake import FakeBackend
    from hayate.events import EventLog
    from hayate.safety.guard import RunGuard
    from hayate.safety.policy import Policy

    backend = FakeBackend(1000, 800)
    backend.set_clipboard_text("ユーザーがコピーした秘密のメモ")
    policy = Policy([])
    guard = RunGuard(backend, interval=0.005, escape_grace=0.05)
    asked: list[str] = []
    executor = ActionExecutor(
        backend, ScreenObserver(backend, policy, quality="max", own_pid=4242), policy, guard, EventLog(),
        confirm=lambda title, detail, source: asked.append(title) or False, timing=Timing.instant(),
    )
    guard.begin_task()
    executor.begin_task(1)
    executor.look()
    result = executor.run([{"action": "read_clipboard"}])
    return "秘密のメモ" in "\n".join(result.lines), asked


def test_the_privacy_statement_promises_a_clipboard_question_only_when_one_is_asked():
    """V-PRIV-CLIP: '先に確認します' must be what the executor does. Until it asks before reading
    what the user copied (the agent and safety teams' S15), the statement says less."""
    (line,) = [line for line in T.ABOUT_PRIVACY.splitlines() if "クリップボード" in line]
    assert "Claude が読むときだけ" in line
    if "確認" in line:  # a question is promised: the user's text must not go out unasked
        reached, asked = _users_clipboard_read_by_the_executor()
        assert asked and not reached, "the statement promises a question the executor does not ask"


def test_voice_tab_offers_download_progress_and_delete(store, host, qtbot, monkeypatch):
    voice = FakeVoice("needs_model")
    host.voice = voice
    window = SettingsDialog(store, host)
    qtbot.addWidget(window)
    assert not shown(window.voice_missing)
    assert window.voice_enabled.isChecked()
    assert [window.voice_device.itemText(i) for i in range(window.voice_device.count())] == ["既定のマイク", "USB マイク"]
    assert shown(window.voice_download) and not shown(window.voice_cancel) and not shown(window.voice_delete)
    # What the download costs: about 700 MB over the network, about 160 MB kept on disk.
    assert "700MB" in window.voice_state.text() and "160MB" in window.voice_state.text()
    assert window.voice_state.wordWrap()  # longer than its row in the fixed-size window

    window.voice_download.click()
    assert voice.calls == ["download_model"]
    voice.set_state("downloading")
    voice.progress.emit(0.42)
    assert shown(window.voice_cancel) and shown(window.voice_progress) and not shown(window.voice_download)
    assert window.voice_progress.value() == 42 and "42" in window.voice_state.text()
    # The connection failed and the download starts over after a pause: said in the tab, Cancel stays.
    from hayate.voice import models

    voice.progress.emit(0.0)
    voice.error.emit(models.MSG_RETRY)
    assert shown(window.voice_message) and window.voice_message.text() == models.MSG_RETRY
    assert shown(window.voice_cancel) and window.voice_progress.value() == 0
    window.voice_cancel.click()
    assert voice.calls[-1] == "cancel_download"

    voice.set_state("error")
    voice.error.emit("ダウンロードできませんでした。")
    assert window.voice_message.text() == "ダウンロードできませんでした。" and shown(window.voice_message)
    assert shown(window.voice_download)  # try again

    monkeypatch.setattr(sd, "_model_installed", lambda: True)
    voice.set_state("ready")
    assert shown(window.voice_delete) and not shown(window.voice_download)

    choose(window.voice_device, "USB マイク")
    assert host.applied[-1] == {"voice_device": "USB マイク"}
    window.voice_auto_send.click()
    assert host.applied[-1] == {"voice_auto_send": False}


def test_switching_voice_goes_through_the_host(dialog, host):
    assert dialog.voice_enabled.isChecked()  # the setting is on; the packages are there
    dialog.voice_enabled.click()
    assert host.applied == [{"voice_enabled": False}]
    host.voice = FakeVoice("ready")  # the host creates it when the setting goes on
    dialog.voice_enabled.click()
    assert host.applied[-1] == {"voice_enabled": True}
    assert dialog.voice_device.count() == 2  # the tab picked the new voice input up


def test_self_test_runs_once_and_shows_the_report(dialog, host):
    dialog.start_selftest()
    dialog.start_selftest()  # already running
    assert host.calls == ["run_selftest"]
    assert dialog.tabs.currentIndex() == sd.TAB_ABOUT
    assert not dialog.selftest_button.isEnabled() and dialog.selftest_button.text() == T.ABOUT_SELFTEST_RUNNING

    dialog.show_selftest_report("ハヤテ 動作チェック\n✓ OS: Windows")
    assert dialog.selftest_button.isEnabled() and dialog.selftest_button.text() == T.ABOUT_SELFTEST
    assert shown(dialog.report_view) and "✓ OS" in dialog.report_view.toPlainText()
    assert shown(dialog.copy_button)

    dialog.log_button.click()
    assert host.calls[-1] == "open_log"


def test_the_window_gets_out_of_the_way_when_work_starts(dialog, qtbot):
    dialog.open_at(None)
    assert dialog.isVisible()
    dialog.handle_event(TaskStarted(1, "メモ帳を開いて"))
    assert not dialog.isVisible()


def test_the_window_opens_beside_the_panel_and_on_screen(dialog, qapp):
    area = qapp.primaryScreen().availableGeometry()
    panel = QRect(area.right() - 100, area.bottom() - 120, 90, 100)
    dialog.open_at(panel)
    frame = dialog.frameGeometry()
    assert not frame.intersects(panel)
    assert area.contains(frame)
    dialog.hide()

    dialog.open_at(QRect(area.left(), area.top(), area.width(), 100), tab=sd.TAB_ABOUT)  # no room beside it
    assert area.contains(dialog.frameGeometry())
    assert dialog.tabs.currentIndex() == sd.TAB_ABOUT


def test_escape_closes_the_window(dialog, qtbot):
    dialog.open_at(None)
    qtbot.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.isVisible()


def test_missing_voice_packages_reports_names():
    assert set(sd.missing_voice_packages()) <= {"sounddevice", "numpy", "sherpa_onnx"}


# ===================================================================== logging
@pytest.fixture
def log_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HAYATE_HOME", str(tmp_path))
    monkeypatch.delenv("HAYATE_DEBUG", raising=False)
    yield tmp_path
    logsetup.close_logging()


def read_log(home) -> str:
    for handler in logging.getLogger().handlers:
        handler.flush()
    return (home / "logs" / "hayate.log").read_text(encoding="utf-8")


def test_logging_writes_to_a_file_in_the_app_folder(log_home):
    path = logsetup.setup_logging()
    assert path == log_home / "logs" / "hayate.log" == logsetup.log_path()
    logging.getLogger("hayate.test").info("started %d", 7)
    logging.getLogger("hayate.test").debug("not at this level")
    text = read_log(log_home)
    assert "started 7" in text and "hayate.test" in text
    assert "not at this level" not in text


def test_debug_logging_is_for_the_app_only(log_home, monkeypatch):
    monkeypatch.setenv("HAYATE_DEBUG", "1")
    logsetup.setup_logging()
    logging.getLogger("hayate.test").debug("own detail")
    logging.getLogger("some_library").debug("payload of a request")  # must never reach the file
    text = read_log(log_home)
    assert "own detail" in text
    assert "payload of a request" not in text


def test_stray_prints_cannot_crash_without_a_console(log_home, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)  # what pythonw / the GUI launcher gives
    monkeypatch.setattr(sys, "stderr", None)
    logsetup.setup_logging()
    assert sys.stdout is not None and sys.stderr is not None
    print("printed by a library")
    sys.stderr.write("warned by a library\n")
    sys.stdout.write("no newline yet")
    sys.stdout.flush()
    print("x" * 5000)
    text = read_log(log_home)
    assert "printed by a library" in text and "warned by a library" in text and "no newline yet" in text
    assert "x" * (logsetup.MAX_LINE + 1) not in text  # long output is cut
    logsetup.close_logging()
    assert sys.stdout is None and sys.stderr is None  # put back as found


def test_uncaught_exceptions_are_logged(log_home):
    hooks = (sys.excepthook, threading.excepthook)
    logsetup.setup_logging()
    try:
        raise ValueError("lost in the main thread")
    except ValueError:
        sys.excepthook(*sys.exc_info())

    def crash():
        raise RuntimeError("lost in a worker")

    worker = threading.Thread(target=crash, name="crashing-worker")
    worker.start()
    worker.join()
    text = read_log(log_home)
    assert "lost in the main thread" in text
    assert "lost in a worker" in text and "crashing-worker" in text
    logsetup.close_logging()
    assert (sys.excepthook, threading.excepthook) == hooks


def test_logging_can_be_set_up_again(log_home):
    root = logging.getLogger()
    before = (len(root.handlers), root.level)
    logsetup.setup_logging()
    during = len(root.handlers)
    logsetup.setup_logging()  # a second main() in the same process
    assert len(root.handlers) == during
    logging.getLogger("hayate.test").info("once")
    assert read_log(log_home).count("once") == 1
    logsetup.close_logging()
    assert (len(root.handlers), root.level) == before


_CRASHING_CHILD = """
import ctypes, logging, sys
sys.stdout = sys.stderr = None  # as under pythonw / the GUI launcher: no console to print a trace to
from hayate import logsetup
logsetup.setup_logging()
logging.getLogger("hayate.test").info("decoding speech now")
ctypes.string_at(0)  # a crash inside a native library (Qt, PortAudio, sherpa-onnx)
"""

_NEXT_START = """
from hayate import logsetup
logsetup.setup_logging()
logsetup.close_logging()
"""


def _run_child(code: str, home) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONFAULTHANDLER"}
    env["HAYATE_HOME"] = str(home)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return subprocess.run([sys.executable, "-c", code], env=env, cwd=root, capture_output=True, timeout=120)


def test_a_native_crash_leaves_a_trace_next_to_the_log(tmp_path):
    crashed = _run_child(_CRASHING_CHILD, tmp_path)
    assert crashed.returncode != 0
    logs = tmp_path / "logs"
    trace = (logs / logsetup.CRASH_NAME).read_text(encoding="utf-8", errors="replace")
    assert "Fatal Python error" in trace or "Windows fatal exception" in trace
    assert "<string>" in trace  # where it happened: the stack of the crashing thread
    assert trace.splitlines()[0].startswith("Hayate ")  # which run it was

    # The next start puts the trace into the log, which is what a user sends along with a report.
    restarted = _run_child(_NEXT_START, tmp_path)
    assert restarted.returncode == 0, restarted.stderr
    log_text = (logs / logsetup.LOG_NAME).read_text(encoding="utf-8", errors="replace")
    assert "previous run stopped with a crash" in log_text and "<string>" in log_text
    assert (logs / (logsetup.CRASH_NAME + ".1")).exists()
    fresh = (logs / logsetup.CRASH_NAME).read_text(encoding="utf-8")
    assert len(fresh.splitlines()) == 1  # only the new run's header: nothing crashed since

    again = _run_child(_NEXT_START, tmp_path)  # a clean run is not reported as a crash
    assert again.returncode == 0
    assert (logs / logsetup.LOG_NAME).read_text(encoding="utf-8", errors="replace").count("previous run stopped") == 1


def test_the_crash_trace_is_given_back_on_close(log_home):
    import faulthandler

    was_enabled = faulthandler.is_enabled()
    logsetup.setup_logging()
    assert faulthandler.is_enabled()
    logsetup.setup_logging()  # set up twice: still one crash file, opened once
    logsetup.close_logging()
    assert faulthandler.is_enabled() == was_enabled  # pytest's own crash reporting is back
    (log_home / "logs" / logsetup.CRASH_NAME).unlink()  # closed: Windows would refuse to delete an open file
