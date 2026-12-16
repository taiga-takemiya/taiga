"""Coordinate math between Qt's logical positions and the agent's physical pixels."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

from hayate.desktop.base import Rect
from hayate.ui import coords
from hayate.ui.coords import ScreenBox

# A typical mixed setup, as Windows and Qt report it: monitors touch in physical pixels and
# every screen keeps its physical origin, so scaled screens leave gaps in logical space.
#   LEFT   4K at 150 %, left of the primary: physical (-3840, 0) 3840 x 2160 -> logical 2560 x 1440
#   MAIN   primary at 100 % with a task bar:  physical (0, 0) 1920 x 1080
#   RIGHT  full HD at 125 %, lower down:      physical (1920, 200) 1920 x 1080 -> logical 1536 x 864
LEFT = ScreenBox(-3840, 0, 2560, 1440, 1.5)
MAIN = ScreenBox(0, 0, 1920, 1080, 1.0, (0, 0, 1920, 1040), True)
RIGHT = ScreenBox(1920, 200, 1536, 864, 1.25)
SCREENS = [LEFT, MAIN, RIGHT]


# ------------------------------------------------------------------------------ pure math
@pytest.mark.parametrize(
    "box, logical, native",
    [
        (MAIN, (0, 0), (0, 0)),
        (MAIN, (100, 250), (100, 250)),
        (MAIN, (1919, 1079), (1919, 1079)),
        (RIGHT, (1920, 200), (1920, 200)),  # the origin of a screen is the same in both spaces
        (RIGHT, (2020, 300), (2045, 325)),  # 100 logical px = 125 physical px
        (RIGHT, (3456, 1064), (3840, 1280)),  # bottom-right corner (exclusive)
        (LEFT, (-3840, 0), (-3840, 0)),
        (LEFT, (-3740, 100), (-3690, 150)),
        (LEFT, (-2560, 720), (-1920, 1080)),  # the middle of the 4K screen
        (LEFT, (-1280, 1440), (0, 2160)),  # its exclusive right / bottom edge meets the primary at x = 0
    ],
)
def test_logical_and_native_positions_match(box, logical, native):
    assert coords.to_native(box, *logical) == native
    back = coords.to_logical(box, *native)
    assert back == pytest.approx(logical)


def test_scale_factor_one_is_the_identity():
    for point in ((0, 0), (17, 923), (1919, 1079)):
        assert coords.to_native(MAIN, *point) == point
        assert coords.to_logical(MAIN, *point) == point


@pytest.mark.parametrize("dpr", [1.0, 1.25, 1.5, 1.75, 2.0])
def test_round_trip_stays_within_one_pixel(dpr):
    box = ScreenBox(-800, 120, 1600, 900, dpr)
    for x in range(-800, 800, 37):
        for y in range(120, 1020, 41):
            nx, ny = coords.to_native(box, x, y)
            lx, ly = coords.to_logical(box, nx, ny)
            assert abs(lx - x) <= 0.5 and abs(ly - y) <= 0.5


def test_native_size_of_a_screen():
    assert LEFT.native == Rect(-3840, 0, 3840, 2160)
    assert MAIN.native == Rect(0, 0, 1920, 1080)
    assert RIGHT.native == Rect(1920, 200, 1920, 1080)


def test_available_area_defaults_to_the_whole_screen():
    assert LEFT.available == LEFT.area == (-3840, 0, 2560, 1440)
    assert MAIN.available == (0, 0, 1920, 1040)


def test_rect_to_native_scales_position_and_size():
    assert coords.rect_to_native(MAIN, 10, 20, 380, 40) == Rect(10, 20, 380, 40)
    assert coords.rect_to_native(RIGHT, 2020, 300, 380, 40) == Rect(2045, 325, 475, 50)
    assert coords.rect_to_native(LEFT, -3740, 100, 380, 560) == Rect(-3690, 150, 570, 840)


def test_screen_of_a_logical_point():
    assert coords.box_for_logical(SCREENS, 5, 5) is MAIN
    assert coords.box_for_logical(SCREENS, -1281, 5) is LEFT
    assert coords.box_for_logical(SCREENS, -3840, 1439) is LEFT
    assert coords.box_for_logical(SCREENS, 1920, 200) is RIGHT
    assert coords.box_for_logical(SCREENS, 3455, 1063) is RIGHT


def test_screen_of_a_native_point():
    assert coords.box_for_native(SCREENS, 5, 5) is MAIN
    assert coords.box_for_native(SCREENS, -1, 2000) is LEFT  # y 2000 only exists on the 4K screen
    assert coords.box_for_native(SCREENS, -3840, 0) is LEFT
    assert coords.box_for_native(SCREENS, 3839, 1279) is RIGHT  # physical bottom-right of the 125 % screen
    assert coords.box_for_native(SCREENS, 1919, 1079) is MAIN


def test_points_outside_every_screen_go_to_the_nearest_one():
    assert coords.box_for_logical(SCREENS, 500, -300) is MAIN  # above the primary
    assert coords.box_for_logical(SCREENS, 500, 5000) is MAIN  # below it
    assert coords.box_for_logical(SCREENS, -9000, 700) is LEFT
    assert coords.box_for_logical(SCREENS, 9000, 700) is RIGHT
    assert coords.box_for_logical(SCREENS, 2500, 50) is RIGHT  # in the gap above the lower right screen
    assert coords.box_for_logical(SCREENS, -600, 500) is MAIN  # in the logical gap the 150 % screen leaves
    assert coords.box_for_logical(SCREENS, -700, 500) is LEFT
    assert coords.box_for_native(SCREENS, -9000, 100) is LEFT
    assert coords.box_for_native(SCREENS, 9000, 100) is RIGHT
    assert coords.box_for_native(SCREENS, 100, -50) is MAIN
    assert coords.box_for_native(SCREENS, 2500, 3000) is RIGHT


def test_primary_box_falls_back_to_the_first_screen():
    assert coords.primary_box(SCREENS) is MAIN
    assert coords.primary_box([LEFT, RIGHT]) is LEFT


def test_clamp_keeps_a_rectangle_inside_an_area():
    area = (0, 0, 1920, 1040)
    assert coords.clamp_into(100, 100, 380, 200, area) == (100, 100)
    assert coords.clamp_into(-50, -50, 380, 200, area) == (0, 0)
    assert coords.clamp_into(1800, 1000, 380, 200, area) == (1540, 840)
    assert coords.clamp_into(-5000, 50, 380, 200, LEFT.available) == (-3840, 50)
    # A rectangle larger than the area keeps its top-left corner inside.
    assert coords.clamp_into(500, 500, 3000, 2000, area) == (0, 0)


@pytest.mark.parametrize("anchor, corner", [("tl", (100, 50)), ("tr", (480, 50)), ("bl", (100, 250)), ("br", (480, 250))])
def test_anchor_corner_and_back(anchor, corner):
    assert coords.anchor_point(100, 50, 380, 200, anchor) == corner
    assert coords.top_left_for(corner, 380, 200, anchor) == (100, 50)
    # A different size keeps the anchor corner where it is.
    x, y = coords.top_left_for(corner, 340, 40, anchor)
    assert coords.anchor_point(x, y, 340, 40, anchor) == corner


def test_inside_corner_is_a_point_of_the_rectangle():
    assert coords.inside_corner((480, 250), "br") == (479, 249)
    assert coords.inside_corner((100, 50), "tl") == (100, 50)
    assert coords.inside_corner((480, 50), "tr") == (479, 50)
    assert coords.inside_corner((100, 250), "bl") == (100, 249)
    # The corner of a panel flush with the right edge of the primary must not count as the next screen.
    assert coords.box_for_logical(SCREENS, *coords.inside_corner((1920, 1040), "br")) is MAIN


def test_quadrant_names_the_nearest_corner():
    area = (0, 0, 1920, 1040)
    assert coords.quadrant(100, 100, area) == "tl"
    assert coords.quadrant(1800, 100, area) == "tr"
    assert coords.quadrant(100, 900, area) == "bl"
    assert coords.quadrant(1800, 900, area) == "br"
    assert coords.quadrant(-3000, 1300, LEFT.available) == "bl"
    assert coords.quadrant(-1400, 100, LEFT.available) == "tr"


def test_corner_of_an_area_with_inset():
    area = (0, 0, 1920, 1040)
    assert coords.corner_of(area, "br", 16) == (1904, 1024)
    assert coords.corner_of(area, "tl", 16) == (16, 16)
    assert coords.corner_of(area, "tr", 16) == (1904, 16)
    assert coords.corner_of(area, "bl", 16) == (16, 1024)
    assert coords.corner_of(LEFT.available, "bl", 16) == (-3824, 1424)


# ---------------------------------------------------------------------------- Qt wrappers
@pytest.fixture
def three_screens(monkeypatch):
    monkeypatch.setattr(coords, "screen_boxes", lambda: list(SCREENS))


def test_native_to_logical_picks_the_screen_of_the_point(qapp, three_screens):
    assert coords.native_to_logical(300, 400) == QPoint(300, 400)
    assert coords.native_to_logical(2045, 325) == QPoint(2020, 300)
    assert coords.native_to_logical(-3690, 150) == QPoint(-3740, 100)
    assert coords.native_to_logical(-1920, 1080) == QPoint(-2560, 720)
    assert coords.native_to_logical(-1, 2159) == QPoint(-1281, 1439)  # last pixel of the 4K screen


def test_logical_to_native_picks_the_screen_of_the_point(qapp, three_screens):
    assert coords.logical_to_native(300, 400) == (300, 400)
    assert coords.logical_to_native(2020, 300) == (2045, 325)
    assert coords.logical_to_native(-3740, 100) == (-3690, 150)
    assert coords.logical_to_native(-2560.4, 720.4) == (-1921, 1081)


def test_wrappers_use_the_nearest_screen_for_points_outside(qapp, three_screens):
    # Left of everything: the scale factor of the left screen applies (150 %).
    assert coords.native_to_logical(-3840 - 150, 0) == QPoint(-3840 - 100, 0)
    assert coords.logical_to_native(-3840 - 100, 0) == (-3840 - 150, 0)
    # Just below the primary: 100 %.
    assert coords.native_to_logical(400, 1300) == QPoint(400, 1300)
    # Right of everything: 125 %.
    assert coords.native_to_logical(3840 + 125, 200) == QPoint(3456 + 100, 200)


def test_widget_native_rect_uses_the_screen_the_widget_is_on(qtbot, three_screens):
    widget = QWidget()
    widget.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
    qtbot.addWidget(widget)
    widget.setGeometry(100, 200, 380, 40)
    assert coords.widget_native_rect(widget) == Rect(100, 200, 380, 40)
    widget.setGeometry(2020, 300, 380, 40)
    assert coords.widget_native_rect(widget) == Rect(2045, 325, 475, 50)
    widget.setGeometry(-3740, 100, 380, 560)
    assert coords.widget_native_rect(widget) == Rect(-3690, 150, 570, 840)


def test_real_screens_are_reported(qapp):
    boxes = coords.screen_boxes()
    screens = QGuiApplication.screens()
    assert len(boxes) == len(screens) >= 1
    assert sum(1 for box in boxes if box.primary) == 1
    primary = QGuiApplication.primaryScreen()
    box = coords.primary_box(boxes)
    geometry = primary.geometry()
    assert box.area == (geometry.x(), geometry.y(), geometry.width(), geometry.height())
    assert box.dpr == primary.devicePixelRatio()
    available = primary.availableGeometry()
    assert box.available == (available.x(), available.y(), available.width(), available.height())


def test_screen_for_native_point_returns_a_real_screen(qapp):
    primary = QGuiApplication.primaryScreen()
    centre = primary.geometry().center()
    native = coords.logical_to_native(centre.x(), centre.y())
    assert coords.screen_for_native_point(*native) is not None
    assert coords.screen_for_native_point(*native).geometry().contains(centre)
    # Far outside every screen: still a screen (the nearest one), never None.
    assert coords.screen_for_native_point(10**6, 10**6) in QGuiApplication.screens()
    assert coords.screen_for_native_point(-(10**6), -(10**6)) in QGuiApplication.screens()


def test_wrappers_without_any_screen(qapp, monkeypatch):
    monkeypatch.setattr(coords, "screen_boxes", lambda: [])
    assert coords.native_to_logical(12, 34) == QPoint(12, 34)
    assert coords.logical_to_native(12.4, 34.6) == (12, 35)
