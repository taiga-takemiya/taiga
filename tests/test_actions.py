import pytest

from hayate.agent.actions import (
    ACTION_NAMES, MAX_ACTIONS, MAX_HOLD, MAX_REPEAT, MAX_SCROLL, MAX_WAIT, POINT_ACTIONS, ActionError, parse_action,
    parse_actions,
)


def one(**item):
    return parse_action(item, 1)


def refused(raw) -> str:
    with pytest.raises(ActionError) as e:
        parse_actions(raw)
    return str(e.value)


def test_click_with_coordinate_and_modifiers():
    a = one(action="left_click", coordinate=[812, 440], text="ctrl+shift")
    assert a.kind == "left_click"
    assert a.coordinate == (812.0, 440.0)
    assert a.modifiers == ("ctrl", "shift")


def test_click_without_coordinate_acts_at_pointer():
    a = one(action="double_click")
    assert a.coordinate is None


def test_super_is_the_windows_key():
    assert one(action="left_click", coordinate=[1, 2], text="super").modifiers == ("win",)


def test_click_rejects_non_modifier_text():
    with pytest.raises(ActionError):
        one(action="left_click", coordinate=[1, 2], text="a")


@pytest.mark.parametrize("coord", ["812,440", "[812, 440]", "(812, 440)", {"x": 812, "y": 440}, (812, 440)])
def test_lenient_coordinate_forms(coord):
    assert one(action="left_click", coordinate=coord).coordinate == (812.0, 440.0)


@pytest.mark.parametrize("coord", [[1], [1, 2, 3], "abc", [1, "x"], [float("nan"), 1], [float("inf"), 1]])
def test_bad_coordinates(coord):
    with pytest.raises(ActionError):
        one(action="left_click", coordinate=coord)


def test_drag_needs_both_points():
    a = one(action="left_click_drag", start_coordinate=[10, 20], coordinate=[300, 400])
    assert a.start_coordinate == (10.0, 20.0) and a.coordinate == (300.0, 400.0)
    with pytest.raises(ActionError):
        one(action="left_click_drag", coordinate=[300, 400])


def test_scroll():
    a = one(action="scroll", coordinate=[5, 6], scroll_direction="down", scroll_amount=5)
    assert (a.direction, a.amount) == ("down", 5)
    assert one(action="scroll", scroll_direction="UP").amount == 3
    assert one(action="scroll", scroll_direction="down", scroll_amount="7").amount == 7
    for bad in (0, 2.5, -1, "lots", True):
        with pytest.raises(ActionError, match="scroll_amount"):
            one(action="scroll", scroll_direction="down", scroll_amount=bad)
    with pytest.raises(ActionError):
        one(action="scroll", scroll_direction="sideways")


def test_type_keeps_text_exactly():
    a = one(action="type", text="こんにちは、世界\n")
    assert a.text == "こんにちは、世界\n"
    with pytest.raises(ActionError):
        one(action="type")
    with pytest.raises(ActionError):
        one(action="type", text="")
    with pytest.raises(ActionError):
        one(action="type", text="x" * 10_001)


@pytest.mark.parametrize(
    "text,canonical",
    [("ctrl+s", "ctrl+s"), ("Return", "enter"), ("alt+Tab", "alt+tab"), ("ctrl+shift+Escape", "ctrl+shift+esc"),
     ("Page_Down", "pagedown"), ("BackSpace", "backspace"), ("super+d", "win+d"), ("F5", "f5"), ("ctrl++", "ctrl++")],
)
def test_key_names(text, canonical):
    a = one(action="key", text=text)
    assert a.combo.canonical() == canonical
    assert a.repeat == 1


def test_key_repeat_and_errors():
    assert one(action="key", text="Down", repeat=5).repeat == 5
    for bad in (0, 1.5, -2, "often", True):
        with pytest.raises(ActionError, match="repeat"):
            one(action="key", text="Down", repeat=bad)
    with pytest.raises(ActionError):
        one(action="key", text="notakey")
    with pytest.raises(ActionError):
        one(action="key", text="hello world")


def test_hold_key_and_wait():
    assert one(action="hold_key", text="shift", duration=2).duration == 2.0
    with pytest.raises(ActionError, match="needs `duration`"):
        one(action="hold_key", text="shift")
    assert one(action="wait").duration == 1.0
    assert one(action="wait", duration=3).duration == 3.0
    assert one(action="wait", seconds="2.5").duration == 2.5
    for bad in (0, -1):
        with pytest.raises(ActionError, match="more than 0"):
            one(action="wait", duration=bad)
        with pytest.raises(ActionError, match="more than 0"):
            one(action="hold_key", text="shift", duration=bad)


@pytest.mark.parametrize(
    "item,field,value,line",
    [
        ({"action": "wait", "duration": 30}, "duration", MAX_WAIT,
         "wait 15s (limited from 30s: the longest single wait; send another wait if needed)"),
        ({"action": "hold_key", "text": "shift", "duration": 12.5}, "duration", MAX_HOLD,
         "hold_key shift 10s (limited from 12.5s: the longest hold)"),
        ({"action": "scroll", "scroll_direction": "down", "scroll_amount": 100}, "amount", MAX_SCROLL,
         "scroll down 50 (limited from 100: the most for one scroll; send another scroll for more)"),
        ({"action": "key", "text": "Down", "repeat": 150}, "repeat", MAX_REPEAT,
         "key down x100 (limited from 150: the most presses for one key action; send another key action for more)"),
    ],
)
def test_values_above_a_limit_are_reduced_to_it_and_the_result_line_says_so(item, field, value, line):
    """A long wait or scroll is a plausible request: it runs at the limit instead of refusing the whole batch."""
    first, limited = parse_actions([{"action": "left_click", "coordinate": [1, 2]}, item])
    assert first.kind == "left_click"
    assert getattr(limited, field) == value and limited.brief() == line


@pytest.mark.parametrize(
    "item",
    [
        {"action": "wait", "duration": MAX_WAIT},
        {"action": "hold_key", "text": "shift", "duration": MAX_HOLD},
        {"action": "scroll", "scroll_direction": "down", "scroll_amount": MAX_SCROLL},
        {"action": "key", "text": "Down", "repeat": MAX_REPEAT},
    ],
)
def test_values_at_the_limit_are_not_marked(item):
    action = parse_action(item, 1)
    assert action.limited_from is None and "limited" not in action.brief()


@pytest.mark.parametrize("value", [True, "nan", "inf", "-inf", "1e999", [2], {"s": 2}, "two"])
def test_only_finite_numbers_count_as_numbers(value):
    for item in ({"action": "wait", "duration": value}, {"action": "hold_key", "text": "a", "duration": value},
                 {"action": "scroll", "scroll_direction": "up", "scroll_amount": value},
                 {"action": "key", "text": "a", "repeat": value}):
        with pytest.raises(ActionError, match="must be a number"):
            parse_action(item, 1)


def test_text_is_a_string_or_an_unquoted_number():
    assert one(action="type", text=2024).text == "2024"
    for bad in (["a", "b"], {"a": 1}, True):
        with pytest.raises(ActionError, match="`text` must be a string"):
            one(action="type", text=bad)


def test_zoom_region():
    assert one(action="zoom", region=[0, 0, 400, 300]).region == (0.0, 0.0, 400.0, 300.0)
    with pytest.raises(ActionError):
        one(action="zoom")
    with pytest.raises(ActionError):
        one(action="zoom", region=[5, 5, 5, 300])


def test_extras_and_aliases():
    assert one(action="open", text="notepad").text == "notepad"
    assert one(action="open", target="https://example.com").text == "https://example.com"
    assert one(action="focus_window", title="メモ帳").text == "メモ帳"
    assert one(action="click", coordinate=[1, 2]).kind == "left_click"
    assert one(action="write_clipboard", text="").text == ""
    assert one(type="screenshot").kind == "screenshot"
    assert one(action="Left-Click", coordinate=[1, 2]).kind == "left_click"
    with pytest.raises(ActionError):
        one(action="open")
    with pytest.raises(ActionError):
        one(action="teleport")
    with pytest.raises(ActionError):
        parse_action(42, 1)
    with pytest.raises(ActionError):
        parse_action({}, 1)


def test_batch_shapes():
    assert [a.kind for a in parse_actions([{"action": "screenshot"}, {"action": "wait"}])] == ["screenshot", "wait"]
    assert parse_actions({"action": "screenshot"})[0].kind == "screenshot"
    assert parse_actions('[{"action": "screenshot"}]')[0].kind == "screenshot"
    for bad in ([], None, "nope", 5):
        with pytest.raises(ActionError):
            parse_actions(bad)
    with pytest.raises(ActionError):
        parse_actions([{"action": "screenshot"}] * (MAX_ACTIONS + 1))


def test_whole_batch_is_rejected_when_one_action_is_malformed():
    with pytest.raises(ActionError) as e:
        parse_actions([{"action": "left_click", "coordinate": [1, 2]}, {"action": "type"}])
    assert "action 2" in str(e.value)


def test_brief_is_compact():
    assert one(action="left_click", coordinate=[812, 440]).brief() == "left_click (812, 440)"
    assert one(action="key", text="ctrl+s").brief() == "key ctrl+s"
    assert one(action="type", text="こんにちは").brief() == 'type "こんにちは"'
    assert "…" in one(action="type", text="x" * 100).brief()
    assert one(action="scroll", scroll_direction="down", scroll_amount=4).brief() == "scroll down 4"
