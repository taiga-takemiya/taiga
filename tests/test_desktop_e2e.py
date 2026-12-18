"""End-to-end checks on a real desktop: the real backend operates a real window.

Claude is replaced by a script (the stand-in the session tests use). Everything below it is
real: screen capture, coordinate scaling, synthetic mouse and keyboard, window handling and
the stop guard, working on the practice window in ``support/target_app.py``.

These checks move the pointer and type, so they only run when ``HAYATE_DESKTOP_TESTS=1``
(set in CI on Windows, and under Xvfb with a window manager on Linux).
"""

from __future__ import annotations

import os
import sys
import threading
import time

import pytest

from hayate.events import ConfirmRequested, Phase, StepStarted
from support.desk import Rig, Target, close_to, colour_close, nudge_pointer, wait_for
from support.target_app import MARKERS, TITLE

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.skipif(os.environ.get("HAYATE_DESKTOP_TESTS") != "1", reason="moves the real pointer; set HAYATE_DESKTOP_TESTS=1"),
]

@pytest.fixture
def target(tmp_path):
    t = Target(tmp_path)
    yield t
    t.close()


@pytest.fixture
def rig(tmp_path, target):
    r = Rig(tmp_path, target)
    yield r
    r.close()


# ---- seeing -----------------------------------------------------------------------------
def test_the_screenshot_shows_the_window_where_it_really_is(rig, target):
    done = rig.run([{"action": "screenshot"}])
    assert done.outcome == "done", rig.outs
    image = rig.images[-1]
    viewport = rig.executor.last_observation.viewport
    assert image.size == rig.executor.last_observation.image_size
    for name, colour in MARKERS.items():
        x, y = viewport.to_image(*target.center(name))
        assert colour_close(image.getpixel((x, y)), colour), f"marker {name} at {(x, y)} is {image.getpixel((x, y))}"
    # and the point the model would name maps back onto the marker on the real screen
    for name in MARKERS:
        sx, sy = viewport.to_screen(*viewport.to_image(*target.center(name)))
        x, y, w, h = target.rect(name)
        assert x <= sx < x + w and y <= sy < y + h
    assert TITLE in rig.outs[-1] or TITLE in rig.hub.sent_texts[0]  # the active window is named for the model


# ---- pointing and typing ------------------------------------------------------------------
def test_filling_in_the_form(rig, target):
    done = rig.run(
        lambda: [rig.click("name"), {"action": "type", "text": "山田 太郎"},
                 rig.click("mail"), {"action": "type", "text": "taro@example.com"},
                 rig.click("important", dx=0.05)],
        lambda: [rig.click("memo"), {"action": "type", "text": "明日10時に電話\n資料を送る（至急）"}],
        lambda: [rig.click("save")],
    )
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: s["saved"] == 1)
    assert state["name"] == "山田 太郎"
    assert state["mail"] == "taro@example.com"
    assert state["important"] is True
    assert state["memo"] == "明日10時に電話\n資料を送る（至急）"
    assert state["status"] == "保存しました（1回目）"
    assert done.steps >= 3
    assert any(isinstance(e, StepStarted) for e in rig.log.events)


def test_typing_replaces_what_is_selected_and_enter_is_pressed(rig, target):
    done = rig.run(
        lambda: [rig.click("name"), {"action": "type", "text": "abc def"}],
        lambda: [{"action": "key", "text": "ctrl+a"}, {"action": "type", "text": "佐藤 花子"}],
        lambda: [rig.click("add")],
    )
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: s["items"] == ["佐藤 花子"])
    assert state["name"] == "佐藤 花子"


def test_choosing_from_a_drop_down_with_the_keyboard(rig, target):
    done = rig.run(
        lambda: [rig.click("category")],
        lambda: [{"action": "key", "text": "Down"}, {"action": "key", "text": "Return"}],
    )
    assert done.outcome == "done", rig.outs
    target.wait(lambda s: s["category"] == "仕事")


def test_every_kind_of_click_arrives_where_it_was_aimed(rig, target):
    clicks = [("left_click", {}), ("right_click", {}), ("middle_click", {}), ("double_click", {}),
              ("left_click", {"text": "shift"}), ("left_click", {"text": "ctrl"}), ("triple_click", {})]
    spots = [target.center("pad", 0.12 + 0.12 * i, 0.6) for i in range(len(clicks))]  # apart: clicks must not merge

    def batch(i):
        return lambda: [{"action": clicks[i][0], "coordinate": rig.at(spots[i]), **clicks[i][1]}]

    done = rig.run(*[batch(i) for i in range(len(clicks))])
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: len([e for e in s["events"] if e["type"] == "release"]) >= 10)
    events = [e for e in state["events"] if e["type"] != "drag"]
    kinds = [(e["type"], e["button"]) for e in events]
    assert kinds == [
        ("press", "left"), ("release", "left"),
        ("press", "right"), ("release", "right"),
        ("press", "middle"), ("release", "middle"),
        ("press", "left"), ("release", "left"), ("double", "left"), ("release", "left"),
        ("press", "left"), ("release", "left"),
        ("press", "left"), ("release", "left"),
        ("press", "left"), ("release", "left"), ("double", "left"), ("release", "left"), ("press", "left"), ("release", "left"),
    ], kinds
    # the model's coordinate is rounded to the screenshot grid: allow that much, no more
    viewport = rig.executor.last_observation.viewport
    wanted = [viewport.to_screen(*viewport.to_image(*spot)) for spot in spots]
    owner = [0, 0, 1, 1, 2, 2, 3, 3, 3, 3, 4, 4, 5, 5, 6, 6, 6, 6, 6, 6]
    assert all(close_to(e["at"], wanted[i]) for e, i in zip(events, owner)), [(e["at"], wanted[i]) for e, i in zip(events, owner)]
    assert events[10]["mods"] == ["shift"] and events[12]["mods"] == ["ctrl"]
    assert all(e["mods"] == [] for e in events[:10] + events[14:])


def test_dragging_and_holding_the_button(rig, target):
    start, end = target.center("pad", 0.2, 0.3), target.center("pad", 0.8, 0.7)
    done = rig.run(
        lambda: [{"action": "left_click_drag", "start_coordinate": rig.at(start), "coordinate": rig.at(end)}],
        lambda: [{"action": "mouse_move", "coordinate": rig.at(end)}, {"action": "left_mouse_down"},
                 {"action": "mouse_move", "coordinate": rig.at(start)}, {"action": "left_mouse_up"}],
    )
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: len([e for e in s["events"] if e["type"] == "release"]) >= 2)
    events = state["events"]
    assert [e["type"] for e in events] == ["press", "drag", "release", "press", "drag", "release"], events
    viewport = rig.executor.last_observation.viewport
    a, b = viewport.to_screen(*viewport.to_image(*start)), viewport.to_screen(*viewport.to_image(*end))
    assert close_to(events[0]["at"], a) and close_to(events[2]["at"], b)
    assert close_to(events[3]["at"], b) and close_to(events[5]["at"], a)
    assert events[1]["count"] >= 3  # the drag is a path, not a jump


def test_the_wheel_scrolls_in_all_four_directions(rig, target):
    pad = lambda: rig.at(target.center("pad"))  # noqa: E731

    def totals(state):
        wheel = [e for e in state["events"] if e["type"] == "wheel"]
        return (sum(e["dy"] for e in wheel if e["dy"] < 0), sum(e["dy"] for e in wheel if e["dy"] > 0),
                sum(abs(e["dx"]) for e in wheel))

    done = rig.run(
        lambda: [{"action": "scroll", "coordinate": pad(), "scroll_direction": "down", "scroll_amount": 3}],
        lambda: [{"action": "scroll", "coordinate": pad(), "scroll_direction": "up", "scroll_amount": 2}],
        lambda: [{"action": "scroll", "coordinate": pad(), "scroll_direction": "right", "scroll_amount": 2}],
        lambda: [{"action": "scroll", "coordinate": pad(), "scroll_direction": "left", "scroll_amount": 1}],
    )
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: totals(s) == (-360, 240, 360), what="three steps down, two up, two right, one left")
    sideways = [e["dx"] for e in state["events"] if e["type"] == "wheel" and e["dx"]]
    first = sum(d for d in sideways if (d > 0) == (sideways[0] > 0))
    assert abs(first) == 240 and abs(sum(sideways)) == 120, sideways  # right twice, then left once
    spot = target.center("pad")
    viewport = rig.executor.last_observation.viewport
    wanted = viewport.to_screen(*viewport.to_image(*spot))
    assert all(close_to(e["at"], wanted) for e in state["events"] if e["type"] == "wheel")


def test_scrolling_a_real_list(rig, target):
    rows = lambda: rig.at(target.center("rows", 0.4, 0.5))  # noqa: E731
    done = rig.run(lambda: [{"action": "scroll", "coordinate": rows(), "scroll_direction": "down", "scroll_amount": 5}])
    assert done.outcome == "done", rig.outs
    moved = target.wait(lambda s: s["scroll"] > 0)["scroll"]
    done = rig.run(lambda: [{"action": "scroll", "coordinate": rows(), "scroll_direction": "up", "scroll_amount": 10}])
    assert done.outcome == "done", rig.outs
    target.wait(lambda s: s["scroll"] == 0)
    assert moved > 0


def test_key_combinations_arrive_with_their_modifiers(rig, target):
    combos = ["ctrl+shift+s", "F5", "ctrl+a", "Delete", "Home", "ctrl+z", "Return", "shift+Right", "ctrl+alt+k", "space", "Escape"]
    done = rig.run(
        lambda: [rig.click("pad")],
        lambda: [{"action": "key", "text": c} for c in combos[:6]],
        lambda: [{"action": "key", "text": c} for c in combos[6:]],
        lambda: [{"action": "key", "text": "Down", "repeat": 3}],
    )
    assert done.outcome == "done", rig.outs  # the Esc the agent presses itself is not "the user pressed Esc"
    state = target.wait(lambda s: len(s["keys"]) >= len(combos) + 3)
    got = [k["combo"] for k in state["keys"]]
    assert got == ["Ctrl+Shift+S", "F5", "Ctrl+A", "Del", "Home", "Ctrl+Z", "Return", "Shift+Right", "Ctrl+Alt+K", "Space", "Esc",
                   "Down", "Down", "Down"], got
    assert not any(k["repeat"] for k in state["keys"])


def test_the_clipboard_goes_both_ways(rig, target):
    done = rig.run(
        lambda: [{"action": "write_clipboard", "text": "貼り付けた文①"}, rig.click("mail"), {"action": "key", "text": "ctrl+v"}],
        lambda: [rig.click("name"), {"action": "type", "text": "コピー元"}, {"action": "key", "text": "ctrl+a"},
                 {"action": "key", "text": "ctrl+c"}, {"action": "read_clipboard"}],
    )
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: s["mail"] == "貼り付けた文①")
    assert state["name"] == "コピー元"
    assert "コピー元" in rig.outs[-1]


# ---- staying safe -------------------------------------------------------------------------
def test_a_destructive_button_is_confirmed_before_it_is_pressed(rig, target):
    """The model says what it is about to do; the user is asked and the press waits for the answer."""
    answers = []

    def answer_when_asked():
        request = wait_for(lambda: (rig.log.of(ConfirmRequested) or [None])[-1], timeout=30, what="the confirmation")
        answers.append((request.title, request.source, target.state()["dialog"]))
        rig.controller.answer_confirm(request.request_id, True)

    threading.Thread(target=answer_when_asked, daemon=True).start()
    def cancel_button():
        target.wait(lambda s: "dialog_no" in s["geometry"], what="the app's own confirmation dialog")
        return [rig.click("dialog_no")]

    done = rig.run((lambda: [rig.click("delete")], "一覧をすべて削除します"), cancel_button)
    assert done.outcome == "done", rig.outs
    assert answers == [("一覧をすべて削除します", "model", False)]  # nothing had been pressed while the question was open
    state = target.wait(lambda s: not s["dialog"])
    assert state["deleted"] == 0


def test_a_risky_button_is_caught_even_when_the_model_does_not_ask(rig, target):
    """The control under the pointer is called "すべて削除": the safety net asks on its own."""
    element = rig.on_desktop(rig.backend.element_at, *target.center("delete"))
    named = element is not None and "削除" in element.name
    if sys.platform == "win32":
        assert named, f"UI Automation did not name the button: {element}"
    asked = []

    def answer_when_asked():
        try:
            request = wait_for(lambda: (rig.log.of(ConfirmRequested) or [None])[-1], timeout=20, what="the confirmation")
        except AssertionError:
            return
        asked.append((request.source, target.state()["dialog"]))
        rig.controller.answer_confirm(request.request_id, False)

    threading.Thread(target=answer_when_asked, daemon=True).start()
    done = rig.run(lambda: [rig.click("delete")])
    assert done.outcome == "done", rig.outs
    if not named:
        pytest.skip("this desktop does not name the control under the pointer; only the model's own confirmation applies")
    assert asked == [("policy", False)]
    time.sleep(0.4)
    assert target.state()["dialog"] is False and target.state()["deleted"] == 0


def test_declining_the_confirmation_presses_nothing(rig, target):
    def decline():
        request = wait_for(lambda: (rig.log.of(ConfirmRequested) or [None])[-1], timeout=30, what="the confirmation")
        rig.controller.answer_confirm(request.request_id, False)

    threading.Thread(target=decline, daemon=True).start()
    done = rig.run((lambda: [rig.click("delete")], "一覧をすべて削除します"))
    assert done.outcome == "done", rig.outs
    time.sleep(0.5)
    state = target.state()
    assert state["dialog"] is False and state["deleted"] == 0
    assert "the user declined" in rig.outs[-1]


def test_the_stop_button_ends_a_run_at_once(rig, target):
    started = time.monotonic()
    stopped_at = []

    def press_stop():
        wait_for(lambda: rig.controller.phase == Phase.ACTING, timeout=30, what="the agent to act")
        time.sleep(0.6)
        stopped_at.append(time.monotonic())
        rig.controller.stop()

    threading.Thread(target=press_stop, daemon=True).start()
    done = rig.run(lambda: [rig.click("pad"), {"action": "wait", "duration": 10}, rig.click("save")])
    assert done.outcome == "stopped"
    assert time.monotonic() - stopped_at[0] < 2.0 and time.monotonic() - started < 9.0
    assert target.state()["saved"] == 0  # the click after the wait never happened


def test_moving_the_mouse_takes_control_back(rig, target):
    """Someone moving the pointer while the agent works ends the run, where the setting says so."""
    rig.controller._guard.stop_on_mouse = True

    def grab_the_mouse():
        wait_for(lambda: rig.controller.phase == Phase.ACTING, timeout=30, what="the agent to act")
        time.sleep(0.8)
        nudge_pointer()

    threading.Thread(target=grab_the_mouse, daemon=True).start()
    done = rig.run(lambda: [rig.click("pad"), {"action": "wait", "duration": 10}, rig.click("save")])
    assert done.outcome == "takeover", rig.outs
    assert target.state()["saved"] == 0
    assert done.duration_s < 9.0
