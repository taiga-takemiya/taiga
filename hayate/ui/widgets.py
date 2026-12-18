"""Small widgets the panel is built from.

Everything here paints with ``theme.palette()`` at paint time and gets its text from
the caller; nothing in this module knows about the agent.
"""

from __future__ import annotations

import html
import math
import unicodedata
import weakref
from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QContextMenuEvent, QFontMetricsF, QGuiApplication, QInputMethodEvent, QKeyEvent, QKeySequence,
    QMouseEvent, QPainter, QPen, QTextCharFormat, QTextCursor, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QFrame, QHBoxLayout, QLabel, QLayout, QLayoutItem, QLineEdit, QMenu,
    QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QStyle, QStyleOptionButton, QStylePainter,
    QToolTip, QVBoxLayout, QWidget,
)

from . import icons, strings as S, theme

_KEYBOARD_FOCUS = (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.ShortcutFocusReason)


def set_tone(label: QWidget, tone: str) -> None:
    """Switch the ``tone`` a style-sheet rule keys on (muted, accent, ok, warn, danger or "")."""
    if label.property("tone") != tone:
        label.setProperty("tone", tone)
        label.style().unpolish(label)
        label.style().polish(label)


_TIP_WIDTH = 80  # tool tip line length in half-width characters (a full-width one counts two): about 500 px


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def _tip_lines(line: str) -> list[str]:
    """Break one long line for a tool tip, after a space when there is one in reach."""
    lines: list[str] = []
    start, space = 0, -1
    for index, char in enumerate(line):
        if char == " ":
            space = index
        if index > start and _width(line[start:index + 1]) > _TIP_WIDTH:
            cut = space + 1 if space > start else index
            lines.append(line[start:cut].rstrip())
            start, space = cut, -1
    lines.append(line[start:])
    return lines


def plain_tip(text: str) -> str:
    """A tool tip that shows ``text`` as it is.

    Qt renders a tool tip as rich text when it looks like markup, and the text of steps,
    requests and options comes from the model or the user (untrusted): it is escaped so
    that it is never interpreted. Qt would also squeeze short rich text into a narrow box,
    so the lines are laid out here (kept as they are, long ones broken) and not wrapped by Qt.
    """
    if not text:
        return ""
    body = html.escape("\n".join(part for line in text.split("\n") for part in _tip_lines(line)))
    return f"<p style='white-space:pre'>{body}</p>"


def button(text: str, kind: str = "", *, focusable: bool = True) -> QPushButton:
    """A push button; ``kind`` is "" (secondary), "primary", "danger" or "quiet"."""
    result = QPushButton(text)
    result.setProperty("kind", kind)
    result.setAutoDefault(False)
    result.setCursor(Qt.CursorShape.PointingHandCursor)
    if not focusable:
        result.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    return result


def refresh_layout(layout: QLayout) -> None:
    """Forget every size cached in ``layout`` and in everything below it.

    Qt brings nested layouts up to date when the event loop next activates them. The
    panel sizes itself right after its content changed, so it measures through this
    first; otherwise it would read the heights of the previous content.
    """
    for index in range(layout.count()):
        item = layout.itemAt(index)
        child = item.layout()
        if child is not None:
            refresh_layout(child)
            continue
        widget = item.widget()
        if widget is not None and widget.layout() is not None:
            refresh_layout(widget.layout())
            widget.updateGeometry()  # drops the size the parent layout remembers for this widget
    layout.invalidate()


def fresh_height(widget: QWidget, width: int) -> int:
    """The height the layout of ``widget`` needs at ``width``, measured anew."""
    layout = widget.layout()
    refresh_layout(layout)
    return layout.totalHeightForWidth(width) if layout.hasHeightForWidth() else layout.totalSizeHint().height()


# ====================================================================== painted basics
class Line(QWidget):
    """A one-pixel separator in the border colour."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedHeight(1)

    def paintEvent(self, _event: object) -> None:
        QPainter(self).fillRect(self.rect(), QColor(theme.palette().border))


class RoundBox(QWidget):
    """A rounded rectangle behind its children; colours are looked up when painting."""

    def __init__(
        self,
        fill: Callable[[theme.Palette], str],
        border: Callable[[theme.Palette], str] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._fill = fill
        self._border = border
        self.radius = theme.RADIUS  # never more than half the box's height when painted

    def paintEvent(self, _event: object) -> None:
        p = theme.palette()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(QColor(self._fill(p)))
        radius = min(self.radius, self.height() / 2)
        if self._border is not None:
            painter.setPen(QPen(QColor(self._border(p)), 1.0))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)


class IconView(QWidget):
    """One painted icon in a text tone."""

    def __init__(self, name: str, tone: str = "muted", size: int = 16, parent: QWidget | None = None):
        super().__init__(parent)
        self._name = name
        self._tone = tone
        self.setFixedSize(size, size)

    def set_icon(self, name: str, tone: str | None = None) -> None:
        self._name = name
        if tone is not None:
            self._tone = tone
        self.update()

    def paintEvent(self, _event: object) -> None:
        painter = QPainter(self)
        icons.paint(painter, self._name, QRectF(self.rect()), theme.palette().tone(self._tone))


class _Animated(QWidget):
    """Base for widgets with a repaint timer that only runs while they are visible and active."""

    def __init__(self, interval_ms: int, parent: QWidget | None = None):
        super().__init__(parent)
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._tick)
        self._animating = False

    def _set_animating(self, on: bool) -> None:
        self._animating = on
        self._sync_timer()

    def _sync_timer(self) -> None:
        run = self._animating and self.isVisible()
        if run and not self._timer.isActive():
            self._timer.start()
        elif not run and self._timer.isActive():
            self._timer.stop()

    def _tick(self) -> None:
        self.update()

    def showEvent(self, event: object) -> None:
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event: object) -> None:
        super().hideEvent(event)
        self._sync_timer()


class StatusDot(_Animated):
    """The phase indicator: a coloured dot, optionally with a pulsing halo."""

    PERIOD_MS = {"slow": 1500, "fast": 750}

    def __init__(self, parent: QWidget | None = None):
        super().__init__(50, parent)
        self._tone = "muted"
        self._pulse = ""
        self._elapsed = 0
        self.setFixedSize(16, 16)

    @property
    def tone(self) -> str:
        return self._tone

    @property
    def pulse(self) -> str:
        return self._pulse

    def set_state(self, tone: str, pulse: str = "") -> None:
        """``pulse`` is "", "slow" or "fast"."""
        if (tone, pulse) == (self._tone, self._pulse):
            return
        self._tone, self._pulse = tone, pulse
        self._elapsed = 0
        self._set_animating(bool(pulse))
        self.update()

    def _tick(self) -> None:
        self._elapsed = (self._elapsed + self._timer.interval()) % self.PERIOD_MS.get(self._pulse, 1500)
        self.update()

    def paintEvent(self, _event: object) -> None:
        color = theme.palette().tone(self._tone)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        centre = QPointF(self.width() / 2, self.height() / 2)
        if self._pulse:
            t = self._elapsed / self.PERIOD_MS[self._pulse]
            halo = QColor(color)
            halo.setAlphaF(0.45 * (1.0 - t))
            painter.setBrush(halo)
            painter.drawEllipse(centre, 4.0 + 4.0 * t, 4.0 + 4.0 * t)
        painter.setBrush(color)
        painter.drawEllipse(centre, 4.0, 4.0)


def paint_spinner(painter: QPainter, rect: QRectF, color: QColor, angle: float, width: float = 1.8) -> None:
    """A three-quarter arc rotated by ``angle`` degrees."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    inset = width / 2 + 0.5
    painter.drawArc(rect.adjusted(inset, inset, -inset, -inset), int(-angle * 16), 270 * 16)
    painter.restore()


class IconButton(QAbstractButton):
    """A square button showing one painted icon; flat with a hover background, or filled."""

    def __init__(
        self, icon_name: str, tooltip: str = "", *, size: int = theme.ICON_BUTTON, icon_size: int = 16,
        fill: str = "", parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._icon = icon_name
        self._icon_size = icon_size
        self._fill = fill  # "" (flat), "accent" or "danger"
        self._keyboard_focus = False
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.set_tip(tooltip)

    @property
    def icon_name(self) -> str:
        return self._icon

    @property
    def fill(self) -> str:
        return self._fill

    def set_tip(self, text: str) -> None:
        self.setToolTip(text)
        self.setAccessibleName(text)

    def set_icon(self, icon_name: str, fill: str | None = None) -> None:
        self._icon = icon_name
        if fill is not None:
            self._fill = fill
        self.update()

    def sizeHint(self) -> QSize:
        return self.size()

    def focusInEvent(self, event: object) -> None:
        self._keyboard_focus = event.reason() in _KEYBOARD_FOCUS
        super().focusInEvent(event)

    def focusOutEvent(self, event: object) -> None:
        self._keyboard_focus = False
        super().focusOutEvent(event)

    def _colors(self) -> tuple[QColor | None, QColor]:
        """Background (None = nothing) and icon colour for the current state."""
        p = theme.palette()
        hovered = self.underMouse() and self.isEnabled()
        if self._fill:
            if not self.isEnabled():
                return QColor(p.surface), QColor(p.disabled)
            base = p.accent_fill if self._fill == "accent" else p.danger_fill
            if self.isDown():
                base = p.fill_pressed(base)
            elif hovered:
                base = p.fill_hover(base)
            return QColor(base), QColor(p.on_fill)
        if not self.isEnabled():
            return None, QColor(p.disabled)
        if self.isDown():
            return QColor(p.pressed), QColor(p.on_hover)
        if hovered:
            return QColor(p.hover), QColor(p.on_hover)
        return None, QColor(p.muted)

    def _outlined(self) -> bool:
        """High contrast: a filled button keeps the theme's fill under the pointer; an outline marks it."""
        return theme.palette().high_contrast and bool(self._fill) and self.isEnabled() and (self.isDown() or self.underMouse())

    def _paint_frame(self, painter: QPainter, background: QColor | None) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        radius = min(self.width(), self.height()) / 2  # round
        if background is not None:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(background)
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)
        if (self._keyboard_focus and self.hasFocus()) or self._outlined():
            ring = theme.palette().fill_ring if self._fill else theme.palette().accent
            painter.setPen(QPen(QColor(ring), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0), radius - 1, radius - 1)

    def _icon_rect(self) -> QRectF:
        s = self._icon_size
        return QRectF((self.width() - s) / 2, (self.height() - s) / 2, s, s)

    def paintEvent(self, _event: object) -> None:
        background, color = self._colors()
        painter = QPainter(self)
        self._paint_frame(painter, background)
        icons.paint(painter, self._icon, self._icon_rect(), color)


class MicButton(IconButton):
    """The microphone button; its look follows ``VoiceInput.state`` and the input level."""

    _SPINNING = ("loading", "transcribing", "downloading")

    def __init__(self, parent: QWidget | None = None):
        super().__init__("mic", S.TIP_MIC, size=32, parent=parent)
        self._state = "off"
        self._level = 0.0
        self._angle = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._spin)

    @property
    def state(self) -> str:
        return self._state

    @property
    def level(self) -> float:
        return self._level

    def set_state(self, state: str) -> None:
        self._state = state
        self._level = 0.0
        tips = {"listening": S.TIP_MIC_STOP, "off": S.TIP_MIC_NEEDS_MODEL, "needs_model": S.TIP_MIC_NEEDS_MODEL}
        self.set_tip(S.TIP_MIC_BUSY if state in self._SPINNING else tips.get(state, S.TIP_MIC))
        self._sync_timer()
        self.update()

    def set_level(self, level: float) -> None:
        self._level = min(max(level, 0.0), 1.0)
        if self._state == "listening":
            self.update()

    def _sync_timer(self) -> None:
        run = self._state in self._SPINNING and self.isVisible()
        if run and not self._timer.isActive():
            self._timer.start()
        elif not run and self._timer.isActive():
            self._timer.stop()

    def _spin(self) -> None:
        self._angle = (self._angle + 24.0) % 360.0
        self.update()

    def showEvent(self, event: object) -> None:
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event: object) -> None:
        super().hideEvent(event)
        self._sync_timer()

    def paintEvent(self, _event: object) -> None:
        p = theme.palette()
        painter = QPainter(self)
        if self._state == "listening":
            self._paint_frame(painter, QColor(p.accent_fill))
            ring = QColor(p.on_fill)
            ring.setAlphaF(0.30)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ring)
            radius = 8.0 + 6.0 * self._level
            painter.drawEllipse(QPointF(self.width() / 2, self.height() / 2), radius, radius)
            icons.paint(painter, "mic", self._icon_rect(), QColor(p.on_fill))
            return
        background, color = self._colors()
        self._paint_frame(painter, background)
        if self._state in self._SPINNING:
            # On the highlight a high-contrast theme marks hover with, its hyperlink colour may not read.
            spinner = color if p.high_contrast and background is not None else QColor(p.accent)
            paint_spinner(painter, self._icon_rect(), spinner, self._angle)
        else:
            icons.paint(painter, "mic", self._icon_rect(), color)


class ElidedLabel(QWidget):
    """One line of text, cut with "…" when it does not fit (the full text is the tool tip then)."""

    def __init__(
        self, text: str = "", *, tone: str = "text", point_size: float = theme.BASE_PT, bold: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._text = text
        self._tone = tone
        self.setFont(theme.ui_font(point_size, bold=bold))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self.updateGeometry()
            self.update()

    def set_tone(self, tone: str) -> None:
        if tone != self._tone:
            self._tone = tone
            self.update()

    @property
    def tone(self) -> str:
        return self._tone

    def _line_height(self) -> int:
        return math.ceil(QFontMetricsF(self.font()).height())

    def sizeHint(self) -> QSize:
        return QSize(math.ceil(QFontMetricsF(self.font()).horizontalAdvance(self._text)) + 1, self._line_height())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self._line_height())

    def _shown(self) -> str:
        return QFontMetricsF(self.font()).elidedText(self._text, Qt.TextElideMode.ElideRight, self.width())

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.ToolTip and not self.toolTip():
            if self._shown() != self._text:
                QToolTip.showText(event.globalPos(), plain_tip(self._text), self)
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().event(event)

    def paintEvent(self, _event: object) -> None:
        painter = QPainter(self)
        painter.setPen(theme.palette().tone(self._tone))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._shown())


_LINE_BREAK = "\u2028"  # LINE SEPARATOR: how a QTextLayout is told to start a new line


def _utf16_slice(text: str, start: int, end: int) -> str:
    """Slice by UTF-16 offsets, which is what Qt's text layout counts in."""
    return text.encode("utf-16-le")[2 * start: 2 * end].decode("utf-16-le", "ignore")


class TextBlock(QWidget):
    """Plain text that wraps anywhere, is exactly as tall as its lines and can be selected.

    QLabel cannot break a long path or command without spaces, which would force the
    panel wider than it is allowed to be; this lays the text out itself.
    """

    _selection_owner: "weakref.ref[TextBlock] | None" = None
    selection_changed = Signal()  # some text became selected, or nothing is selected any more

    def __init__(
        self, text: str = "", *, tone: str = "text", point_size: float = theme.BASE_PT, bold: bool = False,
        max_lines: int = 0, selectable: bool = True, parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._tone = tone
        self._max_lines = max_lines
        self._selectable = selectable and not max_lines
        self._text = ""
        self._layout = QTextLayout()
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self._layout.setTextOption(option)
        self._laid_out_for = -1
        self._height = 0
        self._last_line = ""  # elided text of the last line when lines were cut, else ""
        self._line_height = 0  # measured on first use
        self._selection: tuple[int, int] | None = None  # anchor and position, UTF-16 offsets
        self.setFont(theme.ui_font(point_size, bold=bold))
        self._layout.setFont(self.font())
        # "Preferred", not "Fixed" or "Minimum": those make layouts and scroll areas treat the height of
        # sizeHint() as a limit, and that height is for a guessed width, not for the real one.
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        if self._selectable:
            self.setCursor(Qt.CursorShape.IBeamCursor)
            self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.set_text(text)

    # ---------------------------------------------------------------- content
    def text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        if text == self._text and self._laid_out_for != -1:
            return
        self._text = text
        self._layout.setText(text.replace("\n", _LINE_BREAK))
        self._set_selection(None)
        self._laid_out_for = -1
        self.updateGeometry()
        self.update()

    def set_tone(self, tone: str) -> None:
        if tone != self._tone:
            self._tone = tone
            self.update()

    @property
    def tone(self) -> str:
        return self._tone

    @property
    def truncated(self) -> bool:
        """True when ``max_lines`` cut the text at the current width."""
        self._lay_out(self.width())
        return bool(self._last_line)

    def line_height(self) -> int:
        """Height of one laid-out line (what the layout really uses, which is not always the font's line spacing)."""
        if self._line_height == 0:
            probe = QTextLayout("あ", self.font())
            probe.beginLayout()
            line = probe.createLine()
            probe.endLayout()
            self._line_height = max(1, math.ceil(line.height()))
        return self._line_height

    # ----------------------------------------------------------------- layout
    def _lay_out(self, width: int) -> None:
        width = max(width, 1)
        if width == self._laid_out_for:
            return
        self._laid_out_for = width
        self._last_line = ""
        layout = self._layout
        layout.beginLayout()
        y = 0.0
        count = 0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            line.setPosition(QPointF(0.0, y))
            y += line.height()
            count += 1
            if self._max_lines and count == self._max_lines:
                rest = _utf16_slice(layout.text(), line.textStart(), 1 << 30)
                if len(rest.encode("utf-16-le")) // 2 > line.textLength():
                    flat = " ".join(rest.replace(_LINE_BREAK, " ").split())
                    self._last_line = QFontMetricsF(self.font()).elidedText(flat, Qt.TextElideMode.ElideRight, width)
                break
        layout.endLayout()
        self._height = max(math.ceil(y), self.line_height())

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        self._lay_out(width)
        return self._height

    def sizeHint(self) -> QSize:
        natural = math.ceil(QFontMetricsF(self.font()).horizontalAdvance(self._text.split("\n")[0])) + 1
        width = min(max(natural, 40), 320)
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:
        return QSize(24, self.line_height())

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)
        self.update()

    # ---------------------------------------------------------------- painting
    def paintEvent(self, _event: object) -> None:
        self._lay_out(self.width())
        palette = theme.palette()
        painter = QPainter(self)
        painter.setPen(palette.tone(self._tone))
        layout = self._layout
        if self._last_line:
            for i in range(layout.lineCount() - 1):
                layout.lineAt(i).draw(painter, QPointF(0.0, 0.0))
            last = layout.lineAt(layout.lineCount() - 1)
            painter.setFont(self.font())
            painter.drawText(QPointF(0.0, last.y() + last.ascent()), self._last_line)
            return
        selections = []
        if self._selection is not None and self._selection[0] != self._selection[1]:
            mark = QTextLayout.FormatRange()
            mark.start = min(self._selection)
            mark.length = abs(self._selection[1] - self._selection[0])
            fmt = QTextCharFormat()
            fmt.setBackground(QColor(palette.accent_fill))
            fmt.setForeground(QColor(palette.on_fill))
            mark.format = fmt
            selections.append(mark)
        layout.draw(painter, QPointF(0.0, 0.0), selections)

    # --------------------------------------------------------------- selection
    def has_selection(self) -> bool:
        return self._selection is not None and self._selection[0] != self._selection[1]

    def _set_selection(self, selection: tuple[int, int] | None) -> None:
        had = self.has_selection()
        self._selection = selection
        if self.has_selection() != had:
            self.selection_changed.emit()

    def selected_text(self) -> str:
        if self._selection is None:
            return ""
        return _utf16_slice(self._layout.text(), min(self._selection), max(self._selection)).replace(_LINE_BREAK, "\n")

    def select_all(self) -> None:
        self._take_selection()
        self._set_selection((0, len(self._layout.text().encode("utf-16-le")) // 2))
        self.update()

    def clear_selection(self) -> None:
        if self._selection is not None:
            self._set_selection(None)
            self.update()

    def copy(self) -> None:
        """Copy the selection, or the whole text when nothing is selected."""
        QGuiApplication.clipboard().setText(self.selected_text() or self._text)

    def _take_selection(self) -> None:
        """Only one text block shows a selection at a time."""
        owner = TextBlock._selection_owner() if TextBlock._selection_owner is not None else None
        if owner is not None and owner is not self:
            owner.clear_selection()
        TextBlock._selection_owner = weakref.ref(self)

    def _offset_at(self, pos: QPointF) -> int:
        self._lay_out(self.width())
        layout = self._layout
        for i in range(layout.lineCount()):
            line = layout.lineAt(i)
            if pos.y() < line.y() + line.height() or i == layout.lineCount() - 1:
                return line.xToCursor(pos.x())
        return 0

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self._selectable or event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self._take_selection()
        offset = self._offset_at(event.position())
        self._set_selection((offset, offset))
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._selectable or self._selection is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return super().mouseMoveEvent(event)
        self._set_selection((self._selection[0], self._offset_at(event.position())))
        self.update()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if not self._selectable:
            return super().mouseDoubleClickEvent(event)
        self.select_all()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._selectable and event.matches(QKeySequence.StandardKey.Copy):
            self.copy()
        elif self._selectable and event.matches(QKeySequence.StandardKey.SelectAll):
            self.select_all()
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        if not self._selectable:
            return super().contextMenuEvent(event)
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        menu.addAction(S.MENU_COPY, self.copy)
        menu.addAction(S.MENU_SELECT_ALL, self.select_all)
        menu.popup(event.globalPos())


class ScrollText(QScrollArea):
    """A ``TextBlock`` that starts to scroll once it is taller than ``max_lines`` (or a pixel limit)."""

    def __init__(
        self, text: str = "", *, max_lines: int = 6, tone: str = "text", point_size: float = theme.BASE_PT,
        bold: bool = False, parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.block = TextBlock(text, tone=tone, point_size=point_size, bold=bold)
        self._max_lines = max_lines
        self._limit: int | None = None
        self._min_lines = 1
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWidget(self.block)
        self.block.setAutoFillBackground(False)  # setWidget() switched it on
        self.viewport().setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)  # see TextBlock
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def text(self) -> str:
        return self.block.text()

    def set_text(self, text: str) -> None:
        self.block.set_text(text)
        self.updateGeometry()

    def set_limit(self, pixels: int | None, min_lines: int = 1) -> None:
        """Lower the height at which scrolling starts (None = only ``max_lines`` applies).

        The limit is rounded down to whole lines (no line is cut in half) and never goes
        below ``min_lines``.
        """
        if (pixels, min_lines) != (self._limit, self._min_lines):
            self._limit, self._min_lines = pixels, min_lines
            self.updateGeometry()

    def _cap(self) -> int:
        line = self.block.line_height()
        lines = self._max_lines
        if self._limit is not None:
            lines = min(lines, max(self._limit // line, self._min_lines, 1))
        return lines * line

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return min(self.block.heightForWidth(width), self._cap())

    def sizeHint(self) -> QSize:
        hint = self.block.sizeHint()
        return QSize(hint.width(), min(hint.height(), self._cap()))

    def minimumSizeHint(self) -> QSize:
        return QSize(24, self.block.line_height())


# ============================================================================= editors
class _ImeAware:
    """Mixin for text inputs: remembers whether an input-method composition is in progress.

    Japanese users confirm a conversion with Enter, so Enter must not send while the
    pre-edit string is not empty.
    """

    _preedit = ""

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        self._preedit = event.preeditString()
        super().inputMethodEvent(event)  # type: ignore[misc]

    def focusOutEvent(self, event: object) -> None:
        self._preedit = ""
        super().focusOutEvent(event)  # type: ignore[misc]

    @property
    def composing(self) -> bool:
        return bool(self._preedit)


_EDITING_KEYS = (
    QKeySequence.StandardKey.Paste, QKeySequence.StandardKey.Cut, QKeySequence.StandardKey.Undo,
    QKeySequence.StandardKey.Redo, QKeySequence.StandardKey.DeleteStartOfWord, QKeySequence.StandardKey.DeleteEndOfWord,
)


def join_text(existing: str, added: str) -> str:
    """Append recognised speech to typed text (a space only between two Latin words)."""
    if not existing:
        return added
    if existing[-1].isascii() and existing[-1].isalnum() and added[:1].isascii() and added[:1].isalnum():
        return f"{existing} {added}"
    return existing + added


class RequestEdit(_ImeAware, QPlainTextEdit):
    """The request field: Enter sends, Shift+Enter breaks the line, grows from one to four lines."""

    submitted = Signal()
    pressed = Signal()  # mouse press inside the field
    height_changed = Signal()
    refused_input = Signal()  # a key that would change the text came while speech was being shown

    MAX_LINES = 4
    MARGIN = 1  # around the text; outside the viewport, so a scrolled field shows no sliver of the line above

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("RequestEdit")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet("QPlainTextEdit#RequestEdit { border: none; padding: 0; background: transparent; }")
        self.viewport().setAutoFillBackground(False)
        # The text area is exactly a whole number of lines high and starts on a line boundary
        # when it scrolls: a document margin would be drawn into by the line above it.
        self.document().setDocumentMargin(0)
        self.setViewportMargins(self.MARGIN, self.MARGIN, self.MARGIN, self.MARGIN)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTabChangesFocus(True)
        self.setPlaceholderText(S.PLACEHOLDER)
        self._last_request = ""
        self._interim_base: str | None = None  # the typed text while interim speech is shown after it
        self._interim_start = 0
        self._fitting = False
        self._line_limit = self.MAX_LINES  # lines shown before the field scrolls (see set_line_limit)
        self._hints: tuple[str, ...] = (S.PLACEHOLDER,)  # the hint and its shorter forms (see set_placeholder)
        self._hint_lines_at: tuple[object, dict[str, int]] = (None, {})  # lines of each form, for (width, font)
        self._placeholder_count: tuple[str, int] | None = None  # the hint shown and its lines, as last measured
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self.textChanged.connect(self._fit_height)
        self._fit_height()

    # ---------------------------------------------------------------- content
    def text(self) -> str:
        """The typed text (interim speech is not part of it)."""
        return self._interim_base if self._interim_base is not None else self.toPlainText()

    def has_text(self) -> bool:
        return bool(self.text().strip())

    def set_text(self, text: str) -> None:
        self.clear_interim()
        self.setPlainText(text)
        self.moveCursor(QTextCursor.MoveOperation.End)

    def remember(self, text: str) -> None:
        """Keep a sent request so that Up in the empty field brings it back."""
        self._last_request = text

    def set_interim(self, text: str) -> None:
        """Show not-yet-final speech after the typed text, in the muted colour."""
        if self._interim_base is None:
            self._interim_base = self.toPlainText()
            self._interim_start = self.document().characterCount() - 1
            self.setReadOnly(True)
            self.setUndoRedoEnabled(False)
        cursor = self._interim_cursor()
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(theme.palette().muted))
        cursor.insertText(text, fmt)
        self.moveCursor(QTextCursor.MoveOperation.End)

    def clear_interim(self) -> None:
        if self._interim_base is None:
            return
        self._interim_cursor().removeSelectedText()
        self._interim_base = None
        self.setReadOnly(False)
        self.setUndoRedoEnabled(True)
        self.setCurrentCharFormat(QTextCharFormat())
        self.moveCursor(QTextCursor.MoveOperation.End)

    def _interim_cursor(self) -> QTextCursor:
        cursor = QTextCursor(self.document())
        cursor.setPosition(self._interim_start)
        cursor.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
        return cursor

    # ------------------------------------------------------------------ height
    def _line_height(self) -> float:
        layout = self.document().firstBlock().layout()
        if layout is not None and layout.lineCount() > 0:
            return layout.lineAt(0).height()
        return math.ceil(QFontMetricsF(self.font()).lineSpacing())

    def set_placeholder(self, text: str, *shorter: str) -> None:
        """The hint shown in the empty field, and shorter forms of it (the most wanted first).

        The empty field is as tall as its hint, up to ``MAX_LINES`` (or the limit the panel
        set). A hint never shows cut off: when it needs more lines than that (a narrow panel,
        or a panel that needs the room), the first shorter form that fits is shown instead.
        """
        hints = (text, *shorter)
        if hints != self._hints:
            self._hints = hints
            self._choose_hint()  # also while there is text: it shows as soon as the field is empty
            self._fit_height()

    def _hint_lines(self, text: str) -> int:
        """Lines of a hint as Qt draws it in the empty field (word wrap at the viewport width).

        Measured while the field is on screen; a hidden field may never have had its real
        width, so it keeps the counts it had (and is measured again when it is shown).
        Counting stops once past ``MAX_LINES``.
        """
        measured_for, known = self._hint_lines_at
        if not self.isVisible():
            return known.get(text, text.count("\n") + 1)
        width = max(self.viewport().width(), 1)
        if measured_for != (width, self.font().key()):
            known = {}
            self._hint_lines_at = ((width, self.font().key()), known)
        if text in known:
            return known[text]
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WordWrap)
        count = 0
        for paragraph in text.split("\n"):
            layout = QTextLayout(paragraph, self.font())
            layout.setTextOption(option)
            layout.beginLayout()
            while count <= self.MAX_LINES:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(width)
                count += 1
            layout.endLayout()
        if len(known) > 32:
            known.clear()
        known[text] = count
        return count

    def _placeholder_lines(self) -> int:
        """Lines of the hint shown now."""
        return self._hint_lines(self.placeholderText())

    def _choose_hint(self) -> int:
        """Show the first form of the hint that fits in the lines the field may show; its lines."""
        limit = min(self._line_limit, self.MAX_LINES)
        chosen = next((text for text in self._hints if self._hint_lines(text) <= limit), self._hints[-1])
        if chosen != self.placeholderText():
            self.setPlaceholderText(chosen)
        count = self._hint_lines(chosen)
        self._placeholder_count = (chosen, count)
        return count

    def _line_count(self) -> int:
        """Lines on screen, wrapped ones included; stops counting once past the maximum."""
        if self.document().isEmpty() and any(self._hints):
            return max(1, min(self._choose_hint(), self.MAX_LINES))
        layout = self.document().documentLayout()
        count = 0
        block = self.document().firstBlock()
        while block.isValid() and count <= self.MAX_LINES:
            layout.blockBoundingRect(block)  # lays the block out if the text just changed
            count += max(1, block.layout().lineCount())
            block = block.next()
        return max(1, count)

    def shown_lines(self) -> int:
        """Lines the field shows now (the rest scrolls)."""
        return min(self._line_count(), self._line_limit)

    def set_line_limit(self, lines: int) -> None:
        """Show at most ``lines`` lines (1 to ``MAX_LINES``) before the field scrolls.

        For the panel on a screen that is too small for everything at once. The height
        changes without ``height_changed``: the caller is in the middle of its layout.
        """
        lines = max(1, min(lines, self.MAX_LINES))
        if lines != self._line_limit:
            self._line_limit = lines
            self._fit_height(quiet=True)

    def _fit_height(self, *_args: object, quiet: bool = False) -> None:
        if self._fitting:  # laying out a block reports a new document size, which calls this again
            return
        self._fitting = True
        try:
            lines = self._line_count()
        finally:
            self._fitting = False
        limit = self._line_limit
        scrolls = lines > limit and not self.document().isEmpty()  # the hint in an empty field never scrolls
        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded if scrolls else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        height = math.ceil(min(lines, limit) * self._line_height()) + 2 * self.MARGIN
        if height != self.maximumHeight():
            self.setFixedHeight(height)
            if not quiet:
                self.height_changed.emit()

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)
        self._fit_height()
        self.ensureCursorVisible()  # a field that got lower keeps showing the line being typed

    def showEvent(self, event: object) -> None:
        super().showEvent(event)
        self._fit_height()  # the hint may have changed while the field was hidden

    def background(self) -> str:
        """The colour behind the text (the field box paints it; see ``RequestBox``)."""
        p = theme.palette()
        return p.field if self.isEnabled() else p.surface

    def first_line_top(self) -> float:
        """Where the first whole line starts in the viewport: 0, or a pixel lower while it scrolls."""
        block = self.firstVisibleBlock()
        if not block.isValid() or block.layout() is None:
            return 0.0
        top = self.blockBoundingGeometry(block).translated(self.contentOffset()).top()
        layout = block.layout()
        for index in range(layout.lineCount()):
            y = top + layout.lineAt(index).y()
            if y > -0.01:
                return y
        return 0.0

    def paintEvent(self, event: object) -> None:
        super().paintEvent(event)
        # Scrolled into a wrapped line, Qt puts the top of the view at the natural bottom of
        # the line above (glyph height, not the rounded line height): up to a pixel of that
        # line's descenders would show above the first line. Cover it.
        strip = self.first_line_top()
        if 0.0 < strip < self._line_height():
            painter = QPainter(self.viewport())
            painter.fillRect(QRectF(0.0, 0.0, self.viewport().width(), strip), QColor(self.background()))

    # ------------------------------------------------------------------- input
    def _would_edit(self, event: QKeyEvent) -> bool:
        """Would this key change the text (typing, deleting, pasting, undoing)?"""
        if any(event.matches(key) for key in _EDITING_KEYS):
            return True
        if event.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return True
        text = event.text()
        return bool(text) and text.isprintable()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if self._interim_base is not None and self._would_edit(event):
            # Speech is being shown after the typed text: the field takes no typing now.
            # Say so instead of swallowing the keys without a word.
            event.accept()
            self.refused_input.emit()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self.composing or self.isReadOnly():
                event.accept()  # the input method is confirming a conversion: not a send
            elif event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.textCursor().insertBlock()
                self.ensureCursorVisible()
            else:
                self.submitted.emit()
            return
        if key == Qt.Key.Key_Up and not self.toPlainText() and self._last_request and not self.composing:
            self.set_text(self._last_request)
            return
        if key == Qt.Key.Key_Escape:
            event.ignore()  # the panel decides (hide when idle)
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.pressed.emit()
        super().mousePressEvent(event)


class RequestBox(RoundBox):
    """The rounded field around ``RequestEdit``; shows the focus ring."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(lambda _p: self.edit.background(), self._border_color, parent)
        self.edit = RequestEdit()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 8, 6)
        layout.addWidget(self.edit)
        self.radius = theme.PILL
        self.edit.installEventFilter(self)
        self.setCursor(Qt.CursorShape.IBeamCursor)

    def _border_color(self, p: theme.Palette) -> str:
        return p.accent if self.edit.hasFocus() and self.edit.isEnabled() else p.border

    def eventFilter(self, watched: object, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut, QEvent.Type.EnabledChange):
            self.update()
        return False

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.edit.pressed.emit()
        if self.edit.isEnabled():
            self.edit.setFocus(Qt.FocusReason.MouseFocusReason)


class AnswerEdit(_ImeAware, QLineEdit):
    """One-line answer field of the question card; Enter sends unless a conversion is in progress."""

    submitted = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not self.composing:
                self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


# ================================================================================ drag
class DragArea(QWidget):
    """A surface the window is dragged by; a press and release without movement is a click."""

    clicked = Signal()
    drag_started = Signal(QPoint)  # global position where the button went down
    drag_moved = Signal(QPoint)  # current global position
    drag_finished = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._press: QPoint | None = None
        self._dragging = False

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.globalPosition().toPoint()
            self._dragging = False
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._press is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return
        pos = event.globalPosition().toPoint()
        if not self._dragging and (pos - self._press).manhattanLength() >= QApplication.startDragDistance():
            self._dragging = True
            self.drag_started.emit(self._press)
        if self._dragging:
            self.drag_moved.emit(pos)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._press is None:
            return
        dragging, self._press, self._dragging = self._dragging, None, False
        if dragging:
            self.drag_finished.emit()
        else:
            self.clicked.emit()


# ============================================================================== layout
class FlowLayout(QLayout):
    """Left-to-right layout that wraps to the next row (for the option buttons of a question)."""

    def __init__(self, parent: QWidget | None = None, spacing: int = 6):
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._gap = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        return size

    def _arrange(self, rect: QRect, *, apply: bool) -> int:
        x, y, row_height = rect.x(), rect.y(), 0
        for item in self._items:
            hint = item.sizeHint()
            width = min(hint.width(), rect.width())
            # An item that wraps its text (a long option) is as tall as its lines at this width.
            height = item.heightForWidth(width) if item.hasHeightForWidth() else hint.height()
            if x > rect.x() and x + width > rect.right() + 1:
                x, y, row_height = rect.x(), y + row_height + self._gap, 0
            if apply:
                item.setGeometry(QRect(x, y, width, height))
            x += width + self._gap
            row_height = max(row_height, height)
        return y + row_height - rect.y()


# =============================================================================== cards
class Card(RoundBox):
    """A rounded surface for something that needs the user; its scrollable texts keep it short."""

    MIN_LINES = 2  # lines of each scrollable text that stay visible when the card is at its height limit

    def __init__(self, parent: QWidget | None = None):
        super().__init__(lambda p: p.surface, lambda p: p.border, parent)
        self.setObjectName("Card")
        self._body = QVBoxLayout(self)
        self._body.setContentsMargins(theme.PAD, 8, theme.PAD, 10)
        self._body.setSpacing(6)
        self._flex: ScrollText | None = None  # the text that scrolls first when the card must be shorter
        self._flex_after: list[ScrollText] = []  # texts that give way after it, in this order (full width each)

    def fit(self, width: int, max_height: int = theme.CARD_MAX_HEIGHT, min_lines: int | None = None) -> int:
        """Fix the height for ``width`` and return it.

        Natural height when that is at most ``max_height``; otherwise the scrollable texts
        get shorter one after the other, each down to ``min_lines`` (default: ``MIN_LINES``).
        A card whose other parts alone need more than ``max_height`` stays taller than it:
        buttons are never cut off.
        """
        if min_lines is None:
            min_lines = self.MIN_LINES
        parts = [part for part in (self._flex, *self._flex_after) if part is not None]
        for part in parts:
            part.set_limit(None)
        height = fresh_height(self, width)
        margins = self._body.contentsMargins()
        inner = width - margins.left() - margins.right()
        for part in parts:
            if height <= max_height:
                break
            if part.isHidden():
                continue
            part.set_limit(part.heightForWidth(inner) - (height - max_height), min_lines)
            height = fresh_height(self, width)
        self.setFixedHeight(height)
        return height

    def _button_row(self, *buttons: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(theme.GAP)
        row.addStretch(1)
        for item in buttons:
            row.addWidget(item)
        return row


def _tag(text: str, tone: str = "") -> QLabel:
    label = QLabel(text)
    label.setObjectName("Tag")
    label.setFont(theme.ui_font(theme.TINY_PT))
    label.setProperty("tone", tone)
    label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return label


def _press_focused_button(card: QWidget, event: QKeyEvent) -> bool:
    """Enter on a button of the card that has the keyboard focus presses it (Space already does).

    The focus is the window's own (the key came to this window); a button that takes no
    focus (the answers of a confirmation until ``focus_answer``) is never pressed this way.
    """
    if event.key() not in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        return False
    focused = card.window().focusWidget()
    if (
        isinstance(focused, QPushButton) and focused.isEnabled() and card.isAncestorOf(focused)
        and focused.focusPolicy() != Qt.FocusPolicy.NoFocus
    ):
        focused.click()
        return True
    return False


class ConfirmCard(Card):
    """Asks before a risky step.

    Nothing answers it by accident: its buttons take no keys, so typing meant for another
    window can never approve. Only when the user calls the panel with the summon hot key
    to answer by keyboard (``focus_answer``) do they take Tab, Space and Enter, and the
    focus starts on "やめる".
    """

    answered = Signal(int, bool)
    TITLE_LINES = 4  # a longer title (a long control name) scrolls

    def __init__(self, request_id: int, title: str, detail: str = "", source: str = "model", parent: QWidget | None = None):
        super().__init__(parent)
        self.request_id = request_id
        head = QHBoxLayout()
        head.addWidget(_tag(S.CONFIRM_TAG.get(source, S.CONFIRM_TAG["model"]), "warn" if source == "policy" else ""))
        head.addStretch(1)
        self._body.addLayout(head)
        self.title = ScrollText(title, max_lines=self.TITLE_LINES, bold=True)
        self._body.addWidget(self.title)
        self.detail = ScrollText(detail, max_lines=6)
        self.detail.setVisible(bool(detail.strip()))
        self._body.addWidget(self.detail)
        self._flex = self.detail
        self._flex_after = [self.title]
        self.deny = button(S.CONFIRM_DENY, focusable=False)
        self.approve = button(S.CONFIRM_APPROVE, "primary", focusable=False)
        self.deny.clicked.connect(lambda: self._answer(False))
        self.approve.clicked.connect(lambda: self._answer(True))
        self._body.addLayout(self._button_row(self.deny, self.approve))

    @property
    def waiting(self) -> bool:
        """Not answered yet."""
        return self.deny.isEnabled()

    def focus_answer(self) -> None:
        """Let the keyboard answer (Tab, Space, Enter), starting on the safe choice."""
        for item in (self.deny, self.approve):
            item.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        QWidget.setTabOrder(self.deny, self.approve)
        self.deny.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not _press_focused_button(self, event):
            super().keyPressEvent(event)

    def _answer(self, approved: bool) -> None:
        self.deny.setEnabled(False)
        self.approve.setEnabled(False)
        self.answered.emit(self.request_id, approved)


class OptionButton(QPushButton):
    """One answer the model offers; clicking it sends exactly that text.

    The text is the model's: an "&" is shown as it is (it never becomes a keyboard
    shortcut that could answer the question). A text too long for one line wraps, to at
    most ``MAX_LINES`` lines; a still longer one is cut in the middle with "…", so that its
    start and its end (where two options usually differ) both stay in sight. The card never
    gets wider than the panel, and all of the text is in the tool tip.
    """

    MIN_WIDTH = 48
    MAX_LINES = 3

    def __init__(self, option: str, parent: QWidget | None = None):
        super().__init__(option.replace("&", "&&"), parent)
        self.option = option
        self._flat = " ".join(option.split())  # one paragraph: the label wraps by itself
        self._lines: dict[int, list[str]] = {}  # lines for a text width
        self.setProperty("kind", "")
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # Preferred, not QPushButton's Minimum: layouts may make it narrower than its text;
        # it is then as tall as its wrapped lines.
        policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setToolTip(plain_tip(option))
        self.setAccessibleName(option)

    # ---------------------------------------------------------------- lines
    def _padding(self) -> QSize:
        """What the style adds around the text (border and padding)."""
        option = QStyleOptionButton()
        self.initStyleOption(option)
        probe = QSize(200, 200)  # large enough for no minimum size of the style to matter
        outer = self.style().sizeFromContents(QStyle.ContentsType.CT_PushButton, option, probe, self)
        return QSize(max(outer.width() - probe.width(), 0), max(outer.height() - probe.height(), 0))

    def _first_line(self, text: str, room: int, mode: QTextOption.WrapMode) -> tuple[int, float]:
        """End (UTF-16 offset) and natural width of the first line of ``text`` ``room`` pixels wide."""
        layout = QTextLayout(text, self.font())
        option = QTextOption()
        option.setWrapMode(mode)
        layout.setTextOption(option)
        layout.beginLayout()
        line = layout.createLine()
        line.setLineWidth(room)
        end, width = max(line.textLength(), 1), line.naturalTextWidth()
        layout.endLayout()
        return end, width

    def _wrap(self, text: str, room: int) -> list[str]:
        """``text`` in lines ``room`` pixels wide, broken between words (stops after ``MAX_LINES`` + 1 lines).

        A word longer than a whole line is broken anyway: it then starts right after the
        word before it instead of on a line of its own, so that no line is left nearly empty
        in front of it (a path such as C:\\Users\\... would leave "C:" alone on a line).
        """
        mode = QTextOption.WrapMode
        lines: list[str] = []
        rest = text
        while rest and len(lines) <= self.MAX_LINES:
            size = len(rest.encode("utf-16-le")) // 2
            end, _width = self._first_line(rest, room, mode.WrapAtWordBoundaryOrAnywhere)
            if end < size:
                following = _utf16_slice(rest, end, size).lstrip()
                _end, word_width = self._first_line(following, room, mode.WordWrap)  # its first word, whole
                if word_width > room:
                    end, _width = self._first_line(rest, room, mode.WrapAnywhere)
            lines.append(_utf16_slice(rest, 0, end).strip())
            rest = _utf16_slice(rest, end, size).lstrip()
        return lines or [""]

    def lines_for(self, room: int) -> list[str]:
        """The label's lines in a text area ``room`` pixels wide."""
        room = max(room, 1)
        cached = self._lines.get(room)
        if cached is not None:
            return cached
        text = self._flat
        lines = self._wrap(text, room)
        if len(lines) > self.MAX_LINES:
            # Keep as much of the start and of the end as fits in the lines, "…" between them.
            lines = self._wrap("…", room)
            low, high = 1, len(text) - 1
            while low <= high:
                keep = (low + high) // 2
                head, tail = text[: (keep + 1) // 2].rstrip(), text[len(text) - keep // 2:].lstrip()
                candidate = self._wrap(f"{head}…{tail}", room)
                if len(candidate) <= self.MAX_LINES:
                    lines, low = candidate, keep + 1
                else:
                    high = keep - 1
        if len(self._lines) > 32:
            self._lines.clear()
        self._lines[room] = lines
        return lines

    def _room(self, width: int) -> int:
        return width - self._padding().width()

    def _height_for_lines(self, count: int) -> int:
        option = QStyleOptionButton()
        self.initStyleOption(option)
        text_height = math.ceil(count * QFontMetricsF(self.font()).lineSpacing())
        size = self.style().sizeFromContents(QStyle.ContentsType.CT_PushButton, option, QSize(10, text_height), self)
        return size.height()

    # ----------------------------------------------------------------- sizes
    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        lines = len(self.lines_for(self._room(width)))
        return max(self._height_for_lines(lines), super().sizeHint().height())

    def sizeHint(self) -> QSize:
        return super().sizeHint()  # the whole text on one line

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(min(hint.width(), self.MIN_WIDTH), hint.height())

    def shown_text(self) -> str:
        """The label as drawn at the current width, one line per line (without "&" escaping)."""
        return "\n".join(self.lines_for(self._room(self.width())))

    def paintEvent(self, _event: object) -> None:
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = self.shown_text().replace("&", "&&")
        QStylePainter(self).drawControl(QStyle.ControlElement.CE_PushButton, option)


class QuestionCard(Card):
    """A question from the model: pick an option, type an answer, or dismiss it."""

    answered = Signal(int, object)  # the answer text, or None for "dismiss"
    MIN_LINES = 3  # the question is what the user must read

    def __init__(self, request_id: int, question: str, options: tuple[str, ...] = (), parent: QWidget | None = None):
        super().__init__(parent)
        self.request_id = request_id
        head = QHBoxLayout()
        head.addWidget(_tag(S.QUESTION_TAG))
        head.addStretch(1)
        self.dismiss = button(S.QUESTION_DISMISS, "quiet")
        self.dismiss.clicked.connect(lambda: self._answer(None))
        head.addWidget(self.dismiss)
        self._body.addLayout(head)
        self.question = ScrollText(question, max_lines=5)
        self._body.addWidget(self.question)
        self._flex = self.question

        self.option_buttons: list[OptionButton] = []
        if options:
            flow = FlowLayout()
            for option in options:
                choice = OptionButton(option)
                choice.clicked.connect(lambda _checked=False, text=option: self._answer(text))
                flow.addWidget(choice)
                self.option_buttons.append(choice)
            self._body.addLayout(flow)

        row = QHBoxLayout()
        row.setSpacing(theme.GAP)
        self.field = AnswerEdit()
        self.field.setPlaceholderText(S.QUESTION_PLACEHOLDER)
        self.send = button(S.QUESTION_SEND, "primary")
        self.send.setEnabled(False)
        self.field.textChanged.connect(lambda text: self.send.setEnabled(bool(text.strip())))
        self.field.submitted.connect(self._send_field)
        self.send.clicked.connect(self._send_field)
        row.addWidget(self.field, 1)
        row.addWidget(self.send)
        self._body.addLayout(row)

    @property
    def waiting(self) -> bool:
        """Not answered yet."""
        return self.field.isEnabled()

    def focus_answer(self) -> None:
        """The keyboard starts on the first option (Tab goes on to the others and the field)."""
        target = next((choice for choice in self.option_buttons if choice.isEnabled()), None)
        (target or self.field).setFocus(Qt.FocusReason.ShortcutFocusReason)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not _press_focused_button(self, event):
            super().keyPressEvent(event)

    def _send_field(self) -> None:
        text = self.field.text().strip()
        if text:
            self._answer(text)

    def _answer(self, text: str | None) -> None:
        self.set_answered()
        self.answered.emit(self.request_id, text)

    def set_answered(self) -> None:
        """An answer is on its way: nothing here can be used until the card is closed."""
        for item in (self.dismiss, self.field, self.send, *self.option_buttons):
            item.setEnabled(False)


class SignInCard(Card):
    login_requested = Signal()
    recheck_requested = Signal()

    def __init__(self, detail: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        self._body.addWidget(TextBlock(S.SIGNIN_TITLE, bold=True))
        self._body.addWidget(TextBlock(S.SIGNIN_BODY, tone="muted", point_size=theme.SMALL_PT))
        self.detail = ScrollText(detail, max_lines=4, point_size=theme.SMALL_PT)
        self.detail.setVisible(bool(detail.strip()))
        self._body.addWidget(self.detail)
        self._flex = self.detail
        self.recheck = button(S.SIGNIN_RECHECK)
        self.login = button(S.SIGNIN_OPEN, "primary")
        self.recheck.clicked.connect(self.recheck_requested)
        self.login.clicked.connect(self.login_requested)
        self._body.addLayout(self._button_row(self.recheck, self.login))

    def set_detail(self, detail: str) -> None:
        self.detail.set_text(detail)
        self.detail.setVisible(bool(detail.strip()))


class ErrorCard(Card):
    retry_requested = Signal()

    def __init__(self, detail: str = "", parent: QWidget | None = None):
        super().__init__(parent)
        head = QHBoxLayout()
        head.setSpacing(6)
        head.addWidget(IconView("warning", "danger"))
        head.addWidget(TextBlock(S.ERROR_TITLE, bold=True), 1)
        self._body.addLayout(head)
        self.detail = ScrollText(detail.strip() or S.ERROR_FALLBACK, max_lines=6)
        self._body.addWidget(self.detail)
        self._flex = self.detail
        self.retry = button(S.ERROR_RETRY, "primary")
        self.retry.clicked.connect(self.retry_requested)
        self._body.addLayout(self._button_row(self.retry))

    def set_detail(self, detail: str) -> None:
        self.detail.set_text(detail.strip() or S.ERROR_FALLBACK)


class WelcomeCard(Card):
    started = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._body.setSpacing(6)
        self._body.addWidget(TextBlock(S.WELCOME_TITLE, bold=True))
        for icon_name, text in S.WELCOME_LINES:
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(IconView(icon_name, "accent", 14), 0, Qt.AlignmentFlag.AlignTop)
            row.addWidget(TextBlock(text, point_size=theme.SMALL_PT, selectable=False), 1)
            self._body.addLayout(row)
        self.start = button(S.WELCOME_START, "primary")
        self.start.clicked.connect(self.started)
        self._body.addLayout(self._button_row(self.start))


# ============================================================================= banners
@dataclass
class _Notice:
    level: str  # info | warn | error
    message: str
    seen: bool = False  # has been on screen in the banner


class NoticeBanner(RoundBox):
    """A slim message under the header, one at a time.

    Warnings and errors stay until they are closed. A newer one is shown in front and the
    older ones wait behind it (closing one brings back the one before). At most
    ``MAX_WAITING`` of them are kept; when one more comes, the oldest warning goes (an error
    only when there is no warning left to go). An info notice is shown in front of them and
    goes away by itself: its time grows with its length, and it only runs while the notice
    can be seen (here, or where the panel shows it instead: ``set_shown_elsewhere``) and is
    not being read (pointer on it, text in it selected). It never takes a place of the
    warnings, so it never takes a warning with it.
    """

    closed = Signal()  # the last notice went away
    changed = Signal()  # another notice is in front now (or none)
    INFO_TIMEOUT_MS = 8000  # an info notice of up to 19 characters
    INFO_MS_PER_20_CHARS = 1000  # ... and this much longer for every 20 characters more
    INFO_MAX_MS = 30000
    MAX_WAITING = 3  # warnings and errors; an info notice in front of them is not counted
    MAX_LINES = 4
    _TONES = {"info": ("info", "muted"), "warn": ("warning", "warn"), "error": ("warning", "danger")}
    _RANK = {"info": 0, "warn": 1, "error": 2}

    def __init__(self, parent: QWidget | None = None):
        super().__init__(self._fill_color, self._border_color, parent)
        self._entries: list[_Notice] = []  # the one in front is the last
        self._remaining_ms = 0  # time left for the info notice in front
        self._hovered = False
        self._hovered_elsewhere = False
        self._shown_elsewhere = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 4, 4)
        layout.setSpacing(6)
        self._icon = IconView("info", "muted", 14)
        icon_holder = QVBoxLayout()
        icon_holder.setContentsMargins(0, 7, 0, 0)
        icon_holder.addWidget(self._icon)
        icon_holder.addStretch(1)
        layout.addLayout(icon_holder)
        self.text = ScrollText(max_lines=self.MAX_LINES, point_size=theme.SMALL_PT)
        text_holder = QVBoxLayout()
        text_holder.setContentsMargins(0, 5, 0, 5)
        # A single line can be lower than the close button beside it. The room that is left
        # goes above and below the text: the text itself stays a whole number of lines high,
        # so no sliver of the next line shows when it scrolls.
        text_holder.addStretch(1)
        text_holder.addWidget(self.text)
        text_holder.addStretch(1)
        layout.addLayout(text_holder, 1)
        self.close_button = IconButton("close", S.TIP_CLOSE, icon_size=12)
        layout.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        self.close_button.clicked.connect(self.dismiss)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(self.INFO_TIMEOUT_MS)
        self._timer.timeout.connect(self._timed_out)
        self.text.block.selection_changed.connect(self._sync_timer)
        self.hide()

    # ----------------------------------------------------------------- state
    @property
    def level(self) -> str:
        return self._entries[-1].level if self._entries else "info"

    @property
    def unseen(self) -> bool:
        """The notice in front has not been on screen in this banner yet."""
        return bool(self._entries) and not self._entries[-1].seen

    def message(self) -> str:
        return self.text.text()

    def messages(self) -> list[tuple[str, str]]:
        """(level, text) of every notice kept, the one in front last."""
        return [(entry.level, entry.message) for entry in self._entries]

    @classmethod
    def icon_for(cls, level: str) -> tuple[str, str]:
        """Icon name and tone that mark a notice of this level (also where the panel shows it instead)."""
        return cls._TONES.get(level, cls._TONES["info"])

    @classmethod
    def info_duration_ms(cls, message: str) -> int:
        """How long an info notice stays on screen: longer texts take longer to read."""
        return min(cls.INFO_TIMEOUT_MS + cls.INFO_MS_PER_20_CHARS * (len(message) // 20), cls.INFO_MAX_MS)

    def _signal(self, p: theme.Palette) -> str:
        return p.warn if self.level == "warn" else p.danger

    def _fill_color(self, p: theme.Palette) -> str:
        return p.surface if self.level == "info" else p.tint(self._signal(p))

    def _border_color(self, p: theme.Palette) -> str:
        return p.border if self.level == "info" else p.tint_border(self._signal(p))

    # --------------------------------------------------------------- changes
    def show_notice(self, level: str, message: str) -> None:
        level = level if level in self._TONES else "info"
        # The same text again is one notice, now in front, with the more serious of its
        # levels (a warning posted again as info must not then go away by itself).
        for entry in self._entries:
            if entry.message == message and self._RANK[entry.level] > self._RANK[level]:
                level = entry.level
        # An info notice in front is replaced by whatever comes next; a warning is never
        # replaced, only covered.
        waiting = [entry for entry in self._entries if entry.message != message and entry.level != "info"]
        if level != "info":
            while len(waiting) >= self.MAX_WAITING:  # make room: the oldest warning goes, an error last
                waiting.remove(next((entry for entry in waiting if entry.level == "warn"), waiting[0]))
        waiting.append(_Notice(level, message))  # an info notice: in front of the warnings, in none of their places
        self._entries = waiting
        self._remaining_ms = self.info_duration_ms(message) if level == "info" else 0
        self._timer.stop()
        self._show_front()

    def dismiss(self) -> None:
        """The notice in front goes (closed, or its time ran out); the one before it comes back."""
        if self._entries:
            self._entries.pop()
        self._timer.stop()
        self._remaining_ms = 0  # what waits behind is never an info notice
        self._show_front()

    def clear(self) -> None:
        self._entries.clear()
        self.dismiss()

    def _timed_out(self) -> None:
        if self._entries and self._entries[-1].level == "info":
            self.dismiss()

    def _show_front(self) -> None:
        if not self._entries:
            if not self.isHidden():
                self.hide()
                self.changed.emit()
                self.closed.emit()
            return
        front = self._entries[-1]
        self._icon.set_icon(*self._TONES[front.level])
        self.text.set_text(front.message)
        self.text.verticalScrollBar().setValue(0)  # from its first line
        self.show()
        self.update()
        self._note_seen()
        self._sync_timer()
        self.changed.emit()

    # ----------------------------------------------------------------- timer
    def set_shown_elsewhere(self, shown: bool) -> None:
        """The panel shows the notice in front somewhere else (the bar), so its time runs there."""
        if shown != self._shown_elsewhere:
            self._shown_elsewhere = shown
            self._sync_timer()

    def set_hovered_elsewhere(self, hovered: bool) -> None:
        """The pointer is on the place that shows the notice instead of this banner."""
        if hovered != self._hovered_elsewhere:
            self._hovered_elsewhere = hovered
            self._sync_timer()

    def _note_seen(self) -> None:
        if self._entries and self.isVisible():
            self._entries[-1].seen = True

    def _sync_timer(self) -> None:
        """Run the info timer only while the notice can be seen and nobody is reading it."""
        run = (
            bool(self._entries) and self._entries[-1].level == "info"
            and (self.isVisible() or self._shown_elsewhere)
            and not (self._hovered or self._hovered_elsewhere or self.text.block.has_selection())
        )
        if run and not self._timer.isActive():
            self._timer.start(max(self._remaining_ms, 1))
        elif not run and self._timer.isActive():
            self._remaining_ms = max(self._timer.remainingTime(), 1)
            self._timer.stop()

    def enterEvent(self, event: object) -> None:
        super().enterEvent(event)
        self._hovered = True
        self._sync_timer()

    def leaveEvent(self, event: object) -> None:
        super().leaveEvent(event)
        self._hovered = False
        self._sync_timer()

    def showEvent(self, event: object) -> None:
        super().showEvent(event)
        self._note_seen()
        self._sync_timer()

    def hideEvent(self, event: object) -> None:
        super().hideEvent(event)
        self._hovered = False
        self._sync_timer()

    def fit(self, width: int, max_height: int | None = None) -> int:
        """Fix the height for ``width`` and return it; above ``max_height`` the text shows fewer lines (and scrolls)."""
        line = self.text.block.line_height()
        lines = self.MAX_LINES
        self.text.set_limit(None)
        height = self._wanted_height(width)
        while max_height is not None and height > max_height and lines > 1:
            lines -= 1
            self.text.set_limit(lines * line)
            height = self._wanted_height(width)
        self.setFixedHeight(height)
        return height

    def _wanted_height(self, width: int) -> int:
        return max(fresh_height(self, width), theme.ICON_BUTTON + 8)


class VoicePrompt(RoundBox):
    """Offers the speech-model download, then shows its progress with a way to cancel."""

    download_requested = Signal()
    cancel_requested = Signal()
    closed = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(lambda p: p.surface, lambda p: p.border, parent)
        self.setObjectName("Card")  # same button colours as on a card
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 6, 8)
        layout.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(6)
        self.text = TextBlock(S.VOICE_NEEDS_MODEL, point_size=theme.SMALL_PT, selectable=False)
        text_holder = QVBoxLayout()
        text_holder.setContentsMargins(0, 5, 0, 0)
        text_holder.addWidget(self.text)
        top.addLayout(text_holder, 1)
        self.close_button = IconButton("close", S.TIP_CLOSE, icon_size=12)
        self.close_button.clicked.connect(self.closed)
        top.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(top)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 4, 0)
        bottom.setSpacing(theme.GAP)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(4)
        bottom.addWidget(self.bar, 1)
        self.download = button(S.VOICE_DOWNLOAD, "primary")
        self.download.clicked.connect(self.download_requested)
        self.cancel = button(S.VOICE_CANCEL)
        self.cancel.clicked.connect(self.cancel_requested)
        bottom.addStretch(0)
        bottom.addWidget(self.download)
        bottom.addWidget(self.cancel)
        layout.addLayout(bottom)
        self.downloading = False
        self.set_downloading(False)
        self.hide()

    def set_downloading(self, on: bool) -> None:
        self.downloading = on
        self.bar.setVisible(on)
        self.cancel.setVisible(on)
        self.download.setVisible(not on)
        self.close_button.setVisible(not on)
        if on:
            self.set_progress(0.0)
        else:
            self.text.set_text(S.VOICE_NEEDS_MODEL)

    def set_progress(self, fraction: float) -> None:
        fraction = min(max(fraction, 0.0), 1.0)
        self.bar.setValue(round(fraction * 1000))
        self.text.set_text(f"{S.VOICE_DOWNLOADING} {round(fraction * 100)}%")

    def fit(self, width: int) -> int:
        height = fresh_height(self, width)
        self.setFixedHeight(height)
        return height


class StatusLine(QWidget):
    """The small line at the bottom: which sign-in and model are in use, and the plan allowance."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self._plan_icon = IconView("warning", "warn", 12)
        self.plan = ElidedLabel(tone="muted", point_size=theme.SMALL_PT)
        self.usage = QLabel()
        self.usage.setFont(theme.ui_font(theme.SMALL_PT))
        set_tone(self.usage, "muted")
        layout.addWidget(self._plan_icon)
        layout.addWidget(self.plan, 1)
        layout.addSpacing(8)
        layout.addWidget(self.usage)
        self._plan_icon.hide()
        self.setFixedHeight(math.ceil(QFontMetricsF(theme.ui_font(theme.SMALL_PT)).height()) + 2)
        self._session: tuple[str, bool, str] | None = None  # model, plan sign-in, plan name
        self._overage = False

    def set_session(self, model: str, plan_login: bool, plan: str = "") -> None:
        self._session = (model, plan_login, plan)
        self._show_plan()

    def _show_plan(self) -> None:
        """One honest state: while extra usage is paid for, the line says so instead of "in the plan"."""
        model, plan_login, plan = self._session or ("", True, "")
        if self._overage:
            self.plan.setText(S.overage_text(model))
            self.plan.set_tone("danger")
            self.plan.setToolTip(S.OVERAGE_TIP)
            self._plan_icon.set_icon("warning", "danger")
            self._plan_icon.show()
        elif self._session is None:
            self.plan.setText("")
            self.plan.setToolTip("")
            self._plan_icon.hide()
        elif plan_login:
            self.plan.setText(S.plan_text(plan, model))
            self.plan.set_tone("muted")
            self.plan.setToolTip("")
            self._plan_icon.hide()
        else:
            self.plan.setText(S.NOT_PLAN)
            self.plan.set_tone("warn")
            self.plan.setToolTip(S.NOT_PLAN_TIP)
            self._plan_icon.set_icon("warning", "warn")
            self._plan_icon.show()
        self._plan_icon.setToolTip(self.plan.toolTip())

    def is_empty(self) -> bool:
        """Nothing to say yet (no session, no usage): the panel then leaves the line out."""
        return not self.plan.text() and not self.usage.text()

    def set_usage(
        self, status: str, limit_type: str = "", utilization: float | None = None, resets_at: int | None = None,
        using_overage: bool = False,
    ) -> None:
        self._overage = using_overage
        if using_overage:  # the plan part of the line says it
            self.usage.setText("")
            self.usage.setToolTip("")
        else:
            self.usage.setText(S.usage_text(limit_type, utilization, status))
            set_tone(self.usage, {"allowed_warning": "warn", "rejected": "danger"}.get(status, "muted"))
            self.usage.setToolTip(S.reset_tip(resets_at))
        self._show_plan()
