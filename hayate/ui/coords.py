"""Conversions between Qt's device-independent positions and physical pixels.

Everything that comes from the agent (click points, own-window rectangles, the saved
panel position) is in physical pixels of the virtual desktop; Qt widgets live in
device-independent ("logical") pixels. Each screen has the same origin in both spaces
and its size divided by its scale factor, so for a point on screen S::

    native = (logical - S.topLeft) * S.dpr + S.topLeft

The math is written over plain ``ScreenBox`` values so it can be tested without Qt;
the functions at the bottom read the real screens.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QPoint
from PySide6.QtGui import QGuiApplication, QScreen
from PySide6.QtWidgets import QWidget

from ..desktop.base import Rect

Area = tuple[int, int, int, int]  # x, y, width, height


@dataclass(frozen=True)
class ScreenBox:
    """One screen: logical geometry, scale factor and the part not taken by the task bar."""

    x: int
    y: int
    width: int
    height: int
    dpr: float = 1.0
    avail: Area | None = None  # logical available geometry; None = the whole screen
    primary: bool = False

    @property
    def area(self) -> Area:
        return (self.x, self.y, self.width, self.height)

    @property
    def available(self) -> Area:
        return self.avail if self.avail is not None else self.area

    @property
    def native(self) -> Rect:
        return Rect(self.x, self.y, round(self.width * self.dpr), round(self.height * self.dpr))


# ---- pure math -----------------------------------------------------------------------
def to_native(box: ScreenBox, x: float, y: float) -> tuple[int, int]:
    """Logical position on ``box`` -> physical pixels."""
    return (round((x - box.x) * box.dpr + box.x), round((y - box.y) * box.dpr + box.y))


def to_logical(box: ScreenBox, x: float, y: float) -> tuple[float, float]:
    """Physical pixels on ``box`` -> logical position."""
    return ((x - box.x) / box.dpr + box.x, (y - box.y) / box.dpr + box.y)


def rect_to_native(box: ScreenBox, x: float, y: float, width: float, height: float) -> Rect:
    left, top = to_native(box, x, y)
    right, bottom = to_native(box, x + width, y + height)
    return Rect(left, top, right - left, bottom - top)


def _distance(area: Area, x: float, y: float) -> float:
    """Squared distance from a point to a rectangle (0 inside)."""
    ax, ay, aw, ah = area
    dx = max(ax - x, 0.0, x - (ax + aw - 1))
    dy = max(ay - y, 0.0, y - (ay + ah - 1))
    return dx * dx + dy * dy


def box_for_logical(boxes: list[ScreenBox], x: float, y: float) -> ScreenBox:
    """The screen containing a logical point, or the nearest one."""
    return min(boxes, key=lambda b: _distance(b.area, x, y))


def box_for_native(boxes: list[ScreenBox], x: float, y: float) -> ScreenBox:
    """The screen containing a physical point, or the nearest one."""

    def distance(box: ScreenBox) -> float:
        r = box.native
        return _distance((r.left, r.top, r.width, r.height), x, y)

    return min(boxes, key=distance)


def primary_box(boxes: list[ScreenBox]) -> ScreenBox:
    return next((b for b in boxes if b.primary), boxes[0])


def clamp_into(x: int, y: int, width: int, height: int, area: Area) -> tuple[int, int]:
    """Top-left that keeps a rectangle fully inside ``area`` (top-left wins if it is too big)."""
    ax, ay, aw, ah = area
    x = max(ax, min(x, ax + aw - width))
    y = max(ay, min(y, ay + ah - height))
    return (x, y)


def anchor_point(x: int, y: int, width: int, height: int, anchor: str) -> tuple[int, int]:
    """The corner of a rectangle named by ``anchor`` (tl / tr / bl / br; right and bottom exclusive)."""
    return (x + width if anchor[1] == "r" else x, y + height if anchor[0] == "b" else y)


def top_left_for(corner: tuple[int, int], width: int, height: int, anchor: str) -> tuple[int, int]:
    """Top-left of a rectangle whose ``anchor`` corner is at ``corner``."""
    cx, cy = corner
    return (cx - width if anchor[1] == "r" else cx, cy - height if anchor[0] == "b" else cy)


def inside_corner(corner: tuple[int, int], anchor: str) -> tuple[int, int]:
    """A point just inside the rectangle at its anchor corner (right / bottom edges are exclusive)."""
    cx, cy = corner
    return (cx - 1 if anchor[1] == "r" else cx, cy - 1 if anchor[0] == "b" else cy)


def quadrant(x: float, y: float, area: Area) -> str:
    """Which quarter of ``area`` a point is in, as an anchor name."""
    ax, ay, aw, ah = area
    return ("t" if y < ay + ah / 2 else "b") + ("l" if x < ax + aw / 2 else "r")


def corner_of(area: Area, anchor: str, inset: int) -> tuple[int, int]:
    """The ``anchor`` corner of ``area`` moved ``inset`` px towards the middle."""
    ax, ay, aw, ah = area
    return (ax + aw - inset if anchor[1] == "r" else ax + inset, ay + ah - inset if anchor[0] == "b" else ay + inset)


# ---- Qt ------------------------------------------------------------------------------
def _box(screen: QScreen, primary: QScreen | None) -> ScreenBox:
    g, a = screen.geometry(), screen.availableGeometry()
    return ScreenBox(
        g.x(), g.y(), g.width(), g.height(), screen.devicePixelRatio(),
        (a.x(), a.y(), a.width(), a.height()), screen is primary,
    )


def screen_boxes() -> list[ScreenBox]:
    """Every screen as a ``ScreenBox`` (never empty while the application has a screen)."""
    primary = QGuiApplication.primaryScreen()
    return [_box(screen, primary) for screen in QGuiApplication.screens()]


def screen_for_native_point(x: int, y: int) -> QScreen | None:
    """The screen a physical point is on (the nearest one for points outside every screen)."""
    screens = QGuiApplication.screens()
    if not screens:
        return None
    primary = QGuiApplication.primaryScreen()
    boxes = [_box(screen, primary) for screen in screens]
    return screens[boxes.index(box_for_native(boxes, x, y))]


def native_to_logical(x: int, y: int) -> QPoint:
    """Physical pixels -> Qt position, using the scale factor of the screen the point is on."""
    boxes = screen_boxes()
    if not boxes:
        return QPoint(x, y)
    lx, ly = to_logical(box_for_native(boxes, x, y), x, y)
    return QPoint(round(lx), round(ly))


def logical_to_native(x: float, y: float) -> tuple[int, int]:
    """Qt position -> physical pixels."""
    boxes = screen_boxes()
    if not boxes:
        return (round(x), round(y))
    return to_native(box_for_logical(boxes, x, y), x, y)


def widget_native_rect(widget: QWidget) -> Rect:
    """Physical-pixel rectangle of a top-level widget (on the screen its centre is on)."""
    g = widget.frameGeometry()
    boxes = screen_boxes()
    if not boxes:
        return Rect(g.x(), g.y(), g.width(), g.height())
    centre = g.center()
    return rect_to_native(box_for_logical(boxes, centre.x(), centre.y()), g.x(), g.y(), g.width(), g.height())
