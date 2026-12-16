"""On-screen feedback where the agent acts: a click ripple and an optional screen border.

Every window here is a tiny square or a 3-px strip, click-through and never focusable,
so nothing covers the work area or takes input. Shapes come from window masks rather
than translucency: translucent (per-pixel alpha) windows break capture exclusion on
Windows. A ripple "fades" by getting thinner, not by alpha.
"""

from __future__ import annotations

from PySide6.QtCore import QEasingCurve, QObject, QPoint, QRect, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QCursor, QPainter, QRegion
from PySide6.QtWidgets import QWidget

from ..config import SettingsStore
from ..events import Phase, PhaseChanged, PointerFeedback, TaskFinished, TaskStarted
from . import coords, theme

EFFECT_FLAGS = (
    Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus
)
_BUSY = (Phase.THINKING, Phase.ACTING, Phase.CONFIRMING, Phase.STOPPING)


class _EffectWindow(QWidget):
    """A solid-colour top-level window that lets every click through and cannot get focus."""

    def __init__(self) -> None:
        super().__init__(None, EFFECT_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._color = QColor("#000000")

    def set_color(self, color: QColor | str) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, _event: object) -> None:
        QPainter(self).fillRect(self.rect(), self._color)


def ring_region(centre: QPoint, radius: int, width: int) -> QRegion:
    """A ring around ``centre``; the middle stays empty so the point itself is never covered."""
    outer = QRegion(QRect(centre.x() - radius, centre.y() - radius, 2 * radius, 2 * radius), QRegion.RegionType.Ellipse)
    inner_radius = radius - width
    inner = QRegion(
        QRect(centre.x() - inner_radius, centre.y() - inner_radius, 2 * inner_radius, 2 * inner_radius),
        QRegion.RegionType.Ellipse,
    )
    return outer - inner


class _Ring(_EffectWindow):
    """One ripple: a ring (or two, one after the other) that grows and thins out."""

    SIZE = 72  # logical px; the largest any effect window gets apart from the border strips
    DURATION_MS = 350
    STAGGER_MS = 130  # delay of the second ring of a double click
    START_RADIUS = 10
    START_WIDTH = 6

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(self.SIZE, self.SIZE)
        self._rings = 1
        self._max_radius = self.SIZE // 2 - 2
        self._animation = QVariantAnimation(self)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.valueChanged.connect(self._show_frame)
        self._animation.finished.connect(self.hide)

    def play(self, centre: QPoint, color: QColor | str, *, rings: int = 1, max_radius: int | None = None) -> None:
        """Start the ripple with its middle at the logical position ``centre``."""
        self._animation.stop()
        self._rings = rings
        self._max_radius = min(max_radius or self.SIZE, self.SIZE // 2 - 2)
        self.set_color(color)
        self.move(centre.x() - self.SIZE // 2, centre.y() - self.SIZE // 2)
        self._animation.setDuration(self.DURATION_MS + (rings - 1) * self.STAGGER_MS)
        self._show_frame(0.0)  # the mask is in place before the window shows: never a full square
        self.show()
        self._animation.start()

    def stop(self) -> None:
        self._animation.stop()
        self.hide()

    def _show_frame(self, progress: float) -> None:
        elapsed = float(progress) * self._animation.duration()
        ease = QEasingCurve(QEasingCurve.Type.OutCubic)
        middle = QPoint(self.SIZE // 2, self.SIZE // 2)
        region = QRegion()
        for index in range(self._rings):
            t = (elapsed - index * self.STAGGER_MS) / self.DURATION_MS
            if 0.0 <= t <= 1.0:
                radius = round(self.START_RADIUS + (self._max_radius - self.START_RADIUS) * ease.valueForProgress(t))
                width = max(1, round(self.START_WIDTH * (1.0 - t)))
                region += ring_region(middle, radius, width)
        if region.isEmpty():
            self.hide()  # an empty mask would mean "no mask": the whole square would show
        else:
            self.setMask(region)


class PointerEffects(QObject):
    """Ripples at the points the agent clicks, drags and scrolls."""

    POOL = 4

    def __init__(self, store: SettingsStore, parent: QObject | None = None):
        super().__init__(parent)
        self._store = store
        self._rings: list[_Ring] = []

    def handle_event(self, event: object) -> None:
        if isinstance(event, PointerFeedback):
            self._feedback(event)
        elif isinstance(event, TaskFinished):
            self.hide_now()

    def hide_now(self) -> bool:
        """Hide every ripple at once; True if one was visible."""
        visible = False
        for ring in self._rings:
            visible = visible or ring.isVisible()
            ring.stop()
        return visible

    def windows(self) -> list[QWidget]:
        """The effect windows that exist right now."""
        return list(self._rings)

    def _feedback(self, event: PointerFeedback) -> None:
        if event.kind == "move" or not self._store.get().show_pointer_effects:
            return
        palette = theme.palette()
        if event.kind == "right":
            self._ripple(event.x, event.y, palette.warn)
        elif event.kind == "double":
            self._ripple(event.x, event.y, palette.accent, rings=2)
        elif event.kind == "scroll":
            self._ripple(event.x, event.y, palette.accent, max_radius=20)
        else:  # click, drag
            self._ripple(event.x, event.y, palette.accent)
            if event.kind == "drag" and event.to_x is not None and event.to_y is not None:
                self._ripple(event.to_x, event.to_y, palette.accent)

    def _ripple(self, x: int, y: int, color: str, *, rings: int = 1, max_radius: int | None = None) -> None:
        self._take().play(coords.native_to_logical(x, y), color, rings=rings, max_radius=max_radius)

    def _take(self) -> _Ring:
        """A free window from the pool; when all are busy the oldest ripple is cut short."""
        for ring in self._rings:
            if not ring.isVisible():
                return ring
        if len(self._rings) < self.POOL:
            self._rings.append(_Ring())
            return self._rings[-1]
        self._rings.append(self._rings.pop(0))
        return self._rings[-1]


class ScreenBorder(QObject):
    """A thin frame around the screen being operated, while a request runs (off by default).

    Four strips along the edges: the only screen-sized element of the app, and it covers
    three pixels at the edges and nothing else.
    """

    THICKNESS = 3

    def __init__(self, store: SettingsStore, parent: QObject | None = None):
        super().__init__(parent)
        self._store = store
        self._strips: list[_EffectWindow] = []
        self._running = False
        self._point: tuple[int, int] | None = None  # where the agent last pointed (physical px)

    def handle_event(self, event: object) -> None:
        if isinstance(event, TaskStarted):
            self._running, self._point = True, None
            self._place()
        elif isinstance(event, PointerFeedback):
            self._point = (event.x, event.y)
            self._place()
        elif isinstance(event, TaskFinished) or (isinstance(event, PhaseChanged) and event.phase not in _BUSY):
            self._running = False
            self.hide_now()
        elif isinstance(event, PhaseChanged):
            self._place()  # still running: comes back after hide_now() and follows a changed setting

    def hide_now(self) -> bool:
        visible = any(strip.isVisible() for strip in self._strips)
        for strip in self._strips:
            strip.hide()
        return visible

    def windows(self) -> list[QWidget]:
        return list(self._strips)

    def _place(self) -> None:
        boxes = coords.screen_boxes()
        if not self._running or not boxes or not self._store.get().show_screen_border:
            self.hide_now()
            return
        if self._point is not None:
            box = coords.box_for_native(boxes, *self._point)
        else:  # nothing clicked yet: the screen the user is on
            cursor = QCursor.pos()
            box = coords.box_for_logical(boxes, cursor.x(), cursor.y())
        x, y, width, height = box.area
        t = self.THICKNESS
        edges = (
            QRect(x, y, width, t),
            QRect(x, y + height - t, width, t),
            QRect(x, y + t, t, height - 2 * t),
            QRect(x + width - t, y + t, t, height - 2 * t),
        )
        while len(self._strips) < len(edges):
            self._strips.append(_EffectWindow())
        for strip, edge in zip(self._strips, edges):
            strip.set_color(theme.palette().accent)
            strip.setGeometry(edge)
            strip.show()
