"""The bridges between the agent's threads and the GUI thread (hayate/ui/bridge.py)."""

from __future__ import annotations

import threading
import time

import pytest
from PIL import Image
from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from hayate.desktop.base import Rect
from hayate.ui import bridge as bridge_module
from hayate.ui import native
from hayate.ui.bridge import (
    MARKER,
    EventBridge,
    ExclusionProbe,
    GuiCalls,
    OwnWindows,
    QtUiBridge,
    black_fraction,
    marker_fraction,
    probe_verdict,
)
from hayate.ui.effects import PointerEffects, ScreenBorder
from hayate.ui.panel import Panel
from support.standins import assert_stands_in_for


class Background:
    """Runs ``fn`` on another thread and keeps what it returned."""

    def __init__(self, fn):
        self.result = None
        self.error: BaseException | None = None
        self.seconds = 0.0
        self.done = threading.Event()
        self._fn = fn
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        started = time.monotonic()
        try:
            self.result = self._fn()
        except BaseException as e:  # reported by the test
            self.error = e
        finally:
            self.seconds = time.monotonic() - started
            self.done.set()

    def finish(self, qtbot, timeout: int = 5000):
        """Serve the GUI event loop until the thread is done."""
        qtbot.waitUntil(self.done.is_set, timeout=timeout)
        self._thread.join(1.0)
        assert self.error is None, self.error
        return self.result

    def join(self, timeout: float = 5.0):
        """Wait without serving the event loop (the GUI thread is 'busy')."""
        self._thread.join(timeout)
        assert self.done.is_set(), "the background call did not return"
        assert self.error is None, self.error
        return self.result


FRAMELESS = Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint  # geometry == what was asked for


def geometry_rect(widget: QWidget) -> Rect:
    g = widget.geometry()
    return Rect(g.x(), g.y(), g.width(), g.height())


@pytest.fixture
def own(qapp):
    tracker = OwnWindows(rect_of=geometry_rect)
    tracker.install(qapp)
    yield tracker
    tracker.uninstall()


def window(qtbot, x: int, y: int, w: int, h: int, flags=FRAMELESS) -> QWidget:
    widget = QWidget(None, flags)
    qtbot.addWidget(widget)
    widget.setGeometry(x, y, w, h)
    return widget


# ====================================================================== GuiCalls
def test_gui_call_runs_inline_on_the_gui_thread(qapp):
    calls = GuiCalls()
    seen = []
    assert calls.call(lambda: seen.append(threading.get_ident()) or 42) == 42
    assert seen == [threading.get_ident()]


def test_gui_call_from_a_worker_runs_on_the_gui_thread(qapp, qtbot):
    calls = GuiCalls()
    gui_thread = threading.get_ident()
    seen = []

    def on_gui():
        seen.append(threading.get_ident())
        return "done"

    job = Background(lambda: calls.call(on_gui, timeout=5.0))
    assert job.finish(qtbot) == "done"
    assert seen == [gui_thread]


def test_gui_call_times_out_and_is_never_run_late(qapp, qtbot):
    calls = GuiCalls()
    ran = []
    job = Background(lambda: calls.call(lambda: ran.append(1) or "late", timeout=0.05, default="gave up"))
    assert job.join() == "gave up"  # the GUI thread never served its queue
    assert job.seconds < 1.0
    qtbot.wait(50)  # now it does: the abandoned job must not run
    assert ran == []


def test_gui_call_returns_the_default_when_the_function_raises(qapp, qtbot, caplog):
    calls = GuiCalls()

    def broken():
        raise RuntimeError("boom")

    assert calls.call(broken, default="fallback") == "fallback"
    job = Background(lambda: calls.call(broken, timeout=5.0, default="fallback"))
    assert job.finish(qtbot) == "fallback"
    assert "call into the GUI thread failed" in caplog.text


def test_gui_call_after_close_returns_the_default(qapp, qtbot):
    calls = GuiCalls()
    calls.close()
    ran = []
    assert calls.call(lambda: ran.append(1), default="closed") == "closed"
    job = Background(lambda: calls.call(lambda: ran.append(1), timeout=5.0, default="closed"))
    assert job.join() == "closed"
    assert job.seconds < 1.0
    assert ran == []


def test_close_wakes_a_waiting_caller(qapp, qtbot):
    """At shutdown the GUI thread waits for the agent: a pending call must return at once."""
    calls = GuiCalls()
    ran = []
    job = Background(lambda: calls.call(lambda: ran.append(1), timeout=10.0, default="closed"))
    time.sleep(0.05)  # let the worker start waiting (the GUI thread does not serve it)
    calls.close()
    assert job.join(2.0) == "closed"
    assert job.seconds < 2.0
    qtbot.wait(20)
    assert ran == []


# =================================================================== EventBridge
def test_event_bridge_delivers_on_the_gui_thread(qapp, qtbot):
    bridge = EventBridge()
    gui_thread = threading.get_ident()
    seen = []
    bridge.event.connect(lambda event: seen.append((event, threading.get_ident())))

    bridge("from the gui thread")
    Background(lambda: [bridge(n) for n in range(3)]).finish(qtbot)
    qtbot.waitUntil(lambda: len(seen) == 4)
    assert [event for event, _ in seen] == ["from the gui thread", 0, 1, 2]
    assert {thread for _, thread in seen} == {gui_thread}


def test_event_bridge_drops_events_after_close(qapp, qtbot):
    bridge = EventBridge()
    seen = []
    bridge.event.connect(seen.append)
    Background(lambda: bridge("queued before close")).join()
    bridge.close()
    bridge("after close")
    qtbot.wait(30)
    assert seen == []


# ==================================================================== OwnWindows
def test_own_windows_follow_show_move_resize_and_hide(own, qtbot):
    widget = window(qtbot, 100, 120, 200, 80)
    assert Rect(100, 120, 200, 80) not in own.own_rects()

    widget.show()
    qtbot.waitUntil(lambda: Rect(100, 120, 200, 80) in own.own_rects())

    widget.move(300, 40)
    qtbot.waitUntil(lambda: Rect(300, 40, 200, 80) in own.own_rects())
    assert Rect(100, 120, 200, 80) not in own.own_rects()

    widget.resize(120, 60)
    qtbot.waitUntil(lambda: Rect(300, 40, 120, 60) in own.own_rects())

    widget.hide()
    qtbot.waitUntil(lambda: Rect(300, 40, 120, 60) not in own.own_rects())


def test_own_rects_can_be_read_from_another_thread(own, qtbot):
    widget = window(qtbot, 10, 20, 50, 60)
    widget.show()
    qtbot.waitUntil(lambda: Rect(10, 20, 50, 60) in own.own_rects())
    rects = Background(own.own_rects).join()
    assert Rect(10, 20, 50, 60) in rects
    rects.clear()  # a copy: the caller cannot damage the snapshot
    assert Rect(10, 20, 50, 60) in own.own_rects()


def test_own_windows_ignore_child_widgets_and_click_through_windows(own, qtbot):
    parent = window(qtbot, 400, 400, 100, 100)
    child = QLabel("x", parent)
    child.setGeometry(10, 10, 30, 30)
    effect = window(
        qtbot, 600, 10, 40, 40,
        Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowTransparentForInput,
    )
    parent.show()
    effect.show()
    qtbot.waitUntil(lambda: Rect(400, 400, 100, 100) in own.own_rects())
    rects = own.own_rects()
    assert not any(r.width == 30 and r.height == 30 for r in rects)
    assert Rect(600, 10, 40, 40) not in rects  # cannot be in the way of a click


def test_covering_finds_the_windows_under_a_point(own, qtbot):
    first, second = window(qtbot, 0, 0, 100, 100), window(qtbot, 500, 500, 100, 100)
    first.show()
    second.show()
    qtbot.waitUntil(lambda: len([w for w in (first, second) if w in own.covering([(50, 50), (550, 550)])]) == 2)
    assert first in own.covering([(50, 50)])
    assert second not in own.covering([(50, 50)])
    assert first not in own.covering([(300, 300)]) and second not in own.covering([(300, 300)])


def test_own_windows_default_measure_uses_the_panel_coordinates(qapp, qtbot):
    pytest.importorskip("hayate.ui.coords")
    if native.is_windows():
        pytest.skip("on Windows the rectangle comes from the window manager")
    tracker = OwnWindows()
    tracker.install(qapp)
    try:
        widget = window(qtbot, 30, 40, 50, 60)
        widget.show()
        dpr = widget.devicePixelRatioF()
        qtbot.waitUntil(lambda: any(r.left == 30 and r.top == 40 for r in tracker.own_rects()))
        rect = next(r for r in tracker.own_rects() if r.left == 30 and r.top == 40)
        assert (rect.width, rect.height) == (round(50 * dpr), round(60 * dpr))
    finally:
        tracker.uninstall()


def test_a_measuring_error_does_not_break_tracking(qapp, qtbot, caplog):
    def broken(widget):
        raise RuntimeError("no geometry")

    tracker = OwnWindows(rect_of=broken)
    tracker.install(qapp)
    try:
        widget = window(qtbot, 0, 0, 10, 10)
        widget.show()
        qtbot.wait(20)
        assert tracker.own_rects() == []
        assert caplog.text.count("could not measure a window") == 1  # logged once, not per event
    finally:
        tracker.uninstall()


def test_windows_get_excluded_from_capture_when_shown(qapp, qtbot, monkeypatch):
    excluded, rounded = [], []
    monkeypatch.setattr(native, "is_windows", lambda: True)
    monkeypatch.setattr(native, "exclude_from_capture", lambda hwnd: excluded.append(hwnd) or True)
    monkeypatch.setattr(native, "round_corners", rounded.append)
    monkeypatch.setattr(native, "window_rect", lambda hwnd: None)
    tracker = OwnWindows(rect_of=geometry_rect)
    tracker.install(qapp)
    try:
        normal = window(qtbot, 0, 0, 50, 50, Qt.WindowType.Window)
        panel = window(qtbot, 100, 0, 50, 50, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        effect = window(
            qtbot, 200, 0, 50, 50,
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowTransparentForInput,
        )
        for widget in (normal, panel, effect):
            widget.show()
        handles = [int(widget.winId()) for widget in (normal, panel, effect)]
        assert set(handles) <= set(excluded)  # every top-level window, effects included
        assert int(panel.winId()) in rounded
        assert int(normal.winId()) not in rounded and int(effect.winId()) not in rounded
        assert tracker.excluded_ok
    finally:
        tracker.uninstall()


def test_a_refused_exclusion_is_remembered_and_reported_once(qapp, qtbot, monkeypatch):
    monkeypatch.setattr(native, "is_windows", lambda: True)
    monkeypatch.setattr(native, "exclude_from_capture", lambda hwnd: False)
    monkeypatch.setattr(native, "round_corners", lambda hwnd: None)
    tracker = OwnWindows(rect_of=geometry_rect)
    failures = []
    tracker.exclusion_failed.connect(lambda: failures.append(1))
    tracker.install(qapp)
    try:
        assert tracker.excluded_ok
        for x in (0, 100):
            window(qtbot, x, 0, 50, 50).show()
        assert not tracker.excluded_ok
        assert failures == [1]
    finally:
        tracker.uninstall()


# ==================================================================== QtUiBridge
class FakePanel(QWidget):
    """A top-level window that records ``avoid`` calls and can 'move away'."""

    def __init__(self, moves: bool = False):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.moves = moves
        self.avoided: list[tuple[list[tuple[int, int]], int]] = []

    def avoid(self, points):
        self.avoided.append((list(points), threading.get_ident()))
        if self.moves:
            self.move(self.x() + 400, self.y())
        return self.moves


class FakeEffects:
    def __init__(self, visible: bool = True):
        self.visible = visible
        self.hidden = 0

    def hide_now(self) -> bool:
        self.hidden += 1
        was, self.visible = self.visible, False
        return was


def test_the_stand_ins_are_shaped_like_the_real_parts():
    """TQ-01: the bridge is tested with what the real panel and effects offer, under the same names."""
    assert_stands_in_for(FakePanel, Panel, base=QWidget)
    for effects in (PointerEffects, ScreenBorder):
        assert_stands_in_for(FakeEffects, effects)


@pytest.fixture
def frames(monkeypatch):
    """Count the frame waits instead of sleeping."""
    waited = []
    monkeypatch.setattr(bridge_module, "wait_frame", lambda: waited.append(1))
    return waited


def test_clear_points_asks_the_panel_on_the_gui_thread(own, qtbot, frames):
    panel = FakePanel(moves=True)
    qtbot.addWidget(panel)
    ui = QtUiBridge(GuiCalls(), panel, FakeEffects(), own)
    job = Background(lambda: ui.clear_points([(10.0, 20.0), (30, 40)]))
    job.finish(qtbot)
    assert panel.avoided == [([(10, 20), (30, 40)], threading.get_ident())]
    assert frames == [1]  # something moved: wait for the screen to catch up


def test_clear_points_does_not_wait_when_nothing_was_in_the_way(own, qtbot, frames):
    panel = FakePanel(moves=False)
    qtbot.addWidget(panel)
    ui = QtUiBridge(GuiCalls(), panel, FakeEffects(), own)
    ui.clear_points([(10, 20)])
    assert len(panel.avoided) == 1
    assert frames == []
    ui.clear_points([])
    assert len(panel.avoided) == 1  # nothing to clear, nothing asked


def test_clear_points_hides_other_own_windows_but_not_the_panel(own, qtbot, frames):
    panel = FakePanel(moves=False)  # stays where it is (say it had no room to move)
    qtbot.addWidget(panel)
    panel.setGeometry(0, 0, 100, 100)
    settings = window(qtbot, 50, 50, 200, 200)
    elsewhere = window(qtbot, 800, 500, 100, 100)
    for widget in (panel, settings, elsewhere):
        widget.show()
    qtbot.waitUntil(lambda: len(own.covering([(60, 60)])) == 2)

    QtUiBridge(GuiCalls(), panel, FakeEffects(), own).clear_points([(60, 60)])
    assert not settings.isVisible()  # it covered the point
    assert panel.isVisible()  # moving is the panel's own business
    assert elsewhere.isVisible()
    assert frames == [1]


def test_clear_points_gives_up_quickly_when_the_gui_is_busy(own, qtbot, frames):
    panel = FakePanel(moves=True)
    qtbot.addWidget(panel)
    ui = QtUiBridge(GuiCalls(), panel, FakeEffects(), own)
    job = Background(lambda: ui.clear_points([(1, 2)]))
    job.join(2.0)  # the GUI thread serves nothing meanwhile
    assert job.seconds < 0.8
    qtbot.wait(30)
    assert panel.avoided == []  # and the abandoned request is not carried out later


def test_before_capture_hides_effects_only_without_capture_exclusion(own, qtbot, frames):
    panel = FakePanel()
    qtbot.addWidget(panel)
    effects = FakeEffects(visible=True)
    ui = QtUiBridge(GuiCalls(), panel, effects, own, capture_excluded=True)
    ui.before_capture()
    assert effects.hidden == 0 and frames == []  # they cannot be in the screenshot anyway

    ui.capture_excluded = False
    Background(ui.before_capture).finish(qtbot)
    assert effects.hidden == 1
    assert frames == [1]  # one was visible: let it disappear from the screen first

    ui.before_capture()
    assert effects.hidden == 2
    assert frames == [1]  # nothing was visible this time: no wait


def test_before_capture_gives_up_quickly_when_the_gui_is_busy(own, qtbot, frames):
    panel = FakePanel()
    qtbot.addWidget(panel)
    effects = FakeEffects()
    ui = QtUiBridge(GuiCalls(), panel, effects, own)
    job = Background(ui.before_capture)
    job.join(2.0)
    assert job.seconds < 0.6
    assert effects.hidden == 0


# ================================================================ ExclusionProbe
def solid(rect: Rect, colour) -> Image.Image:
    return Image.new("RGB", (max(rect.width, 1), max(rect.height, 1)), colour)


class FakeCapture:
    """Stands in for ``backend.capture``: the first call is 'before', the second 'after'."""

    def __init__(self, before, after):
        self.colours = [before, after]
        self.rects: list[Rect] = []
        self.probes_visible: list[int] = []

    def __call__(self, rect: Rect) -> Image.Image:
        self.rects.append(rect)
        self.probes_visible.append(len(visible_probes()))
        return solid(rect, self.colours[len(self.rects) - 1])


def visible_probes() -> list[QWidget]:
    return [w for w in QApplication.topLevelWidgets() if isinstance(w, bridge_module._ProbeWindow) and w.isVisible()]


def run_probe(qtbot, capture, *, exclude=lambda hwnd: True, near=None) -> bool:
    probe = ExclusionProbe(GuiCalls(), near=near, exclude=exclude, rect_of=geometry_rect)
    return Background(lambda: probe.run(capture)).finish(qtbot)


GREY = (120, 130, 140)


def test_probe_passes_when_the_marker_is_absent(qapp, qtbot):
    capture = FakeCapture(GREY, GREY)
    assert run_probe(qtbot, capture) is True
    assert len(capture.rects) == 2 and capture.rects[0] == capture.rects[1]
    area = capture.rects[0]
    assert (area.width, area.height) == (2 * bridge_module.PROBE_SIZE, bridge_module.PROBE_SIZE)
    assert capture.probes_visible == [0, 2]  # 'before' without them, 'after' with both on screen
    qtbot.waitUntil(lambda: not visible_probes())  # and they are gone afterwards


def test_probe_fails_when_the_marker_shows_in_the_screenshot(qapp, qtbot):
    assert run_probe(qtbot, FakeCapture(GREY, MARKER)) is False
    qtbot.waitUntil(lambda: not visible_probes())


def test_probe_fails_when_windows_blanks_the_area_to_black(qapp, qtbot):
    assert run_probe(qtbot, FakeCapture(GREY, (0, 0, 0))) is False


def test_probe_passes_over_a_black_desktop(qapp, qtbot):
    assert run_probe(qtbot, FakeCapture((0, 0, 0), (0, 0, 0))) is True


def test_probe_fails_without_capturing_when_exclusion_is_refused(qapp, qtbot):
    capture = FakeCapture(GREY, GREY)
    assert run_probe(qtbot, capture, exclude=lambda hwnd: False) is False
    assert capture.rects == []
    qtbot.waitUntil(lambda: not visible_probes())


def test_probe_fails_when_the_capture_raises(qapp, qtbot, caplog):
    def broken(rect):
        raise OSError("no screen")

    assert run_probe(qtbot, broken) is False
    assert "capture exclusion probe failed" in caplog.text
    qtbot.waitUntil(lambda: not visible_probes())


def test_probe_fails_when_the_gui_does_not_answer(qapp, monkeypatch):
    monkeypatch.setattr(bridge_module, "PROBE_GUI_START_TIMEOUT", 0.05)
    capture = FakeCapture(GREY, GREY)
    probe = ExclusionProbe(GuiCalls(), exclude=lambda hwnd: True, rect_of=geometry_rect)
    job = Background(lambda: probe.run(capture))
    assert job.join(3.0) is False  # nobody serves the GUI queue
    assert capture.rects == []


def test_probe_windows_go_away_even_when_the_gui_is_too_busy_to_close_them(qapp, qtbot):
    class BusyAtTheEnd(GuiCalls):
        """Serves every call except the closing one, as a GUI thread that stalls at that moment would."""

        def call(self, fn, *, timeout=0.5, default=None):
            if getattr(fn, "__name__", "") == "_close":
                return default  # timed out: this call is never run late
            return super().call(fn, timeout=timeout, default=default)

    capture = FakeCapture(GREY, GREY)
    probe = ExclusionProbe(BusyAtTheEnd(), exclude=lambda hwnd: True, rect_of=geometry_rect)
    assert Background(lambda: probe.run(capture)).finish(qtbot) is True
    assert capture.probes_visible == [0, 2]
    qtbot.waitUntil(lambda: not visible_probes())  # no marker square is left on the screen


def test_probe_sits_next_to_the_panel(qapp, qtbot):
    screen = qapp.primaryScreen().availableGeometry()
    panel = QRect(screen.left() + 200, screen.top() + 300, 380, 200)
    capture = FakeCapture(GREY, GREY)
    assert run_probe(qtbot, capture, near=lambda: panel) is True
    area = capture.rects[0]
    assert area.left == panel.left()
    assert area.bottom <= panel.top()  # just above it, not on it


def test_probe_verdict_and_fractions():
    grey, black, marker = (Image.new("RGB", (48, 24), c) for c in (GREY, (0, 0, 0), MARKER))
    assert marker_fraction(marker) == 1.0 and marker_fraction(grey) == 0.0
    assert black_fraction(black) == 1.0 and black_fraction(grey) == 0.0
    assert probe_verdict(grey, grey)
    assert not probe_verdict(grey, marker)
    assert not probe_verdict(grey, black)
    assert probe_verdict(black, black)

    half = Image.new("RGB", (48, 24), GREY)  # only one of the two probe windows leaked
    half.paste(MARKER, (0, 0, 24, 24))
    assert marker_fraction(half) == 0.5
    assert not probe_verdict(grey, half)

    tinted = Image.new("RGB", (48, 24), (236, 20, 228))  # the marker after colour management
    assert not probe_verdict(grey, tinted)


def test_wait_frame_sleeps_briefly_off_windows(monkeypatch):
    if native.is_windows():
        pytest.skip("uses the compositor on Windows")
    started = time.monotonic()
    bridge_module.wait_frame()
    assert 0.02 <= time.monotonic() - started < 0.3
