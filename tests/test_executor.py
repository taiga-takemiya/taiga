import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from hayate import strings as S
from hayate.agent.executor import NOT_EXECUTED, NOT_EXECUTED_LOOK, ActionExecutor, DesktopWorker, Timing
from hayate.agent.observe import ScreenObserver
from hayate.desktop.base import ElementInfo, Rect
from hayate.desktop.fake import FakeBackend
from hayate.desktop.keys import parse_combo
from hayate.events import EventLog, PointerFeedback, StepFinished, StepStarted
from hayate.safety.guard import RunGuard
from hayate.safety.policy import FOR_MODEL_INPUT_TOO_LONG, FOR_MODEL_PROTECTED, PREVIEW_LIMIT, Policy


class Asker:
    """Stands in for the user answering confirmation prompts. ``hook(title, detail, source)``
    runs while the question is open (the screen may change meanwhile)."""

    def __init__(self, answer=True, hook=None):
        self.answer = answer
        self.hook = hook
        self.calls = []

    def __call__(self, title, detail, source):
        self.calls.append((title, detail, source))
        if self.hook is not None:
            self.hook(title, detail, source)
        return self.answer


def make(fb=None, *, blocked=None, answer=True, own_pid=4242, timing=None, every_step=False, watch=False, quality="max"):
    fb = fb or FakeBackend(1000, 800)
    policy = Policy(blocked or [])
    log = EventLog()
    guard = RunGuard(fb, interval=0.005, escape_grace=0.05)
    if watch:
        guard.start()
    asker = Asker(answer)
    observer = ScreenObserver(fb, policy, quality=quality, own_pid=own_pid)
    ex = ActionExecutor(
        fb, observer, policy, guard, log, confirm=asker, timing=timing or Timing.instant(),
        confirm_every_step=every_step,
    )
    guard.begin_task()
    ex.begin_task(1)
    ex.look()
    return fb, ex, log, asker, guard


def test_click_type_key_batch_runs_in_order_and_returns_a_screenshot():
    fb, ex, log, asker, guard = make()
    fb.add_window("メモ帳", Rect(0, 0, 900, 700), "notepad.exe")
    ex.look()
    result = ex.run([
        {"action": "left_click", "coordinate": [300, 200]},
        {"action": "type", "text": "こんにちは"},
        {"action": "key", "text": "ctrl+s"},
    ])
    assert not result.failed and result.stopped is None and result.executed == 3
    assert fb.clicks() == [(300, 200, "left")]
    assert fb.typed == ["こんにちは"]
    assert fb.events_of("key_down") == [("key_down", "ctrl"), ("key_down", "s")]
    assert fb.events_of("key_up") == [("key_up", "s"), ("key_up", "ctrl")]
    assert result.lines == ["1. left_click (300, 200) → OK", '2. type "こんにちは" → OK', "3. key ctrl+s → OK"]
    assert result.observation is not None and result.observation.jpeg[:2] == b"\xff\xd8"
    assert "Screenshot: 1000x800 px" in result.text
    assert len(log.of(StepStarted)) == 3 and all(s.ok for s in log.of(StepFinished))
    assert [p.kind for p in log.of(PointerFeedback)] == ["click"]
    assert not guard.armed and fb.held_keys == [] and fb.held_buttons == []
    assert asker.calls == []


def test_coordinates_are_scaled_from_the_image_to_the_screen():
    fb, ex, log, asker, guard = make(FakeBackend(1920, 1080), quality="auto")
    assert ex.last_observation.image_size == (1459, 821)
    ex.run([{"action": "left_click", "coordinate": [729, 410]}])
    (x, y, _), = fb.clicks()
    assert abs(x - 960) <= 1 and abs(y - 540) <= 1


def test_out_of_range_coordinate_fails_and_stops_the_batch():
    fb, ex, log, asker, guard = make()
    result = ex.run([
        {"action": "left_click", "coordinate": [1000, 200]},
        {"action": "type", "text": "x"},
    ])
    assert result.failed
    assert "FAILED" in result.lines[0] and "outside the screenshot" in result.lines[0]
    assert result.lines[1].endswith(NOT_EXECUTED)
    assert fb.clicks() == [] and fb.typed == []
    assert result.observation is not None


def test_malformed_batch_runs_nothing():
    fb, ex, log, asker, guard = make()
    result = ex.run([{"action": "left_click", "coordinate": [10, 10]}, {"action": "teleport"}])
    assert result.failed and result.executed == 0
    assert result.lines[0].startswith("Nothing was run:")
    assert fb.events == []


def test_first_call_without_having_seen_the_screen_only_looks():
    fb, ex, log, asker, guard = make()
    ex.forget_screen()
    result = ex.run([{"action": "left_click", "coordinate": [10, 10]}])
    assert result.failed and fb.clicks() == []
    assert result.observation is not None
    assert ex.run([{"action": "left_click", "coordinate": [10, 10]}]).executed == 1


def test_never_clicks_where_the_screen_changed_since_the_model_looked():
    fb, ex, log, asker, guard = make()
    fb.add_button(Rect(400, 300, 120, 40), "OK")
    ex.look()
    fb.fill(Rect(380, 280, 200, 100), (250, 250, 250))  # a dialog appeared over the button
    result = ex.run([{"action": "left_click", "coordinate": [450, 320]}, {"action": "type", "text": "x"}])
    assert result.failed and fb.clicks() == [] and fb.typed == []
    assert "NOT DONE" in result.lines[0] and "no longer looks like" in result.lines[0]
    assert result.lines[1].endswith(NOT_EXECUTED)
    # The model now has the new screenshot; choosing the same point again is allowed.
    again = ex.run([{"action": "left_click", "coordinate": [450, 320]}])
    assert not again.failed and fb.clicks() == [(450, 320, "left")]


def test_retry_allowance_is_only_for_the_same_spot_and_only_once():
    fb, ex, log, asker, guard = make()
    ex.look()
    fb.fill(Rect(380, 280, 200, 100), (10, 10, 10))
    assert ex.run([{"action": "left_click", "coordinate": [450, 320]}]).failed
    fb.fill(Rect(0, 0, 200, 200), (200, 0, 0))  # something else changes elsewhere
    other = ex.run([{"action": "left_click", "coordinate": [100, 100]}])
    assert other.failed and fb.clicks() == []


def test_second_click_in_a_batch_is_refused_if_the_first_changed_its_target():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(100, 100, 100, 40), "メニュー", lambda b: b.fill(Rect(100, 150, 200, 200), (255, 255, 255)))
    fb, ex, log, asker, guard = make(fb)
    result = ex.run([
        {"action": "left_click", "coordinate": [150, 120]},
        {"action": "left_click", "coordinate": [150, 200]},  # inside the menu that only now opened
    ])
    assert fb.clicks() == [(150, 120, "left")]
    assert "→ OK" in result.lines[0] and "NOT DONE" in result.lines[1]
    assert result.failed


def test_second_click_elsewhere_in_a_batch_is_fine():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(100, 100, 100, 40), "A", lambda b: b.fill(Rect(100, 150, 200, 200), (255, 255, 255)))
    fb, ex, log, asker, guard = make(fb)
    result = ex.run([
        {"action": "left_click", "coordinate": [150, 120]},
        {"action": "left_click", "coordinate": [800, 600]},
    ])
    assert not result.failed
    assert fb.clicks() == [(150, 120, "left"), (800, 600, "left")]


def test_risky_button_asks_the_user_and_respects_no():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(400, 300, 120, 40), "送信")
    fb, ex, log, asker, guard = make(fb, answer=False)
    result = ex.run([{"action": "left_click", "coordinate": [450, 320]}, {"action": "key", "text": "Return"}])
    assert fb.clicks() == [] and fb.events_of("key_down") == []
    assert len(asker.calls) == 1 and asker.calls[0][2] == "policy" and "送信" in asker.calls[0][0]
    assert "declined" in result.lines[0] and result.lines[1].endswith(NOT_EXECUTED)


def test_risky_button_runs_after_yes_and_step_shows_its_name():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(400, 300, 120, 40), "送信")
    fb, ex, log, asker, guard = make(fb, answer=True)
    result = ex.run([{"action": "left_click", "coordinate": [450, 320]}])
    assert fb.clicks() == [(450, 320, "left")] and not result.failed
    assert len(asker.calls) == 1
    assert any("送信" in s.detail for s in log.of(StepStarted))


def test_model_supplied_confirmation_covers_the_risky_click():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(400, 300, 120, 40), "送信")
    fb, ex, log, asker, guard = make(fb, answer=True)
    result = ex.run([{"action": "left_click", "coordinate": [450, 320]}], confirm="このメールを送信します")
    assert fb.clicks() == [(450, 320, "left")]
    assert len(asker.calls) == 1
    title, detail, source = asker.calls[0]
    assert title == "このメールを送信します" and source == "model" and "クリック" in detail


def test_declined_batch_confirmation_runs_nothing():
    fb, ex, log, asker, guard = make(answer=False)
    result = ex.run([{"action": "key", "text": "Return"}], confirm="注文を確定します")
    assert fb.events == [] and result.failed
    assert result.lines[0].startswith("Nothing was run: the user declined")
    assert result.observation is not None


def test_confirmation_is_not_asked_for_looking_only():
    fb, ex, log, asker, guard = make(every_step=True)
    ex.run([{"action": "screenshot"}, {"action": "zoom", "region": [0, 0, 200, 200]}], confirm="見るだけ")
    assert asker.calls == []


def test_every_step_mode_asks_for_each_batch_with_a_readable_plan():
    fb, ex, log, asker, guard = make(every_step=True)
    ex.run([{"action": "left_click", "coordinate": [10, 10]}, {"action": "type", "text": "abc"}])
    assert len(asker.calls) == 1
    title, detail, source = asker.calls[0]
    assert source == "every_step"
    assert detail.splitlines() == ["1. クリック", "2. 入力 「abc」"]


def test_protected_window_cannot_be_clicked_or_typed_into():
    fb = FakeBackend(1000, 800)
    fb.add_window("メモ帳", Rect(500, 0, 400, 400), "notepad.exe")
    vault = fb.add_window("1Password", Rect(0, 0, 400, 400), "1Password.exe")
    fb, ex, log, asker, guard = make(fb, blocked=["1Password"])
    result = ex.run([{"action": "left_click", "coordinate": [100, 100]}])
    assert fb.clicks() == [] and "blocked by the safety settings" in result.lines[0]
    assert fb.foreground_window().handle == vault.handle
    result = ex.run([{"action": "type", "text": "secret"}])
    assert fb.typed == [] and "blocked" in result.lines[0]
    assert asker.calls == []


def test_typing_is_chunked_and_final_newline_presses_enter():
    fb, ex, log, asker, guard = make()
    text = "あ" * 60
    ex.run([{"action": "type", "text": text + "\n"}])
    assert "".join(fb.typed) == text
    assert [len(t) for t in fb.typed] == [24, 24, 12]
    assert fb.events_of("key_down") == [("key_down", "enter")]


def test_multiline_text_is_pasted_and_the_users_clipboard_comes_back_when_the_request_ends():
    fb, ex, log, asker, guard = make()
    fb.set_clipboard_text("ユーザーのコピー内容")
    fb.events.clear()
    ex.run([{"action": "type", "text": "1行目\n2行目"}])
    assert fb.typed == []  # Enter is never pressed for inner line breaks
    assert fb.events_of("key_down") == [("key_down", "ctrl"), ("key_down", "v")]
    # A slow application reads the clipboard late: our text must still be there after the batch.
    assert fb.get_clipboard_text() == "1行目\n2行目"
    ex.end_task()
    assert fb.events_of("clipboard") == [("clipboard", "1行目\n2行目"), ("clipboard", "ユーザーのコピー内容")]
    assert fb.get_clipboard_text() == "ユーザーのコピー内容"
    ex.end_task()  # nothing left to do the second time
    assert len(fb.events_of("clipboard")) == 2


def test_pasted_text_stays_on_the_clipboard_long_enough_for_a_slow_application():
    fb, ex, log, asker, guard = make(timing=Timing(**{**vars(Timing.instant()), "paste_keep": 0.25}))
    fb.set_clipboard_text("前の内容")
    ex.run([{"action": "type", "text": "a\nb"}])
    started = time.monotonic()
    ex.end_task()
    assert fb.get_clipboard_text() == "前の内容"
    assert time.monotonic() - started >= 0.15  # it waited before taking our text away


def test_reading_or_pasting_the_clipboard_after_our_paste_uses_what_the_user_had():
    fb, ex, log, asker, guard = make()
    fb.set_clipboard_text("ユーザーのコピー内容")
    result = ex.run([{"action": "type", "text": "1行目\n2行目"}, {"action": "read_clipboard"}])
    assert "ユーザーのコピー内容" in result.lines[1] and "1行目" not in result.lines[1]

    ex.run([{"action": "type", "text": "3行目\n4行目"}])
    fb.events.clear()
    ex.run([{"action": "key", "text": "ctrl+v"}])
    assert fb.events[:3] == [("prepare_input",), ("clipboard", "ユーザーのコピー内容"), ("key_down", "ctrl")]


def test_a_copy_or_an_explicit_write_after_our_paste_is_left_alone():
    fb, ex, log, asker, guard = make()
    fb.set_clipboard_text("前の内容")
    ex.run([{"action": "type", "text": "a\nb"}])
    fb.set_clipboard_text("あとでコピーした内容")  # an application answered a later Ctrl+C
    ex.end_task()
    assert fb.get_clipboard_text() == "あとでコピーした内容"

    ex.run([{"action": "type", "text": "c\nd"}, {"action": "write_clipboard", "text": "モデルが置いた内容"}])
    ex.end_task()
    assert fb.get_clipboard_text() == "モデルが置いた内容"


def test_two_pastes_in_a_row_still_bring_back_the_original_clipboard():
    fb, ex, log, asker, guard = make()
    fb.set_clipboard_text("元の内容")
    ex.run([{"action": "type", "text": "a\nb"}, {"action": "type", "text": "c\nd"}])
    assert fb.get_clipboard_text() == "c\nd"
    ex.end_task()
    assert fb.get_clipboard_text() == "元の内容"


def test_an_empty_clipboard_is_not_invented_after_a_paste():
    fb, ex, log, asker, guard = make()
    ex.run([{"action": "type", "text": "a\nb"}])
    fb.events.clear()
    ex.end_task()
    assert fb.events_of("clipboard") == []


class SlowCopy(FakeBackend):
    """An application that takes a moment to answer Ctrl+C, like a busy real one."""

    def __init__(self, *args, delay=0.12, **kwargs):
        super().__init__(*args, **kwargs)
        self.delay = delay

    def key_down(self, key):
        super().key_down(key)
        if key == "c" and "ctrl" in self.held_keys:
            threading.Timer(self.delay, lambda: self.set_clipboard_text("選択していた文章")).start()


def test_reading_the_clipboard_right_after_a_copy_waits_for_the_application():
    timing = Timing(**{**vars(Timing.instant()), "clipboard_wait": 1.0, "clipboard_poll": 0.01})
    fb, ex, log, asker, guard = make(SlowCopy(1000, 800), timing=timing)
    fb.set_clipboard_text("古い内容")
    result = ex.run([{"action": "key", "text": "ctrl+c"}, {"action": "read_clipboard"}])
    assert "選択していた文章" in result.lines[1] and "古い内容" not in result.lines[1]


def test_reading_the_clipboard_does_not_wait_when_nothing_was_copied_in_the_batch():
    timing = Timing(**{**vars(Timing.instant()), "clipboard_wait": 5.0, "clipboard_poll": 0.01})
    fb, ex, log, asker, guard = make(timing=timing)
    fb.set_clipboard_text("内容")
    ex.run([{"action": "key", "text": "ctrl+c"}])  # an earlier batch: long done by now
    started = time.monotonic()
    result = ex.run([{"action": "read_clipboard"}])
    assert "内容" in result.lines[0] and time.monotonic() - started < 2.0


def test_the_keyboard_is_prepared_before_keys_and_handed_back_when_the_request_ends():
    fb, ex, log, asker, guard = make()
    ex.run([{"action": "type", "text": "abc"}, {"action": "key", "text": "enter"}, {"action": "left_click", "coordinate": [10, 10]}])
    names = [e[0] for e in fb.events]
    assert names.index("prepare_input") < names.index("type")
    assert names.count("prepare_input") == 2 and "restore_input" not in names
    ex.run([{"action": "key", "text": "shift"}])
    fb.held_keys.append("ctrl")  # something went wrong half way through a press
    ex._held_keys.append("ctrl")
    ex.end_task()
    assert fb.events[-1] == ("restore_input",) and fb.held_keys == []


def test_typing_in_a_terminal_asks_first():
    fb = FakeBackend(1000, 800)
    fb.add_window("Windows PowerShell", Rect(0, 0, 800, 600), "powershell.exe")
    fb, ex, log, asker, guard = make(fb, answer=False)
    result = ex.run([{"action": "type", "text": "Remove-Item -Recurse .\n"}])
    assert fb.typed == [] and fb.events_of("key_down") == []
    assert asker.calls[0][2] == "policy" and "Remove-Item" in asker.calls[0][1]
    assert "declined" in result.lines[0]


def test_key_rules_are_enforced():
    fb, ex, log, asker, guard = make(answer=False)
    assert "blocked" in ex.run([{"action": "key", "text": "super+l"}]).lines[0]
    assert "declined" in ex.run([{"action": "key", "text": "shift+Delete"}]).lines[0]
    assert fb.events_of("key_down") == []
    ex.run([{"action": "key", "text": "Down", "repeat": 3}])
    assert fb.events_of("key_down") == [("key_down", "down")] * 3


def test_scroll_moves_then_sends_notches_with_modifiers():
    fb, ex, log, asker, guard = make()
    ex.run([{"action": "scroll", "coordinate": [500, 400], "scroll_direction": "down", "scroll_amount": 4, "text": "ctrl"}])
    assert fb.events_of("scroll") == [("scroll", 0, 1, 500, 400)] * 4
    assert fb.events[0] == ("move", 500, 400)
    assert fb.events_of("key_down") == [("key_down", "ctrl")] and fb.held_keys == []
    fb.events.clear()
    ex.run([{"action": "scroll", "scroll_direction": "left", "scroll_amount": 2}])
    assert fb.events_of("scroll") == [("scroll", -1, 0, 500, 400)] * 2


def test_drag_presses_moves_and_releases():
    fb, ex, log, asker, guard = make()
    ex.run([{"action": "left_click_drag", "start_coordinate": [100, 100], "coordinate": [420, 260]}])
    kinds = [e[0] for e in fb.events]
    assert kinds[0] == "move" and kinds[1] == "down" and kinds[-1] == "up"
    assert fb.events[1] == ("down", "left", 100, 100)
    assert fb.events[-1] == ("up", "left", 420, 260)
    assert kinds.count("move") >= 10
    assert fb.held_buttons == []


def test_double_and_right_click():
    fb, ex, log, asker, guard = make()
    ex.run([{"action": "double_click", "coordinate": [50, 60]}, {"action": "right_click", "coordinate": [70, 80]}])
    assert fb.clicks() == [(50, 60, "left"), (50, 60, "left"), (70, 80, "right")]


def test_click_without_coordinate_uses_the_pointer():
    fb, ex, log, asker, guard = make()
    fb.user_moves_mouse(333, 444)
    ex.run([{"action": "left_click"}])
    assert fb.clicks() == [(333, 444, "left")]


def test_cursor_position_reports_image_coordinates():
    fb, ex, log, asker, guard = make(FakeBackend(2000, 1600), quality="saver")
    fb.user_moves_mouse(1000, 800)
    result = ex.run([{"action": "cursor_position"}])
    w, h = ex.last_observation.image_size
    assert f"X={w // 2},Y={h // 2}" in result.lines[0]


def test_a_held_button_is_released_when_the_batch_stops_before_its_release():
    # The parser refuses a press without its release in the same call; the executor's safety
    # net still lets go of a button when the batch stops before its own left_mouse_up.
    fb, ex, log, asker, guard = make()
    result = ex.run([
        {"action": "mouse_move", "coordinate": [100, 100]}, {"action": "left_mouse_down"},
        {"action": "mouse_move", "coordinate": [5000, 100]},  # outside the screenshot: the batch stops here
        {"action": "left_mouse_up"},
    ])
    assert fb.events_of("down"), "the press must have happened, or the test proves nothing"
    assert result.failed and "outside the screenshot" in result.lines[2]
    assert fb.events_of("up") and fb.held_buttons == []


def test_zoom_adds_an_image_and_checks_bounds():
    fb, ex, log, asker, guard = make()
    result = ex.run([{"action": "zoom", "region": [100, 100, 500, 400]}])
    assert len(result.extra_images) == 1 and result.extra_images[0][0][:2] == b"\xff\xd8"
    assert "Image 1: enlarged view" in result.text and "Image 2 is the screen now." in result.text
    bad = ex.run([{"action": "zoom", "region": [100, 100, 5000, 400]}])
    assert bad.failed and "outside the screenshot" in bad.lines[0]


def test_open_waits_for_the_new_window():
    fb = FakeBackend(1000, 800)
    fb.open_handler = lambda b, target: b.add_window("電卓", Rect(100, 100, 300, 400), "calc.exe")
    fb, ex, log, asker, guard = make(fb)
    result = ex.run([{"action": "open", "text": "calc"}, {"action": "type", "text": "1+1"}])
    assert fb.opened == ["calc"] and fb.typed == ["1+1"]
    assert '"電卓" is now the active window' in result.lines[0]
    assert '"電卓" (calc.exe)' in result.text


def test_open_without_a_new_window_stops_the_batch_for_a_look():
    fb, ex, log, asker, guard = make()
    result = ex.run([{"action": "open", "text": "something"}, {"action": "type", "text": "blind"}])
    assert fb.opened == ["something"] and fb.typed == []
    # nothing failed: the rest waits for a look at the new screenshot (C9's wording)
    assert "no new window has appeared yet" in result.lines[0] and result.lines[1].endswith(NOT_EXECUTED_LOOK)
    assert not result.failed


def test_open_failure_and_program_confirmation(tmp_path):
    fb, ex, log, asker, guard = make(answer=False)
    assert "FAILED" in ex.run([{"action": "open", "text": "missing-app"}]).lines[0]
    # A program that exists asks (a path where nothing exists is allowed since part 1's V3-02: nothing
    # can run there, and the backend refuses it).
    setup = tmp_path / "setup.exe"
    setup.write_bytes(b"MZ")
    result = ex.run([{"action": "open", "text": str(setup)}])
    assert "declined" in result.lines[0] and fb.opened == ["missing-app"]
    assert len(asker.calls) == 1 and asker.calls[0][2] == "policy" and asker.calls[0][0] == S.CONFIRM_OPEN_PROGRAM


def test_focus_window_by_title_and_failure():
    fb = FakeBackend(1000, 800)
    a = fb.add_window("請求書.xlsx - Excel", Rect(0, 0, 500, 500), "excel.exe")
    fb.add_window("メモ帳", Rect(100, 100, 300, 300), "notepad.exe")
    fb, ex, log, asker, guard = make(fb)
    result = ex.run([{"action": "focus_window", "text": "excel"}])
    assert fb.foreground_window().handle == a.handle and "is in front" in result.lines[0]
    assert "no open window matches" in ex.run([{"action": "focus_window", "text": "Photoshop"}]).lines[0]


def test_clipboard_actions():
    fb, ex, log, asker, guard = make()
    ex.run([{"action": "write_clipboard", "text": "メモ"}])
    assert fb.get_clipboard_text() == "メモ"
    result = ex.run([{"action": "read_clipboard"}])
    assert "メモ" in result.lines[0] and "untrusted" in result.lines[0]


class PanelStandIn:
    """The panel as the executor sees it: a rectangle that may or may not get out of the way."""

    def __init__(self, rect, moves=True):
        self.rect, self.moves, self.asked = rect, moves, []

    def own_rects(self):
        return [self.rect]

    def clear_points(self, points):
        self.asked.append(points)
        if self.moves and any(self.rect.contains(x, y) for x, y in points):
            self.rect = Rect(0, 700, self.rect.width, self.rect.height)

    def before_capture(self):
        return None


def make_with_panel(panel, *, exclusion):
    fb = FakeBackend(1000, 800)
    fb.supports_capture_exclusion = exclusion
    policy = Policy([])
    log = EventLog()
    guard = RunGuard(fb, interval=0.005, escape_grace=0.05)
    observer = ScreenObserver(fb, policy, quality="max", own_pid=4242, own_rects=panel.own_rects)
    ex = ActionExecutor(fb, observer, policy, guard, log, confirm=Asker(), bridge=panel, timing=Timing.instant())
    guard.begin_task()
    ex.begin_task(1)
    ex.look()
    return fb, ex


def test_the_panel_steps_aside_for_a_click_the_model_could_not_know_it_covers():
    panel = PanelStandIn(Rect(600, 500, 380, 200))
    fb, ex = make_with_panel(panel, exclusion=True)
    result = ex.run([{"action": "left_click", "coordinate": [700, 600]}])
    assert not result.failed and fb.clicks() == [(700, 600, "left")]
    assert panel.asked == [[(700, 600)]] and not panel.rect.contains(700, 600)


def test_nothing_is_pressed_on_the_panel_when_it_cannot_step_aside():
    panel = PanelStandIn(Rect(600, 500, 380, 200), moves=False)
    fb, ex = make_with_panel(panel, exclusion=True)
    result = ex.run([{"action": "left_click", "coordinate": [700, 600]}, {"action": "type", "text": "x"}])
    assert result.failed and fb.clicks() == [] and fb.typed == []
    assert "could not move aside" in result.lines[0] and NOT_EXECUTED in result.lines[1]

    result = ex.run([{"action": "left_click_drag", "start_coordinate": [100, 100], "coordinate": [700, 600]}])
    assert result.failed and fb.events_of("mouse_down") == [] and "could not move aside" in result.lines[0]

    result = ex.run([{"action": "scroll", "coordinate": [700, 600], "scroll_direction": "down", "scroll_amount": 3}])
    assert result.failed and fb.events_of("scroll") == []

    result = ex.run([{"action": "left_click", "coordinate": [100, 100]}])  # anywhere else still works
    assert not result.failed and fb.clicks() == [(100, 100, "left")]


def test_without_capture_exclusion_the_panel_area_is_refused_outright():
    panel = PanelStandIn(Rect(600, 500, 380, 200))
    fb, ex = make_with_panel(panel, exclusion=False)
    result = ex.run([{"action": "left_click", "coordinate": [700, 600]}])
    assert result.failed and fb.clicks() == [] and "covered by this assistant's own panel" in result.lines[0]
    assert panel.asked == []  # the model saw the panel there; it must aim elsewhere


def test_keyboard_goes_back_to_the_users_app_when_our_panel_has_focus():
    fb = FakeBackend(1000, 800)
    app = fb.add_window("メモ帳", Rect(0, 0, 500, 500), "notepad.exe", pid=10)
    fb, ex, log, asker, guard = make(fb, own_pid=4242)
    fb.add_window("Hayate", Rect(600, 600, 300, 100), "python.exe", pid=4242, color=None)
    result = ex.run([{"action": "type", "text": "abc"}])
    assert not result.failed and fb.typed == ["abc"]
    assert fb.foreground_window().handle == app.handle


def test_restore_focus_prefers_the_window_the_ui_saw_in_front():
    fb = FakeBackend(1000, 800)
    editor = fb.add_window("メモ帳", Rect(0, 0, 500, 500), "notepad.exe", pid=10)
    browser = fb.add_window("ブラウザー", Rect(100, 100, 500, 500), "browser.exe", pid=11)
    fb, ex, log, asker, guard = make(fb, own_pid=4242)
    fb.add_window("Hayate", Rect(600, 600, 300, 100), "python.exe", pid=4242, color=None)
    assert ex.restore_focus(editor.handle) is True
    assert fb.foreground_window().handle == editor.handle
    # nothing to do while another app is already in front
    assert ex.restore_focus(browser.handle) is False
    assert fb.foreground_window().handle == editor.handle


def test_restore_focus_falls_back_to_the_front_most_other_window():
    fb = FakeBackend(1000, 800)
    fb.add_window("メモ帳", Rect(0, 0, 500, 500), "notepad.exe", pid=10)
    browser = fb.add_window("ブラウザー", Rect(100, 100, 500, 500), "browser.exe", pid=11)
    fb, ex, log, asker, guard = make(fb, own_pid=4242)
    fb.add_window("Hayate", Rect(600, 600, 300, 100), "python.exe", pid=4242, color=None)
    assert ex.restore_focus(987654) is True  # a handle that no longer exists
    assert fb.foreground_window().handle == browser.handle


def test_restore_focus_without_other_windows_is_a_no_op():
    fb = FakeBackend(1000, 800)
    fb, ex, log, asker, guard = make(fb, own_pid=4242)
    fb.add_window("Hayate", Rect(600, 600, 300, 100), "python.exe", pid=4242, color=None)
    assert ex.restore_focus(None) is False


def test_stop_during_a_wait_ends_quickly_and_reports_it():
    fb, ex, log, asker, guard = make(timing=Timing())
    threading.Timer(0.05, guard.cancel).start()
    started = time.monotonic()
    result = ex.run([{"action": "wait", "duration": 5}, {"action": "type", "text": "never"}])
    assert time.monotonic() - started < 2
    assert result.stopped == "stopped" and fb.typed == []
    assert result.observation is None
    assert not guard.armed


def test_already_stopped_run_does_nothing():
    fb, ex, log, asker, guard = make()
    guard.cancel()
    result = ex.run([{"action": "left_click", "coordinate": [10, 10]}])
    assert result.stopped == "stopped" and fb.events == []


def test_human_grabbing_the_mouse_stops_the_batch_and_releases_everything():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(100, 100, 100, 40), "A", lambda b: b.user_moves_mouse(900, 700))  # human yanks the mouse
    fb, ex, log, asker, guard = make(fb, watch=True, timing=Timing(idle_needed=0, settle_max=0.2))
    try:
        result = ex.run([
            {"action": "left_click", "coordinate": [150, 120]},
            {"action": "wait", "duration": 3},
            {"action": "type", "text": "never"},
        ])
    finally:
        guard.close()
    assert result.stopped == "mouse" and fb.typed == []
    assert fb.held_keys == [] and fb.held_buttons == []


def test_stop_in_the_middle_of_a_drag_releases_the_button():
    fb = FakeBackend(1000, 800)
    fb, ex, log, asker, guard = make(fb, timing=Timing(idle_needed=0))
    threading.Timer(0.15, guard.cancel).start()
    result = ex.run([{"action": "left_click_drag", "start_coordinate": [100, 100], "coordinate": [800, 600]}])
    assert result.stopped == "stopped"
    assert fb.events_of("down") and fb.events_of("up") and fb.held_buttons == []


def test_a_stop_during_a_slow_hit_test_does_not_move_the_pointer():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(400, 300, 120, 40), "OK")
    fb, ex, log, asker, guard = make(fb)
    ex.look()
    inside, release = threading.Event(), threading.Event()
    hit_test = fb.element_at

    def slow_element_at(x, y):  # UI Automation on a busy application, say
        inside.set()
        release.wait(5)
        return hit_test(x, y)

    fb.element_at = slow_element_at
    results = []
    batch = threading.Thread(target=lambda: results.append(ex.run([{"action": "left_click", "coordinate": [450, 320]}])))
    batch.start()
    assert inside.wait(5)
    guard.cancel()
    release.set()
    batch.join(5)
    assert results[0].stopped == "stopped"
    assert fb.events_of("move") == [] and fb.clicks() == []
    assert len(log.of(StepStarted)) == 1  # not shown again with the name of the button


def test_a_batch_whose_request_is_over_stops_at_its_next_step():
    fb, ex, log, asker, guard = make(timing=Timing())
    threading.Timer(0.05, guard.end_task).start()  # the session died under the request, say
    started = time.monotonic()
    result = ex.run([{"action": "wait", "duration": 5}, {"action": "type", "text": "too late"}])
    assert time.monotonic() - started < 2
    assert result.stopped == "stopped" and fb.typed == []
    left_behind = ex.run([{"action": "left_click", "coordinate": [10, 10]}])
    assert left_behind.stopped == "stopped" and fb.clicks() == []
    guard.begin_task()  # the next request
    assert ex.run([{"action": "left_click", "coordinate": [10, 10]}]).executed == 1


def test_declining_does_not_leave_the_guard_armed():
    fb = FakeBackend(1000, 800)
    fb.add_button(Rect(400, 300, 120, 40), "削除")
    fb, ex, log, asker, guard = make(fb, answer=False)
    ex.run([{"action": "left_click", "coordinate": [450, 320]}])
    assert not guard.armed


def test_settle_waits_for_the_screen_to_stop_changing():
    fb = FakeBackend(1000, 800)
    state = {"n": 0}
    real_capture = fb.capture

    def animated_capture(rect):
        if rect.width == 1000 and state["n"] < 4:  # the first few full frames keep changing
            state["n"] += 1
            fb.fill(Rect(0, 0, 400, 80 * state["n"]), (0, 0, 40 * state["n"]))
        return real_capture(rect)

    fb, ex, log, asker, guard = make(fb, timing=Timing(idle_needed=0, settle_min=0.01, settle_poll=0.01, settle_max=1.0))
    fb.capture = animated_capture
    result = ex.run([{"action": "key", "text": "F5"}])
    assert state["n"] == 4
    assert result.observation.frame.getpixel((10, 300)) == (0, 0, 160)  # the final, settled frame


def test_settle_gives_up_after_the_maximum():
    fb = FakeBackend(1000, 800)
    state = {"n": 0}
    real_capture = fb.capture

    def video(rect):
        state["n"] += 1
        fb.fill(Rect(0, 0, 500, 500), (state["n"] * 37 % 255, 0, 0))
        return real_capture(rect)

    fb, ex, log, asker, guard = make(fb, timing=Timing(idle_needed=0, settle_min=0.0, settle_poll=0.02, settle_max=0.2))
    fb.capture = video
    started = time.monotonic()
    result = ex.run([{"action": "wait", "duration": 0.01}])
    assert time.monotonic() - started < 1.5
    assert result.observation is not None


def test_desktop_worker_runs_everything_on_one_thread():
    worker = DesktopWorker()
    try:
        names = {worker.call(lambda: threading.current_thread().name) for _ in range(5)}
        assert len(names) == 1 and next(iter(names)).startswith("hayate-desktop")
    finally:
        worker.shutdown()


@pytest.mark.asyncio
async def test_desktop_worker_async_bridge():
    worker = DesktopWorker()
    try:
        assert await worker.run(lambda a, b: a + b, 2, 3) == 5
    finally:
        worker.shutdown()


def test_desktop_worker_runs_calls_in_order_and_drops_the_rest_at_shutdown():
    worker = DesktopWorker()
    release = threading.Event()
    done = []
    first = worker.submit(lambda: (release.wait(5), done.append(1)))
    second = worker.submit(done.append, 2)
    worker.shutdown()
    release.set()
    first.result(5)
    assert second.cancelled() and done == [1]
    with pytest.raises(RuntimeError):
        worker.submit(done.append, 3)


def test_a_desktop_call_that_never_returns_does_not_keep_the_process_alive():
    code = (
        "import threading\n"
        "from hayate.agent.executor import DesktopWorker\n"
        "worker = DesktopWorker()\n"
        "inside = threading.Event()\n"
        "worker.submit(lambda: (inside.set(), threading.Event().wait()))\n"
        "assert inside.wait(5)\n"
        "worker.shutdown()\n"
    )
    root = Path(__file__).resolve().parents[1]
    finished = subprocess.run([sys.executable, "-c", code], cwd=root, timeout=20, capture_output=True, text=True, check=False)
    assert finished.returncode == 0, finished.stderr
