"""Icons painted with QPainter on a 16-unit grid: no image files, crisp at any scale factor."""

from __future__ import annotations

import math
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QPolygonF

from . import theme

GRID = 16.0
#: scale factors a QIcon carries a pixmap for (Qt scales the nearest one for anything else)
_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0)
_APP_ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def _stroke(p: QPainter, color: QColor, width: float = 1.5) -> None:
    p.setPen(QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)


def _fill(p: QPainter, color: QColor) -> None:
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color)


def _poly(*points: tuple[float, float]) -> QPolygonF:
    return QPolygonF([QPointF(x, y) for x, y in points])


def _line(p: QPainter, x1: float, y1: float, x2: float, y2: float) -> None:
    p.drawLine(QPointF(x1, y1), QPointF(x2, y2))


# ---- controls ------------------------------------------------------------------------
def _send(p: QPainter, c: QColor) -> None:
    _fill(p, c)
    p.drawPolygon(_poly((2.6, 2.4), (14.2, 8.0), (2.6, 13.6), (5.2, 8.0)))


def _stop(p: QPainter, c: QColor) -> None:
    _fill(p, c)
    p.drawRoundedRect(QRectF(4.0, 4.0, 8.0, 8.0), 1.6, 1.6)


def _mic(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.4)
    p.drawRoundedRect(QRectF(6.0, 1.8, 4.0, 7.4), 2.0, 2.0)
    holder = QPainterPath()
    holder.moveTo(3.6, 7.4)
    holder.arcTo(QRectF(3.6, 3.0, 8.8, 8.8), 180.0, 180.0)
    p.drawPath(holder)
    _line(p, 8.0, 11.8, 8.0, 14.2)
    _line(p, 5.6, 14.2, 10.4, 14.2)


def _new(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.6)
    _line(p, 8.0, 3.2, 8.0, 12.8)
    _line(p, 3.2, 8.0, 12.8, 8.0)


def _settings(p: QPainter, c: QColor) -> None:
    gear = QPainterPath()
    gear.setFillRule(Qt.FillRule.OddEvenFill)
    outer, root, teeth = 7.0, 5.1, 8
    points: list[QPointF] = []
    for i in range(teeth):
        centre = 360.0 / teeth * i
        for radius, offset in ((root, -15.0), (outer, -9.0), (outer, 9.0), (root, 15.0)):
            angle = math.radians(centre + offset)
            points.append(QPointF(8.0 + radius * math.cos(angle), 8.0 + radius * math.sin(angle)))
    gear.addPolygon(QPolygonF(points))
    gear.closeSubpath()
    gear.addEllipse(QPointF(8.0, 8.0), 2.3, 2.3)
    _fill(p, c)
    p.drawPath(gear)


def _collapse(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.6)
    p.drawPolyline(_poly((4.0, 6.2), (8.0, 10.2), (12.0, 6.2)))


def _expand(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.6)
    p.drawPolyline(_poly((4.0, 9.8), (8.0, 5.8), (12.0, 9.8)))


def _close(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.5)
    _line(p, 4.4, 4.4, 11.6, 11.6)
    _line(p, 11.6, 4.4, 4.4, 11.6)


def _check(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.8)
    p.drawPolyline(_poly((3.4, 8.4), (6.6, 11.6), (12.6, 4.6)))


def _cross(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.8)
    _line(p, 4.4, 4.4, 11.6, 11.6)
    _line(p, 11.6, 4.4, 4.4, 11.6)


def _warning(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.4)
    p.drawPolygon(_poly((8.0, 2.2), (14.4, 13.4), (1.6, 13.4)))
    _line(p, 8.0, 6.4, 8.0, 9.4)
    _fill(p, c)
    p.drawEllipse(QPointF(8.0, 11.3), 0.85, 0.85)


def _info(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.4)
    p.drawEllipse(QPointF(8.0, 8.0), 6.1, 6.1)
    _line(p, 8.0, 7.6, 8.0, 11.2)
    _fill(p, c)
    p.drawEllipse(QPointF(8.0, 5.0), 0.85, 0.85)


# ---- step kinds ----------------------------------------------------------------------
def _click(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.3)
    p.drawPolygon(_poly((3.6, 2.4), (3.6, 12.4), (6.2, 10.0), (8.0, 13.9), (9.9, 13.0), (8.1, 9.2), (11.6, 9.2)))


def _type(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.4)
    _line(p, 2.4, 5.4, 7.2, 5.4)
    _line(p, 2.4, 8.0, 7.2, 8.0)
    _line(p, 2.4, 10.6, 5.2, 10.6)
    _line(p, 11.2, 3.6, 11.2, 12.4)
    _line(p, 9.6, 3.0, 12.8, 3.0)
    _line(p, 9.6, 13.0, 12.8, 13.0)


def _key(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.3)
    p.drawRoundedRect(QRectF(1.8, 3.6, 12.4, 8.8), 2.0, 2.0)
    _line(p, 5.4, 9.8, 10.6, 9.8)
    _fill(p, c)
    for x in (4.8, 8.0, 11.2):
        p.drawEllipse(QPointF(x, 6.6), 0.8, 0.8)


def _scroll(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.5)
    _line(p, 8.0, 3.0, 8.0, 13.0)
    p.drawPolyline(_poly((5.2, 5.8), (8.0, 3.0), (10.8, 5.8)))
    p.drawPolyline(_poly((5.2, 10.2), (8.0, 13.0), (10.8, 10.2)))


def _drag(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.5)
    _line(p, 5.8, 10.2, 12.2, 3.8)
    p.drawPolyline(_poly((8.0, 3.8), (12.2, 3.8), (12.2, 8.0)))
    _fill(p, c)
    p.drawEllipse(QPointF(4.4, 11.6), 1.7, 1.7)


def _wait(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.4)
    p.drawEllipse(QPointF(8.0, 8.0), 6.0, 6.0)
    p.drawPolyline(_poly((8.0, 4.6), (8.0, 8.0), (10.4, 9.5)))


def _open(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.4)
    p.drawPolyline(_poly((7.0, 3.6), (3.4, 3.6), (3.4, 12.6), (12.4, 12.6), (12.4, 9.0)))
    _line(p, 7.8, 8.2, 13.0, 3.0)
    p.drawPolyline(_poly((9.4, 3.0), (13.0, 3.0), (13.0, 6.6)))


def _focus(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.3)
    p.drawPolyline(_poly((5.8, 5.6), (5.8, 2.8), (13.6, 2.8), (13.6, 9.6), (10.8, 9.6)))
    p.drawRoundedRect(QRectF(2.4, 6.0, 8.0, 7.2), 1.2, 1.2)
    _line(p, 2.4, 8.4, 10.4, 8.4)


def _screenshot(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.3)
    eye = QPainterPath()
    eye.moveTo(1.6, 8.0)
    eye.quadTo(8.0, 1.4, 14.4, 8.0)
    eye.quadTo(8.0, 14.6, 1.6, 8.0)
    p.drawPath(eye)
    _fill(p, c)
    p.drawEllipse(QPointF(8.0, 8.0), 2.0, 2.0)


def _zoom(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.4)
    p.drawEllipse(QPointF(7.0, 7.0), 4.4, 4.4)
    _line(p, 5.2, 7.0, 8.8, 7.0)
    _line(p, 7.0, 5.2, 7.0, 8.8)
    _stroke(p, c, 1.8)
    _line(p, 10.4, 10.4, 13.6, 13.6)


def _clipboard(p: QPainter, c: QColor) -> None:
    _stroke(p, c, 1.3)
    p.drawRoundedRect(QRectF(3.4, 3.4, 9.2, 10.6), 1.5, 1.5)
    _line(p, 5.8, 8.2, 10.2, 8.2)
    _line(p, 5.8, 10.8, 10.2, 10.8)
    _fill(p, c)
    p.drawRoundedRect(QRectF(5.8, 1.8, 4.4, 3.0), 1.0, 1.0)


def _dot(p: QPainter, c: QColor) -> None:
    _fill(p, c)
    p.drawEllipse(QPointF(8.0, 8.0), 2.0, 2.0)


_PAINTERS: dict[str, Callable[[QPainter, QColor], None]] = {
    "send": _send, "stop": _stop, "mic": _mic, "new": _new, "settings": _settings,
    "collapse": _collapse, "expand": _expand, "close": _close, "check": _check, "cross": _cross,
    "warning": _warning, "info": _info,
    "click": _click, "type": _type, "key": _key, "scroll": _scroll, "drag": _drag, "wait": _wait,
    "open": _open, "focus": _focus, "screenshot": _screenshot, "zoom": _zoom, "clipboard": _clipboard,
    "dot": _dot,
}

#: icon names that have a painter (unknown names fall back to "dot")
NAMES = tuple(_PAINTERS)
STEP_KINDS = ("click", "type", "key", "scroll", "drag", "wait", "open", "focus", "screenshot", "zoom", "clipboard")


def step_icon(kind: str) -> str:
    """Icon name for a step kind from ``StepStarted``; unknown kinds get a neutral dot."""
    return kind if kind in STEP_KINDS else "dot"


def paint(painter: QPainter, name: str, rect: QRectF, color: QColor | str) -> None:
    """Draw icon ``name`` into ``rect`` (any size) in one colour."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.translate(rect.topLeft())
    painter.scale(rect.width() / GRID, rect.height() / GRID)
    _PAINTERS.get(name, _dot)(painter, QColor(color))
    painter.restore()


def pixmap(name: str, color: QColor | str | None = None, size: int = 16, scale: float = 1.0) -> QPixmap:
    """Icon as a pixmap of ``size`` logical px for a device with the given scale factor."""
    pixels = max(1, round(size * scale))
    pix = QPixmap(pixels, pixels)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    paint(painter, name, QRectF(0, 0, pixels, pixels), color if color is not None else theme.palette().text)
    painter.end()
    pix.setDevicePixelRatio(pixels / size)
    return pix


def icon(name: str, color: QColor | str | None = None, size: int = 16) -> QIcon:
    """Icon for menus and standard buttons (the panel's own widgets paint the vector directly)."""
    result = QIcon()
    for scale in _SCALES:
        result.addPixmap(pixmap(name, color, size, scale))
    return result


# ---- the app's mark -------------------------------------------------------------------
def _paint_app_mark(painter: QPainter, size: int) -> None:
    """A blue tile with a white pointer that leaves a gust of wind behind (疾風)."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(size / 64.0, size / 64.0)
    tile = QLinearGradient(QPointF(0.0, 0.0), QPointF(64.0, 64.0))
    tile.setColorAt(0.0, QColor("#6EA2FF"))
    tile.setColorAt(1.0, QColor("#2459D9"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(tile)
    painter.drawRoundedRect(QRectF(2.0, 2.0, 60.0, 60.0), 15.0, 15.0)

    white = QColor("#FFFFFF")
    painter.setBrush(white)
    painter.setPen(QPen(white, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.drawPolygon(_poly((27.0, 13.0), (27.0, 46.0), (35.0, 38.5), (40.5, 51.0), (47.0, 48.0), (41.5, 36.0), (52.0, 36.0)))
    if size >= 24:  # the streaks turn to mush on the smallest sizes
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(white, 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        _line(painter, 11.0, 22.0, 19.0, 22.0)
        _line(painter, 8.0, 31.0, 19.0, 31.0)
        _line(painter, 13.0, 40.0, 19.0, 40.0)


def app_icon() -> QIcon:
    """The app's mark for the tray, the task bar and window icons."""
    result = QIcon()
    for size in _APP_ICON_SIZES:
        pix = QPixmap(size, size)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix)
        _paint_app_mark(painter, size)
        painter.end()
        result.addPixmap(pix)
    return result
