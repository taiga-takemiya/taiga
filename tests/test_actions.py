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
    for bad in ("nope", 5):
        assert refused(bad) == "`actions` must be a list of action objects"
    assert refused(None).startswith('`actions` is missing: send the actions as a list, e.g. {"actions": [')
    assert refused([]) == "`actions` is empty: send at least one action"
    too_many = MAX_ACTIONS + 1
    assert refused([{"action": "screenshot"}] * too_many) == (
        f"too many actions in one call ({too_many}); send at most {MAX_ACTIONS}"
    )


# ---- left_mouse_down / left_mouse_up -----------------------------------------------------
def test_a_press_and_its_release_in_one_call_are_accepted():
    drag = [{"action": "mouse_move", "coordinate": [10, 10]}, {"action": "left_mouse_down"},
            {"action": "mouse_move", "coordinate": [50, 50]}, {"action": "wait", "duration": 0.5},
            {"action": "left_mouse_up"}]
    assert [a.kind for a in parse_actions(drag + drag)] == [a["action"] for a in drag + drag]


def test_a_press_without_its_release_in_the_same_call_runs_nothing():
    """The button is let go when a call ends, so the press would act as a click."""
    message = refused([{"action": "mouse_move", "coordinate": [10, 10]}, {"action": "left_mouse_down"},
                       {"action": "mouse_move", "coordinate": [50, 50]}])
    assert message.startswith(
        "action 2: left_mouse_down needs a left_mouse_up later in the same call: nothing stays held between calls"
    )
    assert message.endswith(
        "Send mouse_move, left_mouse_down, the mouse_move steps and left_mouse_up together in one call, or use left_click_drag."
    )


def test_a_release_without_a_press_earlier_in_the_same_call_runs_nothing():
    for batch in ([{"action": "left_mouse_up"}],
                  [{"action": "left_mouse_up"}, {"action": "left_mouse_down"}, {"action": "left_mouse_up"}]):
        message = refused(batch)
        assert message.startswith(
            "action 1: left_mouse_up needs a left_mouse_down earlier in the same call: nothing stays held"
        )
        assert "left_click_drag" in message


def test_a_second_press_while_the_button_is_down_runs_nothing():
    message = refused([{"action": "left_mouse_down"}, {"action": "left_mouse_down"}, {"action": "left_mouse_up"}])
    assert message == "action 2: the left button is already down (action 1); send left_mouse_up before pressing it again"


# ---- positions ---------------------------------------------------------------------------
SPELLINGS = [
    {"coordinate": [300, 200]}, {"x": 300, "y": 200}, {"x": "300", "y": "200"}, {"coordinates": [300, 200]},
    {"position": [300, 200]}, {"point": "300, 200"}, {"location": {"x": 300, "y": 200}},
    {"coordinate": [300, 200], "x": 300, "y": 200},  # the same position twice is still one position
]


@pytest.mark.parametrize("kind", sorted(POINT_ACTIONS))
@pytest.mark.parametrize("spelling", SPELLINGS, ids=lambda s: "+".join(s))
def test_a_position_spelled_differently_is_used_as_coordinate(kind, spelling):
    extra = {"scroll_direction": "down"} if kind == "scroll" else {}
    assert parse_action({"action": kind, **spelling, **extra}, 1).coordinate == (300.0, 200.0)


@pytest.mark.parametrize(
    "spelling,message",
    [
        ({"location": "the OK button"},
         "action 1: `location` must be [x, y], a list of 2 numbers; the usual name is `coordinate`"),
        ({"position": [1, 2, 3]},
         "action 1: `position` must be [x, y], a list of 2 numbers; the usual name is `coordinate`"),
        ({"x": 300}, "action 1: give the position as `coordinate`: [x, y] (`x` and `y` must both be numbers)"),
        ({"x": 300, "y": "top"}, "action 1: give the position as `coordinate`: [x, y] (`x` and `y` must both be numbers)"),
        ({"coordinate": [1, 2], "position": [3, 4]},
         "action 1: `coordinate` and `position` give different positions; send one, as `coordinate`: [x, y]"),
        ({"start_coordinate": [1, 2]},
         "action 1: `start_coordinate` is only for left_click_drag; left_click takes one position, `coordinate`: [x, y]"),
    ],
)
def test_a_position_is_never_dropped(spelling, message):
    """Without a usable position a click would land wherever the pointer happens to be."""
    with pytest.raises(ActionError) as e:
        one(action="left_click", **spelling)
    assert str(e.value) == message


def test_mouse_move_needs_a_position():
    with pytest.raises(ActionError, match=r"`mouse_move` needs `coordinate`: \[x, y\]"):
        one(action="mouse_move")


def test_a_drag_takes_another_spelling_only_for_its_end():
    drag = one(action="left_click_drag", start_coordinate=[10, 20], position=[300, 400])
    assert (drag.start_coordinate, drag.coordinate) == ((10.0, 20.0), (300.0, 400.0))
    assert one(action="left_click_drag", start_coordinate="10, 20", x=300, y=400).coordinate == (300.0, 400.0)
    both = ("action 1: `left_click_drag` needs `start_coordinate` (where the drag starts) "
            "and `coordinate` (where it ends), each [x, y]")
    for ambiguous in ({"x": 300, "y": 400}, {"coordinate": [300, 400]}, {"coordinate": [300, 400], "position": [10, 20]},
                      {"coordinates": [[10, 20], [300, 400]]}, {"start_coordinate": [10, 20]}):
        with pytest.raises(ActionError) as e:
            one(action="left_click_drag", **ambiguous)
        assert str(e.value) == both


@pytest.mark.parametrize(
    "item,message",
    [
        ({"action": "left_mouse_down", "coordinate": [300, 200]},
         "action 1: left_mouse_down acts at the current pointer position, so it takes no `coordinate`: "
         "send mouse_move to [300, 200] before it in the same call"),
        ({"action": "left_mouse_up", "x": 300, "y": 200},
         "action 1: left_mouse_up acts at the current pointer position, so it takes no `x`/`y`: "
         "send mouse_move to [300, 200] before it in the same call"),
        ({"action": "left_mouse_down", "start_coordinate": [1, 2]},
         "action 1: left_mouse_down acts at the current pointer position, so it takes no `start_coordinate`: "
         "send mouse_move to [1, 2] before it in the same call"),
        ({"action": "left_mouse_down", "coords": [300, 200]},
         "action 1: left_mouse_down acts at the current pointer position, so it takes no `coords`: "
         "send mouse_move to [300, 200] before it in the same call"),
        ({"action": "left_mouse_up", "X": 300, "Y": 200},
         "action 1: left_mouse_up acts at the current pointer position, so it takes no `X`/`Y`: "
         "send mouse_move to [300, 200] before it in the same call"),
        ({"action": "left_mouse_down", "x": 300},
         "action 1: left_mouse_down acts at the current pointer position, so it takes no `x`: "
         "send mouse_move to [x, y] before it in the same call"),
        ({"action": "type", "text": "abc", "coordinate": [300, 200]},
         "action 1: type types where the keyboard focus is, so it takes no `coordinate`: click the field first"),
        ({"action": "key", "text": "Return", "position": [300, 200]},
         "action 1: key acts where the keyboard focus is, so it takes no `position`: "
         "click the window or field first if needed"),
        ({"action": "zoom", "region": [0, 0, 100, 100], "point": [5, 5]},
         "action 1: zoom enlarges the area given as `region` = [x0, y0, x1, y1], so it takes no `point`"),
        ({"action": "wait", "location": [5, 5]}, "action 1: wait only waits, so it takes no `location`"),
    ],
)
def test_actions_that_act_where_the_pointer_or_focus_is_refuse_a_position(item, message):
    with pytest.raises(ActionError) as e:
        parse_action(item, 1)
    assert str(e.value) == message


@pytest.mark.parametrize("kind", sorted(set(ACTION_NAMES) - POINT_ACTIONS - {"left_click_drag"}))
@pytest.mark.parametrize(
    "key",
    ["coordinate", "start_coordinate", "x", "y", "coordinates", "position", "point", "location",
     "coord", "coords", "pos", "xy", "end_coordinate", "X", "Y"],
)
def test_every_action_without_a_position_refuses_every_spelling_of_one(kind, key):
    with pytest.raises(ActionError, match=f"so it takes no `{key}`"):
        parse_action({"action": kind, "text": "a", "duration": 1, "region": [0, 0, 10, 10], key: [5, 5]}, 1)
    assert parse_action({"action": kind, "text": "a", "duration": 1, "region": [0, 0, 10, 10], key: None}, 1).kind == kind


def test_an_action_without_a_position_does_not_look_into_other_keys():
    """Only the names of a position are refused there: a pair of numbers under another key is ignored."""
    assert one(action="type", text="abc", range=[1, 5]).text == "abc"
    assert one(action="key", text="Down", offset="3, 4").combo.canonical() == "down"
    assert one(action="open", target="notepad").text == "notepad"  # `target` names what to open


# A position under a key the action does not read would be dropped, and the click would land
# wherever the pointer happens to be: it is refused, with the position to send.
MISNAMED = [
    ({"coord": [300, 200]}, "`coord` is not a parameter"),
    ({"coords": "300, 200"}, "`coords` is not a parameter"),
    ({"pos": {"x": 300, "y": 200}}, "`pos` is not a parameter"),
    ({"target": [300, 200]}, "`target` is not a parameter"),
    ({"xy": "[300, 200]"}, "`xy` is not a parameter"),
    ({"end_coordinate": [300, 200]}, "`end_coordinate` is not a parameter"),
    ({"Coordinate": [300, 200]}, "`Coordinate` is not a parameter"),
    ({"X": 300, "Y": "200"}, "`X` and `Y` are not parameters"),
]


@pytest.mark.parametrize("kind", sorted(POINT_ACTIONS))
@pytest.mark.parametrize("spelling,named", MISNAMED, ids=["+".join(spelling) for spelling, _ in MISNAMED])
def test_a_position_under_a_key_that_is_not_read_runs_nothing(kind, spelling, named):
    extra = {"scroll_direction": "down"} if kind == "scroll" else {}
    with pytest.raises(ActionError) as e:
        parse_actions([{"action": "wait", "duration": 0.1}, {"action": kind, **spelling, **extra}])
    assert str(e.value) == f"action 2: give the position as `coordinate`: [300, 200] ({named} of {kind})"


@pytest.mark.parametrize(
    "item,message",
    [
        ({"pos": [1, 2], "xy": [3, 4]},
         "action 1: give the position as `coordinate`: [x, y] (`pos` and `xy` are not parameters of left_click)"),
        ({"X": 300}, "action 1: give the position as `coordinate`: [x, y] (`X` is not a parameter of left_click)"),
    ],
)
def test_misnamed_positions_that_give_no_single_position_are_named(item, message):
    with pytest.raises(ActionError) as e:
        one(action="left_click", **item)
    assert str(e.value) == message


@pytest.mark.parametrize(
    "item,named",
    [
        ({"start_coordinate": [10, 20], "end_coordinate": [300, 400]}, "`end_coordinate` is not a parameter"),
        ({"start": [10, 20], "end": [300, 400]}, "`start` and `end` are not parameters"),
        ({"from": "10, 20", "coordinate": [300, 400]}, "`from` is not a parameter"),
    ],
)
def test_a_drag_names_the_keys_it_does_not_read(item, named):
    with pytest.raises(ActionError) as e:
        one(action="left_click_drag", **item)
    assert str(e.value) == (
        "action 1: `left_click_drag` needs `start_coordinate` (where the drag starts) "
        f"and `coordinate` (where it ends), each [x, y] ({named} of left_click_drag)"
    )


def test_other_unknown_keys_are_still_ignored():
    a = one(action="left_click", coordinate=[1, 2], button="left", clicks=1, reason="open the menu")
    assert (a.kind, a.coordinate) == ("left_click", (1.0, 2.0))
    assert one(action="type", text="abc", delay=5).text == "abc"
    # keys that hold no position stay ignored on a click at the pointer too: text, one number, a list of one
    a = one(action="left_click", reason="open the menu, then wait", delay=[1], range=5, scroll_y=3)
    assert (a.kind, a.coordinate) == ("left_click", None)
    assert one(action="scroll", scroll_direction="down", scroll_x=0, scroll_y=5).coordinate is None


# ---- which click: `button` and the click count ---------------------------------------------
@pytest.mark.parametrize(
    "item,kind",
    [
        ({"action": "click", "button": "right"}, "right_click"),
        ({"action": "click", "button": " Middle "}, "middle_click"),
        ({"action": "click", "button": "left"}, "left_click"),
        ({"action": "click", "button": ""}, "left_click"),
        ({"action": "click", "clicks": 2}, "double_click"),
        ({"action": "click", "clicks": "3"}, "triple_click"),
        ({"action": "click", "button": "left", "click_count": 2}, "double_click"),
        ({"action": "Click", "clickCount": 1, "button": "RIGHT"}, "right_click"),
        ({"type": "click", "button": "right"}, "right_click"),
        ({"name": "click", "num_clicks": 2}, "double_click"),
    ],
)
def test_after_the_bare_name_click_button_and_clicks_choose_the_click(item, kind):
    """Other APIs name the click this way ({"type": "click", "button": "right"}, pyautogui's clicks=2)."""
    action = parse_action({**item, "x": 300, "y": 200}, 1)
    assert (action.kind, action.coordinate) == (kind, (300.0, 200.0))
    assert action.brief() == f"{kind} (300, 200)"  # the result line shows the click that ran


@pytest.mark.parametrize(
    "item,kind",
    [
        ({"action": "right_click", "button": "Right", "clicks": 1}, "right_click"),
        ({"action": "double_click", "button": "left", "clicks": "2"}, "double_click"),
        ({"action": "triple_click", "click_count": 3}, "triple_click"),
        ({"action": "rightclick", "button": "right"}, "right_click"),
    ],
)
def test_a_button_and_click_count_that_agree_with_the_name_are_accepted(item, kind):
    assert parse_action({**item, "coordinate": [1, 2]}, 1).kind == kind


@pytest.mark.parametrize(
    "item,message",
    [
        ({"action": "left_click", "button": "right"},
         "left_click clicks the left button once; to click the right button once, send right_click"),
        ({"action": "rightclick", "button": "left"},
         "right_click clicks the right button once; to click the left button once, send left_click"),
        ({"action": "left_click", "clicks": 2},
         "left_click clicks the left button once; to click the left button twice, send double_click"),
        ({"action": "double_click", "clicks": 1},
         "double_click clicks the left button twice; to click the left button once, send left_click"),
        ({"action": "double_click", "button": "right"},
         "double_click clicks the left button twice, and no action can click the right button twice "
         "(right_click clicks it once)"),
        ({"action": "right_click", "clicks": 2},
         "right_click clicks the right button once, and no action can click the right button twice"),
        ({"action": "click", "button": "middle", "clicks": 3},
         "no action can click the middle button three times (middle_click clicks it once)"),
        ({"action": "click", "button": "back"}, "`button` must be left, right or middle, not 'back'"),
        ({"action": "left_click", "button": 2}, "`button` must be left, right or middle, not 2"),
        ({"action": "click", "button": "wheel"},
         "`button` must be left, right or middle, not 'wheel' (for the middle button send middle_click; to scroll send scroll)"),
        ({"action": "click", "clicks": 4}, "`clicks` must be 1, 2 or 3 (left_click, double_click or triple_click)"),
        ({"action": "click", "click_count": 1.5},
         "`click_count` must be 1, 2 or 3 (left_click, double_click or triple_click)"),
        ({"action": "right_click", "clicks": "many"}, "`clicks` must be 1, 2 or 3 (left_click, double_click or triple_click)"),
    ],
)
def test_a_button_or_click_count_the_name_cannot_do_runs_nothing(item, message):
    """Ignoring them would run another click than the one asked for, e.g. a left click for a right one."""
    with pytest.raises(ActionError) as e:
        parse_actions([{"action": "wait", "duration": 0.1}, {**item, "coordinate": [300, 200]}])
    assert str(e.value) == f"action 2: {message}"


@pytest.mark.parametrize("kind", ["left_click_drag", "left_mouse_down", "left_mouse_up"])
def test_drags_and_hand_made_presses_take_only_the_left_button(kind):
    drag = {"start_coordinate": [1, 2], "coordinate": [3, 4]} if kind == "left_click_drag" else {}
    for button in (None, "", "left", " Left "):
        assert parse_action({"action": kind, "button": button, **drag}, 1).kind == kind
    for button in ("right", "middle", 1):
        with pytest.raises(ActionError) as e:
            parse_action({"action": kind, "button": button, **drag}, 1)
        assert str(e.value) == f"action 1: {kind} works only with the left button, not {button!r}"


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
    assert one(action="hold_key", text="shift", duration=2).brief() == "hold_key shift 2s"
    assert one(action="wait", duration=0.5).brief() == "wait 0.5s"


# ---- C12: several keys in one `key` text --------------------------------------------------
def keys(raw):
    return [(a.kind, a.combo.canonical(), a.repeat) for a in parse_actions(raw)]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Tab Tab", ["tab", "tab"]),
        ("ctrl+a ctrl+c", ["ctrl+a", "ctrl+c"]),
        ("Down Down Return", ["down", "down", "enter"]),
        ("  alt+F4\tEscape \n", ["alt+f4", "esc"]),
    ],
)
def test_a_key_text_with_several_keys_becomes_one_key_action_per_key_in_order(text, expected):
    """The standard computer-use tool accepts space-separated keys; the executor then sees ordinary key actions."""
    assert keys([{"action": "key", "text": text}]) == [("key", k, 1) for k in expected]


def test_the_keys_of_a_sequence_say_where_they_come_from():
    first, second = parse_actions([{"action": "key", "text": "Tab Return"}])
    assert first.brief() == 'key tab (1/2 of "Tab Return")'
    assert second.brief() == 'key enter (2/2 of "Tab Return")'
    assert first.text == "Tab" and second.text == "Return"


def test_repeat_repeats_the_whole_sequence():
    assert keys([{"action": "key", "text": "Tab Return", "repeat": 2}]) == [
        ("key", "tab", 1), ("key", "enter", 1), ("key", "tab", 1), ("key", "enter", 1)
    ]
    assert parse_actions([{"action": "key", "text": "Tab Return", "repeat": 2}])[3].brief() == (
        'key enter (4/4 of "Tab Return" x2)'
    )


def test_a_single_key_is_still_one_action_with_its_repeat():
    assert keys([{"action": "key", "text": "Down", "repeat": 5}]) == [("key", "down", 5)]
    assert parse_actions([{"action": "key", "text": "ctrl+s"}])[0].brief() == "key ctrl+s"


@pytest.mark.parametrize(
    "text,canonical",
    [("ctrl + a", "ctrl+a"), ("ctrl +shift+ s", "ctrl+shift+s"), ("Page Down", "pagedown"), ("caps lock", "capslock"),
     ("ctrl+Page Up", "ctrl+pageup")],
)
def test_spaces_inside_one_key_or_combination_do_not_split_it(text, canonical):
    assert keys([{"action": "key", "text": text}]) == [("key", canonical, 1)]


def test_a_multi_word_key_name_inside_a_sequence_stays_one_key():
    assert keys([{"action": "key", "text": "Page Down Page Down Return"}]) == [
        ("key", "pagedown", 1), ("key", "pagedown", 1), ("key", "enter", 1)
    ]


def test_an_unknown_key_in_a_sequence_is_named_with_the_sequence():
    message = refused([{"action": "wait", "duration": 0.1}, {"action": "key", "text": "Tab Foo Return"}])
    assert message == (
        "action 2: unknown key 'Foo' (in 'Tab Foo Return'). Use names like Return, Tab, Escape, ctrl+s, alt+F4; "
        "several keys pressed one after another are separated by spaces."
    )
    assert refused([{"action": "key", "text": "hello world"}]).startswith("action 1: unknown key 'hello' (in 'hello world')")


def test_the_action_limit_applies_after_a_sequence_is_split():
    ok = [{"action": "left_click", "coordinate": [1, 2]}, {"action": "key", "text": " ".join(["Tab"] * 11)}]
    assert len(parse_actions(ok)) == MAX_ACTIONS
    too_many = [{"action": "left_click", "coordinate": [1, 2]}, {"action": "key", "text": " ".join(["Tab"] * 12)}]
    assert refused(too_many) == (
        f"too many actions in one call ({MAX_ACTIONS + 1} after the key sequence in action 2 became one key action "
        f"per key); send at most {MAX_ACTIONS}. To press one key several times, use `repeat`."
    )
    two = [{"action": "key", "text": "Tab Tab Tab Tab Tab"}, {"action": "wait", "duration": 0.1},
           {"action": "key", "text": "Down Down Down Down Down Down", "repeat": 1}, {"action": "key", "text": "a b"}]
    assert refused(two).startswith("too many actions in one call (14 after the key sequences in actions 1, 3 and 4 became")


@pytest.mark.parametrize("field", ["repeat", "presses"])
def test_the_action_limit_counts_a_sequence_with_its_repeat_as_asked(field):
    """repeat 150 is above MAX_REPEAT (100); the message counts the 150 the model sent."""
    assert refused([{"action": "key", "text": "Tab Return", field: 150}]).startswith(
        "too many actions in one call (300 after the key sequence in action 1 became one key action per key)"
    )


def test_hold_key_holds_one_combination_and_refuses_several_keys():
    assert one(action="hold_key", text="ctrl + shift", duration=1).combo.canonical() == "ctrl+shift"
    with pytest.raises(ActionError) as e:
        one(action="hold_key", text="shift ctrl", duration=1)
    assert str(e.value) == (
        "action 1: hold_key holds one key or one combination (keys held together are joined with \"+\", "
        "e.g. \"ctrl+shift\"), not several keys one after another ('shift ctrl')"
    )


@pytest.mark.parametrize("field,value", [("presses", 3), ("repeat", 2), ("presses", "many")])
def test_hold_key_refuses_a_number_of_presses(field, value):
    """hold_key holds once: several presses would be silently dropped."""
    with pytest.raises(ActionError) as e:
        one(action="hold_key", text="shift", duration=1, **{field: value})
    assert str(e.value) == (
        f"action 1: hold_key holds the key down once, for `duration` seconds, so it takes no `{field}`; "
        "to press a key several times, send key with `repeat`"
    )


def test_hold_key_with_one_press_is_accepted():
    assert one(action="hold_key", text="shift", duration=1, presses=1, repeat=1).duration == 1


# ---- parser leftovers: pyautogui's `clicks` on scroll and `presses` on key -------------------
@pytest.mark.parametrize(
    "item,amount",
    [
        ({"scroll_direction": "down", "clicks": 5}, 5),
        ({"scroll_direction": "up", "clicks": "7"}, 7),
        ({"scroll_direction": "down", "clicks": -4}, 4),  # pyautogui scrolls down for a negative number
        ({"scroll_direction": "left", "clicks": -2}, 2),
        ({"scroll_direction": "down", "clicks": 5, "scroll_amount": 5}, 5),
        ({"scroll_direction": "down", "clicks": 3, "amount": 3}, 3),
    ],
)
def test_scroll_reads_pyautogui_clicks_as_wheel_clicks(item, amount):
    action = one(action="scroll", **item)
    assert action.amount == amount and action.limited_from is None


def test_scroll_clicks_above_the_limit_are_reduced_like_scroll_amount():
    action = one(action="scroll", scroll_direction="down", clicks=80)
    assert action.amount == MAX_SCROLL and action.brief() == (
        "scroll down 50 (limited from 80: the most for one scroll; send another scroll for more)"
    )


@pytest.mark.parametrize(
    "item,message",
    [
        ({"scroll_direction": "down", "clicks": 5, "scroll_amount": 3},
         "action 1: `scroll_amount` and `clicks` give different numbers of wheel clicks (3 and 5); send one, as `scroll_amount`"),
        ({"scroll_direction": "down", "clicks": 2, "amount": 6},
         "action 1: `amount` and `clicks` give different numbers of wheel clicks (6 and 2); send one, as `scroll_amount`"),
        ({"scroll_direction": "up", "clicks": -3},
         "action 1: `clicks` is negative, which scrolls down or left, but `scroll_direction` is up; "
         "send `scroll_amount` as a positive number of wheel clicks"),
        ({"scroll_direction": "down", "clicks": 0},
         "action 1: `clicks` must be a whole number of wheel clicks, at least 1 (at most 50 per scroll)"),
        ({"scroll_direction": "down", "clicks": 1.5},
         "action 1: `clicks` must be a whole number of wheel clicks, at least 1 (at most 50 per scroll)"),
        ({"scroll_direction": "down", "clicks": "lots"}, "action 1: `clicks` must be a number"),
    ],
)
def test_scroll_clicks_that_cannot_be_read_are_refused(item, message):
    with pytest.raises(ActionError) as e:
        one(action="scroll", **item)
    assert str(e.value) == message


@pytest.mark.parametrize("name", ["click_count", "clickCount", "num_clicks"])
def test_scroll_refuses_other_click_counts(name):
    """Only pyautogui's `clicks` is a number of wheel clicks; another click count would be dropped."""
    with pytest.raises(ActionError) as e:
        one(action="scroll", scroll_direction="down", **{name: 2})
    assert str(e.value) == f"action 1: scroll takes the number of wheel clicks as `scroll_amount`, not `{name}`"


@pytest.mark.parametrize(
    "item,repeat",
    [({"presses": 3}, 3), ({"presses": "2"}, 2), ({"presses": 4, "repeat": 4}, 4)],
)
def test_key_reads_pyautogui_presses_as_repeat(item, repeat):
    assert one(action="key", text="Down", **item).repeat == repeat


@pytest.mark.parametrize(
    "item,message",
    [
        ({"presses": 3, "repeat": 2},
         "action 1: `repeat` and `presses` give different numbers of presses (2 and 3); send one, as `repeat`"),
        ({"presses": 0}, "action 1: `presses` must be a whole number, at least 1 (at most 100 presses per key action)"),
        ({"presses": True}, "action 1: `presses` must be a number"),
    ],
)
def test_key_presses_that_cannot_be_read_are_refused(item, message):
    with pytest.raises(ActionError) as e:
        one(action="key", text="Down", **item)
    assert str(e.value) == message


def test_key_presses_above_the_limit_are_reduced_like_repeat():
    action = one(action="key", text="Down", presses=150)
    assert action.repeat == MAX_REPEAT and "limited from 150" in action.brief()


def test_presses_repeat_a_key_sequence_too():
    assert keys([{"action": "key", "text": "Tab Return", "presses": 2}]) == [
        ("key", "tab", 1), ("key", "enter", 1), ("key", "tab", 1), ("key", "enter", 1)
    ]


# ---- parser leftovers: a click while the left button is held ---------------------------------
@pytest.mark.parametrize(
    "between",
    [
        {"action": "left_click", "coordinate": [30, 30]},
        {"action": "left_click"},
        {"action": "double_click", "coordinate": [30, 30]},
        {"action": "right_click", "coordinate": [30, 30]},
        {"action": "middle_click"},
        {"action": "left_click_drag", "start_coordinate": [1, 1], "coordinate": [30, 30]},
    ],
)
def test_a_click_while_the_left_button_is_held_runs_nothing(between):
    message = refused([{"action": "mouse_move", "coordinate": [10, 10]}, {"action": "left_mouse_down"},
                       {"action": "mouse_move", "coordinate": [20, 20]}, between, {"action": "left_mouse_up"}])
    assert message == (
        f"action 4: {parse_action(between, 4).kind} presses a mouse button while the left button is held down "
        "(left_mouse_down in action 2); send left_mouse_up before it, and use mouse_move to move while the button is held"
    )


def test_keys_scrolls_and_waits_while_the_left_button_is_held_are_accepted():
    drag = [{"action": "mouse_move", "coordinate": [10, 10]}, {"action": "left_mouse_down"},
            {"action": "scroll", "scroll_direction": "down"}, {"action": "key", "text": "ctrl"},
            {"action": "wait", "duration": 0.2}, {"action": "mouse_move", "coordinate": [50, 50]},
            {"action": "left_mouse_up"}, {"action": "left_click", "coordinate": [60, 60]}]
    assert [a.kind for a in parse_actions(drag)] == [a["action"] for a in drag]
