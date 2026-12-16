"""The whole app on a real desktop: the real panel and the real backend, with a scripted Claude.

What the owner asked for is checked where it can be seen: the panel never covers the screen,
shrinks to a slim bar while the PC is being operated, stays out of the pictures Claude gets,
steps aside for a click underneath it, and its Stop and "allow" buttons work with a real mouse
click without taking the keyboard away from the window being operated.

Like ``test_desktop_e2e.py`` these checks move the real pointer: ``HAYATE_DESKTOP_TESTS=1``.
On Linux Qt must be on the real display too (``QT_QPA_PLATFORM=xcb``).
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from hayate.agent.observe import _OWN_COLOR
from hayate.agent.session import AgentController
from hayate.app import SUMMON, HayateApp, Parts, _prepare_application
from hayate.config import SettingsStore
from hayate.desktop.base import Rect
from hayate.events import ConfirmRequested, EventLog, Phase, TaskFinished
from hayate.ui import coords, native, theme
from hayate.ui import shell_strings as T
from hayate.ui.bridge import _native_rect
from hayate.ui.panel import Panel
from hayate.ui.widgets import ConfirmCard
from support.cleanup import delete_app
from support.desk import Rig, Target, colour_close, note, shot, user_click, user_keys
from support.scripted import PLAN_AUTH, Hub, assistant, tool_use

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("HAYATE_DESKTOP_TESTS") != "1", reason="moves the real pointer; set HAYATE_DESKTOP_TESTS=1"),
]

LONG_ANSWER = "一覧を確認しました。" + "不要な行をまとめて消すために、右下の「すべて削除」を押します。" * 6


class AppRig(Rig):
    """The whole app with a scripted Claude. The test thread is the GUI thread and keeps it alive."""

    def __init__(self, tmp_path, target: Target, *, elevated: bool = False, always_elevated: bool = False, **settings):  # replaces Rig.__init__
        self.target = target
        self.confirms: list[ConfirmRequested] = []
        self.outs: list[str] = []
        self.images: list = []
        self.reached: set[str] = set()
        self._gates: dict[str, threading.Event] = {}
        self._closed = False
        self.store = SettingsStore(tmp_path / "settings.json")
        self.store.update(first_run_done=True, voice_enabled=False, **settings)
        self.log = EventLog()
        self.hub = Hub()

        def controller(store, emit, **wiring):
            def both(event):
                self.log(event)
                emit(event)

            made = AgentController(
                store, both, client_factory=self.hub.factory, auth_check=lambda: PLAN_AUTH, work_dir=tmp_path / "work", **wiring,
            )
            self.hub.controller = made
            return made

        # (the app builds the controller.) The CI runners run the tests with raised rights (UAC off):
        # the warning about that would wait in every panel here, so whether it shows, and which one,
        # is the test's choice. The sign-in start is never pointed at the test's interpreter (a
        # developer's own stays).
        parts = Parts(
            controller=controller, elevated=lambda backend: elevated, always_elevated=lambda: always_elevated,
            autostart=lambda: False,
        )
        self.shell = HayateApp(QApplication.instance(), self.store, parts=parts)
        self.controller = self.shell.controller
        self.panel: Panel = self.shell.panel
        self.shell.start()
        self.wait(lambda: self.controller.phase == Phase.IDLE, timeout=40, what="the app to be ready")
        self.settle(0.4)

    # ---- keeping the GUI thread alive while waiting
    def wait(self, condition, timeout=10.0, what="condition"):
        deadline = time.monotonic() + timeout
        while True:
            QApplication.processEvents()
            value = condition()
            if value:
                return value
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.01)

    def settle(self, seconds: float = 0.25) -> None:
        QTest.qWait(int(seconds * 1000))

    def state(self, condition, what="the practice window to change", timeout=8.0) -> dict:
        """Like ``Target.wait``, without starving the GUI thread."""
        found: list[dict] = []

        def check():
            state = self.target.state()
            if condition(state):
                found.append(state)
            return bool(found)

        try:
            self.wait(check, timeout=timeout, what=what)
        except AssertionError:
            shown = {k: v for k, v in self.target.state().items() if k != "geometry"}
            raise AssertionError(f"timed out waiting for {what}; state: {str(shown)[:1200]}") from None
        return found[0]

    # ---- the script side
    async def gate(self, name: str) -> None:
        """Called by a script: stop here until the test has looked."""
        event = self._gates.setdefault(name, threading.Event())
        self.reached.add(name)
        while not event.is_set():
            await asyncio.sleep(0.02)

    def at_gate(self, name: str, timeout: float = 40.0) -> None:
        self.wait(lambda: name in self.reached, timeout=timeout, what=f"the script to reach '{name}'")
        self.settle()

    def release(self, name: str) -> None:
        self._gates.setdefault(name, threading.Event()).set()

    def tasks(self) -> int:
        return len(self.log.of(TaskFinished))

    def submit(self, script, text: str = "練習帳を操作して") -> int:
        count = self.tasks()
        self.hub.scripts.append(script)
        self.controller.submit(text)
        return count

    def finished(self, count: int, timeout: float = 60.0) -> TaskFinished:
        self.wait(lambda: self.tasks() > count, timeout=timeout, what="the request to finish")
        self.settle()
        return self.log.of(TaskFinished)[count]

    def run(self, *batches, request="練習帳を操作して", timeout=90.0) -> TaskFinished:
        async def script(client):
            yield tool_use()
            for batch in batches:
                await self.do(batch)
            yield assistant("終わりました")

        return self.finished(self.submit(script, request), timeout)

    # ---- where things are, in physical pixels
    def panel_rect(self) -> Rect:
        rect = _native_rect(self.panel)
        assert rect is not None
        return rect

    def box(self) -> coords.ScreenBox:
        return coords.box_for_native(coords.screen_boxes(), *self.panel_rect().center)

    def limits(self) -> tuple[int, int]:
        """The largest width and height the panel may ever have on its screen."""
        box = self.box()
        width, height = Panel.size_limits(box)
        return (round(width * box.dpr), round(height * box.dpr))

    def share(self) -> float:
        """How much of its screen the panel covers."""
        return self.panel_rect().area / self.box().native.area

    def point_of(self, widget, pos: QPoint | None = None) -> tuple[int, int]:
        """Physical screen point of a spot in a widget of the panel (its middle by default)."""
        spot = widget.mapToGlobal(pos if pos is not None else widget.rect().center())
        return coords.logical_to_native(spot.x(), spot.y())

    def click(self, name, action="left_click", dx=0.5, dy=0.5, **extra) -> dict:
        return super().click(name, action, dx, dy, **extra)

    def hand_click(self, point: tuple[int, int]) -> None:
        user_click(*point, pause=lambda seconds: QTest.qWait(int(seconds * 1000)))
        self.settle(0.15)

    def within_limits(self) -> None:
        rect, screen, (max_width, max_height) = self.panel_rect(), self.box().native, self.limits()
        assert rect.width <= max_width + 1 and rect.height <= max_height + 1, (rect, (max_width, max_height))
        assert screen.left <= rect.left and rect.right <= screen.right, (rect, screen)
        assert screen.top <= rect.top and rect.bottom <= screen.bottom, (rect, screen)

    def describe(self, when: str) -> None:
        rect, box = self.panel_rect(), self.box()
        note(f"panel {when}: {round(rect.width / box.dpr)}x{round(rect.height / box.dpr)} logical px "
             f"({rect.width}x{rect.height} physical at {box.dpr:g}x) = {self.share():.1%} of the screen, view={self.panel._view}")

    def user_view(self, name: str, whole_screen: bool = False) -> None:
        """A picture as the user sees it, the app's own windows included: the panel and what is around it, or the whole screen.

        On Windows the app hides its windows from every screen capture; that is lifted for
        the moment of the picture. Only call this while the agent is not looking.
        """
        handles = []
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32")
            for widget in QApplication.topLevelWidgets():
                if widget.isVisible() and user32.SetWindowDisplayAffinity(wintypes.HWND(int(widget.winId())), 0):
                    handles.append(int(widget.winId()))
            self.settle(0.3)
        around = self.panel_rect().inflated(round(28 * self.box().dpr))
        shot(name, None if whole_screen else (around.left, around.top, around.width, around.height))
        for handle in handles:
            native.exclude_from_capture(handle)
        if handles:
            self.settle(0.15)

    def close(self):
        self._closed = True
        for name in list(self._gates):
            self.release(name)
        delete_app(self.shell)  # (TQ-05) the app, its windows and its tray menu go with the test
        QApplication.processEvents()


@pytest.fixture
def target(tmp_path):
    t = Target(tmp_path)
    yield t
    t.close()


@pytest.fixture
def make_app(qapp, tmp_path, target, monkeypatch):
    if QGuiApplication.platformName() == "offscreen":
        pytest.skip("Qt has no real display here (run with QT_QPA_PLATFORM=xcb)")
    monkeypatch.setenv("HAYATE_HOME", str(tmp_path / "home"))
    _prepare_application()  # what main() does before it builds the app: style, fonts and colours
    made: list[AppRig] = []

    def make(**settings) -> AppRig:
        made.append(AppRig(tmp_path, target, **settings))  # elevated=True: as if started 「管理者として実行」
        return made[-1]

    yield make
    for rig in made:
        rig.close()


# ---- at rest ------------------------------------------------------------------------------
def test_at_rest_the_panel_is_a_small_window_in_a_corner_and_leaves_the_keyboard_alone(make_app, target):
    rig = make_app()
    assert rig.panel.isVisible() and rig.panel._view == "full"
    rig.within_limits()
    rig.describe("at rest")
    assert rig.share() < 0.12, "an empty panel has no reason to be big"
    rect, box = rig.panel_rect(), rig.box()
    available = coords.rect_to_native(box, *box.available)
    assert available.right - rect.right <= 40 * box.dpr and available.bottom - rect.bottom <= 40 * box.dpr, "bottom right by default"
    assert rect.bottom <= available.bottom + 1, "the panel must not sit on the task bar"
    state = rig.state(lambda s: True)
    assert state["active"], "starting the app took the keyboard away from the window in front"
    # Not elevated (the rig's choice): nothing about raised rights. (A billing variable in this
    # machine's environment may have its own notice.)
    texts = [text for _level, text in rig.panel._notice.messages()]
    assert T.ELEVATED_NOTICE not in texts and T.ELEVATED_ALWAYS_NOTICE not in texts
    rig.user_view("at rest")


@pytest.mark.parametrize("always", [False, True], ids=["started-as-administrator", "uac-off"])
def test_a_start_with_raised_rights_is_warned_in_the_panel(make_app, target, always):
    """wi-10: started 「管理者として実行」, the panel says so and how to start Hayate normally;
    with UAC off (every program elevated), that UAC decides it."""
    rig = make_app(elevated=True, always_elevated=always)
    notice = T.ELEVATED_ALWAYS_NOTICE if always else T.ELEVATED_NOTICE
    rig.wait(lambda: ("warn", notice) in rig.panel._notice.messages(), what="the warning about raised rights")
    rig.settle(0.3)
    assert rig.panel.isVisible() and rig.panel._notice.isVisible()
    rig.within_limits()
    assert rig.state(lambda s: True)["active"], "the warning took the keyboard away from the window in front"
    rig.user_view("started with raised rights" + (" (UAC off)" if always else ""))


# ---- a request, from the user's hand to the result ------------------------------------------
def test_a_request_typed_into_the_panel_runs_in_the_window_the_user_was_in(make_app, target):
    x, y, w, h = target.rect("window")
    # keep the panel off the practice window so that the user's own clicks below are unobstructed
    rig = make_app(panel_anchor="tl", panel_pos=[x + w + 8, y])
    rig.hand_click(target.center("memo"))  # the user is working in the memo field ...
    rig.state(lambda s: s["active"] and s["focus"] == "memo", what="the memo field to have the keyboard")
    rig.hand_click(rig.point_of(rig.panel._edit))  # ... and turns to the panel
    rig.wait(lambda: rig.panel.isActiveWindow() and QApplication.focusWidget() is rig.panel._edit,
             what="the request field to take the keyboard after a click")

    async def script(client):
        yield tool_use()
        await rig.do([{"action": "type", "text": "hayate was here"}])
        await rig.gate("typed")
        yield assistant("メモ欄に入力しました。")

    count = rig.tasks()
    rig.hub.scripts.append(script)
    QTest.keyClicks(rig.panel._edit, "write a note")
    QTest.keyClick(rig.panel._edit, Qt.Key.Key_Return)
    rig.at_gate("typed")

    # while it works: a slim bar and nothing else
    assert rig.panel._view == "bar"
    bar, box = rig.panel_rect(), rig.box()
    assert abs(bar.width - theme.BAR_WIDTH * box.dpr) <= 2 and abs(bar.height - theme.BAR_HEIGHT * box.dpr) <= 2, bar
    assert rig.share() < 0.03
    rig.describe("while working")
    # the keys went to the window the user had been in, and that window still has the keyboard
    state = rig.state(lambda s: s["memo"] == "hayate was here", what="the text to arrive in the memo field")
    assert state["active"] and state["focus"] == "memo"
    assert not rig.panel.isActiveWindow()
    rig.user_view("while working", whole_screen=True)

    rig.release("typed")
    done = rig.finished(count)
    assert done.outcome == "done", rig.outs
    assert "write a note" in rig.hub.sent_texts[-1]
    # afterwards the answer is shown, still within the limits and without grabbing the keyboard
    assert rig.panel._view == "full"
    rig.within_limits()
    rig.describe("with the result")
    assert rig.state(lambda s: True)["active"], "showing the result took the keyboard away"
    rig.user_view("with the result")


# ---- what Claude sees -------------------------------------------------------------------------
def test_the_panel_is_not_in_the_pictures_claude_gets(make_app, target):
    rig = make_app()

    async def script(client):
        yield tool_use()
        await rig.do(lambda: [rig.click("name")])
        await rig.gate("working")
        await rig.do([{"action": "screenshot"}])
        await rig.gate("seen")
        yield assistant("見ました")

    count = rig.submit(script)
    rig.at_gate("working")
    assert rig.panel._view == "bar"
    stop = rig.panel._bar.stop
    spot = QPoint(stop.width() - 7, stop.height() // 2)  # in the button's red, right of its label
    colour = stop.grab().toImage().pixelColor(spot)
    red = (colour.red(), colour.green(), colour.blue())
    assert red[0] > 150 and red[0] - max(red[1], red[2]) > 60, f"expected the Stop button's red, got {red}"
    point = rig.point_of(stop, spot)
    assert rig.panel_rect().contains(*point)
    rig.release("working")
    rig.at_gate("seen")

    image = rig.images[-1]
    seen = image.getpixel(tuple(rig.executor.last_observation.viewport.to_image(*point)))
    excluded = capture_exclusion(rig)
    note(f"panel in Claude's picture: capture exclusion {'on' if excluded else 'off'}; at the Stop button Claude sees {seen} (the button is {red})")
    assert not colour_close(seen, red, 60), "the Stop button is in the picture Claude got"
    if not excluded:
        assert colour_close(seen, _OWN_COLOR, 12), "without capture exclusion the panel's place must be painted out"
    rig.release("seen")
    assert rig.finished(count).outcome == "done", rig.outs
    if excluded:
        # Claude saw what is behind the panel: the same spot looks the same with the panel gone
        rig.panel.hide()
        rig.settle(0.3)
        behind = rig.on_desktop(rig.backend.capture, Rect(point[0] - 1, point[1] - 1, 3, 3)).convert("RGB").getpixel((1, 1))
        assert colour_close(seen, behind, 40), (seen, behind)


def capture_exclusion(rig: AppRig) -> bool:
    """Is the panel kept out of Claude's pictures? Where Windows can do that, it must be (TQ-03).

    Otherwise a regression would only send these checks down their other branch, which
    passes too: the panel painted out of the pictures, a click under it refused.
    """
    excluded = rig.shell.ui_bridge.capture_excluded
    if sys.platform == "win32" and native.windows_build() >= native.MIN_BUILD_CAPTURE_EXCLUSION:
        assert excluded is True, f"Windows {native.windows_build()} can keep the panel out of screenshots, but it is not kept out"
    return excluded


# ---- getting out of the way -------------------------------------------------------------------
def test_a_click_underneath_the_panel(make_app, target):
    """Where Windows keeps the panel out of screenshots Claude sees through it, so the panel steps
    aside for the click. Elsewhere its place is blanked out in the picture, and a click there is
    refused rather than made blind."""
    x, y, w, h = target.rect("save")
    rig = make_app(panel_anchor="tl", panel_pos=[x - 30, y - 8])  # the panel sits on the 保存 button
    aim = target.center("save")
    assert rig.panel_rect().contains(*aim), "the test needs the panel to cover the button"
    saved = target.state()["saved"]

    async def script(client):
        yield tool_use()
        await rig.do(lambda: [rig.click("save")])
        await rig.gate("clicked")
        yield assistant("保存しました")

    count = rig.submit(script)
    rig.at_gate("clicked")
    if capture_exclusion(rig):
        assert not rig.panel_rect().contains(*aim), ("the panel was still on the spot", rig.outs)
        assert rig.state(lambda s: s["saved"] == saved + 1, what="the 保存 button to be pressed")
    else:
        assert "NOT DONE" in rig.outs[-1] and "own panel" in rig.outs[-1], rig.outs
        assert target.state()["saved"] == saved
    rig.within_limits()
    rig.release("clicked")
    assert rig.finished(count).outcome == "done", rig.outs


# ---- asking first -------------------------------------------------------------------------------
def test_a_risky_step_waits_for_a_real_click_on_allow(make_app, target):
    rig = make_app()
    element = rig.on_desktop(rig.backend.element_at, *target.center("delete"))
    named = element is not None and "削除" in element.name  # then the safety net asks on its own
    if sys.platform == "win32":
        assert named, f"UI Automation did not name the button: {element}"

    async def script(client):
        yield assistant(LONG_ANSWER)
        yield tool_use()
        await rig.do(lambda: [rig.click("delete")], confirm=None if named else "一覧をすべて削除します")
        yield assistant("確認の画面が出ました。")

    count = rig.submit(script)
    card = rig.wait(lambda: rig.panel._card if isinstance(rig.panel._card, ConfirmCard) else None, timeout=40,
                    what="the confirmation card")
    rig.settle(0.4)
    assert rig.panel._view == "full", "the question must be readable, not hidden in the bar"
    rig.within_limits()
    rig.describe("asking for confirmation")
    state = rig.state(lambda s: True)
    assert not state["dialog"], "the risky button was pressed before the user answered"
    assert state["active"], "asking took the keyboard away from the window being operated"
    rig.user_view("asking for confirmation")

    rig.hand_click(rig.point_of(card.approve))
    rig.state(lambda s: s["dialog"], what="the button to be pressed once the user allowed it", timeout=20)
    done = rig.finished(count)
    assert done.outcome == "done", rig.outs
    assert [c.source for c in rig.log.of(ConfirmRequested)] == ["policy" if named else "model"]
    assert rig.state(lambda s: True)["active"], "answering took the keyboard away"
    rig.within_limits()


# ---- stopping ---------------------------------------------------------------------------------
def test_stop_is_one_real_click_and_does_not_take_the_keyboard(make_app, target):
    rig = make_app()

    async def script(client):
        yield tool_use()
        await rig.do(lambda: [rig.click("name"), {"action": "type", "text": "abc"}])
        await client.wait_interrupt()  # Claude keeps thinking until it is stopped

    count = rig.submit(script)
    rig.state(lambda s: s["name"] == "abc", what="the first step to arrive", timeout=40)
    rig.settle(0.5)
    assert rig.panel._view == "bar" and rig.tasks() == count
    rig.hand_click(rig.point_of(rig.panel._bar.stop))
    done = rig.finished(count, timeout=20)
    assert done.outcome == "stopped", (done, rig.outs)
    assert rig.hub.clients[-1].interrupts >= 1, "Claude was never told to stop"
    state = rig.state(lambda s: True)
    assert state["active"] and state["focus"] == "name", "the click on Stop took the keyboard away"
    assert state["name"] == "abc"
    rig.within_limits()


# ---- calling it ---------------------------------------------------------------------------------
@pytest.mark.skipif(sys.platform != "win32", reason="global hot keys exist on Windows only")
def test_the_hot_key_brings_the_panel_with_the_keyboard_in_the_request_field(make_app, target):
    rig = make_app()
    if rig.shell.hotkeys.registered(SUMMON) is None:
        pytest.skip("the hot key is taken on this machine")
    assert not rig.panel.isActiveWindow()
    user_keys(0x11, 0x12, 0x20, pause=lambda seconds: QTest.qWait(int(seconds * 1000)))  # Ctrl + Alt + Space
    rig.wait(lambda: rig.panel.isActiveWindow() and QApplication.focusWidget() is rig.panel._edit, timeout=6,
             what="the hot key to bring the panel with the keyboard in the request field")
    rig.within_limits()


@pytest.mark.skipif(sys.platform != "win32", reason="global hot keys exist on Windows only")
def test_a_tap_hides_the_panel_in_front_and_a_long_press_without_voice_input_brings_it(make_app, target):
    """wi-11 on a real keyboard. Voice input is off in these checks: holding the key only shows the panel."""
    rig = make_app()
    if rig.shell.hotkeys.registered(SUMMON) is None:
        pytest.skip("the hot key is taken on this machine")

    def pause(seconds):
        QTest.qWait(int(seconds * 1000))

    user_keys(0x11, 0x12, 0x20, pause=pause)
    rig.wait(lambda: rig.panel.in_front, timeout=6, what="a tap to bring the panel forward")
    user_keys(0x11, 0x12, 0x20, pause=pause)  # tapped again while the panel is in front
    rig.wait(lambda: not rig.panel.isVisible(), timeout=6, what="a tap to hide the panel in front")
    user_keys(0x11, 0x12, 0x20, pause=pause, hold=0.8)  # twice as long as a long press
    rig.wait(lambda: rig.panel.in_front, timeout=6, what="a long press to bring the panel")
    rig.settle(0.5)
    assert rig.panel.isVisible() and QApplication.focusWidget() is rig.panel._edit
    # A tap is told by Space: Ctrl+Alt let go of 0.6 s after it still make it a tap (APP-1).
    user_keys(0x11, 0x12, 0x20, pause=pause, late=0.6)
    rig.wait(lambda: not rig.panel.isVisible(), timeout=6, what="a tap with Ctrl+Alt let go of late to hide the panel")
