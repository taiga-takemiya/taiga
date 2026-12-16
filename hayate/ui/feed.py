"""The activity feed: what was asked, what the agent did step by step, and what it answered.

``FeedModel`` turns agent events into rows (and decides what is shown once); ``FeedView``
shows one small widget per row inside a scroll area.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetricsF, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from . import icons, strings as S, theme
from .widgets import ElidedLabel, IconView, RoundBox, TextBlock, paint_spinner, plain_tip, refresh_layout

MAX_ROWS = 300

_OUTCOME_TONE = {"stopped": "muted", "takeover": "warn", "limit": "warn", "error": "danger"}
_OUTCOME_ICON = {"stopped": "stop", "takeover": "warning", "limit": "warning", "error": "warning"}


@dataclass(eq=False)  # rows are looked up by identity; two rows may hold the same text
class Row:
    kind: str  # "request" | "step" | "text" | "outcome" | "meta"
    task_id: int
    text: str = ""  # request / assistant text / outcome summary / meta line
    step_id: int = 0
    icon: str = ""  # step kind
    title: str = ""
    detail: str = ""
    state: str = ""  # step: running | ok | failed | ended; text: streaming | ""
    note: str = ""
    outcome: str = ""
    old: bool = False  # belongs to an earlier request (shown dimmed)


def first_line(text: str) -> str:
    """The first non-empty line, for one-line summaries."""
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


class FeedModel(QObject):
    """Rows of the feed. Events for requests it does not show are ignored.

    Text the model writes before a step, a confirmation or a question of the same request
    is a working note ("Scrolled past it; go up a bit."), not the answer: its row goes
    when that step or card arrives. What is still the last text when the request ends
    is the answer. Text is shown without Markdown marks (``strings.strip_marks``).
    """

    inserted = Signal(int)  # a row was added at this index
    changed = Signal(int)  # the row at this index has new content
    removed = Signal(int)  # this many rows were dropped from the top
    removed_at = Signal(int)  # the row at this index was taken out
    cleared = Signal()
    answered = Signal(int)  # a request ended; its answer starts at this row

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.rows: list[Row] = []
        self._tasks: set[int] = set()
        self._newest: int | None = None  # the request started last
        self._streaming: Row | None = None  # the text row deltas are appended to
        self._raw = ""  # what was streamed into it, marks included (they may be split across deltas)

    # ----------------------------------------------------------------- queries
    def knows(self, task_id: int) -> bool:
        return task_id in self._tasks

    def activity(self, task_id: int) -> str:
        """What the agent is doing right now: the running step ("クリック 「送信」"), else "".

        Never the model's text: that may be a working note, not something to show as news.
        """
        last = next((row for row in reversed(self.rows) if row.task_id == task_id), None)
        if last is not None and last.kind == "step" and last.state == "running":
            return f"{last.title} {last.detail}".strip()
        return ""

    # ------------------------------------------------------------------ events
    def clear(self) -> None:
        self.rows.clear()
        self._tasks.clear()
        self._newest = None
        self._streaming = None
        self.cleared.emit()

    def start_task(self, task_id: int, text: str) -> None:
        self._streaming = None
        for index, row in enumerate(self.rows):
            if not row.old:
                row.old = True
                if row.kind == "step" and row.state == "running":
                    row.state = "ended"
                self.changed.emit(index)
        self._tasks.add(task_id)
        self._newest = task_id
        self._append(Row("request", task_id, text=text))

    def step_started(self, task_id: int, step_id: int, kind: str, title: str, detail: str = "") -> None:
        if not self.knows(task_id):
            return
        index = self._step_index(task_id, step_id)
        if index is None:
            self.drop_notes(task_id)
            self._append(Row("step", task_id, step_id=step_id, icon=kind, title=title, detail=detail, state="running"))
            return
        self._close_stream()  # the same step with a better detail: not a new step
        row = self.rows[index]
        row.icon, row.title, row.detail = kind, title, detail
        self.changed.emit(index)

    def drop_notes(self, task_id: int) -> None:
        """A step or a card follows: the text since the last step (or the request) was a working note."""
        if not self.knows(task_id):
            return
        start = next(
            (i for i in range(len(self.rows) - 1, -1, -1)
             if self.rows[i].task_id == task_id and self.rows[i].kind in ("request", "step")),
            -1,
        )
        for index in range(len(self.rows) - 1, start, -1):
            row = self.rows[index]
            if row.task_id == task_id and row.kind == "text":
                del self.rows[index]
                self.removed_at.emit(index)
        self._close_stream()

    def step_finished(self, task_id: int, step_id: int, ok: bool, note: str = "") -> None:
        index = self._step_index(task_id, step_id) if self.knows(task_id) else None
        if index is None:
            return
        row = self.rows[index]
        row.state, row.note = ("ok" if ok else "failed"), note.strip()
        self.changed.emit(index)

    def delta(self, task_id: int, text: str) -> None:
        if not self.knows(task_id) or not text:
            return
        row = self._streaming
        if row is None or row.task_id != task_id:
            self._raw = text
            self._streaming = Row("text", task_id, text=S.strip_marks(text), state="streaming")
            self._append(self._streaming)
            return
        self._raw += text
        row.text = S.strip_marks(self._raw)
        self.changed.emit(self.rows.index(row))

    def assistant_text(self, task_id: int, text: str) -> None:
        """A finished block of text: replaces what was streamed for it."""
        if not self.knows(task_id) or not text.strip():
            return
        text = S.strip_marks(text)
        row = self._streaming
        if row is not None and row.task_id == task_id:
            row.text, row.state = text, ""
            self._streaming = None
            self.changed.emit(self.rows.index(row))
        elif self._last_text(task_id) != text.strip():
            self._append(Row("text", task_id, text=text))

    def finish(self, task_id: int, outcome: str, summary: str = "", duration_s: float = 0.0, steps: int = 0) -> None:
        if not self.knows(task_id):
            return
        self.end_task(task_id)
        summary = S.strip_marks(summary).strip()
        shown = self._last_text(task_id)
        if outcome == "done":
            if summary and summary != shown:
                self._append(Row("text", task_id, text=summary))
        else:
            rest = summary[len(shown):].strip() if shown and summary.startswith(shown) else summary
            label = S.OUTCOME_LABEL.get(outcome, S.OUTCOME_LABEL["error"])
            self._append(Row("outcome", task_id, text=rest or label, outcome=outcome))
        meta = S.meta_text(outcome, duration_s, steps)
        if meta:
            self._append(Row("meta", task_id, text=meta, outcome=outcome))
        start = self._answer_start(task_id)
        if start is not None:
            self.answered.emit(start)

    def end_task(self, task_id: int) -> None:
        """Nothing more will happen in this request: no step keeps spinning, no text keeps streaming."""
        self._close_stream()
        for index, row in enumerate(self.rows):
            if row.task_id == task_id and row.kind == "step" and row.state == "running":
                row.state = "ended"
                self.changed.emit(index)

    # ---------------------------------------------------------------- internals
    def _append(self, row: Row) -> None:
        self.rows.append(row)
        self.inserted.emit(len(self.rows) - 1)
        extra = len(self.rows) - MAX_ROWS
        if extra > 0:
            del self.rows[:extra]
            # A request whose rows are all gone is no longer shown: its late events are ignored,
            # and the set stays as small as the feed in an app that runs for weeks.
            self._tasks = {kept.task_id for kept in self.rows}
            if self._newest is not None:
                self._tasks.add(self._newest)
            self.removed.emit(extra)

    def _close_stream(self) -> None:
        row, self._streaming = self._streaming, None
        if row is not None and row in self.rows:
            row.state = ""
            self.changed.emit(self.rows.index(row))

    def _step_index(self, task_id: int, step_id: int) -> int | None:
        for index in range(len(self.rows) - 1, -1, -1):
            row = self.rows[index]
            if row.kind == "step" and row.task_id == task_id and row.step_id == step_id:
                return index
        return None

    def _answer_start(self, task_id: int) -> int | None:
        """First row of what the request answered: its text after the last step, else its outcome."""
        found = None
        for index in range(len(self.rows) - 1, -1, -1):
            row = self.rows[index]
            if row.task_id != task_id:
                continue
            if row.kind in ("text", "outcome"):
                found = index
            elif row.kind in ("step", "request"):
                break
        return found

    def _last_text(self, task_id: int) -> str:
        for row in reversed(self.rows):
            if row.task_id == task_id and row.kind == "text":
                return row.text.strip()
        return ""


# ================================================================================ rows
class _RequestRow(QWidget):
    """What the user asked: a quiet bubble, two lines at most (the tool tip has all of it)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(0, 0, 0, 2)
        bubble = RoundBox(lambda p: p.surface)
        inner = QVBoxLayout(bubble)
        inner.setContentsMargins(10, 5, 10, 6)
        self.label = TextBlock(tone="muted", max_lines=2)
        inner.addWidget(self.label)
        self._outer.addWidget(bubble)

    def set_first(self, first: bool) -> None:
        """Requests after the first one keep a little distance from what is above them."""
        self._outer.setContentsMargins(0, 0 if first else 10, 0, 2)

    def apply(self, row: Row) -> None:
        self.label.set_text(" ".join(row.text.split()))
        self.setToolTip(plain_tip(row.text))


class _StepRow(QWidget):
    """One action: icon, title, detail and how it went."""

    LINE = 24

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.row: Row | None = None
        self.angle = 0.0
        self._font = theme.ui_font()
        self._note_font = theme.ui_font(theme.SMALL_PT)
        self._note_height = math.ceil(QFontMetricsF(self._note_font).height()) + 2
        self.setFixedHeight(self.LINE)

    def apply(self, row: Row) -> None:
        self.row = row
        failed_note = row.state == "failed" and bool(row.note)
        self.setFixedHeight(self.LINE + (self._note_height if failed_note else 0))
        tip = f"{row.title} {row.detail}".strip()
        self.setToolTip(plain_tip(f"{tip}\n{row.note}" if row.note else tip))
        self.update()

    def paintEvent(self, _event: object) -> None:
        row = self.row
        if row is None:
            return
        p = theme.palette()
        painter = QPainter(self)
        width = self.width()
        text_color = p.tone("muted" if row.old else "text")
        icons.paint(painter, icons.step_icon(row.icon), QRectF(0, (self.LINE - 16) / 2, 16, 16), p.tone("muted"))

        mark = QRectF(width - 16, (self.LINE - 14) / 2, 14, 14)
        if row.state == "running":
            paint_spinner(painter, mark, p.tone("accent"), self.angle)
        elif row.state == "ok":
            icons.paint(painter, "check", mark, p.tone("muted" if row.old else "ok"))
        elif row.state == "failed":
            icons.paint(painter, "cross", mark, p.tone("muted" if row.old else "danger"))

        painter.setFont(self._font)
        metrics = QFontMetricsF(self._font)
        left, right = 24.0, width - 22.0
        title = metrics.elidedText(row.title, Qt.TextElideMode.ElideRight, right - left)
        painter.setPen(text_color)
        line = QRectF(left, 0, right - left, self.LINE)
        painter.drawText(line, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
        used = metrics.horizontalAdvance(title) + 6.0
        if row.detail and right - left - used > 24:
            detail = metrics.elidedText(row.detail, Qt.TextElideMode.ElideRight, right - left - used)
            painter.setPen(p.tone("muted"))
            painter.drawText(line.adjusted(used, 0, 0, 0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, detail)

        if row.state == "failed" and row.note:
            painter.setFont(self._note_font)
            note_metrics = QFontMetricsF(self._note_font)
            note = note_metrics.elidedText(" ".join(row.note.split()), Qt.TextElideMode.ElideRight, width - left)
            painter.setPen(p.tone("muted" if row.old else "danger"))
            painter.drawText(
                QRectF(left, self.LINE - 2, width - left, self._note_height),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, note,
            )


class _TextRow(TextBlock):
    """The assistant's words."""

    def apply(self, row: Row) -> None:
        text = row.text.strip()
        self.set_text(text)
        self.set_tone("muted" if row.old else "text")
        self.setVisible(bool(text))  # never an empty line while only white space has arrived


class _OutcomeRow(QWidget):
    """How a request ended when it did not simply finish."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(8)
        self.icon = IconView("warning", "warn", 14)
        holder = QVBoxLayout()
        holder.setContentsMargins(1, 3, 1, 0)
        holder.addWidget(self.icon)
        holder.addStretch(1)
        layout.addLayout(holder)
        self.label = TextBlock()
        layout.addWidget(self.label, 1)

    def apply(self, row: Row) -> None:
        tone = "muted" if row.old else _OUTCOME_TONE.get(row.outcome, "danger")
        self.icon.set_icon(_OUTCOME_ICON.get(row.outcome, "warning"), tone)
        self.label.set_text(row.text)
        self.label.set_tone(tone)


class _MetaRow(QWidget):
    """The tiny line under a finished request: "完了・3.2秒・4手順"."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 2)
        layout.setSpacing(4)
        self.icon = IconView("check", "ok", 12)
        self.label = ElidedLabel(tone="muted", point_size=theme.TINY_PT)
        layout.addWidget(self.icon)
        layout.addWidget(self.label, 1)

    def apply(self, row: Row) -> None:
        self.icon.setVisible(row.outcome == "done")
        self.icon.set_icon("check", "muted" if row.old else "ok")
        self.label.setText(row.text)


_ROW_WIDGETS = {"request": _RequestRow, "step": _StepRow, "text": _TextRow, "outcome": _OutcomeRow, "meta": _MetaRow}


# ================================================================================ view
class FeedView(QScrollArea):
    """Shows the model's rows; follows the newest row unless the user has scrolled up.

    When a request ends, its answer is shown from its first line: a long answer is not
    opened at its end. The view stays there until the user scrolls or asks again.
    """

    SPACING = 2
    RIGHT_GAP = 2  # between the rows and the scroll bar

    def __init__(self, model: FeedModel, parent: QWidget | None = None):
        super().__init__(parent)
        self.model = model
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Always on: the rows keep their width when the feed starts to scroll.
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._content = QWidget()
        self._layout = QVBoxLayout(self._content)
        self._layout.setContentsMargins(0, 0, self.RIGHT_GAP, 0)
        self._layout.setSpacing(self.SPACING)
        self._layout.addStretch(1)
        self.setWidget(self._content)
        self._content.setAutoFillBackground(False)  # setWidget() switched it on
        self.viewport().setAutoFillBackground(False)
        self.widgets: list[QWidget] = []  # one per model row, same order

        self._follow = True
        self._anchor: QWidget | None = None  # the first row of the answer, kept in view from its top
        self._scrolling = False  # the view moves itself (not the user)
        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self._on_scrolled)
        bar.rangeChanged.connect(self._on_range_changed)

        self._spin = QTimer(self)
        self._spin.setInterval(80)
        self._spin.timeout.connect(self._advance_spinners)

        model.inserted.connect(self._insert)
        model.changed.connect(self._update)
        model.removed.connect(self._remove)
        model.removed_at.connect(self._remove_at)
        model.cleared.connect(self._clear)
        model.answered.connect(self._answered)
        for index in range(len(model.rows)):
            self._insert(index)

    # ------------------------------------------------------------------- sizing
    def content_height(self, width: int) -> int:
        """Height all rows need when the feed is ``width`` wide (0 for an empty feed)."""
        if not self.widgets:
            return 0
        inner = width - theme.SCROLLBAR
        refresh_layout(self._layout)
        if self._layout.hasHeightForWidth():
            return self._layout.totalHeightForWidth(inner)
        return self._layout.totalSizeHint().height()

    # --------------------------------------------------------------- model slots
    def _insert(self, index: int) -> None:
        row = self.model.rows[index]
        if row.kind == "request":
            # The user has just asked for something: show it and what follows, even if they had
            # scrolled up to read an older answer.
            self._follow = True
            self._anchor = None
        widget = _ROW_WIDGETS[row.kind]()
        self._layout.insertWidget(index, widget)
        widget.show()  # at once, not on the next event-loop turn: the panel sizes itself right after this
        widget.apply(row)
        self.widgets.insert(index, widget)
        self._mark_first()
        self._sync_spinner()

    def _update(self, index: int) -> None:
        self.widgets[index].apply(self.model.rows[index])
        self._sync_spinner()

    def _remove(self, count: int) -> None:
        for widget in self.widgets[:count]:
            self._drop(widget)
        del self.widgets[:count]
        self._mark_first()
        self._sync_spinner()

    def _remove_at(self, index: int) -> None:
        self._drop(self.widgets.pop(index))
        self._mark_first()
        self._sync_spinner()

    def _drop(self, widget: QWidget) -> None:
        if widget is self._anchor:
            self._anchor = None
        self._layout.removeWidget(widget)
        widget.hide()
        widget.deleteLater()

    def _clear(self) -> None:
        self._remove(len(self.widgets))
        self._follow = True
        self._anchor = None

    def _mark_first(self) -> None:
        for index, widget in enumerate(self.widgets):
            if isinstance(widget, _RequestRow):
                widget.set_first(index == 0)

    # ---------------------------------------------------------------- scrolling
    def _answered(self, index: int) -> None:
        self._anchor = self.widgets[index] if 0 <= index < len(self.widgets) else None
        self._show_anchor()
        QTimer.singleShot(0, self._show_anchor)  # once the new rows have their places

    def _show_anchor(self) -> None:
        """The answer from its first line; when all of it fits, the end of the feed (which shows it whole)."""
        anchor = self._anchor
        if anchor is None:
            return
        self._layout.activate()
        bar = self.verticalScrollBar()
        self._scrolling = True
        try:
            bar.setValue(min(anchor.y(), bar.maximum()))
        finally:
            self._scrolling = False

    def _on_scrolled(self, value: int) -> None:
        if self._scrolling:
            return
        self._anchor = None  # the user scrolls: the view is theirs
        self._follow = value >= self.verticalScrollBar().maximum() - 2

    def _on_range_changed(self, _minimum: int, maximum: int) -> None:
        if self._anchor is not None:
            self._show_anchor()
        elif self._follow:
            self.verticalScrollBar().setValue(maximum)

    # ----------------------------------------------------------------- spinners
    def _running(self) -> list[_StepRow]:
        return [w for w in self.widgets if isinstance(w, _StepRow) and w.row is not None and w.row.state == "running"]

    def _sync_spinner(self) -> None:
        run = self.isVisible() and bool(self._running())
        if run and not self._spin.isActive():
            self._spin.start()
        elif not run and self._spin.isActive():
            self._spin.stop()

    def _advance_spinners(self) -> None:
        for widget in self._running():
            widget.angle = (widget.angle + 30.0) % 360.0
            widget.update()

    def showEvent(self, event: object) -> None:
        super().showEvent(event)
        self._sync_spinner()

    def hideEvent(self, event: object) -> None:
        super().hideEvent(event)
        self._sync_spinner()
