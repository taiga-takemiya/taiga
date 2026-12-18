"""The floating panel: events in, actions out, views, focus rules, sizes, position and voice."""

from __future__ import annotations

import datetime
import math
import re
import sys

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QEnterEvent, QFocusEvent, QFontMetricsF, QHelpEvent, QImage, QInputMethodEvent, QMouseEvent, QPalette,
)
from PySide6.QtWidgets import QApplication, QLabel, QLayout, QMenu, QToolTip, QWidget

from hayate import strings as S_CORE
from hayate.agent.session import AgentController
from hayate.app import HayateApp
from hayate.config import SettingsStore
from hayate.events import (
    AssistantDelta, AssistantText, ConfirmRequested, Notice, Phase, PhaseChanged, PointerFeedback, QuestionAsked,
    RequestClosed, SessionReady, StepFinished, StepStarted, TaskFinished, TaskStarted, UsageChanged,
)
from hayate.ui import coords, feed, panel as panel_module, strings as S, theme
from hayate.ui.coords import ScreenBox
from hayate.ui.feed import FeedModel
from hayate.ui.panel import Panel, PanelActions
from hayate.ui.settings_dialog import SettingsHost
from hayate.ui.widgets import (
    ConfirmCard, ErrorCard, NoticeBanner, QuestionCard, SignInCard, TextBlock, WelcomeCard, plain_tip,
)
from hayate.voice.controller import VoiceInput
from support.standins import assert_satisfies, assert_stands_in_for

FULL_HD = ScreenBox(0, 0, 1920, 1080, 1.0, (0, 0, 1920, 1040), True)
LAPTOP = ScreenBox(0, 0, 1366, 768, 1.0, (0, 0, 1366, 728), True)
NO_FOCUS = Qt.WindowType.WindowDoesNotAcceptFocus
LEFT = Qt.MouseButton.LeftButton


# ================================================================================ helpers
class FakeActions:
    """Records what the panel asks of the agent."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def submit(self, text: str) -> None:
        self.calls.append(("submit", text))

    def stop(self) -> None:
        self.calls.append(("stop",))

    def answer_confirm(self, request_id: int, approved: bool) -> None:
        self.calls.append(("answer_confirm", request_id, approved))

    def answer_question(self, request_id: int, text: str | None) -> None:
        self.calls.append(("answer_question", request_id, text))

    def new_conversation(self) -> None:
        self.calls.append(("new_conversation",))

    def open_login(self) -> None:
        self.calls.append(("open_login",))

    def recheck_login(self) -> None:
        self.calls.append(("recheck_login",))


class FakeVoice(QObject):
    """Same signals and methods as ``hayate.voice.controller.VoiceInput``; no audio."""

    state_changed = Signal(str)
    level = Signal(float)
    partial = Signal(str)
    final = Signal(str)
    error = Signal(str)
    progress = Signal(float)

    def __init__(self, state: str = "ready") -> None:
        super().__init__()
        self._state = state
        self.calls: list[tuple] = []

    @property
    def state(self) -> str:
        return self._state

    def set(self, state: str) -> None:
        self._state = state
        self.state_changed.emit(state)

    def prepare(self) -> None:
        self.calls.append(("prepare",))

    def download_model(self) -> None:
        self.calls.append(("download_model",))
        self.set("downloading")

    def cancel_download(self) -> None:
        self.calls.append(("cancel_download",))
        self.set("needs_model")

    def start(self, *, auto_stop: bool = False) -> None:
        self.calls.append(("start", auto_stop))
        self.set("listening")

    def stop(self) -> None:
        self.calls.append(("stop",))
        self.set("transcribing")

    def cancel(self) -> None:
        self.calls.append(("cancel",))
        self.set("ready")


def test_the_stand_ins_are_shaped_like_the_real_parts():
    """TQ-01: a renamed method of VoiceInput, the controller or the app fails here, not only in use."""
    for voice in (FakeVoice, _NoMicVoice, _DeviceVoice):
        assert_stands_in_for(voice, VoiceInput, base=QObject, helpers=["set"])
    assert_satisfies(FakeActions, PanelActions)
    assert_stands_in_for(FakeActions, AgentController)  # what the app forwards the actions to
    assert_satisfies(_SettingsHost, SettingsHost)
    assert_stands_in_for(_SettingsHost, HayateApp)


@pytest.fixture(scope="module", autouse=True)
def themed(qapp):
    """The panel is tested with its theme; afterwards the shared application looks as before."""
    sheet = qapp.styleSheet()
    qapp.setStyleSheet("")  # with a style sheet the style is wrapped and has no name
    style_name = qapp.style().name()
    look = (qapp.palette(), qapp.font())
    state = (bool(qapp.property(theme._CONNECTED)), theme._forced, theme._current)
    theme.apply_theme(qapp, dark=True)
    yield
    if not state[0]:
        hints = theme._accessibility_hints()
        for signal in (qapp.styleHints().colorSchemeChanged, *([hints.contrastPreferenceChanged] if hints else [])):
            try:
                signal.disconnect(theme._on_scheme_changed)
            except (RuntimeError, TypeError):
                pass
        qapp.setProperty(theme._CONNECTED, False)
    theme._forced, theme._current = state[1], state[2]
    qapp.setStyleSheet("")
    if style_name:
        qapp.setStyle(style_name)
    qapp.setPalette(look[0])
    qapp.setFont(look[1])
    qapp.setStyleSheet(sheet)


@pytest.fixture
def screens(monkeypatch):
    """Pretend the desktop consists of these screens (one full-HD screen with a task bar by default)."""
    current = [FULL_HD]

    def use(*boxes: ScreenBox) -> None:
        current[:] = boxes

    monkeypatch.setattr(coords, "screen_boxes", lambda: list(current))
    return use


@pytest.fixture
def make(qtbot, tmp_path, screens, monkeypatch):
    """Factory: ``panel, actions, store = make(...)``; the panel is shown unless ``show=False``."""
    monkeypatch.setattr(Panel, "_begin_system_move", lambda self: False)  # drags are simulated by hand
    monkeypatch.setattr(Panel, "hotkeys_shown", False)  # the same field on every platform (see the hot key tests)
    count = [0]

    def build(*, voice: FakeVoice | None = None, show: bool = True, store: SettingsStore | None = None, **settings):
        if store is None:
            count[0] += 1
            store = SettingsStore(tmp_path / f"settings{count[0]}.json")
            store.update(**{"first_run_done": True, **settings})
        actions = FakeActions()
        panel = Panel(store, actions, voice=voice)
        qtbot.addWidget(panel)
        if show:
            panel.show()
        return panel, actions, store

    return build


def settle() -> None:
    for _ in range(4):
        QApplication.processEvents()


def idle(panel: Panel) -> None:
    panel.handle_event(PhaseChanged(Phase.IDLE))
    panel.handle_event(SessionReady("example-sonnet-model", True, "2.1.0", "Claude Max"))


def start(panel: Panel, task: int = 1, text: str = "メモ帳を開いて") -> None:
    """A request starts the way the agent reports it."""
    panel.handle_event(TaskStarted(task, text))
    panel.handle_event(PhaseChanged(Phase.THINKING))


def finish(panel: Panel, task: int = 1, outcome: str = "done", summary: str = "終わりました。", steps: int = 1) -> None:
    panel.handle_event(TaskFinished(task, outcome, summary, 3.2, steps))
    panel.handle_event(PhaseChanged(Phase.IDLE))


def rows(panel: Panel) -> list[feed.Row]:
    return panel._feed_model.rows


def kinds(panel: Panel) -> list[str]:
    return [row.kind for row in rows(panel)]


def no_activate(panel: Panel) -> bool:
    return bool(panel.windowHandle().flags() & NO_FOCUS)


def corner(panel: Panel, anchor: str) -> tuple[int, int]:
    g = panel.geometry()
    return coords.anchor_point(g.x(), g.y(), g.width(), g.height(), anchor)


def inside(panel: Panel, area: tuple[int, int, int, int]) -> bool:
    g = panel.geometry()
    ax, ay, aw, ah = area
    return g.x() >= ax and g.y() >= ay and g.x() + g.width() <= ax + aw and g.y() + g.height() <= ay + ah


def mouse(widget, kind: QEvent.Type, global_pos: QPoint, button, buttons) -> None:
    local = widget.mapFromGlobal(global_pos)
    QApplication.sendEvent(widget, QMouseEvent(kind, QPointF(local), QPointF(global_pos), button, buttons, Qt.KeyboardModifier.NoModifier))


def drag(widget, delta: QPoint, start_at: QPoint = QPoint(120, 20)) -> None:
    """Press on ``widget``, move by ``delta`` in a few steps, release."""
    origin = widget.mapToGlobal(start_at)
    mouse(widget, QEvent.Type.MouseButtonPress, origin, LEFT, LEFT)
    for step in range(1, 6):
        mouse(widget, QEvent.Type.MouseMove, origin + delta * step / 5, Qt.MouseButton.NoButton, LEFT)
    mouse(widget, QEvent.Type.MouseButtonRelease, origin + delta, LEFT, Qt.MouseButton.NoButton)


def active_timers(panel: Panel) -> list[QTimer]:
    return [timer for timer in panel.findChildren(QTimer) if timer.isActive()]


# ========================================================================== events -> feed
def test_a_full_request_is_shown_once(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel, 1, "メモ帳を開いて、買い物リストを書いて")
    panel.handle_event(PhaseChanged(Phase.ACTING))
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "(120, 80)"))
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "「ファイル」メニュー"))  # same id: a better detail
    panel.handle_event(StepFinished(1, 1, True))
    panel.handle_event(StepStarted(1, 2, "type", "入力", "「牛乳、卵」"))
    panel.handle_event(StepFinished(1, 2, True))
    for chunk in ("買い物リストを", "書いて", "おきました"):
        panel.handle_event(AssistantDelta(1, chunk))
    final = "買い物リストを書いておきました。"
    panel.handle_event(AssistantText(1, final))  # replaces what was streamed
    finish(panel, 1, "done", final, steps=2)

    assert kinds(panel) == ["request", "step", "step", "text", "meta"]
    request, first, second, text, meta = rows(panel)
    assert request.text == "メモ帳を開いて、買い物リストを書いて"
    assert (first.title, first.detail, first.state) == ("クリック", "「ファイル」メニュー", "ok")
    assert (second.icon, second.detail, second.state) == ("type", "「牛乳、卵」", "ok")
    assert text.text == final
    assert sum(row.text.strip() == final for row in rows(panel)) == 1  # the summary equals the last text: shown once
    assert meta.text == "完了・3.2秒・2手順"
    assert len(panel._feed.widgets) == len(rows(panel))
    assert panel._feed.isVisibleTo(panel)
    assert not panel.busy


def test_streamed_text_appears_while_it_arrives(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(AssistantDelta(1, "まず、"))
    panel.handle_event(AssistantDelta(1, "メモ帳を開きます。"))
    assert kinds(panel) == ["request", "text"]
    assert rows(panel)[1].text == "まず、メモ帳を開きます。"
    assert panel._feed.widgets[1].text() == "まず、メモ帳を開きます。"
    # A step follows: that text was a working note and goes; text after the step is a new row.
    panel.handle_event(StepStarted(1, 1, "open", "開く", "メモ帳"))
    assert kinds(panel) == ["request", "step"]
    assert len(panel._feed.widgets) == 2 and isinstance(panel._feed.widgets[1], feed._StepRow)
    panel.handle_event(AssistantDelta(1, "開きました。"))
    assert kinds(panel) == ["request", "step", "text"]
    assert panel._feed.widgets[2].text() == "開きました。"


def test_done_summary_that_differs_from_the_last_text_is_added(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "key", "キー操作", "Ctrl+S"))
    panel.handle_event(StepFinished(1, 1, True))
    panel.handle_event(AssistantText(1, "保存できたか確認します。"))
    finish(panel, 1, "done", "保存しました。")
    assert [row.text for row in rows(panel) if row.kind == "text"] == ["保存できたか確認します。", "保存しました。"]


# The two notes below are what the real model wrote in live runs (addendum 1 of the panel spec).
def test_a_working_note_between_steps_is_removed_and_the_answer_stays(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel, 1, "設定画面で通知をオフにして")
    note = "Scroll with the mouse over a non-field area to avoid changing the select."
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "「設定」"))
    panel.handle_event(StepFinished(1, 1, True))
    panel.handle_event(AssistantDelta(1, note[:20]))
    panel.handle_event(AssistantDelta(1, note[20:]))
    assert rows(panel)[-1].text == note  # while it streams it may be seen ...
    assert panel._bar_text() == "考え中…"  # ... but never in the bar
    panel.handle_event(AssistantText(1, note))
    assert panel._bar_text() == "考え中…"
    panel.handle_event(PhaseChanged(Phase.ACTING))
    panel.handle_event(StepStarted(1, 2, "scroll", "スクロール", "下へ 3"))
    assert kinds(panel) == ["request", "step", "step"]
    assert not any(note in row.text for row in rows(panel))
    assert len(panel._feed.widgets) == 3 and not any(isinstance(w, feed._TextRow) for w in panel._feed.widgets)
    panel.handle_event(StepStarted(1, 2, "scroll", "スクロール", "下へ 3（一覧）"))  # an update is not a new step
    panel.handle_event(StepFinished(1, 2, True))
    panel.handle_event(PhaseChanged(Phase.THINKING))
    answer = "通知をオフにしました。"
    panel.handle_event(AssistantText(1, answer))
    finish(panel, 1, "done", answer, steps=2)
    assert kinds(panel) == ["request", "step", "step", "text", "meta"]
    assert rows(panel)[3].text == answer
    assert [type(w) for w in panel._feed.widgets] == [
        feed._RequestRow, feed._StepRow, feed._StepRow, feed._TextRow, feed._MetaRow,
    ]
    assert panel._feed.widgets[3].text() == answer


def test_a_working_note_before_a_confirmation_is_removed(make):
    panel, actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel, 1, "通知の履歴を消して")
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "「通知」"))
    panel.handle_event(StepFinished(1, 1, True))
    note = "「すべて削除」は削除なので確認が必要。"
    panel.handle_event(AssistantText(1, note))
    assert panel._bar_text() == "考え中…"
    panel.handle_event(ConfirmRequested(7, "すべて削除", "1. クリック 「すべて削除」", "model"))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))
    assert kinds(panel) == ["request", "step"]
    assert len(panel._feed.widgets) == 2
    assert isinstance(panel._card, ConfirmCard)
    panel._card.approve.click()
    assert actions.calls == [("answer_confirm", 7, True)]
    panel.handle_event(RequestClosed(7))
    panel.handle_event(PhaseChanged(Phase.ACTING))
    panel.handle_event(StepStarted(1, 2, "click", "クリック", "「すべて削除」"))
    panel.handle_event(StepFinished(1, 2, True))
    finish(panel, 1, "done", "履歴をすべて削除しました。", steps=2)
    assert [(row.kind, row.text) for row in rows(panel) if row.kind == "text"] == [("text", "履歴をすべて削除しました。")]


def test_a_working_note_before_a_question_is_removed(make):
    panel, actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel, 2, "メールを送って")
    panel.handle_event(AssistantDelta(2, "Need the address "))
    panel.handle_event(AssistantDelta(2, "first."))
    panel.handle_event(QuestionAsked(9, "宛先を教えてください", ("田中さん", "佐藤さん")))
    assert kinds(panel) == ["request"]
    assert len(panel._feed.widgets) == 1
    panel.handle_event(AssistantDelta(2, "x"))  # (nothing streams into the removed row)
    assert [row.text for row in rows(panel)] == ["メールを送って", "x"]
    panel._card.option_buttons[0].click()
    assert actions.calls == [("answer_question", 9, "田中さん")]


def test_the_last_text_stays_when_a_request_is_stopped(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "open", "開く", "メモ帳"))
    panel.handle_event(StepFinished(1, 1, True))
    panel.handle_event(AssistantText(1, "メモ帳が開きました。次に入力します。"))
    finish(panel, 1, "stopped", "停止しました。")
    assert [(row.kind, row.text) for row in rows(panel)][2:4] == [
        ("text", "メモ帳が開きました。次に入力します。"), ("outcome", "停止しました。"),
    ]


def test_notes_of_an_older_request_are_not_touched(qapp):
    model = FeedModel()
    model.start_task(1, "一つ目")
    model.step_started(1, 1, "click", "クリック")
    model.assistant_text(1, "一つ目の答えです。")
    model.finish(1, "done", "一つ目の答えです。", 1.0, 1)
    model.start_task(2, "二つ目")
    model.assistant_text(2, "Let me look first.")
    removed = []
    model.removed_at.connect(removed.append)
    model.step_started(2, 1, "screenshot", "画面を確認")
    assert removed == [len(model.rows) - 1]
    assert [(row.task_id, row.kind) for row in model.rows] == [
        (1, "request"), (1, "step"), (1, "text"), (1, "meta"), (2, "request"), (2, "step"),
    ]
    model.drop_notes(99)  # unknown request: nothing happens
    assert len(model.rows) == 6


@pytest.mark.parametrize(
    "outcome, summary, shown",
    [
        ("stopped", "停止しました。", "停止しました。"),
        ("takeover", "マウス操作を検知したので停止しました", "マウス操作を検知したので停止しました"),
        ("limit", "プランの利用上限に達しました。18:30 にリセットされます。", "プランの利用上限に達しました。18:30 にリセットされます。"),
        ("error", "エラーで中断しました: connection reset", "エラーで中断しました: connection reset"),
        ("stopped", "", "停止しました"),  # never an empty line: the label stands in
        ("takeover", "  ", "中断しました"),
        ("limit", "", "上限に達しました"),
        ("error", "", "エラー"),
    ],
)
def test_other_outcomes_show_the_summary(make, outcome, summary, shown):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "「送信」"))
    panel.handle_event(TaskFinished(1, outcome, summary, 65.0, 0))
    panel.handle_event(PhaseChanged(Phase.IDLE))
    assert kinds(panel) == ["request", "step", "outcome", "meta"]
    line = rows(panel)[2]
    assert (line.text, line.outcome) == (shown, outcome)
    assert rows(panel)[1].state == "ended"  # the step no longer spins
    assert rows(panel)[3].text == "1分05秒"  # no "完了", and no step count when it is 0
    assert panel._feed.widgets[2].label.text() == shown
    assert all(row.text.strip() or row.kind == "step" for row in rows(panel))


def test_outcome_line_does_not_repeat_the_reply(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(AssistantText(1, "ここまで進めました。"))
    panel.handle_event(TaskFinished(1, "limit", "ここまで進めました。\n\n手順の上限（40）に達しました。", 9.0, 40))
    assert [(row.kind, row.text) for row in rows(panel)[1:3]] == [
        ("text", "ここまで進めました。"), ("outcome", "手順の上限（40）に達しました。"),
    ]


def test_unknown_tasks_and_unknown_events_are_ignored(make):
    panel, actions, _store = make()
    idle(panel)
    for event in (
        StepStarted(99, 1, "click", "クリック"), StepFinished(99, 1, True), AssistantDelta(99, "x"),
        AssistantText(99, "x"), TaskFinished(99, "done", "x", 1.0, 1), RequestClosed(5),
        PointerFeedback(1, 2, "click"), object(), "text", None, 42,
    ):
        panel.handle_event(event)
    assert rows(panel) == [] and panel._feed.widgets == []
    assert panel._feed.isHidden()  # an empty feed takes no space
    assert not panel.busy and actions.calls == []

    # A finished step for a step that never started is ignored too.
    start(panel)
    panel.handle_event(StepFinished(1, 7, True))
    assert kinds(panel) == ["request"]


def test_new_conversation_clears_the_feed_and_later_events_are_ignored(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    panel._header.new.click()
    assert actions.calls == [("new_conversation",)]
    assert rows(panel) == [] and panel._feed.isHidden()
    panel.handle_event(StepFinished(1, 1, True))
    panel.handle_event(AssistantText(1, "まだ来る"))
    panel.handle_event(TaskFinished(1, "stopped", "停止しました。", 1.0, 1))
    panel.handle_event(PhaseChanged(Phase.IDLE))
    assert rows(panel) == []
    assert not panel.busy
    assert panel._bar_text() == S.PHASE_TEXT[Phase.IDLE]  # no outcome of a request that is not shown


def test_new_conversation_is_public_for_the_tray(make):
    """The tray reaches it through hayate/app.py; the "+" button and the menu use the same method."""
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    finish(panel, 1, "done", "終わりました。")
    assert panel._bar_text() == "終わりました。"
    panel.new_conversation()
    assert actions.calls == [("new_conversation",)]
    assert rows(panel) == [] and panel._feed.widgets == [] and panel._feed.isHidden()
    assert panel._outcome_line == "" and panel._bar_text() == S.PHASE_TEXT[Phase.IDLE]
    for event in (StepStarted(1, 2, "click", "クリック"), AssistantText(1, "古い"), TaskFinished(1, "done", "古い", 1.0, 1)):
        panel.handle_event(event)
    assert rows(panel) == []
    assert not hasattr(panel, "_new_conversation")
    panel._build_menu().actions()[0].trigger()
    assert actions.calls == [("new_conversation",)] * 2


def test_older_requests_stay_above_dimmed(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel, 1, "一つ目")
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    finish(panel, 1, "done", "一つ目が終わりました。")
    start(panel, 2, "二つ目")
    panel.handle_event(AssistantText(2, "二つ目です。"))
    old = [row for row in rows(panel) if row.task_id == 1]
    new = [row for row in rows(panel) if row.task_id == 2]
    assert old and all(row.old for row in old)
    assert new and not any(row.old for row in new)
    assert panel._feed.widgets[kinds(panel).index("text")].tone == "muted"
    assert panel._feed.widgets[-1].tone == "text"


def test_a_replaced_request_is_stopped_and_the_new_one_shown(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel, 1, "古い依頼")
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    panel.handle_event(PhaseChanged(Phase.STOPPING))
    panel.handle_event(TaskFinished(1, "stopped", "停止しました。", 1.0, 1))
    assert panel._view == "bar"  # no flash of the full view between the two requests
    panel.handle_event(TaskStarted(2, "新しい依頼"))
    panel.handle_event(PhaseChanged(Phase.THINKING))
    assert panel.busy and panel._view == "bar"
    assert [row.kind for row in rows(panel) if row.task_id == 1] == ["request", "step", "outcome", "meta"]
    assert rows(panel)[-1].text == "新しい依頼"


def test_failed_step_shows_its_note(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "key", "キー操作", "Ctrl+S"))
    widget = panel._feed.widgets[1]
    before = widget.height()
    panel.handle_event(StepFinished(1, 1, False, "保存ダイアログが表示されませんでした"))
    row = rows(panel)[1]
    assert (row.state, row.note) == ("failed", "保存ダイアログが表示されませんでした")
    assert widget.height() > before  # the note has its own line
    assert "保存ダイアログが表示されませんでした" in widget.toolTip()


def test_request_text_is_two_lines_at_most_with_the_full_text_as_tool_tip(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    text = "明日の予定をカレンダーに追加して。" * 8
    start(panel, 1, text)
    settle()
    widget = panel._feed.widgets[0]
    assert widget.toolTip() == plain_tip(text)
    assert widget.label.truncated
    assert widget.label.height() == 2 * widget.label.line_height()


def test_feed_keeps_at_most_300_rows(qapp):
    model = FeedModel()
    view = feed.FeedView(model)
    model.start_task(1, "たくさん")
    for index in range(400):
        model.step_started(1, index, "click", "クリック", str(index))
        model.step_finished(1, index, True)
    assert len(model.rows) == feed.MAX_ROWS == 300
    assert len(view.widgets) == 300
    assert model.rows[-1].detail == "399" and model.rows[0].detail == "100"
    view.deleteLater()


def test_feed_follows_the_newest_row_unless_scrolled_up(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel)
    for index in range(30):
        panel.handle_event(StepStarted(1, index, "click", "クリック", f"項目 {index}"))
        panel.handle_event(StepFinished(1, index, True))
    settle()
    bar = panel._feed.verticalScrollBar()
    assert bar.maximum() > 0
    assert bar.value() == bar.maximum()

    bar.setValue(0)  # the user scrolls up to read
    panel.handle_event(StepStarted(1, 100, "click", "クリック", "あとから"))
    settle()
    assert bar.value() == 0

    bar.setValue(bar.maximum())  # back at the end: following again
    panel.handle_event(StepStarted(1, 101, "click", "クリック", "さらに"))
    settle()
    assert bar.value() == bar.maximum()


def test_a_new_request_is_followed_even_after_the_user_scrolled_up(make):
    panel, _actions, _store = make()  # compact while working: the feed is out of sight during the request
    idle(panel)
    for task in range(1, 4):
        start(panel, task, f"依頼 {task}")
        for index in range(6):
            panel.handle_event(StepStarted(task, index, "click", "クリック", f"項目 {index}"))
            panel.handle_event(StepFinished(task, index, True))
        panel.handle_event(AssistantText(task, f"依頼 {task} の答えです。" * 3))
        finish(panel, task, "done", f"依頼 {task} の答えです。" * 3, steps=6)
        settle()
    bar = panel._feed.verticalScrollBar()
    assert 0 < bar.maximum() == bar.value()
    bar.setValue(0)  # the user scrolls up to read the first answer
    settle()

    panel._edit.set_text("次の依頼")
    panel._send_clicked()
    start(panel, 4, "次の依頼")
    settle()
    for index in range(6):
        panel.handle_event(StepStarted(4, index, "click", "クリック", f"項目 {index}"))
        panel.handle_event(StepFinished(4, index, True))
    panel.handle_event(AssistantText(4, "新しい答えです。"))
    finish(panel, 4, "done", "新しい答えです。", steps=6)
    settle()
    assert panel._view == "full"
    assert bar.value() == bar.maximum()
    answer = [w for w in panel._feed.widgets if isinstance(w, feed._TextRow)][-1]
    assert answer.text() == "新しい答えです。"
    top = answer.mapTo(panel._feed.viewport(), QPoint(0, 0)).y()
    assert 0 <= top and top + answer.height() <= panel._feed.viewport().height()


@pytest.mark.parametrize("compact", [True, False])
def test_a_long_answer_opens_at_its_start(make, compact):
    panel, _actions, _store = make(compact_while_working=compact)
    idle(panel)
    start(panel)
    for index in range(8):
        panel.handle_event(StepStarted(1, index, "click", "クリック", f"項目 {index}"))
        panel.handle_event(StepFinished(1, index, True))
    answer = "\n".join(f"{index + 1} 行目の答えです。" for index in range(40))
    panel.handle_event(AssistantText(1, answer))
    finish(panel, summary=answer, steps=8)
    settle()
    assert panel._view == "full"
    bar = panel._feed.verticalScrollBar()
    row = [w for w in panel._feed.widgets if isinstance(w, feed._TextRow)][-1]
    assert row.text().startswith("1 行目")
    assert 0 < bar.value() == row.y() < bar.maximum()  # its first line at the top of the feed, the rest below

    bar.setValue(bar.maximum())  # the user reads on: the view is theirs
    panel.handle_event(PhaseChanged(Phase.IDLE))
    settle()
    assert bar.value() == bar.maximum()

    start(panel, 2, "次の依頼")  # a new request is followed at the end again
    panel.handle_event(StepStarted(2, 1, "click", "クリック", "ボタン"))
    settle()
    assert bar.value() == bar.maximum()
    finish(panel, 2, summary="短い答えです。")  # an answer that fits is shown whole, at the end
    settle()
    short = [w for w in panel._feed.widgets if isinstance(w, feed._TextRow)][-1]
    assert short.text() == "短い答えです。" and bar.value() == bar.maximum()
    assert short.y() + short.height() <= bar.value() + panel._feed.viewport().height()


def test_the_requests_the_feed_knows_stay_as_few_as_its_rows(qapp):
    model = FeedModel()
    view = feed.FeedView(model)
    for task in range(1, 1001):
        model.start_task(task, f"依頼 {task}")
        model.step_started(task, 1, "click", "クリック")
        model.step_finished(task, 1, True)
        model.finish(task, "done", "はい。", 1.0, 1)
    assert len(model.rows) == feed.MAX_ROWS and len(view.widgets) == feed.MAX_ROWS
    assert len(model._tasks) <= feed.MAX_ROWS + 1
    assert not model.knows(1) and model.knows(1000)
    model.start_task(1001, "まだ動いている")
    for index in range(feed.MAX_ROWS + 5):  # a long request pushes even its own request row out
        model.step_started(1001, index, "click", "クリック", str(index))
    assert model.knows(1001)
    model.step_finished(1001, feed.MAX_ROWS + 4, True)
    assert model.rows[-1].state == "ok"
    view.deleteLater()


# ============================================================================== Markdown
@pytest.mark.parametrize(
    "text",
    [
        "メモ帳を開いて、買い物リストを書きました。",
        "a * b = c、x_1 と y_2",
        "my_file_name.txt を保存しました",
        "2*3 は 6 です",
        "__init__.py と C:\\__pycache__\\x を確認しました",
        "#1 の項目と #hashtag",
        "-5度、*注",
        "** 太字ではない **",
        "it`s",
        "1. 一つ目\n2. 二つ目",
        "",
    ],
)
def test_text_without_marks_is_returned_unchanged(text):
    assert S.strip_marks(text) == text


@pytest.mark.parametrize(
    "text, shown",
    [
        ("**保存**しました。", "保存しました。"),
        ("__強調__です", "強調です"),
        ("`report.txt` を確認", "report.txt を確認"),
        ("``a`b`` を入力", "a`b を入力"),
        ("`**x**` はそのまま", "**x** はそのまま"),  # nothing changes inside `...`
        ("**`x`** も", "x も"),
        ("## 結果", "結果"),
        ("# 見出し\n本文", "見出し\n本文"),
        ("- 一つ目\n* 二つ目\n  - 下位", "・一つ目\n・二つ目\n  ・下位"),
        ("**a** と **b**", "a と b"),
        (
            "## 結果\n**保存**しました。`report.txt` を確認してください。\n- 一つ目\n* 二つ目\n__強調__",
            "結果\n保存しました。report.txt を確認してください。\n・一つ目\n・二つ目\n強調",
        ),
        ("**二行に\nまたがる**", "**二行に\nまたがる**"),  # marks only count within one line
    ],
)
def test_markdown_marks_are_taken_out(text, shown):
    assert S.strip_marks(text) == shown


def test_the_feed_and_the_bar_show_text_without_marks(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel)
    for chunk in ("## 結", "果\n**保", "存**しました。`rep", "ort.txt`"):  # marks split across deltas
        panel.handle_event(AssistantDelta(1, chunk))
    assert rows(panel)[-1].text == "結果\n保存しました。report.txt"
    assert panel._feed.widgets[-1].text() == "結果\n保存しました。report.txt"
    reply = "## 結果\n**保存**しました。`report.txt` を確認してください。\n- 一つ目"
    panel.handle_event(AssistantText(1, reply))
    finish(panel, 1, "done", reply)
    shown = "結果\n保存しました。report.txt を確認してください。\n・一つ目"
    assert [row.text for row in rows(panel) if row.kind == "text"] == [shown]  # the summary is not added again
    assert panel._feed.widgets[1].text() == shown
    assert panel._bar_text() == "結果"

    start(panel, 2)
    panel.handle_event(AssistantText(2, "**ここまで**進めました。"))
    panel.handle_event(TaskFinished(2, "limit", "**ここまで**進めました。\n\n手順の上限（40）に達しました。", 9.0, 40))
    assert [(row.kind, row.text) for row in rows(panel) if row.task_id == 2][1:3] == [
        ("text", "ここまで進めました。"), ("outcome", "手順の上限（40）に達しました。"),
    ]
    assert panel._feed.widgets[-2].label.text() == "手順の上限（40）に達しました。"


def test_cards_show_the_models_words_without_marks(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(ConfirmRequested(7, "**メールを送信**", "1. 入力 「**重要** `rm` __init__」", "model"))
    card = panel._card
    assert card.title.text() == "メールを送信"
    assert card.detail.text() == "1. 入力 「**重要** `rm` __init__」"  # what will be typed, exactly
    panel.handle_event(RequestClosed(7))
    panel.handle_event(ConfirmRequested(8, "「**」を含む名前のボタンを押します", "「**」", "policy"))
    assert panel._card.title.text() == "「**」を含む名前のボタンを押します"  # written by the agent's code: as it is
    panel.handle_event(RequestClosed(8))
    panel.handle_event(QuestionAsked(10, "## どれにしますか？\n**A** か **B**", ("A", "B")))
    assert panel._card.question.text() == "どれにしますか？\nA か B"


# ============================================================================== tool tips
def test_tool_tips_show_untrusted_text_as_it_is(make, qtbot):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel, 1, "<b>太字</b> にして")
    panel.handle_event(StepStarted(1, 1, "type", "入力", "「<b>太字</b>を<u>下線</u>で」"))
    panel.handle_event(StepFinished(1, 1, False, "<i>失敗</i>"))
    request, step = panel._feed.widgets[:2]
    for widget, text in ((request, "<b>太字</b> にして"), (step, "入力 「<b>太字</b>を<u>下線</u>で」\n<i>失敗</i>")):
        assert widget.toolTip() == plain_tip(text)
        assert "&lt;b&gt;" in widget.toolTip() or "&lt;i&gt;" in widget.toolTip()
        assert "<b>" not in widget.toolTip()
    question(panel, options=("<h1>大</h1> 選択肢",))
    option = panel._card.option_buttons[0]
    assert option.toolTip() == plain_tip("<h1>大</h1> 選択肢") and "<h1>" not in option.toolTip()
    assert plain_tip("") == ""
    assert plain_tip("a\nb & <c>") == "<p style='white-space:pre'>a\nb &amp; &lt;c&gt;</p>"
    # Qt does not wrap it (it would squeeze a short text into a narrow box): long lines are broken here,
    # at about 80 half-width characters, after a space when there is one.
    lines = plain_tip("予定" * 50 + "\n" + ("word " * 30).strip())[len("<p style='white-space:pre'>"):-len("</p>")].split("\n")
    assert lines[:3] == ["予定" * 20, "予定" * 20, "予定" * 10]
    assert all(len(line) <= 80 and not line.endswith(" ") for line in lines[3:]) and len(lines) == 5
    assert " ".join(lines[3:]).split() == ["word"] * 30

    # A one-line label cut with "…" shows its whole text as a tool tip: escaped too.
    label = panel._bar.text
    panel._set_view("bar")
    label.setText("<b>" + "長い文" * 40 + "</b>")
    settle()
    QApplication.sendEvent(label, QHelpEvent(QEvent.Type.ToolTip, QPoint(5, 5), label.mapToGlobal(QPoint(5, 5))))
    assert QToolTip.text() == plain_tip(label.text())
    QToolTip.hideText()


# ============================================================================ the editor
def test_enter_sends_the_trimmed_text_and_clears_the_field(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    panel._edit.setPlainText("  メモ帳を開いて \n")
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    assert actions.calls == [("submit", "メモ帳を開いて")]
    assert panel._edit.toPlainText() == ""


def test_shift_enter_inserts_a_newline(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    qtbot.keyClicks(panel._edit, "one")
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    qtbot.keyClicks(panel._edit, "two")
    assert panel._edit.toPlainText() == "one\ntwo"
    assert actions.calls == []
    qtbot.keyClick(panel._edit, Qt.Key.Key_Enter)  # the keypad key sends as well
    assert actions.calls == [("submit", "one\ntwo")]


def test_empty_input_is_not_sent(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    assert not panel._send.isEnabled()
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    panel._edit.setPlainText("   \n  ")
    assert not panel._send.isEnabled()
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    panel._send.click()
    assert actions.calls == []
    panel._edit.setPlainText("x")
    assert panel._send.isEnabled()


def test_enter_does_not_send_while_the_input_method_is_composing(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    edit = panel._edit
    QApplication.sendEvent(edit, QInputMethodEvent("にほんご", []))  # pre-edit text, not yet confirmed
    assert edit.composing
    qtbot.keyClick(edit, Qt.Key.Key_Return)  # this Enter confirms the conversion; it must not send
    assert actions.calls == []

    commit = QInputMethodEvent()
    commit.setCommitString("日本語")
    QApplication.sendEvent(edit, commit)
    assert not edit.composing
    assert edit.toPlainText() == "日本語"
    qtbot.keyClick(edit, Qt.Key.Key_Return)
    assert actions.calls == [("submit", "日本語")]


def test_up_arrow_in_the_empty_field_recalls_the_last_request(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    qtbot.keyClick(panel._edit, Qt.Key.Key_Up)
    assert panel._edit.toPlainText() == ""  # nothing sent yet
    panel._edit.setPlainText("天気を調べて")
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    qtbot.keyClick(panel._edit, Qt.Key.Key_Up)
    assert panel._edit.toPlainText() == "天気を調べて"
    panel._edit.setPlainText("別の文")
    qtbot.keyClick(panel._edit, Qt.Key.Key_Up)  # not empty: the arrow key only moves the cursor
    assert panel._edit.toPlainText() == "別の文"
    assert actions.calls == [("submit", "天気を調べて")]


def test_send_button_becomes_stop_while_a_request_runs(make):
    panel, actions, _store = make(compact_while_working=False)
    idle(panel)
    assert panel._send.icon_name == "send" and panel._send.toolTip() == "送信"
    panel._edit.setPlainText("メモ帳を開いて")
    panel._send.click()
    assert actions.calls == [("submit", "メモ帳を開いて")]

    start(panel)
    assert panel._send.icon_name == "stop" and panel._send.fill == "danger"
    assert panel._send.isEnabled() and panel._send.toolTip() == "停止"  # always enabled, also with an empty field
    panel._send.click()
    assert actions.calls[-1] == ("stop",)

    finish(panel)
    assert panel._send.icon_name == "send" and not panel._send.isEnabled()


def test_bar_has_a_stop_button_while_a_request_runs(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    assert panel._view == "bar"
    assert panel._bar.stop.isVisible() and panel._bar.stop.text() == "停止"
    panel._bar.stop.click()
    assert actions.calls == [("stop",)]
    assert panel._view == "bar"  # stopping is not expanding
    finish(panel, 1, "stopped", "停止しました。")
    panel._choose_view("bar")
    assert not panel._bar.stop.isVisible()


@pytest.mark.parametrize(
    "phase, placeholder",
    [
        (Phase.STARTING, S.PLACEHOLDER_STARTING),
        (Phase.NEEDS_LOGIN, "サインインすると使えます"),
        (Phase.ERROR, S.PLACEHOLDER_ERROR),
    ],
)
def test_editor_is_disabled_with_an_explanation_when_unavailable(make, qtbot, phase, placeholder):
    panel, actions, _store = make()
    panel.handle_event(PhaseChanged(phase, "x"))
    assert not panel._edit.isEnabled()
    assert panel._edit.placeholderText() == placeholder
    assert not panel._send.isEnabled()
    panel._edit.setPlainText("無視される")
    panel._send_editor()
    assert actions.calls == []
    idle(panel)
    assert panel._edit.isEnabled()
    assert panel._edit.placeholderText() == "やってほしいことを入力（Enterで送信）"


def test_editor_grows_to_four_lines_then_scrolls(make):
    panel, _actions, _store = make()
    idle(panel)
    settle()
    one = panel._edit.height()
    heights = []
    for lines in range(1, 8):
        panel._edit.setPlainText("\n".join("行" for _ in range(lines)))
        heights.append(panel._edit.height())
    assert heights[0] == one
    assert heights[0] < heights[1] < heights[2] < heights[3]
    assert heights[3] == heights[4] == heights[6]  # four lines at most
    assert panel._edit.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    panel._edit.setPlainText("")
    assert panel._edit.height() == one
    assert panel._edit.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff


@pytest.mark.parametrize("text", ["abcdefghij" * 40, "あいうえおかきくけこさしすせそたちつてと" * 20])
def test_a_scrolled_request_field_shows_no_sliver_of_the_line_above(make, text):
    panel, _actions, _store = make()
    idle(panel)
    edit = panel._edit
    edit.set_text(text)  # one long wrapped line: the field scrolls to its end
    settle()
    assert edit.verticalScrollBar().value() > 0
    assert edit.document().documentMargin() == 0
    assert edit.viewport().height() == edit.shown_lines() * edit._line_height()  # whole lines, nothing more
    image = panel._box.grab().toImage()
    origin = edit.viewport().mapTo(panel._box, QPoint(0, 0))
    background = QColor(edit.background())
    for y in range(origin.y(), origin.y() + math.ceil(edit.first_line_top())):
        for x in range(origin.x(), origin.x() + edit.viewport().width()):
            pixel = image.pixelColor(x, y)
            assert max(abs(pixel.red() - background.red()), abs(pixel.green() - background.green()),
                       abs(pixel.blue() - background.blue())) <= 2, (x, y, pixel.name())
    # Also the very first row of the text area (where the line above used to show through).
    row = [image.pixelColor(x, origin.y()) for x in range(origin.x(), origin.x() + edit.viewport().width())]
    assert all(abs(pixel.lightness() - background.lightness()) <= 2 for pixel in row)


def test_long_text_wraps_in_the_editor_and_the_panel_grows_with_it(make):
    panel, _actions, _store = make()
    idle(panel)
    settle()
    before = panel.height()
    bottom_right = corner(panel, "br")
    panel._edit.setPlainText("デスクトップにある請求書フォルダーを開いて、今月分のPDFを日付順に並べ替えて")
    settle()
    assert panel.height() > before
    assert corner(panel, "br") == bottom_right  # it grows upwards from the anchored corner


def test_the_empty_field_names_the_users_hot_keys(make, monkeypatch):
    monkeypatch.setattr(Panel, "hotkeys_shown", True)  # (on Windows, where the hot keys exist)
    voice = FakeVoice("ready")
    panel, _actions, store = make(voice=voice)
    idle(panel)
    hint = f"{S.PLACEHOLDER}\n呼び出し Ctrl+Alt+Space\n長押しで音声入力"  # one line each; holding that key talks
    assert panel._edit.placeholderText() == hint
    settle()
    hint_lines = panel._edit._placeholder_lines()
    assert hint_lines >= 3 and panel._edit.height() == editor_height(panel, hint_lines)  # all of the hint is seen

    store.update(hotkey_talk="ctrl+alt+v")  # an extra talk key of the user's own is named as well
    panel.refresh_settings()
    assert panel._edit.placeholderText() == f"{hint}\n押している間 音声入力 Ctrl+Alt+V"

    store.update(hotkey_summon="ctrl+shift+h", voice_enabled=False)
    panel.refresh_settings()
    assert panel._edit.placeholderText() == f"{S.PLACEHOLDER}\n呼び出し Ctrl+Shift+H"  # the user's key; no voice key
    panel._edit.set_text("メモ帳を開いて")
    settle()
    assert panel._edit.height() == editor_height(panel, 1)  # typed text: as many lines as it has
    start(panel)
    assert panel._edit.placeholderText() == S.PLACEHOLDER_BUSY  # while Claude works: what the field does now


def test_only_hot_keys_that_work_are_named(make, monkeypatch):
    monkeypatch.setattr(Panel, "hotkeys_shown", True)
    panel, _actions, _store = make(voice=FakeVoice("ready"), hotkey_talk="ctrl+alt+v")
    panel.hotkey_in_use = lambda field: field == "hotkey_talk"  # the summon key is taken by another program
    idle(panel)
    # (and no "長押しで音声入力" either: it is the summon key that would be held)
    assert panel._edit.placeholderText() == f"{S.PLACEHOLDER}\n押している間 音声入力 Ctrl+Alt+V"
    panel.hotkey_in_use = lambda field: False
    panel.refresh_settings()
    assert panel._edit.placeholderText() == S.PLACEHOLDER


def test_on_a_narrow_panel_the_hint_in_the_empty_field_gives_way_before_the_answer(make, screens, monkeypatch):
    monkeypatch.setattr(Panel, "hotkeys_shown", True)
    box = ScreenBox(0, 0, 683, 384, 2.0, (0, 0, 683, 336), True)  # 1366x768 at 200 %: a panel of 273 x 208
    screens(box)
    panel, _actions, _store = make(voice=FakeVoice("ready"))
    idle(panel)
    start(panel)
    answer = "\n".join(f"{index + 1}. 領収書を登録しました。" for index in range(20))
    panel.handle_event(AssistantText(1, answer))
    finish(panel, summary=answer)
    settle()
    assert (panel.width(), panel.height()) == Panel.size_limits(box) and nothing_squeezed(panel)
    assert panel._feed.isVisibleTo(panel)  # the answer is there ...
    row = [w for w in panel._feed.widgets if isinstance(w, feed._TextRow)][-1]
    top = row.mapTo(panel._feed.viewport(), QPoint(0, 0)).y()
    assert 0 <= top < panel._feed.viewport().height()  # ... from its first line
    edit = panel._edit
    full_hint = f"{S.PLACEHOLDER}\n呼び出し Ctrl+Alt+Space\n長押しで音声入力"
    assert edit.shown_lines() < edit._hint_lines(full_hint)  # the hint gave way ...
    assert edit._placeholder_lines() <= edit.shown_lines()  # ... to a shorter form of it, shown whole
    assert edit.height() == editor_height(panel, edit.shown_lines())
    assert not panel._edit.verticalScrollBar().isVisible()  # (a hint is not something to scroll)


@pytest.mark.parametrize(
    "keys, named",
    [
        ({}, ["呼び出し Ctrl+Alt+Space", "長押しで音声入力"]),
        ({"hotkey_talk": "ctrl+alt+v"}, ["呼び出し Ctrl+Alt+Space"]),
        ({"hotkey_summon": "ctrl+shift+alt+f12", "hotkey_talk": "ctrl+alt+pagedown"}, ["呼び出し Ctrl+Shift+Alt+F12"]),
    ],
    ids=["usual keys", "extra talk key", "long keys"],
)
def test_on_a_narrow_panel_the_hint_is_never_cut_off(make, screens, monkeypatch, keys, named):
    monkeypatch.setattr(Panel, "hotkeys_shown", True)
    panel, _actions, _store = make(voice=FakeVoice("ready"), **keys)
    idle(panel)
    settle()
    edit = panel._edit
    wide_hint = edit.placeholderText()
    assert all(line in wide_hint.split("\n") for line in named)
    screens(ScreenBox(0, 0, 683, 384, 2.0, (0, 0, 683, 336), True))  # to 1366x768 at 200 %: a panel 273 px wide
    panel._screens_changed()
    settle()
    assert panel.width() == 273
    # Every line of the hint is seen: a shorter form of it rather than one cut off at the bottom
    # (which showed "押している間 音声入力" without its keys).
    assert edit._placeholder_lines() <= edit.shown_lines()
    assert edit.height() == editor_height(panel, edit._placeholder_lines())
    assert all(line in edit.placeholderText().split("\n") for line in named)  # each hot key with its keys
    screens(FULL_HD)  # and back
    panel._screens_changed()
    settle()
    assert edit.placeholderText() == wide_hint and edit._placeholder_lines() <= edit.shown_lines()


@pytest.mark.parametrize("while_", ["question", "working"])
def test_on_a_narrow_panel_the_hint_of_a_crowded_field_is_never_cut_off(make, screens, while_):
    screens(ScreenBox(0, 0, 683, 384, 2.0, (0, 0, 683, 336), True))  # 1366x768 at 200 %: a panel 273 px wide
    panel, _actions, _store = make(voice=FakeVoice("ready"))  # (with the microphone button beside the field)
    idle(panel)
    start(panel)
    if while_ == "question":
        question(panel, options=("ドキュメントフォルダーに保存する", "デスクトップに保存する", "保存しないで閉じる"))
        forms = (S.PLACEHOLDER_QUESTION, *S.PLACEHOLDER_QUESTION_SHORTER)
    else:
        panel._choose_view("full")
        panel.handle_event(Notice("warn", "プランの利用上限が近づいています（91%）。\nこのまま続けると、しばらく使えなくなります。"))
        for step in range(1, 9):
            panel.handle_event(StepStarted(1, step, "click", "クリック", f"「ボタン{step}」"))
            panel.handle_event(StepFinished(1, step, True))
        forms = (S.PLACEHOLDER_BUSY, *S.PLACEHOLDER_BUSY_SHORTER)
    settle()
    edit = panel._edit
    assert edit.shown_lines() == 1  # the field gave way for the card (or the notice and the steps) ...
    # ... and shows its hint, or a shorter form of it where the font needs that (Windows' font is
    # narrower: there the whole hint may fit in the line) ...
    assert edit.placeholderText() in forms
    assert edit._placeholder_lines() <= edit.shown_lines()  # ... whole, not its first line cut off


def test_the_hot_keys_are_not_named_where_there_are_none(make):
    voice = FakeVoice("ready")
    panel, _actions, _store = make(voice=voice)  # (the fixture: as on a machine without hot keys)
    idle(panel)
    assert panel._edit.placeholderText() == S.PLACEHOLDER
    settle()
    assert panel._edit.height() == editor_height(panel, 1)


# ================================================================================== cards
def confirm(panel: Panel, request_id: int = 7, source: str = "model", detail: str = "宛先: tanaka@example.com") -> None:
    panel.handle_event(ConfirmRequested(request_id, "メールを送信", detail, source))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))


@pytest.mark.parametrize("approved", [True, False])
def test_confirmation_card_answers_and_waits_for_the_request_to_close(make, approved):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    confirm(panel)
    card = panel._card
    assert isinstance(card, ConfirmCard)
    assert card.isVisibleTo(panel)
    assert card.title.text() == "メールを送信" and card.detail.text() == "宛先: tanaka@example.com"
    assert (card.approve.text(), card.deny.text()) == ("実行する", "やめる")
    assert card.approve.property("kind") == "primary"

    (card.approve if approved else card.deny).click()
    assert actions.calls == [("answer_confirm", 7, approved)]
    assert not card.approve.isEnabled() and not card.deny.isEnabled()
    card.approve.click()
    card.deny.click()
    assert len(actions.calls) == 1  # a second click does nothing
    assert panel._card is card  # it stays until the agent closes the request

    panel.handle_event(RequestClosed(7))
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert panel._card is None


def test_no_key_approves_a_confirmation(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    confirm(panel)
    card = panel._card
    for button in (card.approve, card.deny):
        assert button.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert not button.autoDefault() and not button.isDefault()
        assert button.shortcut().isEmpty()
    for target in (panel, card, panel._edit):
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space, Qt.Key.Key_Y):
            qtbot.keyClick(target, key)
    assert not [call for call in actions.calls if call[0] == "answer_confirm"]
    assert panel._card is card


@pytest.mark.parametrize("source, tag", [("model", "確認"), ("policy", "安全確認"), ("every_step", "毎回確認")])
def test_confirmation_card_names_its_source(make, source, tag):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    confirm(panel, source=source)
    assert [label.text() for label in panel._card.findChildren(QLabel)] == [tag]


def test_confirmation_without_detail_and_with_a_very_long_one(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    confirm(panel, detail="")
    assert panel._card.detail.isHidden()
    short = panel._card.height()

    long_detail = "\n".join(f"{index} 行目の説明です。" for index in range(40))
    confirm(panel, request_id=8, detail=long_detail)
    settle()
    card = panel._card
    assert card.request_id == 8
    assert short < card.height() <= theme.CARD_MAX_HEIGHT  # the detail scrolls instead of the card growing
    shown = card.detail.height() / card.detail.block.line_height()
    assert shown == int(shown) and 2 <= shown <= 6  # whole lines only
    assert card.detail.verticalScrollBar().maximum() > 0
    assert card.approve.isVisibleTo(panel) and card.geometry().contains(card.approve.geometry())


def question(panel: Panel, request_id: int = 9, options: tuple[str, ...] = ("ドキュメント", "デスクトップ")) -> None:
    panel.handle_event(QuestionAsked(request_id, "保存先はどこにしますか？", options))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))


def test_question_card_option_answers_with_its_text(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel)
    card = panel._card
    assert isinstance(card, QuestionCard)
    assert card.question.text() == "保存先はどこにしますか？"
    assert [button.text() for button in card.option_buttons] == ["ドキュメント", "デスクトップ"]
    card.option_buttons[1].click()
    assert actions.calls == [("answer_question", 9, "デスクトップ")]
    assert not any(button.isEnabled() for button in card.option_buttons)
    assert not card.field.isEnabled() and not card.dismiss.isEnabled()
    panel.handle_event(RequestClosed(9))
    assert panel._card is None


def test_question_card_free_text(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel, options=())
    card = panel._card
    assert card.option_buttons == []
    assert not card.send.isEnabled()
    card.send.click()
    qtbot.keyClick(card.field, Qt.Key.Key_Return)
    assert actions.calls == []  # nothing typed: nothing sent

    qtbot.keyClicks(card.field, " D:/reports ")
    assert card.send.isEnabled()
    qtbot.keyClick(card.field, Qt.Key.Key_Return)
    assert actions.calls == [("answer_question", 9, "D:/reports")]

    question(panel, request_id=10, options=())
    card = panel._card
    card.field.setText("ボタンで送る")
    card.send.click()
    assert actions.calls[-1] == ("answer_question", 10, "ボタンで送る")


def test_question_card_field_respects_the_input_method(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel, options=())
    field = panel._card.field
    QApplication.sendEvent(field, QInputMethodEvent("かいぎしつ", []))
    qtbot.keyClick(field, Qt.Key.Key_Return)
    assert actions.calls == []
    commit = QInputMethodEvent()
    commit.setCommitString("会議室")
    QApplication.sendEvent(field, commit)
    qtbot.keyClick(field, Qt.Key.Key_Return)
    assert actions.calls == [("answer_question", 9, "会議室")]


def inside_viewport(area, widget) -> bool:
    """The widget lies completely inside the visible part of a scroll area."""
    top_left = widget.mapTo(area.viewport(), QPoint(0, 0))
    return top_left.x() >= 0 and top_left.x() + widget.width() <= area.viewport().width()


@pytest.mark.parametrize("screen", [LAPTOP, FULL_HD], ids=["1366x768", "1920x1080"])
def test_long_options_never_make_the_question_card_wider_than_the_panel(make, screens, screen):
    screens(screen)
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    long = "共有ドライブ（営業部／二〇二六年度／見積書と請求書と納品書のまとめ）に保存して、関係者にも知らせる" + "あ" * 11
    assert len(long) >= 60
    options = (long, "共有ドライブ（経理部／二〇二六年度／請求書）に保存する", "保存しない")
    panel.handle_event(QuestionAsked(9, "どこに保存しますか？" * 4, options))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))
    settle()
    card, area = panel._card, panel._card_area
    assert panel.width() == 380
    assert card.width() <= area.viewport().width()
    for widget in (card.dismiss, card.send, card.field, card.question, *card.option_buttons):
        assert inside_viewport(area, widget), widget
        assert whole(panel, widget), widget
    first = card.option_buttons[0]
    lines = first.shown_text().split("\n")
    assert 2 <= len(lines) <= 3 and "".join(lines) == long  # wrapped, nothing cut
    assert first.width() <= area.viewport().width()
    assert first.height() >= first.heightForWidth(first.width()) > card.option_buttons[2].height()
    assert card.option_buttons[2].shown_text() == "保存しない"  # a short one stays on one line
    assert first.accessibleName() == long and first.toolTip() == plain_tip(long)
    first.click()
    assert actions.calls == [("answer_question", 9, long)]  # the whole text is the answer


def test_an_option_too_long_for_three_lines_is_cut_in_the_middle(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    longer = "デスクトップの「見積書」フォルダーにある二〇二六年度の見積書をすべて開いて、" * 3 + "最後に古い版を削除する"
    question(panel, options=(longer, "やめておく"))
    settle()
    choice = panel._card.option_buttons[0]
    lines = choice.shown_text().split("\n")
    shown = "".join(lines)
    assert len(lines) == 3 and "…" in shown
    head, tail = shown.split("…")
    assert longer.startswith(head) and longer.endswith(tail)  # the start and the end are both in sight
    assert len(head) > 10 and tail.endswith("古い版を削除する")
    assert whole(panel, choice) and choice.width() <= panel._card_area.viewport().width()
    choice.click()
    assert actions.calls == [("answer_question", 9, longer)]


def test_a_long_path_option_fills_its_lines_from_the_first_one(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    path = r"C:\Users\Public\Documents\quarterly_report_2026_final_revision_reviewed_by_finance_department_draft.docx"
    question(panel, options=(path, "やめておく"))
    settle()
    choice = panel._card.option_buttons[0]
    lines = choice.shown_text().split("\n")
    assert len(lines) <= 3
    # Not "C:" alone on the first line (the rest of a path has no place to break, so it went to the next line).
    room = choice._room(choice.width())
    metrics = QFontMetricsF(choice.font())
    assert path.startswith(lines[0]) and metrics.horizontalAdvance(lines[0]) > 0.75 * room
    shown = "".join(lines)
    if "…" in shown:  # (with a wider font it may still be cut, in the middle)
        head, tail = shown.split("…")
        assert path.startswith(head) and path.endswith(tail) and tail.endswith(".docx")
    else:
        assert shown == path
    choice.click()
    assert actions.calls[-1] == ("answer_question", 9, path)


def test_options_that_differ_at_the_end_look_different(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    a = "デスクトップの「見積書_最新版.xlsx」を上書きして保存し、元のファイルは削除する"
    b = "デスクトップの「見積書_最新版.xlsx」を上書きして保存し、元のファイルは残しておく"
    question(panel, options=(a, b))
    settle()
    shown = [choice.shown_text() for choice in panel._card.option_buttons]
    assert shown[0] != shown[1]
    assert shown[0].endswith("削除する") and shown[1].endswith("残しておく")


def test_an_ampersand_in_an_option_is_text_not_a_shortcut(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel, options=("R&D部", "Tom & Jerry"))
    settle()
    rd, tom = panel._card.option_buttons
    assert (rd.text(), tom.text()) == ("R&&D部", "Tom && Jerry")  # "&&" draws one "&", no mnemonic
    assert rd.shown_text() == "R&D部" and tom.shown_text() == "Tom & Jerry"
    assert rd.shortcut().isEmpty() and tom.shortcut().isEmpty()
    rd.click()
    assert actions.calls == [("answer_question", 9, "R&D部")]


def test_question_card_dismiss_answers_none(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel)
    assert panel._card.dismiss.text() == "やめる"
    panel._card.dismiss.click()
    assert actions.calls == [("answer_question", 9, None)]


def test_request_field_answers_an_open_question(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel)
    assert panel._edit.isEnabled()
    panel._edit.setPlainText(" 前回と同じ場所 ")
    assert panel._send.icon_name == "send"  # with an answer typed, the button sends it
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    assert actions.calls == [("answer_question", 9, "前回と同じ場所")]
    assert panel._edit.toPlainText() == ""
    assert not panel._card.field.isEnabled()
    # A second text is a new request, not a second answer.
    panel._edit.setPlainText("やっぱり別のことをして")
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    assert actions.calls[-1] == ("submit", "やっぱり別のことをして")


def test_a_newer_request_replaces_the_card_and_other_ids_do_not_close_it(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    confirm(panel, request_id=1)
    first = panel._card
    question(panel, request_id=2)
    second = panel._card
    assert second is not first and isinstance(second, QuestionCard)
    panel.handle_event(RequestClosed(1))  # the old request closing must not remove the new card
    assert panel._card is second
    panel.handle_event(RequestClosed(2))
    assert panel._card is None


def test_card_leaves_when_the_request_ends(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    confirm(panel)
    finish(panel, 1, "stopped", "停止しました。")
    assert panel._card is None

    start(panel, 2)
    question(panel)
    panel.handle_event(TaskStarted(3, "次の依頼"))  # replaced before it was answered
    assert panel._card is None


def test_sign_in_card(make):
    panel, actions, _store = make()
    panel.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, "Claude にサインインしていません。"))
    card = panel._card
    assert isinstance(card, SignInCard) and card.isVisibleTo(panel)
    assert card.detail.text() == "Claude にサインインしていません。" and not card.detail.isHidden()
    assert (card.login.text(), card.recheck.text()) == ("サインインする", "もう一度確認")
    card.login.click()
    card.recheck.click()
    assert actions.calls == [("open_login",), ("recheck_login",)]

    panel.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, ""))  # the same card, the detail goes away
    assert panel._card is card and card.detail.isHidden()
    idle(panel)
    assert panel._card is None


def test_sign_in_card_texts():
    assert S.SIGNIN_TITLE == "Claude にサインインしてください"
    assert "ブラウザー" in S.SIGNIN_BODY and "プラン" in S.SIGNIN_BODY


def test_error_card(make):
    panel, actions, _store = make()
    panel.handle_event(PhaseChanged(Phase.ERROR, "Claude Code が見つかりません。"))
    card = panel._card
    assert isinstance(card, ErrorCard)
    assert card.detail.text() == "Claude Code が見つかりません。"
    assert card.retry.text() == "再試行"
    card.retry.click()
    assert actions.calls == [("recheck_login",)]
    panel.handle_event(PhaseChanged(Phase.ERROR, "別のエラーです。"))
    assert panel._card is card and card.detail.text() == "別のエラーです。"
    panel.handle_event(PhaseChanged(Phase.ERROR, ""))
    assert card.detail.text() == S.ERROR_FALLBACK  # never an empty card
    panel.handle_event(PhaseChanged(Phase.STARTING))
    assert panel._card is None


def test_welcome_card_until_the_user_starts(make):
    panel, _actions, store = make(first_run_done=False)
    assert panel._card is None  # not while starting
    idle(panel)
    card = panel._card
    assert isinstance(card, WelcomeCard) and card.isVisibleTo(panel)
    assert S.WELCOME_TITLE == "ハヤテへようこそ" and len(S.WELCOME_LINES) == 4
    # R6: the safety check is best effort (an app whose controls cannot be read may get no question).
    assert not any("必ず" in text for _icon, text in S.WELCOME_LINES)
    assert card.start.text() == "はじめる"
    card.start.click()
    assert store.get().first_run_done is True
    assert panel._card is None
    panel.handle_event(PhaseChanged(Phase.IDLE))
    assert panel._card is None


def test_welcome_card_only_on_first_run_and_only_when_idle(make):
    panel, _actions, _store = make(first_run_done=True)
    idle(panel)
    assert panel._card is None

    panel, _actions, _store = make(first_run_done=False)
    panel.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, ""))
    assert isinstance(panel._card, SignInCard)
    idle(panel)
    assert isinstance(panel._card, WelcomeCard)


def test_sending_the_first_request_also_ends_the_welcome(make, qtbot):
    panel, actions, store = make(first_run_done=False)
    idle(panel)
    panel._edit.setPlainText("メモ帳を開いて")
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    assert actions.calls == [("submit", "メモ帳を開いて")]
    assert store.get().first_run_done is True
    start(panel)
    finish(panel)
    assert panel._card is None


# ================================================================================ notices
def test_notice_banner_levels_replacement_and_close(make):
    panel, _actions, _store = make()
    idle(panel)
    banner = panel._notice
    assert banner.isHidden()
    plain = panel.height()

    panel.handle_event(Notice("warn", "プランの利用上限が近づいています。"))
    assert banner.isVisibleTo(panel)
    assert (banner.level, banner.message()) == ("warn", "プランの利用上限が近づいています。")
    assert not banner._timer.isActive()  # warnings stay until closed or replaced
    assert panel.height() > plain

    panel.handle_event(Notice("error", "接続できませんでした。"))  # the newest is shown in front ...
    assert (banner.level, banner.message()) == ("error", "接続できませんでした。")
    assert not banner._timer.isActive()

    banner.close_button.click()  # ... and the older one has waited behind it
    assert banner.isVisibleTo(panel) and (banner.level, banner.message()) == ("warn", "プランの利用上限が近づいています。")
    banner.close_button.click()
    assert banner.isHidden()
    assert panel.height() == plain


def test_info_notice_disappears_by_itself(make, qtbot, monkeypatch):
    panel, _actions, _store = make()
    idle(panel)
    banner = panel._notice
    # 8 s, and 1 s more for every 20 characters, at most 30 s.
    assert [banner.info_duration_ms("あ" * n) for n in (5, 19, 20, 45, 1000)] == [8000, 8000, 9000, 10000, 30000]
    monkeypatch.setattr(NoticeBanner, "info_duration_ms", classmethod(lambda cls, message: 30))
    plain = panel.height()
    panel.handle_event(Notice("info", "ブラウザーでサインインを完了してください。"))
    assert banner.isVisibleTo(panel) and banner.level == "info" and banner._timer.isActive()
    qtbot.waitUntil(banner.isHidden, timeout=2000)
    settle()
    assert panel.height() == plain

    # A warning that replaces an info notice cancels the timer.
    panel.handle_event(Notice("info", "一時的なお知らせ"))
    panel.handle_event(Notice("warn", "残るお知らせ"))
    assert not banner._timer.isActive()
    qtbot.wait(80)
    assert banner.isVisibleTo(panel) and banner.message() == "残るお知らせ"


def test_notice_with_an_unknown_level_and_a_very_long_text(make):
    panel, _actions, _store = make()
    idle(panel)
    panel.handle_event(Notice("strange", "長い文です。" * 60))
    settle()
    banner = panel._notice
    assert banner.level == "info"
    lines = banner.text.height() / banner.text.block.line_height()
    assert lines == 4  # four lines, the rest scrolls
    assert panel.width() == 380


@pytest.mark.parametrize("name", ["ELEVATED_NOTICE", "ELEVATED_ALWAYS_NOTICE", "HOTKEY_FAILED", "VOICE_UNAVAILABLE_NOTICE"])
def test_the_shells_warnings_fit_the_banner_at_rest(make, name):
    """UI-1: a warning the app gives at start shows whole in its four lines, with no scroll bar."""
    from hayate.ui import shell_strings as T

    panel, _actions, _store = make()
    idle(panel)
    panel.handle_event(Notice("warn", getattr(T, name).format(keys="Ctrl+Alt+Space")))
    settle()
    banner = panel._notice
    view, line = banner.text, banner.text.block.line_height()
    assert banner.isVisible() and not view.verticalScrollBar().isVisible()
    assert view.block.heightForWidth(view.viewport().width()) <= NoticeBanner.MAX_LINES * line + 0.5
    # With room to spare (another font may be a little wider): about two characters a line.
    assert view.block.heightForWidth(view.viewport().width() - 20) <= NoticeBanner.MAX_LINES * line + 0.5


class _NoMicVoice(FakeVoice):
    """Like VoiceInput.start when the microphone cannot be opened: an error, and the state stays "ready"."""

    def start(self, *, auto_stop: bool = False) -> None:
        self.calls.append(("start", auto_stop))
        self.error.emit("マイクを使えません。")


def test_a_push_to_talk_failure_from_the_hidden_panel_is_seen(make, monkeypatch):
    voice = _NoMicVoice("ready")
    panel, _actions, _store = make(voice=voice, show=False)
    idle(panel)
    activated = []
    monkeypatch.setattr(panel, "activateWindow", lambda: activated.append(True))
    panel.start_talk()  # the talk hot key while the panel is hidden
    settle()
    assert panel.isVisible() and panel._view == "full"
    assert panel._notice.isVisible() and panel._notice.message() == "マイクを使えません。"
    assert activated == [] and panel.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)  # the keyboard stays
    panel.end_talk()


def test_nothing_heard_after_push_to_talk_shows_the_hint_in_the_full_view(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, show=False)
    idle(panel)
    panel.start_talk()
    assert panel._view == "bar"  # listening: the slim bar
    panel.end_talk()
    voice.final.emit("")
    voice.set("ready")
    settle()
    assert panel._view == "full"  # never a bare "準備OK" bar
    assert panel._notice.isVisible() and panel._notice.message() == S.VOICE_NOT_HEARD
    assert panel._notice._timer.isActive()  # on screen: its time runs
    assert actions.calls == []


def test_a_notice_while_claude_works_is_shown_in_the_bar_until_the_bar_is_clicked(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "「送信」"))
    assert panel._view == "bar"
    panel.handle_event(Notice("warn", "プランの利用上限が近づいています（91%）。\n詳しい説明の二行目"))
    settle()
    bar = panel._bar
    assert panel._view == "bar"  # the work stays uncovered ...
    assert bar.text.text() == "プランの利用上限が近づいています（91%）。"  # ... and the bar says it: its first line
    assert bar.mark.isVisible() and bar.mark._tone == "warn"
    panel.handle_event(StepStarted(1, 2, "type", "入力"))
    assert bar.text.text() == "プランの利用上限が近づいています（91%）。"  # it stays until it is dealt with
    press = bar.mapToGlobal(QPoint(150, 20))
    mouse(bar, QEvent.Type.MouseButtonPress, press, LEFT, LEFT)
    mouse(bar, QEvent.Type.MouseButtonRelease, press, LEFT, Qt.MouseButton.NoButton)
    assert panel._view == "full" and panel._notice.isVisible()
    panel._header.collapse.click()  # seen: the bar shows the work again
    assert bar.text.text() == "入力" and bar.mark.isHidden()
    assert panel._notice.message().startswith("プランの利用上限")  # still in the full view until it is closed


def test_a_notice_not_seen_when_the_request_ends_opens_the_full_view(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    panel._header.collapse.click()  # the user keeps the bar
    start(panel)
    panel.handle_event(Notice("error", "接続が一時的に切れました。"))
    assert panel._view == "bar" and panel._bar.text.text() == "接続が一時的に切れました。"
    finish(panel)
    settle()
    assert panel._view == "full" and panel._notice.isVisible()
    assert panel._notice.message() == "接続が一時的に切れました。"


def test_a_voice_error_while_claude_works_is_shown_in_the_bar(make):
    voice = _NoMicVoice("ready")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    start(panel)
    panel.start_talk()
    settle()
    assert panel._view == "bar" and panel._bar.text.text() == "マイクを使えません。"
    assert panel._bar.mark.isVisible()
    panel.end_talk()


def test_an_agent_notice_while_the_panel_is_hidden_waits_until_the_panel_is_shown(make):
    panel, _actions, _store = make(show=False)
    idle(panel)
    panel.handle_event(Notice("info", "ブラウザーでサインインを完了してください。"))
    assert not panel.isVisible()  # the app decides how to bring it into sight (a tray message)
    assert not panel._notice._timer.isActive()  # nobody can see it: its time does not run
    panel._set_view("bar")
    panel.show()  # e.g. by the app, without the focus
    settle()
    assert panel._view == "full" and panel._notice.isVisible() and panel._notice._timer.isActive()


def test_an_unseen_warning_survives_a_later_info_notice(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert panel._view == "bar"
    banner = panel._notice
    panel.handle_event(Notice("warn", "プランの利用上限が近づいています（91%）。"))
    panel.handle_event(Notice("info", "操作中は設定を開けません。停止してからもう一度お試しください。"))
    assert banner.messages()[0] == ("warn", "プランの利用上限が近づいています（91%）。")
    assert panel._bar.text.text().startswith("操作中は設定を開けません")  # the newest in front
    banner._timer.timeout.emit()  # the info notice's time runs out while the bar shows it
    assert banner.message() == "プランの利用上限が近づいています（91%）。"
    assert panel._bar.text.text() == "プランの利用上限が近づいています（91%）。"
    banner._timer.timeout.emit()  # a stray timeout never takes a warning away
    assert banner.message() == "プランの利用上限が近づいています（91%）。"
    finish(panel)
    settle()
    assert panel._view == "full" and banner.isVisible() and "上限" in banner.message()


def test_notices_wait_behind_each_other_and_an_info_notice_never_replaces_a_warning(qtbot):
    banner = NoticeBanner()
    qtbot.addWidget(banner)
    banner.show_notice("warn", "A")
    banner.show_notice("info", "i1")
    banner.show_notice("info", "i2")  # one info notice at a time
    assert banner.messages() == [("warn", "A"), ("info", "i2")]
    banner.show_notice("error", "B")  # a warning ends a passing info notice
    assert banner.messages() == [("warn", "A"), ("error", "B")]
    banner.show_notice("warn", "A")  # the same text again: one notice, now in front
    assert banner.messages() == [("error", "B"), ("warn", "A")]
    for name in "CDE":
        banner.show_notice("warn", name)
    # At most three wait; to make room the oldest warning goes (an error only when no warning is left).
    assert banner.messages() == [("error", "B"), ("warn", "D"), ("warn", "E")]
    closed = []
    banner.closed.connect(lambda: closed.append(True))
    banner.dismiss()
    banner.dismiss()
    assert banner.messages() == [("error", "B")] and not banner.isHidden() and closed == []
    banner.dismiss()
    assert banner.isHidden() and closed == [True]
    for name in "FGHI":
        banner.show_notice("error", name)
    assert banner.messages() == [("error", "G"), ("error", "H"), ("error", "I")]  # the newest is always shown


@pytest.mark.parametrize("first", ["warn", "error"])
def test_an_info_notice_never_pushes_a_waiting_warning_out(qtbot, first):
    """Three warnings (or errors) wait; an info notice comes and goes by itself: all three are still there."""
    banner = NoticeBanner()
    qtbot.addWidget(banner)
    waiting = [
        (first, "ショートカットキーを登録できませんでした。"),
        ("warn", "プランの利用上限が近づいています。"),
        ("warn", "マイクを使えません。"),
    ]
    for level, text in waiting:
        banner.show_notice(level, text)
    banner.show_notice("info", "操作中は設定を開けません。")  # e.g. the settings were asked for while Claude works
    assert banner.messages() == [*waiting, ("info", "操作中は設定を開けません。")]
    banner._timer.timeout.emit()  # its time runs out
    assert banner.messages() == waiting
    for level, text in reversed(waiting):  # each one is seen once the one in front of it is closed
        assert (banner.level, banner.message()) == (level, text)
        banner.dismiss()
    assert banner.isHidden()


def test_a_warning_posted_again_as_info_stays_until_it_is_closed(qtbot):
    banner = NoticeBanner()
    qtbot.addWidget(banner)
    banner.show_notice("warn", "マイクを使えません。")
    banner.show_notice("info", "マイクを使えません。")  # the same text again, now as a passing note
    assert banner.messages() == [("warn", "マイクを使えません。")]
    assert not banner._timer.isActive()  # no time runs that could take the warning away


def test_an_info_notice_waits_while_it_is_read(make):
    panel, _actions, _store = make()
    idle(panel)
    banner = panel._notice
    panel.handle_event(Notice("info", "ブラウザーでサインインを完了してください。" * 3))
    timer = banner._timer
    assert timer.isActive() and timer.interval() == banner.info_duration_ms(banner.message()) == 11000  # 63 characters
    QApplication.sendEvent(banner, QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))  # the pointer is on it
    assert not timer.isActive()
    QApplication.sendEvent(banner, QEvent(QEvent.Type.Leave))
    assert timer.isActive()
    banner.text.block.select_all()  # its text is selected (to copy it)
    assert not timer.isActive()
    banner.text.block.clear_selection()
    assert timer.isActive()
    left = timer.remainingTime()
    panel.hide()  # out of sight: the time stops ...
    assert not timer.isActive() and banner.message()
    panel.show()  # ... and goes on from where it was
    assert timer.isActive() and timer.remainingTime() <= left


def test_an_info_notice_shown_in_the_bar_waits_while_the_pointer_is_on_the_bar(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(Notice("info", "操作中は設定を開けません。"))
    timer = panel._notice._timer
    assert panel._view == "bar" and panel._bar.text.text() == "操作中は設定を開けません。"
    assert timer.isActive()  # the bar shows it: its time runs
    QApplication.sendEvent(panel._bar, QEnterEvent(QPointF(5, 5), QPointF(5, 5), QPointF(5, 5)))
    assert not timer.isActive()
    QApplication.sendEvent(panel._bar, QEvent(QEvent.Type.Leave))
    assert timer.isActive()


# ============================================================================ status texts
@pytest.mark.parametrize(
    "phase, text, tone, pulse",
    [
        (Phase.STARTING, "起動中…", "muted", "slow"),
        (Phase.NEEDS_LOGIN, "サインインが必要です", "warn", ""),
        (Phase.IDLE, "準備OK", "ok", ""),
        (Phase.THINKING, "考え中…", "accent", "slow"),
        (Phase.ACTING, "操作中…", "accent", "fast"),
        (Phase.CONFIRMING, "確認待ち", "warn", ""),
        (Phase.STOPPING, "停止中…", "muted", ""),
        (Phase.ERROR, "エラー", "danger", ""),
    ],
)
def test_phase_text_and_dot(make, phase, text, tone, pulse):
    panel, _actions, _store = make()
    panel.handle_event(PhaseChanged(phase))
    assert panel._header.status.text() == text
    assert (panel._header.dot.tone, panel._header.dot.pulse) == (tone, pulse)
    assert (panel._bar.dot.tone, panel._bar.dot.pulse) == (tone, pulse)
    assert panel._bar.text.text() == text
    assert panel.busy == (phase in (Phase.THINKING, Phase.ACTING, Phase.CONFIRMING, Phase.STOPPING))


def test_new_panel_starts_in_the_starting_phase(make):
    panel, _actions, _store = make()
    assert panel._header.status.text() == "起動中…"
    assert not panel._edit.isEnabled()
    assert not panel.busy


@pytest.mark.parametrize(
    "model, plan, text",
    [
        ("example-sonnet-model", "Claude Max", "プラン内で動作中（Claude Max）・Sonnet"),
        ("example-opus-model", "Claude Pro", "プラン内で動作中（Claude Pro）・Opus"),
        ("example-haiku-model", "", "プラン内で動作中・Haiku"),  # no bracket without a plan name
        ("sonnet", "Max", "プラン内で動作中（Max）・Sonnet"),
    ],
)
def test_status_line_names_plan_and_model(make, model, plan, text):
    panel, _actions, _store = make()
    panel.handle_event(PhaseChanged(Phase.IDLE))
    assert panel._status_line.isHidden()  # nothing to say before the session is ready
    panel.handle_event(SessionReady(model, True, "2.1.0", plan))
    line = panel._status_line
    assert line.isVisibleTo(panel)
    assert line.plan.text() == text and line.plan.tone == "muted"
    assert line.plan.toolTip() == ""


def test_status_line_warns_when_the_sign_in_is_not_a_plan(make):
    panel, _actions, _store = make()
    panel.handle_event(PhaseChanged(Phase.IDLE))
    panel.handle_event(SessionReady("example-sonnet-model", False, "2.1.0", ""))
    line = panel._status_line
    assert line.plan.text() == "プラン以外の認証で動作中"
    assert line.plan.tone == "warn"
    assert not line._plan_icon.isHidden()  # the painted warning sign stands for "⚠"
    tip = line.plan.toolTip()
    assert "API" in tip and "料金" in tip and "設定" in tip and "プラン内のみ" in tip
    # Signing in to the plan afterwards clears the warning.
    panel.handle_event(SessionReady("example-sonnet-model", True, "2.1.0", "Claude Max"))
    assert line.plan.tone == "muted" and line._plan_icon.isHidden() and line.plan.toolTip() == ""


@pytest.mark.parametrize(
    "event, text, tone",
    [
        (UsageChanged("allowed", "five_hour", 0.62), "5時間枠 62%", "muted"),
        (UsageChanged("allowed_warning", "seven_day", 0.91), "週間枠 91%", "warn"),
        (UsageChanged("rejected", "seven_day_opus", 1.0), "週間枠（Opus） 100%", "danger"),
        (UsageChanged("allowed", "seven_day_sonnet", 0.055), "週間枠（Sonnet） 6%", "muted"),
        (UsageChanged("allowed", "overage", 0.3), "追加利用 30%", "muted"),
        (UsageChanged("allowed", "five_hour", None), "", "muted"),  # no number known: none is invented
    ],
)
def test_status_line_usage(make, event, text, tone):
    panel, _actions, _store = make()
    idle(panel)
    panel.handle_event(event)
    usage = panel._status_line.usage
    assert usage.text() == text
    assert usage.property("tone") == tone
    assert panel._status_line._plan_icon.isHidden()
    assert panel._status_line.plan.text() == "プラン内で動作中（Claude Max）・Sonnet"
    assert not any(ch.isdigit() for ch in usage.text()) or event.utilization is not None


@pytest.mark.parametrize(
    "resets_at",
    [10**18, 2**63, 2**1000, float("inf"), float("-inf"), float("nan"), 1e300, -1, -1.5, 0, None, True, "1700000000", [1]],
    ids=lambda value: repr(value)[:16],
)
def test_a_reset_time_that_is_no_time_shows_none(resets_at):
    """C1: the number is what Claude Code sent; one that no clock function takes must not raise."""
    assert S.reset_tip(resets_at) == ""


def test_the_reset_time_is_shown_as_a_time_of_day_or_with_its_date():
    now = datetime.datetime(2026, 12, 16, 9, 0)
    today = datetime.datetime(2026, 12, 16, 14, 5).timestamp()
    assert S.reset_tip(int(today), now=now) == "14:05 にリセットされます"
    assert S.reset_tip(today + 0.5, now=now) == "14:05 にリセットされます"  # a float as well
    later = datetime.datetime(2026, 12, 18, 7, 30).timestamp()
    assert S.reset_tip(int(later), now=now) == "12/18 07:30 にリセットされます"


def test_a_usage_event_with_an_impossible_reset_time_still_shows_the_usage(make):
    panel, _actions, _store = make()
    idle(panel)
    panel.handle_event(UsageChanged("allowed_warning", "five_hour", 0.91, 10**18))
    usage = panel._status_line.usage
    assert usage.text() == "5時間枠 91%" and usage.toolTip() == ""


def test_status_line_says_one_honest_state_while_extra_usage_is_paid_for(make):
    panel, _actions, _store = make()
    idle(panel)
    line = panel._status_line
    panel.handle_event(UsageChanged("allowed", "overage", None, None, True))
    assert line.plan.text() == "追加利用（課金）で動作中・Sonnet" and line.plan.tone == "danger"
    assert "プラン内" not in line.plan.text() + line.usage.text()  # never both "in the plan" and "paid"
    assert not line._plan_icon.isHidden() and line.plan.toolTip() == S.OVERAGE_TIP
    panel.handle_event(SessionReady("example-opus-model", True, "2.1.0", "Claude Max"))  # a new session meanwhile
    assert line.plan.text() == "追加利用（課金）で動作中・Opus"
    panel.handle_event(UsageChanged("allowed", "five_hour", 0.2))  # back inside the plan
    assert line.plan.text() == "プラン内で動作中（Claude Max）・Opus" and line.plan.tone == "muted"
    assert line.usage.text() == "5時間枠 20%" and line._plan_icon.isHidden()


def test_bar_text_priority(make):
    voice = FakeVoice()
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    assert panel._bar_text() == "準備OK"
    start(panel)
    assert panel._bar_text() == "考え中…"  # nothing else yet
    panel.handle_event(AssistantDelta(1, "まず、メモ帳を"))
    panel.handle_event(AssistantDelta(1, "開きます。\nそのあと入力します。"))
    assert panel._bar_text() == "考え中…"  # never the model's text: it may be a working note
    assert panel._bar.text.text() == "考え中…"
    panel.handle_event(PhaseChanged(Phase.ACTING))
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "「送信」"))
    assert panel._bar_text() == "クリック 「送信」"  # the running step
    assert panel._bar.text.text() == "クリック 「送信」"
    panel.handle_event(StepFinished(1, 1, True))
    assert panel._bar_text() == "考え中…"  # no step running: "thinking"
    panel.handle_event(AssistantText(1, "送信しました。"))
    assert panel._bar_text() == "考え中…"

    voice.set("listening")
    assert panel._bar_text() == "聞いています…"  # voice wins over everything
    voice.partial.emit("やっぱり")
    assert panel._bar_text() == "やっぱり"
    voice.set("transcribing")
    assert panel._bar_text() == "文字にしています…"
    voice.set("ready")

    confirm(panel)
    assert panel._bar_text() == "確認待ち"
    panel.handle_event(RequestClosed(7))
    panel.handle_event(PhaseChanged(Phase.STOPPING))
    assert panel._bar_text() == "停止中…"
    finish(panel, 1, "done", "保存しました。\n二行目")
    assert panel._bar_text() == "保存しました。"  # after the request: how it ended
    start(panel, 2)
    assert panel._bar_text() == "考え中…"
    finish(panel, 2, "takeover", "")
    assert panel._bar_text() == "中断しました"
    panel.handle_event(PhaseChanged(Phase.ERROR, "x"))
    assert panel._bar_text() == "エラー"


# ================================================================================== views
def test_compact_mode_switches_between_bar_and_full(make):
    panel, _actions, _store = make()
    idle(panel)
    assert panel._view == "full"
    assert (panel.width(), panel._full.isVisible(), panel._bar.isVisible()) == (380, True, False)

    start(panel)  # a request starts: slim bar
    assert panel._view == "bar"
    assert (panel.width(), panel.height()) == (300, 36)
    assert panel._bar.isVisible() and not panel._full.isVisible()

    confirm(panel)  # a card needs the user: full view
    assert panel._view == "full" and panel._card.isVisibleTo(panel)

    panel._card.approve.click()
    panel.handle_event(RequestClosed(7))  # answered, the request goes on: bar again
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert panel._view == "bar"

    question(panel)
    assert panel._view == "full"
    panel.handle_event(RequestClosed(9))
    panel.handle_event(PhaseChanged(Phase.THINKING))
    assert panel._view == "bar"

    finish(panel)  # the result is shown in the full view
    assert panel._view == "full"
    assert kinds(panel)[-1] == "meta"


def test_result_is_shown_even_without_a_phase_change(make):
    panel, _actions, _store = make()
    idle(panel)
    panel.handle_event(TaskStarted(1, "x"))  # no "thinking" phase reported (not what the agent does, but harmless)
    assert panel._view == "bar" and panel.busy
    panel.handle_event(TaskFinished(1, "done", "終わりました。", 1.0, 0))
    assert panel._view == "full" and not panel.busy


def test_request_that_ends_without_task_finished(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    confirm(panel)
    panel.handle_event(PhaseChanged(Phase.ERROR, "接続が切れました。"))
    assert not panel.busy and panel._view == "full"
    assert isinstance(panel._card, ErrorCard)
    assert rows(panel)[1].state == "ended"
    assert not no_activate(panel)


def test_manual_view_choice_is_respected_until_the_request_ends(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel._bar.expand.click()  # the user wants to watch
    assert panel._view == "full"
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    confirm(panel)
    panel.handle_event(RequestClosed(7))
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert panel._view == "full"  # not sent back to the bar
    finish(panel)
    assert panel._view == "full"

    start(panel, 2)  # the choice ended with that request
    assert panel._view == "bar"
    panel._bar.expand.click()
    panel._header.collapse.click()  # collapsed by hand
    assert panel._view == "bar"
    question(panel)  # a card still comes to the front: it needs the user
    assert panel._view == "full"
    panel.handle_event(RequestClosed(9))
    assert panel._view == "bar"
    finish(panel, 2)
    assert panel._view == "full"


def test_clicking_the_bar_expands_it(make):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    bar = panel._bar
    press = bar.mapToGlobal(QPoint(150, 20))
    mouse(bar, QEvent.Type.MouseButtonPress, press, LEFT, LEFT)
    mouse(bar, QEvent.Type.MouseButtonRelease, press, LEFT, Qt.MouseButton.NoButton)
    assert panel._view == "full"
    assert actions.calls == []


def test_compact_mode_off_keeps_the_view_the_user_chose(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel)
    assert panel._view == "full"
    confirm(panel)
    panel.handle_event(RequestClosed(7))
    finish(panel)
    assert panel._view == "full"

    panel._header.collapse.click()
    assert panel._view == "bar"
    start(panel, 2)
    panel.handle_event(StepStarted(2, 1, "click", "クリック"))
    finish(panel, 2)
    assert panel._view == "bar"  # still what the user chose
    assert panel._bar.text.text() == "終わりました。"


@pytest.mark.parametrize("compact, view", [(True, "bar"), (False, "full")])
def test_hidden_panel_shows_itself_when_a_request_starts(make, monkeypatch, compact, view):
    panel, _actions, _store = make(show=False, compact_while_working=compact)
    idle(panel)
    activated = []
    monkeypatch.setattr(panel, "activateWindow", lambda: activated.append(True))
    assert not panel.isVisible()
    start(panel)  # e.g. started from the tray
    assert panel.isVisible() and panel._view == view  # without compact mode the work shows in full
    assert panel._bar.stop.isVisible() or panel._send.toolTip() == S.TIP_STOP  # there is always a visible Stop
    assert no_activate(panel) and activated == []
    assert panel.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)


def test_summon_shows_the_full_view_and_focuses_the_field_when_idle(make, monkeypatch):
    panel, _actions, _store = make(show=False)
    idle(panel)
    activated = []
    monkeypatch.setattr(panel, "activateWindow", lambda: activated.append(True))
    panel._set_view("bar")
    panel.summon()
    assert panel.isVisible() and panel._view == "full"
    assert activated == [True]
    assert panel.focusWidget() is panel._edit


def test_summon_does_not_activate_while_a_request_runs(make, monkeypatch):
    panel, _actions, _store = make()
    idle(panel)
    activated = []
    monkeypatch.setattr(panel, "activateWindow", lambda: activated.append(True))
    start(panel)
    assert panel._view == "bar"
    panel.summon()
    assert panel._view == "full" and panel.isVisible()
    assert activated == [] and no_activate(panel)
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    assert panel._view == "full"  # summoned on purpose: stays open until the request ends


def test_toggle(make, monkeypatch):
    panel, _actions, _store = make()
    idle(panel)
    active = [True]
    monkeypatch.setattr(panel, "isActiveWindow", lambda: active[0])
    monkeypatch.setattr(panel, "activateWindow", lambda: None)
    panel.toggle()  # visible and active: hide
    assert not panel.isVisible()
    panel.toggle()  # hidden: summon
    assert panel.isVisible() and panel._view == "full"
    active[0] = False
    panel._set_view("bar")
    panel.toggle()  # visible but not active: summon (bring it up), do not hide
    assert panel.isVisible() and panel._view == "full"


def test_toggle_never_hides_while_a_request_runs(make, monkeypatch):
    panel, _actions, _store = make()
    idle(panel)
    monkeypatch.setattr(panel, "isActiveWindow", lambda: True)
    monkeypatch.setattr(panel, "activateWindow", lambda: None)
    start(panel)
    panel.toggle()
    assert panel.isVisible() and panel._view == "full"


def test_in_front_is_what_a_tap_of_the_summon_key_hides(make, monkeypatch):
    """wi-11: the app asks before the key comes up whether a tap would hide the panel."""
    panel, _actions, _store = make()
    idle(panel)
    active = [True]
    monkeypatch.setattr(panel, "isActiveWindow", lambda: active[0])
    assert panel.in_front
    active[0] = False
    assert not panel.in_front  # visible behind another window: a tap brings it up
    active[0] = True
    start(panel)
    assert not panel.in_front  # never hidden while a request runs
    finish(panel)
    panel.hide()
    assert not panel.in_front


@pytest.mark.parametrize(
    "state, talks",
    [
        ("ready", True), ("listening", True), ("loading", True), ("transcribing", True), ("error", True),
        ("off", False), ("needs_model", False), ("downloading", False),
    ],
)
def test_holding_the_summon_key_talks_only_once_voice_input_is_set_up(make, monkeypatch, state, talks):
    """Before the speech model is there a long press only shows the panel (no notice about the model)."""
    monkeypatch.setattr(Panel, "hotkeys_shown", True)
    panel, _actions, store = make(voice=FakeVoice(state))
    idle(panel)
    assert panel.can_talk() is talks
    if state not in ("listening", "transcribing"):  # (those show "聞いています…" / "文字にしています…")
        assert (S.HOTKEY_HINT_HOLD in panel._edit.placeholderText().split("\n")) is talks  # the hint says what works
    store.update(voice_enabled=False)
    panel.refresh_settings()
    assert not panel.can_talk() and S.HOTKEY_HINT_HOLD not in panel._edit.placeholderText()


def test_the_long_press_hint_follows_the_voice_input(make, monkeypatch):
    monkeypatch.setattr(Panel, "hotkeys_shown", True)
    voice = FakeVoice("needs_model")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    assert panel._edit.placeholderText() == f"{S.PLACEHOLDER}\n呼び出し Ctrl+Alt+Space"
    voice.set("ready")  # the model was downloaded and loaded
    assert panel._edit.placeholderText() == f"{S.PLACEHOLDER}\n呼び出し Ctrl+Alt+Space\n長押しで音声入力"
    panel.set_voice(None)
    assert not panel.can_talk() and panel._edit.placeholderText() == f"{S.PLACEHOLDER}\n呼び出し Ctrl+Alt+Space"


def test_escape_hides_the_panel_only_while_idle(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    qtbot.keyClick(panel._edit, Qt.Key.Key_Escape)
    assert not panel.isVisible()

    panel.show()
    start(panel)
    panel._bar.expand.click()
    qtbot.keyClick(panel._edit, Qt.Key.Key_Escape)  # the agent side stops on Esc by itself
    assert panel.isVisible()
    assert actions.calls == []


def test_header_buttons_and_menu(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    header = panel._header
    assert (header.new.toolTip(), header.settings.toolTip(), header.collapse.toolTip()) == ("新しい会話", "設定", "小さくする")
    assert panel._bar.expand.toolTip() == "開く"

    with qtbot.waitSignal(panel.settings_requested, timeout=500):
        header.settings.click()
    header.collapse.click()
    assert panel._view == "bar"
    panel._bar.expand.click()
    assert panel._view == "full"

    menu = panel._build_menu()
    entries = {action.text(): action for action in menu.actions() if not action.isSeparator()}
    assert list(entries) == ["新しい会話", "設定", "隠す", "終了"]
    entries["新しい会話"].trigger()
    assert actions.calls == [("new_conversation",)]
    with qtbot.waitSignal(panel.settings_requested, timeout=500):
        entries["設定"].trigger()
    with qtbot.waitSignal(panel.quit_requested, timeout=500):
        entries["終了"].trigger()
    entries["隠す"].trigger()
    assert not panel.isVisible()


def test_right_clicks_do_not_pile_up_menus(make):
    panel, _actions, _store = make()
    idle(panel)
    for count in range(20):
        area = panel._header if count % 2 else panel._bar
        area.menu_requested.emit(QPoint(100, 100))
        panel._menu.hide()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    QApplication.processEvents()
    menus = panel.findChildren(QMenu)
    assert len(menus) <= 1 and panel._menu in menus
    entries = [action.text() for action in panel._menu.actions() if not action.isSeparator()]
    assert entries == ["新しい会話", "設定", "隠す", "終了"]


def test_hiding_or_closing_during_a_request_leaves_the_bar(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel)
    assert panel._view == "full"
    panel._hide_requested()
    assert panel.isVisible() and panel._view == "bar"  # Stop stays in sight
    panel._bar.expand.click()
    panel.close()
    assert panel.isVisible() and panel._view == "bar"
    finish(panel)
    panel.close()
    assert not panel.isVisible()


# ================================================================================== focus
def test_window_never_activates_by_being_shown(make):
    panel, _actions, _store = make()
    flags = panel.windowFlags()
    assert (flags & Qt.WindowType.WindowType_Mask) == Qt.WindowType.Tool
    assert flags & Qt.WindowType.FramelessWindowHint
    assert flags & Qt.WindowType.WindowStaysOnTopHint
    assert panel.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert not panel.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)  # opaque, for capture exclusion


def test_no_activate_mode_follows_the_request(make):
    panel, _actions, _store = make()
    assert not no_activate(panel)  # starting
    idle(panel)
    assert not no_activate(panel)

    start(panel)
    assert no_activate(panel)  # thinking
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert no_activate(panel)
    confirm(panel)
    assert no_activate(panel)  # a confirmation is clicked without taking the focus
    panel.handle_event(RequestClosed(7))
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert no_activate(panel)

    question(panel)
    assert not no_activate(panel)  # a question needs a text field that can take the focus
    panel.handle_event(RequestClosed(9))
    panel.handle_event(PhaseChanged(Phase.THINKING))
    assert no_activate(panel)

    panel.handle_event(PhaseChanged(Phase.STOPPING))
    assert no_activate(panel)
    finish(panel, 1, "stopped", "停止しました。")
    assert not no_activate(panel)

    for phase in (Phase.NEEDS_LOGIN, Phase.ERROR, Phase.STARTING, Phase.IDLE):
        panel.handle_event(PhaseChanged(phase))
        assert not no_activate(panel)


def test_no_activate_flag_survives_hiding_showing_and_view_changes(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.hide()
    panel.show()
    assert no_activate(panel)
    panel._bar.expand.click()
    panel._header.collapse.click()
    assert no_activate(panel)


def test_pressing_the_request_field_while_running_stops_and_takes_the_focus(make, qtbot, monkeypatch):
    panel, actions, _store = make(compact_while_working=False)
    idle(panel)
    activated = []
    monkeypatch.setattr(panel, "activateWindow", lambda: activated.append(True))
    start(panel)
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert no_activate(panel)
    assert panel._edit.placeholderText() == S.PLACEHOLDER_BUSY

    qtbot.mouseClick(panel._edit.viewport(), LEFT)  # "I want to change the instruction"
    assert actions.calls == [("stop",)]
    assert not no_activate(panel)
    assert activated == [True]
    assert panel._edit.placeholderText() == S.PLACEHOLDER

    qtbot.mouseClick(panel._edit.viewport(), LEFT)  # pressing again does not stop twice
    assert actions.calls == [("stop",)]
    panel.handle_event(PhaseChanged(Phase.STOPPING))
    assert not no_activate(panel)  # the user is typing: stay usable until the request has ended

    # The new instruction replaces the request.
    panel._edit.setPlainText("やっぱり電卓を開いて")
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    assert actions.calls[-1] == ("submit", "やっぱり電卓を開いて")
    panel.handle_event(TaskFinished(1, "stopped", "停止しました。", 1.0, 0))
    panel.handle_event(TaskStarted(2, "やっぱり電卓を開いて"))
    panel.handle_event(PhaseChanged(Phase.THINKING))
    assert no_activate(panel)  # the next request runs without the panel taking focus again


def test_pressing_the_field_does_not_stop_when_idle_or_answering(make, qtbot):
    panel, actions, _store = make()
    idle(panel)
    qtbot.mouseClick(panel._edit.viewport(), LEFT)
    start(panel)
    question(panel)
    qtbot.mouseClick(panel._edit.viewport(), LEFT)  # typing the answer is not "stop"
    assert actions.calls == []


@pytest.fixture
def focus_owner(monkeypatch):
    """The window that had the keyboard before the panel (4242), and where the panel gives it back."""
    given: list[int] = []
    monkeypatch.setattr(panel_module, "_foreground_window", lambda: 4242)
    monkeypatch.setattr(panel_module, "_give_focus_to", lambda hwnd: given.append(hwnd) or True)
    return given


def pretend_activation(panel: Panel, monkeypatch) -> list[bool]:
    """The window system activates the panel when asked (a test cannot count on that on every desktop)."""
    activated: list[bool] = []
    monkeypatch.setattr(panel, "activateWindow", lambda: activated.append(True))
    monkeypatch.setattr(panel, "isActiveWindow", lambda: bool(activated))
    return activated


def test_summon_lets_the_keyboard_answer_a_waiting_question_and_then_gives_it_back(make, qtbot, focus_owner, monkeypatch):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel)
    activated = pretend_activation(panel, monkeypatch)
    card = panel._card
    first, second = card.option_buttons
    panel.summon()  # Ctrl+Alt+Space while the question waits
    assert activated == [True] and panel.focusWidget() is first  # the keyboard starts on the first answer
    qtbot.keyClick(first, Qt.Key.Key_Tab)
    assert panel.focusWidget() is second
    qtbot.keyClick(second, Qt.Key.Key_Return)
    assert actions.calls == [("answer_question", 9, "デスクトップ")]
    assert focus_owner == [4242]  # back to the window the user was in
    panel.handle_event(RequestClosed(9))
    panel.handle_event(PhaseChanged(Phase.ACTING))
    assert no_activate(panel)  # and no focus is taken while Claude works on
    panel.summon()
    assert focus_owner == [4242] and no_activate(panel) and activated == [True]  # nothing waits: only shown


@pytest.mark.parametrize("keys, approved", [((Qt.Key.Key_Tab, Qt.Key.Key_Space), True), ((Qt.Key.Key_Return,), False)])
def test_summon_lets_the_keyboard_answer_a_waiting_confirmation_starting_on_no(
    make, qtbot, focus_owner, monkeypatch, keys, approved,
):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    confirm(panel)
    activated = pretend_activation(panel, monkeypatch)
    card = panel._card
    assert no_activate(panel) and card.approve.focusPolicy() == Qt.FocusPolicy.NoFocus  # until summoned
    qtbot.keyClick(card, Qt.Key.Key_Return)  # (a key that reaches the card before that answers nothing)
    assert actions.calls == []
    panel.summon()
    assert not no_activate(panel) and activated == [True]
    assert panel.focusWidget() is card.deny  # the safe choice first
    for key in keys:
        qtbot.keyClick(panel.focusWidget(), key)
    assert actions.calls == [("answer_confirm", 7, approved)]
    assert focus_owner == [4242] and no_activate(panel)


def test_a_card_that_goes_unanswered_also_gives_the_keyboard_back(make, focus_owner, monkeypatch):
    panel, actions, _store = make()
    idle(panel)
    start(panel)
    question(panel)
    pretend_activation(panel, monkeypatch)
    panel.summon()
    assert not no_activate(panel)
    panel.handle_event(RequestClosed(9))  # e.g. the request was stopped from the tray
    panel.handle_event(PhaseChanged(Phase.THINKING))
    assert focus_owner == [4242] and no_activate(panel) and actions.calls == []


def test_giving_the_keyboard_back_is_harmless_where_it_cannot_be_done():
    assert panel_module._give_focus_to(0) is False
    if sys.platform != "win32":
        assert panel_module._give_focus_to(4242) is False
        assert panel_module._foreground_window() == 0


# ================================================================================== sizes
def work(panel: Panel, title: str = "プログラムを実行します") -> None:
    """A long feed and a confirmation with a long detail: more than any screen has room for."""
    start(panel, 1, "とても長い依頼です。" * 12)
    panel.handle_event(PhaseChanged(Phase.ACTING))
    for index in range(40):
        panel.handle_event(StepStarted(1, index, "click", "クリック", f"「項目 {index}」のとても長い説明がここに入ります"))
        panel.handle_event(StepFinished(1, index, index % 7 != 0, "うまくいきませんでした"))
    panel.handle_event(AssistantText(1, "https://example.com/" + "very/long/path/" * 20 + "\n" + "長い説明です。" * 40))
    panel.handle_event(ConfirmRequested(3, title, "C:\\Users\\user\\Downloads\\" + "x" * 300 + "\n" + "補足\n" * 30, "policy"))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))


def fill(panel: Panel, voice: FakeVoice | None = None) -> None:
    """Everything at once: the long work, a long card title, a long notice, a full editor, the voice prompt."""
    work(panel, title="プログラムを実行します" * 4)
    panel.handle_event(Notice("warn", "プランの利用上限が近づいています。" * 6))
    panel._edit.setPlainText("\n".join("長い入力" * 10 for _ in range(8)))
    if voice is not None:
        voice.set("needs_model")
        panel._mic.click()


def whole(panel: Panel, widget) -> bool:
    """The widget is shown and lies completely inside the panel."""
    top_left = widget.mapTo(panel, QPoint(0, 0))
    bottom_right = top_left + QPoint(widget.width() - 1, widget.height() - 1)
    return widget.isVisibleTo(panel) and panel.rect().contains(top_left) and panel.rect().contains(bottom_right)


def editor_height(panel: Panel, lines: int) -> int:
    return math.ceil(lines * panel._edit._line_height()) + 2 * panel._edit.MARGIN


def nothing_squeezed(panel: Panel) -> bool:
    """The window is as tall as its layout needs, so no part is laid over another or cut off."""
    return panel._view == "bar" or panel._full.layout().totalSizeHint().height() + 2 == panel.height()


@pytest.mark.parametrize("box", [LAPTOP, FULL_HD], ids=["1366x768", "1920x1080"])
def test_panel_never_exceeds_its_caps(make, screens, box):
    screens(box)
    voice = FakeVoice()
    panel, _actions, _store = make(voice=voice)
    max_width = min(380, int(box.width * 0.40))
    max_height = min(560, int(box.available[3] * 0.62))
    assert Panel.size_limits(box) == (max_width, max_height)
    assert max_width <= 420 and max_height <= 560

    def check() -> None:
        settle()
        assert panel.width() <= max_width and panel.height() <= max_height
        assert inside(panel, box.available)
        assert not panel.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen)
        assert nothing_squeezed(panel)

    check()
    idle(panel)
    check()
    fill(panel, voice)
    check()
    assert panel.width() == max_width
    assert not panel._feed.isVisibleTo(panel) or panel._feed.height() < theme.FEED_MAX_HEIGHT  # the limit was felt
    panel._header.collapse.click()
    check()
    assert (panel.width(), panel.height()) == (300, 36)
    finish(panel, 1, "error", "エラーで中断しました: " + "x" * 400)
    check()
    assert panel._view == "full"
    panel.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, "サインインが必要です。" * 30))
    check()
    panel.handle_event(PhaseChanged(Phase.ERROR, "エラーの詳細です。" * 60))
    check()


@pytest.mark.parametrize("box", [LAPTOP, FULL_HD], ids=["1366x768", "1920x1080"])
def test_when_the_cap_is_hit_the_feed_shrinks_and_the_card_and_editor_keep_their_size(make, screens, box):
    screens(box)
    panel, _actions, _store = make()
    idle(panel)
    work(panel)
    panel._edit.setPlainText("一行目\n二行目")
    settle()
    assert panel.height() == Panel.size_limits(box)[1] and nothing_squeezed(panel)
    card, feed_view = panel._card, panel._feed
    assert feed_view.isVisibleTo(panel)
    assert 26 <= feed_view.height() < theme.FEED_MAX_HEIGHT  # it gave way ...
    assert feed_view.verticalScrollBar().maximum() > 0  # ... and it scrolls
    unlimited = card.fit(panel.width() - 2 - 2 * theme.PAD)  # what the card takes when nothing presses it
    assert panel._card_area.height() == card.height() == unlimited <= theme.CARD_MAX_HEIGHT
    assert panel._card_area.verticalScrollBar().maximum() == 0
    assert card.detail.verticalScrollBar().maximum() > 0  # the long detail scrolls inside the card
    assert whole(panel, card.approve) and whole(panel, card.deny)
    assert panel._edit.height() == editor_height(panel, 2)
    assert whole(panel, panel._box) and whole(panel, panel._send)


@pytest.fixture
def room(monkeypatch):
    """Lets a test set the height limit of the panel directly (None = the rule for the screen)."""
    limit: list[int | None] = [None]
    rule = Panel.size_limits

    def limits(box: ScreenBox) -> tuple[int, int]:
        width, height = rule(box)
        return width, height if limit[0] is None else limit[0]

    def use(height: int | None) -> None:
        limit[0] = height

    monkeypatch.setattr(Panel, "size_limits", staticmethod(limits))
    return use


def concessions(panel: Panel) -> tuple[bool, int, int, int, bool]:
    """What gave way: (the feed is gone, lines of the card's text, of the notice, of the request field, the card is cut).

    (The tuple keeps this order for the tests; the order in which the parts give way is in ``gave_way_in_order``.)
    """
    card, area, notice, edit = panel._card, panel._card_area, panel._notice.text, panel._edit
    detail = card.detail
    # Text that scrolls always shows whole lines: no sliver of the next line.
    assert detail.height() % detail.block.line_height() == 0, (detail.height(), detail.block.line_height())
    assert notice.height() % notice.block.line_height() == 0, (notice.height(), notice.block.line_height())
    typed = round((edit.height() - 2 * edit.MARGIN) / edit._line_height())
    assert edit.height() == editor_height(panel, typed), (edit.height(), typed)
    return (
        not panel._feed.isVisibleTo(panel),
        detail.height() // detail.block.line_height(),
        notice.height() // notice.block.line_height(),
        typed,
        area.height() < card.height(),
    )


def gave_way_in_order(state: tuple[bool, int, int, int, bool], regular: tuple[bool, int, int, int, bool]) -> bool:
    """A part gives way only after the ones before it gave all they can.

    The order: the feed, the notice, the request field, the card's text (what the user must
    read keeps its lines longest), and last the card as a whole.
    ``regular`` is what the parts show when nothing presses them.
    """
    feed_gone, detail, notice, typed, cut = state
    if notice < regular[2] and not feed_gone:
        return False
    if typed < regular[3] and notice > 1:
        return False
    if detail < regular[1] and typed > 1:
        return False
    return not (cut and detail > 1)


def test_on_a_crowded_small_screen_the_feed_goes_first(make, screens):
    """1366x768 with a four-line notice, a long confirmation and a full editor: more than the feed can give."""
    screens(LAPTOP)
    panel, _actions, _store = make()
    idle(panel)
    fill(panel)
    settle()
    assert panel.height() <= Panel.size_limits(LAPTOP)[1] and nothing_squeezed(panel)
    card = panel._card
    state = concessions(panel)
    assert state[0]  # the feed is gone; how much the others had to give depends on the font, the order does not
    assert gave_way_in_order(state, (False, state[1], 4, 4, False))
    assert card.detail.verticalScrollBar().maximum() > 0  # the long text of the card scrolls
    if not state[4]:
        assert panel._card_area.verticalScrollBar().maximum() == 0
        assert whole(panel, card.title) and whole(panel, card.approve) and whole(panel, card.deny)
    assert whole(panel, panel._box) and whole(panel, panel._send)


def test_with_everything_open_on_a_small_screen_the_parts_give_way_in_order(make, screens):
    screens(LAPTOP)
    voice = FakeVoice()
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    fill(panel, voice)
    settle()
    assert panel.height() <= Panel.size_limits(LAPTOP)[1] and nothing_squeezed(panel)
    card, area = panel._card, panel._card_area
    state = concessions(panel)
    assert state[0] and state[2] == 1 and state[3] == 1  # feed gone, the notice and the request field one line each ...
    assert gave_way_in_order(state, (False, state[1], 4, 4, False))
    assert panel._notice.text.verticalScrollBar().maximum() > 0
    if state[4]:  # the card can be scrolled as a whole
        assert panel.height() == Panel.size_limits(LAPTOP)[1]
        assert panel_module._CARD_MIN_HEIGHT <= area.height() and area.verticalScrollBar().maximum() > 0
    else:  # the confirmation can be read and answered without scrolling
        assert whole(panel, card.title) and whole(panel, card.approve) and whole(panel, card.deny)
    assert whole(panel, panel._voice_prompt) and whole(panel, panel._box) and whole(panel, panel._send)

    panel._voice_prompt.close_button.click()  # room again: the card is whole, and the notice gets lines back
    panel._edit.setPlainText("")
    settle()
    after = concessions(panel)
    assert area.height() == card.height() and area.verticalScrollBar().maximum() == 0
    assert after[1] >= state[1] and after[2] > state[2] and gave_way_in_order(after, (False, after[1], 4, 1, False))
    assert nothing_squeezed(panel)


def test_as_the_room_gets_smaller_the_parts_give_way_one_after_the_other(make, room):
    """The height limit goes down in small steps from "all it wants" to "impossible".

    Which limit triggers which step depends on the font; the order of the steps and what stays
    whole do not, so this holds on every machine. (The content is small enough for the window
    to stay lower than any screen when nothing limits it.)
    """
    panel, _actions, _store = make()
    idle(panel)
    start(panel, 1, "インストーラーを実行して")
    panel.handle_event(PhaseChanged(Phase.ACTING))
    for index in range(2):
        panel.handle_event(StepStarted(1, index, "click", "クリック", f"「項目 {index}」"))
        panel.handle_event(StepFinished(1, index, True, ""))
    panel.handle_event(ConfirmRequested(3, "プログラムを実行します", "C:\\Users\\user\\Downloads\\setup.exe\n" + "補足\n" * 30, "policy"))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))
    panel.handle_event(Notice("warn", "プランの利用上限が近づいています。" * 2))
    panel._edit.setPlainText("一行目\n二行目\n三行目")
    room(5000)  # nothing limits it
    panel._relayout()
    settle()
    wanted = panel.height()
    card, area, feed_view = panel._card, panel._card_area, panel._feed
    regular = concessions(panel)
    assert regular == (False, regular[1], 2, 3, False) and regular[1] >= 2
    assert feed_view.height() > 2 * panel_module._FEED_MIN_HEIGHT and nothing_squeezed(panel)
    stages: list[int] = []
    feed_regular = feed_view.height()
    sizes = (feed_regular, regular[1], regular[2], regular[3], area.height())
    for limit in range(wanted, 100, -3):
        room(limit)
        panel._relayout()
        settle()
        if not nothing_squeezed(panel):
            break  # nothing is left that could give way
        assert panel.height() <= limit
        state = concessions(panel)
        assert gave_way_in_order(state, regular), (limit, state)
        feed_gone, detail, notice, typed, cut = state
        assert feed_gone or feed_view.height() >= panel_module._FEED_MIN_HEIGHT
        now = (0 if feed_gone else feed_view.height(), detail, notice, typed, area.height())
        assert all(after <= before for after, before in zip(now, sizes)), (limit, now, sizes)  # nothing grows back
        if cut:
            stages.append(5)
            assert area.height() >= panel_module._CARD_MIN_HEIGHT and area.verticalScrollBar().maximum() > 0
        elif detail < regular[1]:
            stages.append(4)
            assert card.detail.verticalScrollBar().maximum() > 0  # the rest of the card's text scrolls
        elif typed < regular[3]:
            stages.append(3)
            assert panel._edit.verticalScrollBar().maximum() > 0  # the rest of the typed text scrolls
        elif notice < regular[2]:
            stages.append(2)
            assert panel._notice.text.verticalScrollBar().maximum() > 0
        else:
            stages.append(1 if now[0] < feed_regular else 0)
        sizes = now
        if not cut:  # the card is whole: its title and both buttons can be seen
            assert whole(panel, card.title) and whole(panel, card.approve) and whole(panel, card.deny)
        # The request field with its buttons and the status line are never covered or cut off.
        assert whole(panel, panel._box) and whole(panel, panel._send) and whole(panel, panel._status_line)
    else:
        pytest.fail("the panel never ran out of parts that can give way")
    assert stages == sorted(stages) and set(stages) == {0, 1, 2, 3, 4, 5}  # every step was taken, in this order
    # Only when everything has given all it can is the window smaller than its content.
    assert concessions(panel) == (True, 1, 1, 1, True) and area.height() == panel_module._CARD_MIN_HEIGHT


def test_the_request_field_gets_its_lines_back_when_there_is_room_again(make, room, qtbot):
    panel, _actions, _store = make()
    idle(panel)
    panel._edit.setPlainText("\n".join(str(index) for index in range(8)))
    panel._edit.moveCursor(panel._edit.textCursor().MoveOperation.End)
    settle()
    full = panel.height()
    edit = panel._edit
    assert edit.height() == editor_height(panel, 4)
    low = full - math.ceil(1.5 * edit._line_height())  # too low for three lines; nothing else is open to give way
    room(low)
    panel._relayout()
    settle()
    assert panel.height() <= low and nothing_squeezed(panel)
    assert edit.height() == editor_height(panel, 2) and edit.verticalScrollBar().maximum() > 0
    assert edit.viewport().rect().contains(edit.cursorRect().center())  # the line being typed stays in view
    qtbot.keyClick(edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)  # typing goes on in the lower field:
    qtbot.keyClicks(edit, "9")  # it scrolls, and the panel keeps its height
    assert edit.toPlainText().endswith("7\n9")
    settle()
    assert edit.height() == editor_height(panel, 2) and panel.height() <= low
    assert edit.viewport().rect().contains(edit.cursorRect().center())
    room(None)
    panel.handle_event(Notice("info", "お知らせ"))  # anything that lays the panel out again
    settle()
    assert edit.height() == editor_height(panel, 4) and nothing_squeezed(panel)


def test_the_window_system_gets_no_reason_to_change_the_size_the_panel_asks_for(make, screens, monkeypatch):
    """On Windows, Qt replaces the size requested for a top-level window whose widget reports
    hasHeightForWidth() by QLayout.closestAcceptableSize() (QWindowsWindow::handleGeometryChanging).
    That answer comes from cached layout sizes, and it left the panel taller than its limit on the
    Windows machines. The same question is asked here for every size the panel sets."""
    changed = []
    original = Panel.setGeometry

    def set_geometry(self, x, y, width, height):
        if self.isVisible():
            size = QLayout.closestAcceptableSize(self, QSize(width, height))
            if (size.width(), size.height()) != (width, height):
                changed.append(((width, height), (size.width(), size.height())))
        return original(self, x, y, width, height)

    monkeypatch.setattr(Panel, "setGeometry", set_geometry)
    screens(LAPTOP)
    voice = FakeVoice()
    panel, _actions, _store = make(voice=voice)
    assert not panel.hasHeightForWidth()  # so Windows does not even ask
    idle(panel)
    fill(panel, voice)  # hits the height limit
    settle()
    panel._voice_prompt.close_button.click()  # shrinks
    panel._notice.close_button.click()
    panel._edit.setPlainText("")
    settle()
    panel.handle_event(RequestClosed(3))
    finish(panel, 1, "done", "終わりました。")
    settle()
    panel._mic.click()  # grows, then shrinks again
    voice.set("downloading")
    voice.set("ready")
    panel.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, "サインインしてください。" * 20))
    panel.handle_event(PhaseChanged(Phase.IDLE))
    settle()
    assert changed == []  # ... and the layout would not have objected either
    assert panel.height() <= Panel.size_limits(LAPTOP)[1] and nothing_squeezed(panel)


def test_feed_and_card_have_their_own_limits_on_a_large_screen(make, screens):
    screens(ScreenBox(0, 0, 3840, 2160, 1.0, None, True))
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel)
    for index in range(40):
        panel.handle_event(StepStarted(1, index, "click", "クリック", str(index)))
    settle()
    assert panel._feed.height() == theme.FEED_MAX_HEIGHT == 260
    assert panel.height() < 560
    confirm(panel, detail="長い説明\n" * 40)
    settle()
    assert panel._card.height() <= theme.CARD_MAX_HEIGHT == 220
    assert panel.width() == 380 and panel.height() <= 560


def test_tiny_screen_scrolls_the_card_instead_of_cutting_it(make, screens):
    box = ScreenBox(0, 0, 800, 480, 1.0, None, True)
    screens(box)
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    panel.handle_event(QuestionAsked(4, "どの方法で整理しますか？" * 5, ("撮影日ごとにフォルダーを分ける", "イベントごとにまとめる", "重複だけ削除する", "おまかせ")))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))
    settle()
    assert (panel.width(), panel.height()) == Panel.size_limits(box) == (320, 297)
    assert inside(panel, box.available)
    area = panel._card_area
    assert area.height() < panel._card.height()
    assert area.verticalScrollBar().maximum() > 0  # everything on the card can still be reached
    assert panel._edit.isVisibleTo(panel) and panel._send.isVisibleTo(panel)


def _scaled(width: int, height: int, scale: float) -> ScreenBox:
    """A screen of ``width`` x ``height`` pixels at a display scale, in logical pixels, task bar 48 at the bottom."""
    w, h = round(width / scale), round(height / scale)
    return ScreenBox(0, 0, w, h, scale, (0, 0, w, h - 48), True)


SCALED_SCREENS = {
    f"{w}x{h}@{round(scale * 100)}%": _scaled(w, h, scale)
    for w, h in ((1920, 1080), (1366, 768)) for scale in (1.0, 1.5, 2.0)
}
TYPED_300 = ("Get-ChildItem -Path C:\\Users\\user\\Documents -Recurse | Where-Object { $_.Length -gt 1MB }⏎" * 4)[:300]


def _safety_card(panel: Panel, kind: str) -> None:
    """The longest cards the safety rules ask with: 300 characters of input with its notes, a batch, a question."""
    if kind == "input":
        detail = "\n".join((
            S_CORE.CONFIRM_INPUT_DETAIL.format(window="Windows PowerShell", text=TYPED_300),
            S_CORE.INPUT_RUNS_NOTE, S_CORE.INPUT_KEYS_NOTE,
        ))
        panel.handle_event(ConfirmRequested(3, S_CORE.CONFIRM_TERMINAL, detail, "policy"))
    elif kind == "batch":
        steps = [f"{n}. クリック 「{'とても長い名前のボタン' * 3}」" for n in range(1, 9)]
        steps.append(f"9. 入力 「{TYPED_300}」")
        panel.handle_event(ConfirmRequested(3, S_CORE.CONFIRM_EVERY_STEP_TITLE, "\n".join(steps), "every_step"))
    else:
        text = ("次のファイルを上書きしてよいですか？ C:\\Users\\user\\Documents\\報告書\\2026年度\\" * 6)[:300]
        panel.handle_event(QuestionAsked(3, text, ("上書きする", "別の名前で保存する", "やめておく")))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))


def _reachable(panel: Panel, widget: QWidget) -> bool:
    """The widget can be seen whole in the card area, scrolled to it if need be (as the user would)."""
    area = panel._card_area
    bar, room = area.verticalScrollBar(), area.viewport().height()
    top = widget.mapTo(area.widget(), QPoint(0, 0)).y()
    if top + widget.height() > bar.value() + room:
        bar.setValue(top + widget.height() - room)
    if top < bar.value():
        bar.setValue(top)
    top_left = widget.mapTo(area.viewport(), QPoint(0, 0))
    inside_area = area.viewport().rect().contains(QRect(top_left, widget.size()))
    return widget.isVisibleTo(panel) and inside_area and whole(panel, area)


@pytest.mark.parametrize("kind", ["input", "batch", "question"])
@pytest.mark.parametrize("box", list(SCALED_SCREENS.values()), ids=list(SCALED_SCREENS))
def test_long_safety_questions_wrap_and_scroll_at_every_scale(make, screens, box, kind):
    screens(box)
    panel, _actions, _store = make()
    idle(panel)
    start(panel, 1, "PowerShell でファイルを整理して")
    panel.handle_event(StepStarted(1, 1, "click", "クリック", "「Windows PowerShell」"))
    panel.handle_event(StepFinished(1, 1, True))
    _safety_card(panel, kind)
    settle()
    max_width, max_height = Panel.size_limits(box)
    assert panel.width() <= max_width and panel.height() <= max_height and inside(panel, box.available)
    assert nothing_squeezed(panel)
    card, area = panel._card, panel._card_area
    text = card.detail if isinstance(card, ConfirmCard) else card.question
    assert text.block.width() <= text.width() <= card.width()  # wrapped to the card: nothing runs off to the side
    assert text.verticalScrollBar().maximum() > 0 or area.verticalScrollBar().maximum() > 0  # the rest scrolls
    assert text.height() >= text.block.line_height()  # at least a line of what is asked stays in sight
    answers = (card.deny, card.approve) if isinstance(card, ConfirmCard) else (*card.option_buttons, card.field)
    assert all(_reachable(panel, answer) for answer in answers)
    assert whole(panel, panel._box) and whole(panel, panel._status_line)


def test_the_question_keeps_its_lines_while_the_notice_and_the_request_field_give_way(make, room):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    panel.handle_event(QuestionAsked(9, "どちらの表に入力しますか？ 売上の表と、在庫の表があります。" * 3, ("売上の表", "在庫の表")))
    panel.handle_event(PhaseChanged(Phase.CONFIRMING))
    panel.handle_event(Notice("warn", "プランの利用上限が近づいています。" * 4))
    panel._edit.setPlainText("一行目\n二行目\n三行目\n四行目")
    room(5000)
    panel._relayout()
    settle()
    card, edit, notice = panel._card, panel._edit, panel._notice.text

    def lines() -> tuple[int, int, int]:
        typed = round((edit.height() - 2 * edit.MARGIN) / edit._line_height())
        return card.question.height() // card.question.block.line_height(), notice.height() // notice.block.line_height(), typed

    regular = lines()
    assert regular[0] >= 3 and regular[1] >= 2 and regular[2] == 4
    seen = set()
    for limit in range(panel.height(), 100, -3):
        room(limit)
        panel._relayout()
        settle()
        if not nothing_squeezed(panel):
            break
        asked, told, typed = lines()
        if asked < regular[0]:  # the question is the last text to give way ...
            assert told == 1 and typed == 1, (limit, lines())
            seen.add("question")
        elif told < regular[1] or typed < regular[2]:  # ... after the notice and the request field
            seen.add("others")
    assert seen == {"others", "question"}


def test_window_height_is_exactly_what_its_content_needs(make):
    """No stale sizes: right after each event the window is as tall as its layout wants."""
    voice = FakeVoice("needs_model")
    panel, _actions, _store = make(voice=voice, compact_while_working=False)

    def check(label: str) -> None:
        at_once = panel.height()
        settle()
        wanted = panel._full.layout().totalSizeHint().height() + 2
        assert at_once == panel.height() == wanted, label

    check("starting")
    idle(panel)
    check("idle")
    panel.handle_event(UsageChanged("allowed", "five_hour", 0.5))
    check("usage")
    panel.handle_event(Notice("warn", "短いお知らせ"))
    check("notice")
    panel.handle_event(Notice("warn", "長いお知らせです。" * 12))
    check("longer notice")
    panel._notice.close_button.click()
    check("notice closed")
    start(panel)
    check("request")
    panel.handle_event(StepStarted(1, 1, "key", "キー操作", "Ctrl+S"))
    check("step")
    panel.handle_event(StepFinished(1, 1, False, "失敗しました"))
    check("failed step")
    panel.handle_event(AssistantText(1, "説明です。" * 20))
    check("text")
    confirm(panel)
    check("confirmation")
    panel.handle_event(RequestClosed(7))
    check("confirmation closed")
    question(panel)
    check("question")
    finish(panel, 1, "limit", "上限に達しました。")
    check("finished")
    panel._mic.click()
    check("voice prompt")
    voice.set("downloading")
    voice.progress.emit(0.4)
    check("downloading")
    voice.set("ready")
    check("voice ready")
    panel._edit.setPlainText("一行目\n二行目\n三行目")
    check("three lines typed")
    panel.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, "サインインしてください。"))
    check("sign-in")
    panel.handle_event(PhaseChanged(Phase.NEEDS_LOGIN, ""))
    check("sign-in without detail")
    panel.handle_event(PhaseChanged(Phase.ERROR, "エラーです。" * 10))
    check("error")


def test_unbreakable_text_wraps_instead_of_widening_the_panel(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel, 1, "C:\\" + "a" * 300)
    panel.handle_event(AssistantText(1, "https://example.com/" + "x" * 400))
    finish(panel, 1, "done", "https://example.com/" + "x" * 400)
    start(panel, 2, "C:\\" + "b" * 300)
    panel.handle_event(StepStarted(2, 1, "open", "開く", "y" * 400))
    confirm(panel, detail="z" * 500)
    settle()
    assert panel.width() == 380
    text_row = panel._feed.widgets[1]
    assert text_row.height() > 3 * text_row.line_height()
    assert text_row.width() <= 380
    for child in panel.findChildren(TextBlock):
        if child.isVisibleTo(panel):
            assert child.mapTo(panel, QPoint(child.width(), 0)).x() <= panel.width()


def test_maximising_is_undone(make):
    panel, _actions, _store = make()
    idle(panel)
    settle()
    size = (panel.width(), panel.height())
    panel.showMaximized()
    settle()
    QApplication.processEvents()
    assert not panel.isMaximized() and not panel.isFullScreen()
    panel.showFullScreen()
    settle()
    assert not panel.isFullScreen()
    panel._relayout()
    assert (panel.width(), panel.height()) == size


# =============================================================================== position
def test_default_position_is_inside_the_bottom_right_of_the_available_area(make):
    panel, _actions, store = make()
    idle(panel)
    assert store.get().panel_pos is None
    assert corner(panel, "br") == (1920 - 16, 1040 - 16)  # above the task bar
    assert inside(panel, FULL_HD.available)


@pytest.mark.parametrize(
    "anchor, pos",
    [("br", None), ("tl", [100, 80]), ("tr", [1800, 60]), ("bl", [40, 1000])],
)
def test_anchor_corner_stays_put_when_the_size_changes(make, anchor, pos):
    panel, _actions, _store = make(panel_anchor=anchor, panel_pos=pos, compact_while_working=False)
    idle(panel)
    fixed = corner(panel, anchor)
    if pos is not None:
        assert fixed == tuple(pos)
    sizes = {(panel.width(), panel.height())}

    panel._header.collapse.click()
    assert corner(panel, anchor) == fixed
    sizes.add((panel.width(), panel.height()))
    panel._bar.expand.click()
    assert corner(panel, anchor) == fixed

    start(panel)
    for index in range(6):
        panel.handle_event(StepStarted(1, index, "click", "クリック", str(index)))
        assert corner(panel, anchor) == fixed
    sizes.add((panel.width(), panel.height()))
    confirm(panel)
    assert corner(panel, anchor) == fixed
    sizes.add((panel.width(), panel.height()))
    finish(panel)
    panel._header.new.click()
    assert corner(panel, anchor) == fixed
    assert len(sizes) == 4  # the size really changed each time
    assert inside(panel, FULL_HD.available)


def test_drag_moves_the_panel_and_saves_anchor_and_corner(make):
    panel, _actions, store = make()
    idle(panel)
    settle()
    before = panel.geometry()
    drag(panel._header, QPoint(-900, -500))
    after = panel.geometry()
    assert (after.x(), after.y()) == (before.x() - 900, before.y() - 500)
    assert after.size() == before.size()
    # The centre is now in the top-left quarter of the screen: that corner is the anchor.
    settings = store.get()
    assert settings.panel_anchor == "tl"
    assert settings.panel_pos == [after.x(), after.y()]
    panel._header.collapse.click()
    assert (panel.x(), panel.y()) == (after.x(), after.y())  # the bar keeps the top-left corner


def test_drag_by_the_bar(make):
    panel, _actions, store = make()
    idle(panel)
    start(panel)
    before = panel.geometry()
    drag(panel._bar, QPoint(-300, -200), QPoint(100, 20))
    assert panel._view == "bar"  # a drag is not a click
    assert (panel.x(), panel.y()) == (before.x() - 300, before.y() - 200)
    assert store.get().panel_anchor == "br"
    assert store.get().panel_pos == [panel.x() + 300, panel.y() + 36]


@pytest.mark.parametrize(
    "delta, anchor",
    [(QPoint(-5000, -5000), "tl"), (QPoint(5000, -5000), "tr"), (QPoint(-5000, 5000), "bl"), (QPoint(5000, 5000), "br")],
)
def test_drag_beyond_the_screen_is_clamped(make, delta, anchor):
    panel, _actions, store = make(panel_anchor="tl", panel_pos=[800, 400])
    idle(panel)
    drag(panel._header, delta)
    assert inside(panel, FULL_HD.available)  # fully on the screen, above the task bar
    assert store.get().panel_anchor == anchor
    area_corner = coords.corner_of(FULL_HD.available, anchor, 0)
    assert corner(panel, anchor) == area_corner
    assert store.get().panel_pos == list(area_corner)


def test_small_mouse_movement_is_a_click_not_a_drag(make):
    panel, _actions, store = make()
    idle(panel)
    before = panel.geometry()
    drag(panel._header, QPoint(2, 1))
    assert panel.geometry() == before
    assert store.get().panel_pos is None


def test_position_round_trip_through_the_settings_in_physical_pixels(make, screens, tmp_path):
    scaled = ScreenBox(0, 0, 1280, 720, 1.5, (0, 0, 1280, 680), True)  # a full-HD screen at 150 %
    screens(scaled)
    panel, _actions, store = make()
    idle(panel)
    assert corner(panel, "br") == (1280 - 16, 680 - 16)
    drag(panel._header, QPoint(-700, -300))
    logical = corner(panel, "tl")
    assert store.get().panel_anchor == "tl"
    assert store.get().panel_pos == [round(logical[0] * 1.5), round(logical[1] * 1.5)]  # physical pixels
    geometry = panel.geometry()

    # A new session reads the file again.
    reloaded = SettingsStore(store.path)
    assert reloaded.get().panel_anchor == "tl" and reloaded.get().panel_pos == store.get().panel_pos
    again, _actions2, _store2 = make(store=reloaded)
    again.handle_event(PhaseChanged(Phase.IDLE))
    again.handle_event(SessionReady("example-sonnet-model", True, "2.1.0", "Claude Max"))
    assert again.geometry() == geometry


def test_saved_position_on_a_second_screen(make, screens):
    left = ScreenBox(-3840, 0, 2560, 1440, 1.5)  # 4K at 150 % left of the primary
    screens(left, FULL_HD)
    panel, _actions, _store = make(panel_anchor="bl", panel_pos=[-3840 + 300, 1500])
    idle(panel)
    # Physical (-3540, 1500) on that screen is logical (-3640, 1000).
    assert corner(panel, "bl") == (-3640, 1000)
    assert inside(panel, left.available)


def test_saved_position_outside_every_screen_is_brought_back(make, screens):
    panel, _actions, _store = make(panel_anchor="br", panel_pos=[9000, 9000])  # e.g. a monitor was unplugged
    idle(panel)
    assert inside(panel, FULL_HD.available)
    assert corner(panel, "br") == (1920, 1040)


def test_panel_is_reclamped_when_the_screens_change(make, screens):
    panel, _actions, _store = make(panel_anchor="br", panel_pos=[1900, 1000])
    idle(panel)
    assert corner(panel, "br") == (1900, 1000)
    screens(LAPTOP)  # the resolution changed
    panel._screens_changed()
    assert inside(panel, LAPTOP.available)
    assert panel.width() <= Panel.size_limits(LAPTOP)[0] and panel.height() <= Panel.size_limits(LAPTOP)[1]

    smaller = ScreenBox(0, 0, 1366, 768, 1.0, (0, 0, 1366, 600), True)  # a taller task bar
    screens(smaller)
    panel._screens_changed()
    assert inside(panel, smaller.available)


def test_refresh_settings_applies_a_changed_position_and_compact_mode(make):
    panel, _actions, store = make(compact_while_working=False)
    idle(panel)
    store.update(panel_anchor="tl", panel_pos=[50, 60])
    panel.refresh_settings()
    assert corner(panel, "tl") == (50, 60)
    start(panel)
    assert panel._view == "full"
    store.update(compact_while_working=True)
    panel.refresh_settings()
    assert panel._view == "bar"


def system_drag(panel: Panel, monkeypatch, *, held: list[bool] | None = None) -> None:
    """Start a drag that the window system runs: press on the header and move past the threshold."""
    monkeypatch.setattr(Panel, "_begin_system_move", lambda self: True)
    if held is not None:
        monkeypatch.setattr(panel_module, "_mouse_button_down", lambda: held[0])
    header = panel._header
    origin = header.mapToGlobal(QPoint(120, 20))
    mouse(header, QEvent.Type.MouseButtonPress, origin, LEFT, LEFT)
    mouse(header, QEvent.Type.MouseMove, origin + QPoint(-40, -40), Qt.MouseButton.NoButton, LEFT)
    assert panel._system_drag


def release(panel: Panel) -> None:
    header = panel._header
    mouse(header, QEvent.Type.MouseButtonRelease, header.mapToGlobal(QPoint(80, 20)), LEFT, Qt.MouseButton.NoButton)


def test_system_move_ends_when_the_window_rests_and_no_button_is_held(make, qtbot, monkeypatch):
    panel, _actions, store = make()
    idle(panel)
    system_drag(panel, monkeypatch, held=[False])
    panel.move(300, 200)  # what the window system does; no release event reaches the widget
    assert store.get().panel_pos is None
    qtbot.waitUntil(lambda: store.get().panel_pos is not None, timeout=3000)
    assert store.get().panel_anchor == "tl" and store.get().panel_pos == [300, 200]
    assert not panel._system_drag and panel._drag_offset is None and not panel._drag_timer.isActive()


def test_system_move_is_not_over_while_a_button_is_held(make, qtbot, monkeypatch):
    panel, _actions, store = make()
    idle(panel)
    held = [True]
    system_drag(panel, monkeypatch, held=held)
    panel.move(300, 200)
    qtbot.wait(750)  # resting, but the user still holds the window
    assert panel._system_drag and store.get().panel_pos is None
    panel.move(1700, 900)  # ... and goes on, past the screen edge
    held[0] = False
    qtbot.waitUntil(lambda: store.get().panel_pos is not None, timeout=3000)
    assert inside(panel, FULL_HD.available)
    assert store.get().panel_anchor == "br" and store.get().panel_pos == list(corner(panel, "br"))


def test_a_release_reported_before_anything_moved_does_not_end_a_system_move(make, qtbot, monkeypatch):
    """X11: Qt sees the button come up the moment the window manager takes the drag over."""
    panel, _actions, store = make()
    idle(panel)
    system_drag(panel, monkeypatch, held=[False])
    release(panel)
    assert panel._system_drag and store.get().panel_pos is None  # not settled at the old place
    panel.move(300, 200)
    qtbot.waitUntil(lambda: store.get().panel_pos is not None, timeout=3000)
    assert store.get().panel_pos == [300, 200]


def test_a_release_after_the_window_moved_ends_a_system_move_at_once(make, monkeypatch):
    """Windows: Qt reports the release when the window system has finished the drag."""
    panel, _actions, store = make()
    idle(panel)
    system_drag(panel, monkeypatch, held=[True])  # whatever the buttons say
    panel.move(300, 200)
    release(panel)
    assert not panel._system_drag and not panel._drag_timer.isActive()
    assert store.get().panel_anchor == "tl" and store.get().panel_pos == [300, 200]


def test_a_system_move_that_only_rested_goes_on(make, qtbot, monkeypatch):
    """Where the buttons cannot be seen, a rest looks like the end; moving on must still count."""
    panel, _actions, store = make()
    idle(panel)
    system_drag(panel, monkeypatch, held=[False])
    panel.move(300, 200)
    qtbot.waitUntil(lambda: store.get().panel_pos == [300, 200], timeout=3000)
    QWidget.move(panel, 900, 500)  # the window system moves it further
    assert panel._system_drag
    qtbot.waitUntil(lambda: not panel._system_drag, timeout=3000)
    assert corner(panel, store.get().panel_anchor) == tuple(store.get().panel_pos)
    assert panel.geometry().topLeft() == QPoint(900, 500)


def test_content_that_changes_during_a_drag_does_not_pull_the_panel_back(make, monkeypatch):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    system_drag(panel, monkeypatch, held=[True])
    panel.move(300, 200)
    height = panel.height()
    start(panel)  # the feed appears: the window grows where the user holds it
    assert panel.height() > height
    assert panel.geometry().topLeft() == QPoint(300, 200)
    release(panel)
    assert panel.geometry().topLeft() == QPoint(300, 200)


def test_a_move_by_the_window_system_outside_a_drag_is_undone(make, qtbot):
    """Some X11 window managers place a window themselves when it is first shown."""
    panel, _actions, store = make()
    idle(panel)
    home = panel.geometry()
    QWidget.move(panel, 0, 0)
    qtbot.waitUntil(lambda: panel.geometry() == home, timeout=2000)
    assert store.get().panel_pos is None  # nothing was saved: it was not the user
    for _ in range(5):  # ... but the panel does not fight a window system that insists
        QWidget.move(panel, 0, 0)
        qtbot.wait(120)
    assert panel.geometry().topLeft() == QPoint(0, 0)
    panel.handle_event(Notice("info", "お知らせ"))  # the next layout puts it where it belongs
    assert corner(panel, "br") == (home.right() + 1, home.bottom() + 1)


@pytest.mark.skipif(sys.platform == "win32", reason="on Windows the state of the real buttons is asked, which a test cannot press")
def test_mouse_button_state_comes_from_qt_off_windows(make, qtbot):
    panel, _actions, _store = make()
    assert panel_module._mouse_button_down() is False
    qtbot.mousePress(panel._header, LEFT)
    try:
        assert panel_module._mouse_button_down() is True
    finally:
        qtbot.mouseRelease(panel._header, LEFT)  # (Qt remembers the button for the tests that follow)
    assert panel_module._mouse_button_down() is False


def test_mouse_button_state_is_asked_of_windows_itself(monkeypatch):
    """The Windows branch with a stand-in for user32 (the real call only exists there)."""
    from types import SimpleNamespace

    down: set[int] = set()
    asked: list[int] = []

    def get_async_key_state(vk: int) -> int:
        asked.append(vk)
        return -32768 if vk in down else 0  # SHORT with the top bit set = held

    monkeypatch.setattr(panel_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(panel_module, "ctypes", SimpleNamespace(windll=SimpleNamespace(user32=SimpleNamespace(GetAsyncKeyState=get_async_key_state))))
    assert panel_module._mouse_button_down() is False
    assert asked == [0x01, 0x02]  # left and right: the buttons may be swapped
    down.add(0x02)
    assert panel_module._mouse_button_down() is True
    down.clear()
    down.add(0x01)
    assert panel_module._mouse_button_down() is True
    # If the call is not there after all, Qt's idea of the buttons is used.
    buttons = [Qt.MouseButton.NoButton]
    monkeypatch.setattr(panel_module, "QGuiApplication", SimpleNamespace(mouseButtons=lambda: buttons[0]))
    monkeypatch.setattr(panel_module, "ctypes", SimpleNamespace())
    assert panel_module._mouse_button_down() is False
    buttons[0] = Qt.MouseButton.RightButton
    assert panel_module._mouse_button_down() is True


# ================================================================================== avoid
def grown_rect(panel: Panel, margin: int = 24):
    g = panel.geometry()
    return coords.rect_to_native(coords.screen_boxes()[0], g.x() - margin, g.y() - margin, g.width() + 2 * margin, g.height() + 2 * margin)


def test_avoid_leaves_the_panel_in_the_users_hand_during_a_drag(make, monkeypatch):
    panel, _actions, _store = make()
    idle(panel)
    system_drag(panel, monkeypatch, held=[True])
    panel.move(300, 200)
    assert panel.avoid([(400, 250)]) is False  # honest: it did not move
    assert panel.geometry().topLeft() == QPoint(300, 200)
    release(panel)


def test_avoid_moves_away_from_a_point_under_the_panel(make):
    panel, _actions, store = make()
    idle(panel)
    home = panel.geometry()
    point = (home.center().x(), home.center().y())
    assert panel.avoid([point]) is True
    moved = panel.geometry()
    assert moved != home and moved.size() == home.size()
    assert not grown_rect(panel).contains(*point)
    assert inside(panel, FULL_HD.available)
    # First choice: the same place in the other vertical half of the screen.
    assert moved.x() == home.x() and moved.y() == 16
    assert panel.avoid([point]) is False  # already clear
    assert store.get().panel_pos is None  # a temporary move is not saved


def test_avoid_does_nothing_for_points_elsewhere(make):
    panel, _actions, _store = make()
    idle(panel)
    home = panel.geometry()
    assert panel.avoid([(100, 100), (900, 500)]) is False
    assert panel.avoid([]) is False
    assert panel.geometry() == home


def test_avoid_keeps_a_margin_around_the_panel(make):
    panel, _actions, _store = make()
    idle(panel)
    home = panel.geometry()
    assert panel.avoid([(home.left() - 40, home.center().y())]) is False  # 40 px away: fine
    assert panel.geometry() == home
    assert panel.avoid([(home.left() - 10, home.center().y())]) is True  # 10 px away: too close
    assert not grown_rect(panel).contains(home.left() - 10, home.center().y())


def test_avoid_tries_the_corners_when_the_other_half_is_taken_too(make):
    panel, _actions, _store = make()
    idle(panel)
    home = panel.geometry()
    points = [(home.center().x(), home.center().y()), (home.center().x(), 16 + home.height() // 2)]
    assert panel.avoid(points) is True
    for point in points:
        assert not grown_rect(panel).contains(*point)
    assert inside(panel, FULL_HD.available)
    assert panel.x() == 16  # a corner on the other side


def test_avoid_returns_home_when_the_request_ends(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel)
    home_corner = corner(panel, "br")
    assert panel.avoid([(panel.geometry().center().x(), panel.geometry().center().y())]) is True
    assert corner(panel, "br") != home_corner
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))  # content changes do not bring it back early
    assert corner(panel, "br") != home_corner
    finish(panel)
    assert corner(panel, "br") == home_corner
    assert inside(panel, FULL_HD.available)


def test_avoid_works_in_the_bar_view(make):
    panel, _actions, _store = make()
    idle(panel)
    start(panel)
    assert panel._view == "bar"
    home = panel.geometry()
    point = (home.center().x(), home.center().y())
    assert panel.avoid([point]) is True
    assert panel._view == "bar" and (panel.width(), panel.height()) == (300, 36)
    assert not grown_rect(panel).contains(*point)
    finish(panel)
    assert corner(panel, "br") == (1904, 1024)


def test_avoid_uses_physical_pixels(make, screens):
    scaled = ScreenBox(0, 0, 1280, 720, 1.5, (0, 0, 1280, 680), True)
    screens(scaled)
    panel, _actions, _store = make()
    idle(panel)
    home = panel.geometry()
    logical_centre = home.center()
    # The same numbers taken as physical pixels are a different place: not under the panel.
    assert panel.avoid([(logical_centre.x(), logical_centre.y())]) is False
    physical = coords.to_native(scaled, logical_centre.x(), logical_centre.y())
    assert panel.avoid([physical]) is True
    assert not grown_rect(panel).contains(*physical)
    assert inside(panel, scaled.available)


def test_avoid_ignores_points_on_another_screen(make, screens):
    left = ScreenBox(-1920, 0, 1920, 1080, 1.0)
    screens(FULL_HD, left)
    panel, _actions, _store = make()
    idle(panel)
    home = panel.geometry()
    assert panel.avoid([(-500, 500), (-1900, 1000)]) is False
    assert panel.geometry() == home


def test_avoid_does_nothing_while_hidden(make):
    panel, _actions, _store = make(show=False)
    idle(panel)
    g = panel.geometry()
    assert panel.avoid([(g.center().x(), g.center().y())]) is False


def test_avoid_falls_back_to_the_bar_when_no_place_is_free(make):
    panel, _actions, _store = make(compact_while_working=False)
    idle(panel)
    start(panel)
    for index in range(12):
        panel.handle_event(StepStarted(1, index, "click", "クリック", str(index)))
    settle()
    assert panel._view == "full"
    height = panel.height()
    # Points wherever the full view could go: all four corners and the mirrored place.
    points = []
    for x in (16 + 190, 1904 - 190):
        for y in (16 + height // 2, 1024 - height // 2):
            points.append((x, y))
    assert panel.avoid(points) is True
    assert panel._view == "bar"  # the slim bar finds room where the full view cannot
    for point in points:
        assert not grown_rect(panel).contains(*point)
    assert inside(panel, FULL_HD.available)
    finish(panel)
    assert panel._view == "full" and corner(panel, "br") == (1904, 1024)


# ================================================================================== voice
def test_no_voice_input_no_microphone_button(make):
    panel, _actions, _store = make()
    idle(panel)
    assert panel._mic.isHidden()
    panel.start_talk()  # the hot key without voice: a notice, no crash
    assert panel._notice.message() == S.VOICE_UNAVAILABLE
    panel.end_talk()


def test_microphone_button_follows_the_setting_and_the_voice_input(make):
    voice = FakeVoice()
    panel, _actions, store = make(voice=voice)
    idle(panel)
    assert panel._mic.isVisibleTo(panel)
    store.update(voice_enabled=False)
    panel.refresh_settings()
    assert panel._mic.isHidden()
    store.update(voice_enabled=True)
    panel.refresh_settings()
    assert panel._mic.isVisibleTo(panel)
    panel.set_voice(None)
    assert panel._mic.isHidden()
    voice.set("listening")  # a detached voice input no longer drives the panel
    assert panel._mic.state == "off"
    panel.set_voice(voice)
    assert panel._mic.isVisibleTo(panel) and panel._mic.state == "listening"


def test_microphone_button_states_and_level(make):
    voice = FakeVoice("off")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    mic = panel._mic
    for state in ("needs_model", "downloading", "loading", "ready", "listening", "transcribing", "error", "off"):
        voice.set(state)
        assert mic.state == state
        spinning = state in ("downloading", "loading", "transcribing")
        assert mic._timer.isActive() == spinning  # a spinner only while something is in progress
    voice.set("listening")
    voice.level.emit(0.7)
    assert mic.level == pytest.approx(0.7)
    voice.level.emit(7.0)
    assert mic.level == 1.0
    voice.set("ready")
    assert mic.level == 0.0


def test_clicking_the_microphone_starts_and_stops_listening(make):
    voice = FakeVoice("ready")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    panel._mic.click()
    assert voice.calls == [("start", True)]  # ends by itself after a pause in speech
    assert panel._edit.placeholderText() == "聞いています…"
    panel._mic.click()
    assert voice.calls == [("start", True), ("stop",)]
    assert panel._edit.placeholderText() == "文字にしています…"
    panel._mic.click()  # transcribing: nothing to do
    assert len(voice.calls) == 2


@pytest.mark.parametrize("state", ["off", "needs_model"])
def test_missing_model_opens_the_download_prompt(make, state):
    voice = FakeVoice(state)
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    prompt = panel._voice_prompt
    assert prompt.isHidden()
    plain = panel.height()
    panel._mic.click()
    assert prompt.isVisibleTo(panel)
    assert prompt.text.text() == "音声入力には音声モデルのダウンロードが必要です（通信量 約700MB・保存 約160MB）"
    assert prompt.download.isVisibleTo(panel) and prompt.download.text() == "ダウンロード"
    assert prompt.bar.isHidden() and prompt.cancel.isHidden()
    assert panel.height() > plain
    assert ("start", True) not in voice.calls

    prompt.download.click()
    assert ("download_model",) in voice.calls
    assert prompt.downloading and prompt.bar.isVisibleTo(panel) and prompt.cancel.isVisibleTo(panel)
    assert prompt.download.isHidden()
    voice.progress.emit(0.42)
    assert prompt.bar.value() == 420 and "42%" in prompt.text.text()

    prompt.cancel.click()
    assert voice.calls[-1] == ("cancel_download",)
    assert not prompt.downloading and prompt.isVisibleTo(panel)  # back to the offer

    prompt.download.click()
    voice.progress.emit(1.0)
    voice.set("loading")
    assert prompt.isHidden()  # downloaded: the prompt is gone
    voice.set("ready")
    settle()
    assert panel.height() == plain


def test_download_prompt_can_be_closed(make):
    voice = FakeVoice("needs_model")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    panel._mic.click()
    panel._voice_prompt.close_button.click()
    assert panel._voice_prompt.isHidden()
    assert voice.calls == []


def test_interim_speech_is_shown_but_is_not_typed_text(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=False)
    idle(panel)
    panel._edit.setPlainText("メモ帳を開いて")
    voice.set("listening")
    voice.partial.emit("買い物")
    voice.partial.emit("買い物リストを")
    assert panel._edit.toPlainText() == "メモ帳を開いて買い物リストを"  # visible in the field ...
    assert panel._edit.text() == "メモ帳を開いて"  # ... but not content yet
    assert panel._edit.isReadOnly()
    interim = panel._edit.textCursor()
    interim.setPosition(len("メモ帳を開いて") + 1)
    assert interim.charFormat().foreground().color().name().upper() == theme.palette().muted  # muted colour

    voice.set("transcribing")
    assert panel._edit.toPlainText() == "メモ帳を開いて買い物リストを"
    voice.final.emit("買い物リストを書いて")
    voice.set("ready")
    assert panel._edit.toPlainText() == "メモ帳を開いて買い物リストを書いて"  # appended to what was there
    assert not panel._edit.isReadOnly()
    assert actions.calls == []


def test_final_speech_is_sent_like_typed_text_when_auto_send_is_on(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    voice.set("listening")
    voice.partial.emit("電卓を")
    voice.set("transcribing")
    voice.final.emit(" 電卓を開いて ")
    voice.set("ready")
    assert actions.calls == [("submit", "電卓を開いて")]
    assert panel._edit.toPlainText() == ""
    # It can be recalled like a typed request.
    assert panel._edit._last_request == "電卓を開いて"


def test_final_speech_goes_into_the_field_when_auto_send_is_off(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=False)
    idle(panel)
    panel._edit.setPlainText("open")
    voice.final.emit("notepad")
    assert panel._edit.toPlainText() == "open notepad"  # a space between two Latin words
    voice.final.emit("を開いて")
    assert panel._edit.toPlainText() == "open notepadを開いて"
    assert actions.calls == []
    assert panel._send.isEnabled()


def test_nothing_heard_is_a_short_hint(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice)
    idle(panel)
    voice.final.emit("")
    assert panel._notice.isVisibleTo(panel)
    assert (panel._notice.level, panel._notice.message()) == ("info", "聞き取れませんでした")
    assert actions.calls == [] and panel._edit.toPlainText() == ""


def test_voice_does_not_answer_a_confirmation(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    start(panel)
    confirm(panel)
    voice.final.emit("はい実行して")
    assert actions.calls == []  # neither sent nor taken as approval
    assert panel._edit.toPlainText() == "はい実行して"
    assert isinstance(panel._card, ConfirmCard) and panel._card.approve.isEnabled()


def test_voice_answers_a_question_like_typed_text(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    start(panel)
    question(panel)
    voice.final.emit("デスクトップ")
    assert actions.calls == [("answer_question", 9, "デスクトップ")]


def test_spoken_words_go_after_an_answer_typed_in_the_question_card(make):
    """Typed 「Dドライブの」 in the card's own field, then spoke the rest: nothing is lost, nothing half is sent."""
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    start(panel)
    question(panel)
    card = panel._card
    card.field.setText("Dドライブの")
    voice.final.emit("レポートのフォルダー")
    assert actions.calls == []  # not only the spoken half
    assert card.field.text() == "Dドライブのレポートのフォルダー" and panel._edit.text() == ""
    card.send.click()  # both parts, with the card's button
    assert actions.calls == [("answer_question", 9, "Dドライブのレポートのフォルダー")]


@pytest.mark.parametrize("heard", ["はい", "あっ", "a", "OK", " え "])
def test_one_or_two_characters_are_never_sent_by_themselves(make, heard):
    """The recogniser answers a noise with はい / あっ: such a result waits in the field."""
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    panel._set_view("bar")
    voice.set("listening")
    voice.set("transcribing")
    voice.final.emit(heard)
    voice.set("ready")
    assert actions.calls == []
    assert panel._edit.toPlainText() == heard.strip()
    assert panel._view == "full" and panel._send.isEnabled()  # there to be sent or deleted


def test_a_short_spoken_answer_to_a_question_waits_in_the_field(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    start(panel)
    question(panel)
    voice.final.emit("はい")
    assert actions.calls == []
    assert panel._edit.toPlainText() == "はい"


def test_three_characters_are_sent_when_auto_send_is_on(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    voice.final.emit("戻して")
    assert actions.calls == [("submit", "戻して")]
    assert panel._edit.toPlainText() == ""


def test_spoken_text_shows_the_hidden_panel_when_it_is_not_sent(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=False, show=False)
    idle(panel)
    voice.final.emit("メモ帳を開いて")
    assert panel.isVisible() and panel._view == "full"
    assert panel._edit.toPlainText() == "メモ帳を開いて" and actions.calls == []


def test_hold_to_talk(make):
    voice = FakeVoice("ready")
    panel, _actions, _store = make(voice=voice, show=False)
    idle(panel)
    panel.start_talk()
    assert voice.calls == [("start", False)]  # no automatic stop: the key decides
    assert panel.isVisible() and panel._view == "bar"  # something shows that it is listening
    assert panel._bar.text.text() == "聞いています…"
    panel.start_talk()  # key repeat while listening
    assert voice.calls == [("start", False)]
    panel.end_talk()
    assert voice.calls == [("start", False), ("stop",)]
    panel.end_talk()  # released twice: nothing
    assert len(voice.calls) == 2


@pytest.mark.parametrize("state", ["off", "needs_model", "downloading", "loading", "transcribing", "error"])
def test_hold_to_talk_explains_why_it_cannot_listen(make, state):
    voice = FakeVoice(state)
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    panel.start_talk()
    assert voice.calls == []
    assert panel._notice.isVisibleTo(panel)
    assert (panel._notice.level, panel._notice.message()) == ("warn", S.VOICE_NOT_READY[state])


def test_hold_to_talk_with_voice_switched_off(make):
    voice = FakeVoice("ready")
    panel, _actions, _store = make(voice=voice, voice_enabled=False, show=False)
    idle(panel)
    panel.start_talk()
    assert voice.calls == []
    assert panel.isVisible() and panel._notice.message() == S.VOICE_UNAVAILABLE


def test_voice_error_is_a_warning_notice(make):
    voice = FakeVoice("ready")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    voice.error.emit("マイクが見つかりません。")
    voice.set("error")
    assert (panel._notice.level, panel._notice.message()) == ("warn", "マイクが見つかりません。")
    panel._mic.click()  # trying again
    assert voice.calls == [("start", True)]


def test_escape_cancels_listening_instead_of_hiding(make, qtbot):
    voice = FakeVoice("ready")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    panel._mic.click()
    qtbot.keyClick(panel, Qt.Key.Key_Escape)
    assert voice.calls == [("start", True), ("cancel",)]
    assert panel.isVisible()


def test_spoken_words_are_added_to_what_was_typed_and_wait_to_be_sent(make):
    """Typed "Chromeで、", then spoke the rest: nothing is lost, and nothing half is sent."""
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    panel._edit.set_text("Chromeで、")
    panel.start_talk()
    voice.partial.emit("今日の天気を")
    assert panel._edit.toPlainText() == "Chromeで、今日の天気を"
    panel.end_talk()
    voice.final.emit("今日の天気を調べて")
    voice.set("ready")
    assert actions.calls == []  # not only the spoken half
    assert panel._edit.text() == "Chromeで、今日の天気を調べて"  # both parts, sent with Enter
    assert panel._view == "full" and panel._send.isEnabled()


def test_words_heard_while_the_talk_key_is_still_held_are_not_sent(make):
    """Listening ends at its time limit while the key is still down: the words wait in the field."""
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=True)
    idle(panel)
    panel.start_talk()
    voice.set("transcribing")  # cut at the time limit
    voice.final.emit("メモ帳を開いて")
    voice.set("ready")
    assert actions.calls == [] and panel._edit.text() == "メモ帳を開いて"
    panel.end_talk()
    assert actions.calls == [] and voice.calls == [("start", False)]  # releasing the key sends nothing either

    panel._edit.set_text("")
    panel.start_talk()  # released before the end: sent as usual
    panel.end_talk()
    voice.final.emit("電卓を開いて")
    voice.set("ready")
    assert actions.calls == [("submit", "電卓を開いて")]


def test_typing_while_speech_is_shown_says_once_why_it_does_not_go_in(make, qtbot):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, voice_auto_send=False)
    idle(panel)
    panel._edit.set_text("メモ帳を")
    panel._mic.click()
    voice.partial.emit("開いて")
    qtbot.keyClicks(panel._edit, "abc")
    assert panel._edit.toPlainText() == "メモ帳を開いて"  # the field shows what it hears ...
    assert (panel._notice.level, panel._notice.message()) == ("info", S.VOICE_TYPING_WAIT)  # ... and says why
    assert panel._notice.isVisible()
    panel._notice.dismiss()
    qtbot.keyClick(panel._edit, Qt.Key.Key_Backspace)
    qtbot.keyClick(panel._edit, Qt.Key.Key_Return)
    assert panel._notice.isHidden() and actions.calls == []  # said once; Enter sends nothing half heard
    voice.set("transcribing")
    voice.final.emit("開いて")
    voice.set("ready")
    qtbot.keyClicks(panel._edit, "!")
    assert panel._edit.text() == "メモ帳を開いて!"  # typing works again
    panel._mic.click()
    voice.partial.emit("もう一度")
    qtbot.keyClicks(panel._edit, "x")
    assert panel._notice.message() == S.VOICE_TYPING_WAIT and panel._notice.isVisible()  # said again next time


def test_switching_voice_off_during_the_download_takes_the_offer_away(make):
    voice = FakeVoice("needs_model")
    panel, _actions, _store = make(voice=voice)
    idle(panel)
    panel._mic.click()
    panel._voice_prompt.download.click()
    assert voice.state == "downloading" and panel._voice_prompt.isVisibleTo(panel)
    panel.set_voice(None)  # what the app does when 音声入力 is switched off
    settle()
    assert panel._voice_prompt.isHidden() and not panel._voice_prompt.downloading
    assert panel._mic.isHidden()


def test_push_to_talk_from_the_hidden_panel_shows_the_work_in_full_without_compact_mode(make):
    voice = FakeVoice("ready")
    panel, actions, _store = make(voice=voice, show=False, compact_while_working=False, voice_auto_send=True)
    idle(panel)
    panel.start_talk()
    assert panel.isVisible() and panel._view == "bar"  # listening, without covering the screen
    panel.end_talk()
    voice.final.emit("メモ帳を開いて")
    voice.set("ready")
    assert actions.calls == [("submit", "メモ帳を開いて")]
    start(panel)
    assert panel._view == "full"  # 作業中は小さく表示 is off: the work shows in full ...
    finish(panel)
    assert panel._view == "full" and panel.isVisible()  # ... and so does the result
    assert "終わりました。" in [row.text for row in rows(panel)]


# ============================================================================= animations
def test_no_timer_runs_while_idle_or_hidden(make):
    voice = FakeVoice("ready")
    panel, _actions, _store = make(voice=voice, compact_while_working=False)
    idle(panel)
    settle()
    assert active_timers(panel) == []  # idle: nothing ticks

    start(panel)
    panel.handle_event(PhaseChanged(Phase.ACTING))
    panel.handle_event(StepStarted(1, 1, "click", "クリック"))
    settle()
    running = active_timers(panel)
    assert panel._header.dot._timer in running  # the dot pulses
    assert panel._feed._spin in running  # the running step spins
    assert panel._bar.dot._timer not in running  # the hidden bar animates nothing

    panel._header.collapse.click()
    settle()
    running = active_timers(panel)
    assert panel._bar.dot._timer in running
    assert panel._header.dot._timer not in running and panel._feed._spin not in running

    panel.handle_event(StepFinished(1, 1, True))
    finish(panel)
    settle()
    assert active_timers(panel) == []

    panel._bar.expand.click()
    panel.handle_event(PhaseChanged(Phase.STARTING))  # pulsing again ...
    assert active_timers(panel) != []
    panel.hide()  # ... but not while nobody can see it
    settle()
    assert active_timers(panel) == []
    voice.set("loading")
    assert active_timers(panel) == []
    panel.show()
    assert panel._mic._timer.isActive() and panel._header.dot._timer.isActive()


# ================================================================================== theme
def _luminance(color: str) -> float:
    channels = [int(color.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(a: str, b: str) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("p", [theme.DARK, theme.LIGHT], ids=["dark", "light"])
def test_text_colours_reach_wcag_aa(p):
    aa = 4.5
    # Body text and muted text, on every background they are used on.
    for background in (p.bg, p.surface, p.field, p.hover, p.tint(p.warn), p.tint(p.danger), p.tint(p.accent)):
        assert contrast(p.text, background) >= aa
    for background in (p.bg, p.surface, p.field):
        assert contrast(p.muted, background) >= aa
    # Coloured text lines (outcomes, failed steps, usage, warnings) are written on the panel background.
    for colour in (p.warn, p.danger, p.ok, p.accent):
        assert contrast(colour, p.bg) >= aa
    # White on the filled buttons.
    assert contrast(p.on_fill, p.accent_fill) >= aa
    assert contrast(p.on_fill, p.danger_fill) >= aa
    # Icons and indicators need 3:1 against what they sit on.
    for colour in (p.accent, p.ok, p.warn, p.danger, p.muted):
        for background in (p.bg, p.surface):
            assert contrast(colour, background) >= 3.0


def test_palette_follows_the_requested_scheme(qapp):
    theme.apply_theme(qapp, dark=False)
    assert theme.palette() is theme.LIGHT and not theme.palette().dark
    assert theme.LIGHT.bg in qapp.styleSheet()
    theme.apply_theme(qapp, dark=True)
    assert theme.palette() is theme.DARK
    assert theme.DARK.bg in qapp.styleSheet()
    qapp.setStyleSheet("")  # with a style sheet the style is wrapped and has no name
    assert qapp.style().name().lower() == "fusion"
    theme.apply_theme(qapp, dark=True)
    font = qapp.font()
    assert font.families()[:2] == ["Yu Gothic UI", "Meiryo UI"] and font.pointSizeF() == 10.0
    assert theme.ui_font(5.0).pointSizeF() == 8.5  # nothing below 8.5 pt


def test_panel_repaints_in_the_other_scheme(make, qapp):
    panel, _actions, _store = make()
    idle(panel)
    settle()
    dark = panel.grab().toImage().pixelColor(30, 5).name().upper()
    theme.apply_theme(qapp, dark=False)
    settle()
    light = panel.grab().toImage().pixelColor(30, 5).name().upper()
    theme.apply_theme(qapp, dark=True)
    assert (dark, light) == (theme.DARK.bg, theme.LIGHT.bg)


#: Windows 11's contrast theme 「水生」 (Aquatic): its system colours as Microsoft's GetSysColor
#: documentation lists them (background and text, selected text on its highlight, hyperlink, inactive text).
AQUATIC = {
    "window": "#202020", "window_text": "#FFFFFF", "highlight": "#8EE3F0", "highlight_text": "#263B50",
    "hotlight": "#75E9FC", "gray_text": "#A6A6A6",
}
WINDOWS_BLUE = "#0078D4"  # Windows' default accent colour


def contrast_theme(**changed: str) -> QPalette:
    """A contrast theme (Aquatic unless ``changed``) as a Qt palette holds it.

    ``highlight=WINDOWS_BLUE`` is what Qt 6.9 and later put there on Windows: the accent colour.
    """
    colours = {**AQUATIC, **changed}
    system = QPalette()
    roles = QPalette.ColorRole
    for role, key in (
        (roles.Window, "window"), (roles.Base, "window"), (roles.Button, "window"), (roles.WindowText, "window_text"),
        (roles.Text, "window_text"), (roles.ButtonText, "window_text"), (roles.Highlight, "highlight"),
        (roles.HighlightedText, "highlight_text"), (roles.Link, "hotlight"),
    ):
        system.setColor(role, QColor(colours[key]))
    system.setColor(QPalette.ColorGroup.Disabled, roles.WindowText, QColor(colours["gray_text"]))
    return system


def test_a_high_contrast_theme_gives_its_own_colours():
    """wi-15: the theme's pairs only (no tints, no colours of ours), signal colours as text."""
    p = theme.high_contrast_palette(contrast_theme())
    assert p.high_contrast and p.dark
    assert (p.bg, p.surface, p.field, p.text, p.muted, p.border) == ("#202020",) * 3 + ("#FFFFFF",) * 3
    assert (p.ok, p.warn, p.danger) == ("#FFFFFF",) * 3  # the words and icons say which state it is
    assert (p.accent, p.accent_fill, p.danger_fill, p.on_fill) == ("#75E9FC", "#8EE3F0", "#8EE3F0", "#263B50")
    assert p.disabled == "#A6A6A6"  # the theme's GrayText
    assert p.tint(p.warn) == p.bg and p.tint_border(p.accent) == p.text
    sheet = theme.style_sheet(p)
    assert "#8EE3F0" in sheet and theme.LIGHT.accent_fill not in sheet and theme.DARK.surface not in sheet
    # The ordinary palettes are as before.
    assert not theme.LIGHT.high_contrast and theme.LIGHT.disabled != theme.LIGHT.gray


def test_the_contrast_ratio_is_wcags():
    assert theme.contrast_ratio("#000000", "#FFFFFF") == pytest.approx(21.0)
    assert theme.contrast_ratio("#FFFFFF", "#FFFFFF") == pytest.approx(1.0)
    for a, b in (("#263B50", WINDOWS_BLUE), ("#263B50", "#8EE3F0"), (theme.LIGHT.text, theme.LIGHT.bg)):
        assert theme.contrast_ratio(a, b) == pytest.approx(contrast(a, b)) == pytest.approx(theme.contrast_ratio(b, a))


def test_an_accent_colour_in_highlight_is_not_taken_for_the_themes_pair():
    """HC-HIGHLIGHT: Qt 6.9+ fills Highlight with the accent colour under a contrast theme.

    Paired with the theme's highlighted text that gave the Stop and send buttons 2.5:1. The fill
    becomes the theme's text colour with its window colour on it (16:1 on Aquatic).
    """
    assert contrast(AQUATIC["highlight_text"], WINDOWS_BLUE) < 3.0  # what the Stop button showed
    p = theme.high_contrast_palette(contrast_theme(highlight=WINDOWS_BLUE))
    assert (p.accent_fill, p.danger_fill, p.on_fill) == ("#FFFFFF", "#FFFFFF", "#202020")
    assert contrast(p.on_fill, p.danger_fill) >= 4.5 and p.fill_ring == p.on_fill
    assert (p.bg, p.text, p.accent) == ("#202020", "#FFFFFF", "#75E9FC")  # the rest is the theme's, as before


def test_a_hyperlink_colour_that_does_not_read_gives_way_to_the_text_colour():
    p = theme.high_contrast_palette(contrast_theme(hotlight="#3A3A3A"))  # 1.4:1 on #202020
    assert p.accent == "#FFFFFF"
    assert theme.high_contrast_palette(contrast_theme()).accent == "#75E9FC"


def test_a_weak_pair_of_the_theme_stays_when_its_window_pair_is_weaker_still():
    """A theme the user made with little contrast everywhere: its highlight pair is still the best there is."""
    weak = {"window": "#999999", "window_text": "#FFFFFF", "highlight": "#000000", "highlight_text": "#666666"}
    assert contrast(weak["window_text"], weak["window"]) < contrast(weak["highlight_text"], weak["highlight"]) < 4.5
    p = theme.high_contrast_palette(contrast_theme(**weak))
    assert (p.accent_fill, p.on_fill) == ("#000000", "#666666")


def test_on_windows_the_contrast_theme_is_read_from_windows_itself(qapp, monkeypatch):
    """HC-HIGHLIGHT: GetSysColor holds the theme's own highlight pair where Qt's palette has the accent."""
    monkeypatch.setattr(qapp, "palette", lambda *args: contrast_theme(highlight=WINDOWS_BLUE))  # what Qt holds
    monkeypatch.setattr(theme.native, "system_colours", lambda: dict(AQUATIC))
    try:
        p = theme.high_contrast_palette(theme._contrast_theme_colours(qapp))
        assert (p.bg, p.text, p.accent, p.disabled) == ("#202020", "#FFFFFF", "#75E9FC", "#A6A6A6")
        assert (p.accent_fill, p.danger_fill, p.on_fill) == ("#8EE3F0", "#8EE3F0", "#263B50")  # the theme's pair
        # Elsewhere, or when Windows cannot say: Qt's palette (and the fill that reads).
        monkeypatch.setattr(theme.native, "system_colours", lambda: None)
        assert theme.high_contrast_palette(theme._contrast_theme_colours(qapp)).accent_fill == "#FFFFFF"

        def broken():
            raise OSError("no user32")

        monkeypatch.setattr(theme.native, "system_colours", broken)
        assert theme.high_contrast_palette(theme._contrast_theme_colours(qapp)).accent_fill == "#FFFFFF"
    finally:
        monkeypatch.undo()
        theme.apply_theme(qapp, dark=True)  # (this module's look; the platform palette was asked for)


@pytest.mark.parametrize("highlight", [AQUATIC["highlight"], WINDOWS_BLUE], ids=["themes-highlight", "accent-in-highlight"])
def test_in_high_contrast_every_state_is_marked_with_the_themes_colours(highlight):
    """HC-MENU-SELECTION: the chosen menu item, hover and press take the theme's selection pair, no tints.

    A tint of ours (9 % of the text colour) sat 1.3:1 from the window colour: the item Enter would
    choose could not be seen.
    """
    p = theme.high_contrast_palette(contrast_theme(highlight=highlight))
    sheet = theme.style_sheet(p)
    theirs = {p.bg, p.text, p.accent, p.accent_fill, p.on_fill, p.disabled}
    assert set(re.findall(r"#[0-9A-F]{6}", sheet.upper())) <= theirs  # nothing mixed in anywhere
    for pair in ((p.text, p.bg), (p.accent, p.bg), (p.on_fill, p.accent_fill), (p.fill_ring, p.accent_fill)):
        assert contrast(*pair) >= 4.5, pair
    assert f"QMenu::item:selected {{ background: {p.accent_fill}; color: {p.on_fill}; }}" in sheet
    lit = f"background: {p.accent_fill}; color: {p.on_fill}; border-color: {p.accent_fill}; }}"
    for rule in ("QPushButton:hover", "QPushButton:pressed", "#Card QPushButton:hover", "#Card QPushButton:pressed"):
        assert f"\n{rule} {{ {lit}" in sheet, rule
    assert f'QPushButton[kind="quiet"]:hover {{ background: {p.accent_fill}; color: {p.on_fill}; }}' in sheet
    # A filled button keeps its fill; an outline in its label's colour marks hover, press and focus.
    for kind in ("primary", "danger"):
        for state in ("hover", "pressed"):
            assert f'QPushButton[kind="{kind}"]:{state} {{ background: {p.accent_fill}; border-color: {p.on_fill}; }}' in sheet
        assert f'QPushButton[kind="{kind}"]:focus {{ border: 1px solid {p.on_fill}; }}' in sheet
    # The empty part of a progress bar: the window colour in a text-coloured frame, so the filled part shows.
    assert f"QProgressBar {{ background: {p.bg}; border: 1px solid {p.text};" in sheet
    assert f"QTabBar::tab:selected {{ background: {p.accent_fill}; color: {p.on_fill}; }}" in sheet  # settings' tabs


def logical_pixel(image: QImage, x: int, y: int) -> str:
    """The colour at a point given in the widget's own (logical) coordinates: a grab holds device
    pixels, 1.5 of them per unit at 150 % (TEST-1)."""
    ratio = image.devicePixelRatio()
    return image.pixelColor(round(x * ratio), round(y * ratio)).name().upper()


def test_the_chosen_settings_tab_shows_in_high_contrast(qapp, qtbot, monkeypatch):
    """Fusion marks the chosen tab by a shade (#2A2A2A beside #272727 on #202020): the theme's pair instead."""
    from PySide6.QtWidgets import QTabWidget

    tabs = QTabWidget()
    qtbot.addWidget(tabs)
    tabs.setDocumentMode(True)  # as the settings window
    for name in ("アカウント", "動作", "画面", "操作", "音声", "情報"):
        tabs.addTab(QLabel(name), name)
    tabs.setCurrentIndex(1)
    tabs.show()
    qtbot.waitExposed(tabs)
    bar = tabs.tabBar()
    ordinary = [bar.tabRect(i) for i in range(bar.count())]

    def middle(index: int) -> str:
        place = bar.tabRect(index)
        return logical_pixel(bar.grab().toImage(), place.left() + 3, place.top() + 3)

    monkeypatch.setattr(theme, "_forced", None)
    monkeypatch.setattr(theme, "_system_wants_high_contrast", lambda: True)
    monkeypatch.setattr(theme, "_contrast_theme_colours", lambda app: contrast_theme())
    try:
        theme._on_scheme_changed()
        settle()
        assert middle(1) == AQUATIC["highlight"] and middle(0) != AQUATIC["highlight"]
        assert [bar.tabRect(i) for i in range(bar.count())] == ordinary  # the same sizes as Fusion's own tabs
    finally:
        monkeypatch.undo()
        theme.apply_theme(qapp, dark=True)  # (this module's look)


def test_the_ordinary_themes_keep_their_states():
    """The high-contrast fragments add nothing to the light and dark themes."""
    for p in (theme.LIGHT, theme.DARK):
        sheet = theme.style_sheet(p)
        assert f"QMenu::item:selected {{ background: {theme.mix(p.bg, p.text, 0.09)}; color: {p.text}; }}" in sheet
        assert f"\nQPushButton:hover {{ background: {theme.mix(p.surface, p.text, 0.08)}; }}" in sheet
        assert f"\n#Card QPushButton:hover {{ background: {theme.mix(p.bg, p.text, 0.09)}; }}" in sheet
        assert f'QPushButton[kind="danger"]:hover {{ background: {theme.mix(p.danger_fill, "#FFFFFF", 0.12)}; }}' in sheet
        assert f'QPushButton[kind="primary"]:focus {{ border: 1px solid {p.text}; }}' in sheet
        assert f"QProgressBar {{ background: {p.border}; border: none;" in sheet
        assert "QTabBar" not in sheet  # Fusion's own tabs
        assert (p.on_hover, p.fill_ring, p.track) == (p.text, p.text, p.border)


def _hover(widget: QWidget) -> None:
    """Put a widget under the pointer, as Qt sees it (the real pointer stays where it is)."""
    widget.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    centre = QPointF(widget.width() / 2, widget.height() / 2)
    QApplication.sendEvent(widget, QEnterEvent(centre, widget.mapToGlobal(centre), widget.mapToGlobal(centre)))
    QApplication.sendEvent(widget, QMouseEvent(
        QEvent.Type.MouseMove, centre, widget.mapToGlobal(centre), Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    ))
    settle()


@pytest.mark.parametrize("highlight", [AQUATIC["highlight"], WINDOWS_BLUE], ids=["themes-highlight", "accent-in-highlight"])
def test_the_high_contrast_states_reach_the_widgets(qapp, qtbot, monkeypatch, highlight):
    """HC-MENU-SELECTION, as painted: the chosen menu item, a hovered button and card button, a pressed Stop."""
    from PySide6.QtWidgets import QFrame, QVBoxLayout

    from hayate.ui.widgets import IconButton, button

    monkeypatch.setattr(theme, "_forced", None)
    monkeypatch.setattr(theme, "_system_wants_high_contrast", lambda: True)
    monkeypatch.setattr(theme, "_contrast_theme_colours", lambda app: contrast_theme(highlight=highlight))
    try:
        theme._on_scheme_changed()
        p = theme.palette()
        assert p.high_contrast and p.accent_fill == (highlight if highlight == AQUATIC["highlight"] else "#FFFFFF")
        menu = QMenu()
        menu.addAction("いまの依頼を停止")
        chosen = menu.addAction("設定")
        menu.adjustSize()
        menu.setActiveAction(chosen)  # moved there with the arrow keys
        place = menu.actionGeometry(chosen)
        assert logical_pixel(menu.grab().toImage(), place.left() + 4, place.center().y()) == p.accent_fill
        menu.deleteLater()

        host = QWidget()
        qtbot.addWidget(host)
        layout = QVBoxLayout(host)
        secondary, stop = button("設定を開く"), button(S.STOP, "danger")
        card = QFrame()
        card.setObjectName("Card")
        in_card = button("拒否")
        QVBoxLayout(card).addWidget(in_card)
        flat = IconButton("settings", "設定")
        filled = IconButton("send", "送信", fill="accent")
        for widget in (secondary, stop, card, flat, filled):
            layout.addWidget(widget)
        host.show()
        qtbot.waitExposed(host)

        def inside(widget: QWidget) -> str:
            image = widget.grab().toImage()
            return image.pixelColor(6, image.height() // 2).name().upper()

        for widget in (secondary, in_card):
            _hover(widget)
            assert inside(widget) == p.accent_fill, widget.text()
        stop.setDown(True)  # pressed: the theme's fill stays, its outline is the label's colour
        settle()
        image = stop.grab().toImage()
        assert (inside(stop), image.pixelColor(image.width() // 2, 0).name().upper()) == (p.accent_fill, p.on_fill)
        # The panel's own icon buttons, painted by hand.
        flat.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        filled.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        assert [c.name().upper() for c in flat._colors()] == [p.accent_fill, p.on_fill]
        assert [c.name().upper() for c in filled._colors()] == [p.accent_fill, p.on_fill] and filled._outlined()
        filled.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
        assert not filled._outlined()
    finally:
        monkeypatch.undo()
        theme.apply_theme(qapp, dark=True)  # (this module's look)


def test_the_icon_buttons_keep_their_tints_in_the_ordinary_themes(qtbot):
    from hayate.ui.widgets import IconButton

    p = theme.palette()
    flat, filled = IconButton("settings", "設定"), IconButton("send", "送信", fill="accent")
    for widget in (flat, filled):
        qtbot.addWidget(widget)
        widget.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    assert [c.name().upper() for c in flat._colors()] == [theme.mix(p.bg, p.text, 0.09), p.text]
    assert [c.name().upper() for c in filled._colors()] == [theme.mix(p.accent_fill, "#FFFFFF", 0.12), p.on_fill]
    assert not filled._outlined()


def test_the_app_follows_a_high_contrast_theme_while_it_is_on(qapp, monkeypatch):
    """wi-15: switched on in Windows, the panel takes the theme's colours; switched off, ours again."""
    monkeypatch.setattr(theme, "_forced", None)
    monkeypatch.setattr(theme, "_system_is_dark", lambda: False)
    on = [True]
    monkeypatch.setattr(theme, "_system_wants_high_contrast", lambda: on[0])
    monkeypatch.setattr(qapp, "palette", lambda *args: contrast_theme(highlight=WINDOWS_BLUE))  # what Qt 6.12 holds
    monkeypatch.setattr(theme.native, "system_colours", lambda: dict(AQUATIC))  # what Windows says
    bar = panel_module._Bar()
    bar.ensurePolished()  # as in a panel that has been shown
    try:
        assert bar._stop_icon_colour == theme.DARK.on_fill  # white on our red
        theme._on_scheme_changed()  # what Qt's contrastPreferenceChanged runs
        assert theme.palette().high_contrast and theme.palette().bg == "#202020"
        assert "#8EE3F0" in qapp.styleSheet() and WINDOWS_BLUE not in qapp.styleSheet()
        assert bar._stop_icon_colour == "#263B50"  # the theme's text on its highlight, as the label
        on[0] = False
        theme._on_scheme_changed()
        assert theme.palette() is theme.LIGHT and bar._stop_icon_colour == theme.LIGHT.on_fill
    finally:
        bar.deleteLater()
        monkeypatch.undo()
        theme.apply_theme(qapp, dark=True)  # (this module's look)


def test_the_contrast_preference_can_be_asked_again_and_again(qapp, monkeypatch):
    """PySide6 marks the hints deleted with the style hints they came from: they are held for it."""
    monkeypatch.setattr(theme, "_style_hints", [])
    for _ in range(3):
        hints = theme._accessibility_hints()
        if hints is None:
            pytest.skip("Qt before 6.10 has no accessibility hints")
        assert hints.contrastPreference() in tuple(Qt.ContrastPreference)  # not "already deleted"
        del hints
        assert theme._system_wants_high_contrast() is False  # (no high-contrast theme here)


def test_the_contrast_preference_is_asked_of_qt(monkeypatch):
    class Hints:
        preference = Qt.ContrastPreference.HighContrast

        def contrastPreference(self):  # noqa: N802 (Qt name)
            return self.preference

    hints = Hints()
    monkeypatch.setattr(theme, "_accessibility_hints", lambda: hints)
    assert theme._system_wants_high_contrast() is True
    hints.preference = Qt.ContrastPreference.NoPreference
    assert theme._system_wants_high_contrast() is False
    monkeypatch.setattr(theme, "_accessibility_hints", lambda: None)  # Qt before 6.10
    assert theme._system_wants_high_contrast() is False


# ================================================================================== icons
def test_icons_are_painted_for_every_name_and_scale(qapp):
    from PySide6.QtGui import QColor

    from hayate.ui import icons

    for name in ("send", "stop", "mic", "new", "settings", "collapse", "expand", "close", "check", "cross", "warning"):
        assert name in icons.NAMES
    for kind in ("click", "type", "key", "scroll", "drag", "wait", "open", "focus", "screenshot", "zoom", "clipboard"):
        assert icons.step_icon(kind) == kind
    assert icons.step_icon("something_new") in icons.NAMES  # unknown step kinds still get an icon
    for name in icons.NAMES:
        for scale in (1.0, 1.25, 1.5, 2.0):
            pixmap = icons.pixmap(name, QColor("#FFFFFF"), 16, scale)
            assert pixmap.width() == round(16 * scale)
            image = pixmap.toImage()
            inked = sum(image.pixelColor(x, y).alpha() > 0 for x in range(image.width()) for y in range(image.height()))
            assert inked > 0, name
    assert not icons.icon("send").isNull()
    app_icon = icons.app_icon()
    assert not app_icon.isNull()
    assert {16, 32, 48, 256} <= {size.width() for size in app_icon.availableSizes()}


# ======================================================================= settings window
class _SettingsHost:
    """What the settings window asks of the app (see ``SettingsHost``)."""

    def __init__(self, store: SettingsStore) -> None:
        self.store = store
        self.hotkey_requests: list[tuple[str, str]] = []
        self.voice: FakeVoice | None = None

    def apply_settings(self, **changes) -> None:
        self.store.update(**changes)

    def set_hotkey(self, field: str, combo: str) -> bool:
        self.hotkey_requests.append((field, combo))
        self.store.update(**{field: combo})
        return True

    def hotkeys_supported(self) -> bool:
        return True

    def border_available(self) -> bool:
        return True

    def open_login(self) -> None: ...

    def recheck_login(self) -> None: ...

    def current_voice(self):
        return self.voice

    def run_selftest(self) -> None: ...

    def open_log(self) -> None: ...


class _DeviceVoice(FakeVoice):
    def devices(self) -> list[tuple[str, str]]:
        return []


@pytest.fixture
def settings_window(qtbot, tmp_path, monkeypatch):
    """Factory for the settings window, with the voice packages and the model installed."""
    from hayate.ui import settings_dialog

    monkeypatch.setattr(settings_dialog, "missing_voice_packages", lambda: [])
    monkeypatch.setattr(settings_dialog, "_model_installed", lambda: True)
    store = SettingsStore(tmp_path / "settings.json")
    host = _SettingsHost(store)

    def build():
        window = settings_dialog.SettingsDialog(store, host)
        qtbot.addWidget(window)
        return window

    return build, host, store


def focus_change(widget: QWidget, gets_focus: bool) -> None:
    """The keyboard moves into or out of the widget (as when the user clicks or tabs)."""
    kind = QEvent.Type.FocusIn if gets_focus else QEvent.Type.FocusOut
    QApplication.sendEvent(widget, QFocusEvent(kind, Qt.FocusReason.MouseFocusReason))


def test_a_hot_key_is_set_by_pressing_it(settings_window, qtbot):
    from hayate.ui import shell_strings as T

    build, host, store = settings_window
    store.update(hotkey_talk="ctrl+alt+v")  # an extra talk key ...
    host.voice = _DeviceVoice("ready")  # ... and with voice input on, that one is in use too
    window = build()
    edit, note = window.hotkey_edits["hotkey_summon"], window.hotkey_notes["hotkey_summon"]
    focus_change(edit, True)
    assert edit.text() == "" and edit.placeholderText() == "キーを押してください"
    # The key in use reaches the app, not the field: the field says so.
    assert note.text() == (
        "いまのキー（Ctrl+Alt+Space）は使用中のため、ここでは押せません。変えるときは、Ctrl と Alt を押しながら新しいキーを押してください。"
    )
    qtbot.keyClick(edit, Qt.Key.Key_K, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
    assert host.hotkey_requests == [("hotkey_summon", "ctrl+alt+k")]
    assert edit.text() == "Ctrl+Alt+K" and note.text() == T.HOTKEY_OK and store.get().hotkey_summon == "ctrl+alt+k"
    qtbot.keyClick(edit, Qt.Key.Key_A)  # a key alone is typing (the fallback), not a hot key ...
    assert host.hotkey_requests == [("hotkey_summon", "ctrl+alt+k")]
    assert edit.text() == "a"  # ... and it replaces the key shown instead of being added to it

    talk, talk_note = window.hotkey_edits["hotkey_talk"], window.hotkey_notes["hotkey_talk"]
    focus_change(edit, False)
    focus_change(talk, True)
    assert talk_note.text() == (
        "いまのキー（Ctrl+Alt+V）は使用中のため、ここでは押せません。変えるときは、Ctrl と Alt を押しながら新しいキーを押してください。"
    )
    qtbot.keyClicks(talk, "ctrl+shift+t")  # typing the name, then Enter
    qtbot.keyClick(talk, Qt.Key.Key_Return)
    assert host.hotkey_requests[-1] == ("hotkey_talk", "ctrl+shift+t") and talk.text() == "Ctrl+Shift+T"
    qtbot.keyClicks(talk, "ctrl+alt+j")  # typed again right away: it replaces the name shown
    qtbot.keyClick(talk, Qt.Key.Key_Return)
    assert host.hotkey_requests[-1] == ("hotkey_talk", "ctrl+alt+j") and talk.text() == "Ctrl+Alt+J"


CTRL, ALT, SHIFT = Qt.KeyboardModifier.ControlModifier, Qt.KeyboardModifier.AltModifier, Qt.KeyboardModifier.ShiftModifier


@pytest.mark.parametrize(
    "key, modifiers, refused, shown",
    [
        (Qt.Key.Key_Backspace, CTRL, "", ""),  # deletes, as in any text field
        (Qt.Key.Key_Return, CTRL, "", "Ctrl+Alt+Space"),  # Enter: nothing was pressed yet, so the key stays
        (Qt.Key.Key_Left, CTRL | SHIFT, "", ""),  # selects, as in any text field
        (Qt.Key.Key_Home, CTRL, "Ctrl+Home", ""),
        (Qt.Key.Key_W, CTRL, "Ctrl+W", ""),
        (Qt.Key.Key_F12, CTRL, "Ctrl+F12", ""),
        (Qt.Key.Key_Space, ALT, "Alt+Space", ""),
        (Qt.Key.Key_W, ALT, "Alt+W", ""),  # (and no "w" is typed)
        (Qt.Key.Key_T, CTRL | SHIFT, "Ctrl+Shift+T", ""),
    ],
    ids=[
        "ctrl+backspace", "ctrl+enter", "ctrl+shift+left", "ctrl+home", "ctrl+w", "ctrl+f12", "alt+space", "alt+w",
        "ctrl+shift+t",
    ],
)
def test_an_everyday_shortcut_pressed_in_the_hot_key_field_never_becomes_the_hot_key(
    settings_window, qtbot, key, modifiers, refused, shown,
):
    build, host, store = settings_window
    window = build()
    edit, note = window.hotkey_edits["hotkey_summon"], window.hotkey_notes["hotkey_summon"]
    focus_change(edit, True)
    qtbot.keyClick(edit, key, modifiers)  # pressed out of habit (Ctrl alone or Alt alone)
    assert host.hotkey_requests == [] and store.get().hotkey_summon == "ctrl+alt+space"
    assert edit.text() == shown
    if refused:  # a combination the field has no use for: it says what works instead
        assert note.text() == S.HOTKEY_CAPTURE_COMMON.format(keys=refused) and note.property("tone") == "warn"
    else:
        assert note.property("tone") != "warn"
    qtbot.keyClick(edit, Qt.Key.Key_K, CTRL | ALT)  # Ctrl and Alt together: that is taken
    assert host.hotkey_requests == [("hotkey_summon", "ctrl+alt+k")] and store.get().hotkey_summon == "ctrl+alt+k"
    focus_change(edit, False)
    assert note.property("tone") == "ok"  # (the result stays; a note about a refused key would not)


def test_a_refused_key_is_taken_by_the_field_and_does_not_reach_the_window(qtbot):
    from PySide6.QtGui import QKeyEvent

    from hayate.ui.settings_dialog import HotkeyField

    field = HotkeyField("Ctrl+Alt+Space")
    qtbot.addWidget(field)
    refused = []
    field.refused.connect(refused.append)
    for key, modifiers, text, taken, said in (
        (Qt.Key.Key_Space, ALT, " ", True, "alt+space"),  # (else Windows opens the window menu)
        (Qt.Key.Key_W, CTRL, "", True, "ctrl+w"),
        (Qt.Key.Key_Backspace, CTRL, "", True, None),  # an editing key: the field uses it
        (Qt.Key.Key_Return, CTRL, "", False, None),  # Enter goes on, as from any text field
    ):
        refused.clear()
        event = QKeyEvent(QEvent.Type.KeyPress, key, modifiers, text)
        QApplication.sendEvent(field, event)
        assert event.isAccepted() == taken and refused == ([said] if said else [])


def test_a_refused_key_note_goes_when_the_field_is_left(settings_window, qtbot):
    from hayate.ui import shell_strings as T

    build, host, _store = settings_window
    window = build()
    edit, note = window.hotkey_edits["hotkey_summon"], window.hotkey_notes["hotkey_summon"]
    focus_change(edit, True)
    qtbot.keyClick(edit, Qt.Key.Key_W, CTRL)
    assert note.property("tone") == "warn"
    focus_change(edit, False)
    assert note.text() == T.HOTKEY_SUMMON_NOTE and note.property("tone") != "warn" and edit.text() == "Ctrl+Alt+Space"


def test_enter_before_any_key_keeps_the_key_without_a_warning(settings_window, qtbot):
    build, host, store = settings_window
    window = build()
    edit, note = window.hotkey_edits["hotkey_summon"], window.hotkey_notes["hotkey_summon"]
    focus_change(edit, True)
    shown = note.text()
    qtbot.keyClick(edit, Qt.Key.Key_Return)  # nothing was pressed or typed yet
    assert note.text() == shown and note.property("tone") != "warn"
    assert edit.text() == "Ctrl+Alt+Space" and edit.selectedText() == "Ctrl+Alt+Space"  # the next key replaces it
    assert host.hotkey_requests == [] and store.get().hotkey_summon == "ctrl+alt+space"


def test_leaving_the_hot_key_field_without_a_key_keeps_the_key(settings_window, qtbot):
    from hayate.ui import shell_strings as T

    build, host, store = settings_window
    store.update(hotkey_talk="ctrl+alt+v")
    window = build()  # no voice input: the talk key is not registered
    talk, note = window.hotkey_edits["hotkey_talk"], window.hotkey_notes["hotkey_talk"]
    focus_change(talk, True)
    assert talk.text() == "" and note.text() == S.HOTKEY_CAPTURE_NOTE  # it can be pressed: say how
    focus_change(talk, False)
    assert talk.text() == "Ctrl+Alt+V" and note.text() == T.HOTKEY_TALK_NOTE  # unchanged
    assert host.hotkey_requests == []


def test_leaving_the_empty_talk_key_field_without_a_key_keeps_none(settings_window, qtbot):
    from hayate.ui import shell_strings as T

    build, host, store = settings_window
    host.voice = _DeviceVoice("ready")
    window = build()  # no extra talk key (the default)
    talk, note = window.hotkey_edits["hotkey_talk"], window.hotkey_notes["hotkey_talk"]
    assert talk.text() == "" and talk.placeholderText() == T.HOTKEY_NONE
    focus_change(talk, True)
    assert talk.placeholderText() == S.HOTKEY_CAPTURE and note.text() == S.HOTKEY_CAPTURE_NOTE
    qtbot.keyClick(talk, Qt.Key.Key_Return)  # Enter before any key: nothing is tried
    assert host.hotkey_requests == [] and note.property("tone") != "warn"
    focus_change(talk, False)
    assert talk.text() == "" and talk.placeholderText() == T.HOTKEY_NONE and note.text() == T.HOTKEY_TALK_NOTE
    qtbot.keyClick(talk, Qt.Key.Key_T, CTRL | ALT)  # pressed: it becomes the extra talk key
    assert host.hotkey_requests == [("hotkey_talk", "ctrl+alt+t")] and store.get().hotkey_talk == "ctrl+alt+t"


def test_a_host_that_knows_which_hot_keys_it_holds_is_asked(settings_window):
    build, host, store = settings_window
    store.update(hotkey_talk="ctrl+alt+v")
    host.hotkey_registered = lambda field: field == "hotkey_talk"
    window = build()
    window._capture_started("hotkey_summon")
    assert window.hotkey_notes["hotkey_summon"].text() == S.HOTKEY_CAPTURE_NOTE
    window._capture_started("hotkey_talk")
    assert "Ctrl+Alt+V" in window.hotkey_notes["hotkey_talk"].text()


def test_the_settings_name_the_model_like_the_panel(settings_window):
    build, _host, _store = settings_window
    window = build()
    window.handle_event(SessionReady("example-sonnet-model", True, "2.1.350", "Claude Max"))
    window.handle_event(PhaseChanged(Phase.IDLE))
    assert window.account_details.text() == "モデル: Sonnet・Claude Code 2.1.350"
    window.handle_event(SessionReady("example-opus-model", True, "", "Claude Max"))
    assert window.account_details.text() == "モデル: Opus"


def test_the_voice_tab_says_plainly_when_installed_voice_input_cannot_be_loaded(settings_window):
    from hayate.ui import shell_strings as T

    build, host, store = settings_window
    window = build()  # installed and switched on, but the app has no voice input: it would not load
    assert window.voice_enabled.isChecked()
    assert not window.voice_problem.isHidden() and window.voice_problem.text() == S.VOICE_CANNOT_LOAD
    assert window.voice_state.text() == S.VOICE_NOT_LOADED  # not "オフ" next to a ticked box
    assert window.voice_problem.property("tone") == "warn"

    host.voice_problem = lambda: "音声入力の部品を読み込めませんでした。"  # the app's own words, if it has them
    window.refresh_voice()
    assert window.voice_problem.text() == "音声入力の部品を読み込めませんでした。"

    store.update(voice_enabled=False)  # switched off: nothing to explain
    window.refresh_voice()
    assert window.voice_problem.isHidden() and window.voice_state.text() == T.VOICE_OFF_NOTE

    store.update(voice_enabled=True)
    host.voice = _DeviceVoice("ready")  # it loads
    window.refresh_voice()
    assert window.voice_problem.isHidden() and window.voice_state.text() != S.VOICE_NOT_LOADED


def test_the_bar_is_a_capsule_and_the_full_view_has_round_corners(make):
    """The opaque window is cut to its shape: the corners are outside it, the middle of each edge inside."""
    panel, _actions, _store = make()
    idle(panel)
    settle()
    for view in ("full", "bar"):
        if view == "bar":
            start(panel)
            settle()
        assert panel._view == view
        width, height, shape = panel.width(), panel.height(), panel.mask()
        for corner in (QPoint(0, 0), QPoint(width - 1, 0), QPoint(0, height - 1), QPoint(width - 1, height - 1)):
            assert not shape.contains(corner), (view, corner)
        for inside_point in (QPoint(width // 2, 1), QPoint(width // 2, height - 2), QPoint(2, height // 2), QPoint(width - 3, height // 2)):
            assert shape.contains(inside_point), (view, inside_point)
    assert not panel.mask().contains(QPoint(3, 3))  # the bar's ends are half circles
