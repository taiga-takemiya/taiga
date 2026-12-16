"""Click ripples and the screen border: tiny, click-through, shaped by masks, easy to hide."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, QRect, Qt
from PySide6.QtGui import QColor

from hayate.config import SettingsStore
from hayate.events import Phase, PhaseChanged, PointerFeedback, TaskFinished, TaskStarted
from hayate.ui import coords, effects, theme
from hayate.ui.coords import ScreenBox
from hayate.ui.effects import PointerEffects, ScreenBorder, ring_region

MAIN = ScreenBox(0, 0, 1920, 1080, 1.0, (0, 0, 1920, 1040), True)
SIDE = ScreenBox(1920, 0, 1280, 720, 1.5)  # physical 1920 x 1080 right of the primary
CLICK_THROUGH = Qt.WindowType.WindowTransparentForInput
NO_FOCUS = Qt.WindowType.WindowDoesNotAcceptFocus


@pytest.fixture
def screens(monkeypatch):
    monkeypatch.setattr(coords, "screen_boxes", lambda: [MAIN, SIDE])


@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / "settings.json")


@pytest.fixture
def pointer(qapp, store, screens):
    fx = PointerEffects(store)
    yield fx
    fx.hide_now()
    for window in fx.windows():
        window.deleteLater()


@pytest.fixture
def border(qapp, store, screens):
    frame = ScreenBorder(store)
    yield frame
    frame.hide_now()
    for window in frame.windows():
        window.deleteLater()


def visible(fx) -> list:
    return [window for window in fx.windows() if window.isVisible()]


def assert_never_takes_input(window) -> None:
    flags = window.windowFlags()
    assert flags & CLICK_THROUGH
    assert flags & NO_FOCUS
    assert flags & Qt.WindowType.FramelessWindowHint
    assert flags & Qt.WindowType.WindowStaysOnTopHint
    assert (flags & Qt.WindowType.WindowType_Mask) == Qt.WindowType.Tool
    assert window.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert window.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert not window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)  # opaque: capture exclusion needs it
    assert window.focusPolicy() == Qt.FocusPolicy.NoFocus


# ------------------------------------------------------------------------------ the shape
def test_ring_region_has_an_empty_middle():
    centre = QPoint(36, 36)
    region = ring_region(centre, 20, 5)
    assert not region.contains(centre)
    assert not region.contains(QPoint(36, 26))  # 10 px from the middle: inside the hole
    assert region.contains(QPoint(36, 18))  # 18 px from the middle: on the ring
    assert region.contains(QPoint(54, 36))
    assert not region.contains(QPoint(36, 13))  # outside
    assert region.boundingRect() == QRect(16, 16, 40, 40)


# -------------------------------------------------------------------------------- ripples
def test_click_shows_one_small_masked_ring_at_the_point(pointer):
    pointer.handle_event(PointerFeedback(400, 300, "click"))
    rings = visible(pointer)
    assert len(rings) == 1
    ring = rings[0]
    assert ring.width() <= 72 and ring.height() <= 72
    assert ring.geometry().center() in (QPoint(400, 300), QPoint(399, 299))
    mask = ring.mask()
    assert not mask.isEmpty()
    assert not mask.contains(QPoint(ring.width() // 2, ring.height() // 2))  # the click point stays uncovered
    assert ring.rect().contains(mask.boundingRect())
    assert mask.boundingRect().width() < ring.width()  # a ring, not the whole square
    assert_never_takes_input(ring)


def test_ring_is_placed_in_logical_pixels_on_a_scaled_screen(pointer):
    # Physical (1920 + 300, 150) on the 150 % screen is logical (1920 + 200, 100).
    pointer.handle_event(PointerFeedback(2220, 150, "click"))
    centre = visible(pointer)[0].geometry().center()
    assert abs(centre.x() - 2120) <= 1 and abs(centre.y() - 100) <= 1


def test_ring_grows_thins_out_and_disappears(pointer, qtbot):
    pointer.handle_event(PointerFeedback(400, 300, "click"))
    ring = visible(pointer)[0]
    ring._animation.pause()
    ring._show_frame(0.0)
    start = ring.mask().boundingRect()
    ring._show_frame(0.8)
    late = ring.mask().boundingRect()
    assert late.width() > start.width()
    middle = QPoint(ring.width() // 2, ring.height() // 2)
    thick_start = sum(1 for x in range(ring.width()) if ring_region(middle, 10, 6).contains(QPoint(x, middle.y())))
    thick_late = sum(1 for x in range(ring.width()) if ring.mask().contains(QPoint(x, middle.y())))
    assert thick_late < thick_start  # it fades by getting thinner, not by transparency
    assert not ring.mask().contains(middle)
    ring._animation.resume()
    qtbot.waitUntil(lambda: not ring.isVisible(), timeout=3000)


def test_kinds_of_feedback(pointer):
    accent, warn = QColor(theme.palette().accent), QColor(theme.palette().warn)

    pointer.handle_event(PointerFeedback(100, 100, "move"))
    assert visible(pointer) == []

    pointer.handle_event(PointerFeedback(100, 100, "click"))
    (click,) = visible(pointer)
    assert click._rings == 1 and click._color == accent
    pointer.hide_now()

    pointer.handle_event(PointerFeedback(100, 100, "double"))
    (double,) = visible(pointer)
    assert double._rings == 2
    assert double._animation.duration() > effects._Ring.DURATION_MS
    pointer.hide_now()

    pointer.handle_event(PointerFeedback(100, 100, "right"))
    (right,) = visible(pointer)
    assert right._color == warn and right._color != accent
    pointer.hide_now()

    pointer.handle_event(PointerFeedback(100, 100, "scroll"))
    (scroll,) = visible(pointer)
    assert scroll._max_radius < click.width() // 2 - 2
    pointer.hide_now()

    pointer.handle_event(PointerFeedback(100, 100, "drag", 700, 500))
    start, end = visible(pointer)
    assert abs(start.geometry().center().x() - 100) <= 1 and abs(start.geometry().center().y() - 100) <= 1
    assert abs(end.geometry().center().x() - 700) <= 1 and abs(end.geometry().center().y() - 500) <= 1


def test_double_click_draws_two_rings_one_after_the_other(pointer):
    pointer.handle_event(PointerFeedback(100, 100, "double"))
    ring = visible(pointer)[0]
    ring._animation.pause()
    middle_row = ring.height() // 2

    def segments() -> int:
        """Separate runs of masked pixels on the row through the middle (2 per ring)."""
        mask, runs, inside = ring.mask(), 0, False
        for x in range(ring.width()):
            hit = mask.contains(QPoint(x, middle_row))
            runs += hit and not inside
            inside = hit
        return runs

    ring._show_frame(0.05)
    assert segments() == 2  # only the first ring so far
    ring._show_frame(0.55)
    assert segments() == 4  # both rings
    assert not ring.mask().contains(QPoint(ring.width() // 2, middle_row))


def test_windows_are_reused_from_a_small_pool(pointer):
    for index in range(12):
        pointer.handle_event(PointerFeedback(50 + 40 * index, 300, "click"))
    assert len(pointer.windows()) == PointerEffects.POOL == 4
    assert len(visible(pointer)) == 4
    # The newest clicks are the ones shown.
    xs = sorted(window.geometry().center().x() for window in visible(pointer))
    assert xs[-1] >= 50 + 40 * 11 - 1

    pointer.hide_now()
    pointer.handle_event(PointerFeedback(10, 10, "click"))
    assert len(pointer.windows()) == 4  # a hidden window is taken, no new one is made


def test_hide_now_hides_everything_and_reports_it(pointer):
    assert pointer.hide_now() is False
    pointer.handle_event(PointerFeedback(100, 100, "click"))
    pointer.handle_event(PointerFeedback(300, 100, "click"))
    assert len(visible(pointer)) == 2
    assert pointer.hide_now() is True
    assert visible(pointer) == []
    assert pointer.hide_now() is False
    stopped = QAbstractAnimation.State.Stopped
    assert all(window._animation.state() == stopped for window in pointer.windows())  # nothing keeps ticking


def test_rings_go_away_when_the_request_ends(pointer):
    pointer.handle_event(PointerFeedback(100, 100, "click"))
    pointer.handle_event(TaskFinished(1, "done", "", 1.0, 1))
    assert visible(pointer) == []


def test_nothing_is_shown_when_the_setting_is_off(pointer, store):
    store.update(show_pointer_effects=False)
    for kind in ("click", "double", "right", "drag", "scroll", "move"):
        pointer.handle_event(PointerFeedback(100, 100, kind, 300, 300))
    assert pointer.windows() == []
    assert pointer.hide_now() is False


def test_other_events_are_ignored(pointer, border):
    for fx in (pointer, border):
        fx.handle_event(object())
        fx.handle_event(PhaseChanged(Phase.IDLE))
        fx.handle_event("not an event")
    assert pointer.windows() == [] and visible(border) == []


# ---------------------------------------------------------------------------- the border
def strip_rects(frame) -> list[tuple[int, int, int, int]]:
    return sorted((w.x(), w.y(), w.width(), w.height()) for w in visible(frame))


def test_border_is_off_by_default(border):
    border.handle_event(TaskStarted(1, "x"))
    border.handle_event(PointerFeedback(100, 100, "click"))
    assert visible(border) == []
    assert border.hide_now() is False


def test_border_frames_the_screen_being_operated(border, store, monkeypatch):
    store.update(show_screen_border=True)
    monkeypatch.setattr(effects.QCursor, "pos", staticmethod(lambda: QPoint(2000, 100)))  # the mouse is on the side screen
    border.handle_event(TaskStarted(1, "x"))
    # Before the first click: the screen under the mouse cursor.
    assert strip_rects(border) == sorted([(1920, 0, 1280, 3), (1920, 717, 1280, 3), (1920, 3, 3, 714), (3197, 3, 3, 714)])

    # The agent clicks on the primary screen: the frame moves there.
    border.handle_event(PointerFeedback(500, 500, "click"))
    assert strip_rects(border) == sorted([(0, 0, 1920, 3), (0, 1077, 1920, 3), (0, 3, 3, 1074), (1917, 3, 3, 1074)])

    # A physical point on the 150 % screen.
    border.handle_event(PointerFeedback(1920 + 1500, 900, "click"))
    assert strip_rects(border)[0] == (1920, 0, 1280, 3)

    strips = visible(border)
    assert len(strips) == 4
    for strip in strips:
        assert min(strip.width(), strip.height()) == 3  # only three pixels at the edge are covered
        assert strip._color == QColor(theme.palette().accent)
        assert_never_takes_input(strip)


def test_border_hides_when_the_request_ends(border, store):
    store.update(show_screen_border=True)
    border.handle_event(TaskStarted(1, "x"))
    assert len(visible(border)) == 4
    border.handle_event(TaskFinished(1, "done", "", 1.0, 0))
    assert visible(border) == []

    # Without a new request nothing brings it back.
    border.handle_event(PointerFeedback(10, 10, "click"))
    assert visible(border) == []

    border.handle_event(TaskStarted(2, "y"))
    assert len(visible(border)) == 4
    border.handle_event(PhaseChanged(Phase.ERROR, "x"))  # ended without a TaskFinished
    assert visible(border) == []


def test_border_hide_now_and_return(border, store):
    store.update(show_screen_border=True)
    border.handle_event(TaskStarted(1, "x"))
    assert border.hide_now() is True
    assert visible(border) == []
    assert border.hide_now() is False
    border.handle_event(PhaseChanged(Phase.ACTING))  # the request goes on: the frame is back
    assert len(visible(border)) == 4


def test_border_follows_the_setting_during_a_request(border, store):
    border.handle_event(TaskStarted(1, "x"))
    assert visible(border) == []
    store.update(show_screen_border=True)
    border.handle_event(PhaseChanged(Phase.ACTING))
    assert len(visible(border)) == 4
    store.update(show_screen_border=False)
    border.handle_event(PointerFeedback(10, 10, "click"))
    assert visible(border) == []
