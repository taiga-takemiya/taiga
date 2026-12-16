"""The action vocabulary the model uses, and validation of what it sends.

Names and parameters follow Anthropic's computer-use toolset (``left_click``,
``scroll_direction``, ``start_coordinate`` ...), because that is the vocabulary Claude is
trained on. A few desktop conveniences are added (``open``, ``focus_window``, clipboard).
Everything is validated before the first action of a batch runs, so a malformed request
never leaves a half-executed batch behind.

The Agent SDK checks the arguments against the tool's JSON schema
(``prompts.COMPUTER_TOOL_SCHEMA``) before they arrive here, and its messages name neither
the action nor the parameter. The schema therefore checks only the action names (and
``confirm``): everything else is judged here, and these messages are what the model reads.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from ..desktop.keys import MODIFIERS, KeyCombo, KeyParseError, normalize_key, parse_combo

MAX_ACTIONS = 12
MAX_TYPE_CHARS = 10_000
#: Above these limits the action runs at the limit, and its result line says so.
MAX_SCROLL = 50
MAX_REPEAT = 100
MAX_WAIT = 15.0
MAX_HOLD = 10.0

#: action name -> (mouse button, click count)
CLICKS: dict[str, tuple[str, int]] = {
    "left_click": ("left", 1),
    "right_click": ("right", 1),
    "middle_click": ("middle", 1),
    "double_click": ("left", 2),
    "triple_click": ("left", 3),
}

NO_ARG_ACTIONS = {"screenshot", "cursor_position", "left_mouse_down", "left_mouse_up", "read_clipboard"}
ACTION_NAMES: tuple[str, ...] = (
    *CLICKS, "left_click_drag", "mouse_move", "left_mouse_down", "left_mouse_up", "scroll",
    "type", "key", "hold_key", "wait", "screenshot", "zoom", "cursor_position",
    "open", "focus_window", "read_clipboard", "write_clipboard",
)

#: actions that never change the desktop (used by the "confirm every step" mode)
PASSIVE_ACTIONS = {"screenshot", "zoom", "cursor_position", "wait"}

#: actions that take one position, as `coordinate` (left_click_drag takes two)
POINT_ACTIONS = frozenset({*CLICKS, "mouse_move", "scroll"})
#: other names models give `coordinate`; `x` with `y` is read the same way
_COORDINATE_NAMES = ("coordinates", "position", "point", "location")
#: every key that carries a position
_POSITION_KEYS = ("coordinate", "start_coordinate", "x", "y", *_COORDINATE_NAMES)
#: why an action that takes no position has none, and what to do instead ({at}: the position given)
_NO_POSITION: dict[str, tuple[str, str]] = {
    "left_mouse_down": ("acts at the current pointer position", "send mouse_move to {at} before it in the same call"),
    "left_mouse_up": ("acts at the current pointer position", "send mouse_move to {at} before it in the same call"),
    "type": ("types where the keyboard focus is", "click the field first"),
    "key": ("acts where the keyboard focus is", "click the window or field first if needed"),
    "hold_key": ("acts where the keyboard focus is", "click the window or field first if needed"),
    "zoom": ("enlarges the area given as `region` = [x0, y0, x1, y1]", ""),
    "cursor_position": ("only reports where the pointer is", "use mouse_move to move it"),
    "screenshot": ("only returns a fresh screenshot", "use zoom with `region` for a closer look at an area"),
    "wait": ("only waits", ""),
    "open": ("opens what `text` names", ""),
    "focus_window": ("brings forward the window that `text` names", ""),
    "read_clipboard": ("only reads the clipboard", ""),
    "write_clipboard": ("only sets the clipboard text", ""),
}
#: the note brief() adds when a value was above its limit ({}: the value asked for)
_LIMITED = {
    "wait": "(limited from {:g}s: the longest single wait; send another wait if needed)",
    "hold_key": "(limited from {:g}s: the longest hold)",
    "scroll": "(limited from {:g}: the most for one scroll; send another scroll for more)",
    "key": "(limited from {:g}: the most presses for one key action; send another key action for more)",
}
_PAIR_ADVICE = (
    "Send mouse_move, left_mouse_down, the mouse_move steps and left_mouse_up together in one call, "
    "or use left_click_drag."
)

_ALIASES = {
    "click": "left_click", "leftclick": "left_click", "rightclick": "right_click", "doubleclick": "double_click",
    "drag": "left_click_drag", "move": "mouse_move", "hover": "mouse_move", "press": "key", "keypress": "key",
    "sleep": "wait", "launch": "open", "open_app": "open", "open_application": "open", "open_url": "open",
    "focus": "focus_window", "activate_window": "focus_window", "switch_window": "focus_window",
    "get_clipboard": "read_clipboard", "set_clipboard": "write_clipboard",
}
_DIRECTIONS = {"up", "down", "left", "right"}
_SHAPES = {2: "[x, y]", 4: "[x0, y0, x1, y1]"}


class ActionError(ValueError):
    """The request is malformed. The message is written for the model."""


@dataclass(frozen=True)
class Action:
    kind: str
    coordinate: tuple[float, float] | None = None
    start_coordinate: tuple[float, float] | None = None
    text: str | None = None
    direction: str | None = None
    amount: int = 0
    repeat: int = 1
    duration: float = 0.0
    region: tuple[float, float, float, float] | None = None
    modifiers: tuple[str, ...] = ()
    combo: KeyCombo | None = None
    #: what the model asked for when that was above the limit; the duration, scroll amount
    #: or repeat count above is then the limit
    limited_from: float | None = None

    def brief(self) -> str:
        """Compact echo of the action for the result text sent back to the model."""
        parts = [self.kind]
        if self.start_coordinate is not None:
            parts.append(f"{_pt(self.start_coordinate)}→{_pt(self.coordinate)}")
        elif self.coordinate is not None:
            parts.append(_pt(self.coordinate))
        if self.kind == "scroll":
            parts.append(f"{self.direction} {self.amount}")
        elif self.kind in ("key", "hold_key") and self.combo is not None:
            parts.append(self.combo.canonical() + (f" x{self.repeat}" if self.repeat > 1 else ""))
            if self.kind == "hold_key":
                parts.append(f"{self.duration:g}s")
        elif self.kind in ("type", "write_clipboard") and self.text is not None:
            shown = self.text if len(self.text) <= 30 else self.text[:29] + "…"
            parts.append(json.dumps(shown, ensure_ascii=False))
        elif self.kind in ("open", "focus_window") and self.text:
            parts.append(json.dumps(self.text, ensure_ascii=False))
        elif self.kind == "wait":
            parts.append(f"{self.duration:g}s")
        elif self.kind == "zoom" and self.region is not None:
            parts.append("(" + ", ".join(f"{v:g}" for v in self.region) + ")")
        if self.modifiers:
            parts.append("+".join(self.modifiers))
        if self.limited_from is not None and self.kind in _LIMITED:
            parts.append(_LIMITED[self.kind].format(self.limited_from))
        return " ".join(parts)


def _pt(p: tuple[float, float] | None) -> str:
    return "(?)" if p is None else f"({p[0]:g}, {p[1]:g})"


def _finite(value: Any) -> float | None:
    """``value`` as a finite number (a number written as text counts), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _numbers(value: Any, count: int, name: str, index: int) -> tuple[float, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [v for v in value.replace("(", "").replace(")", "").replace("[", "").replace("]", "").split(",")]
    if isinstance(value, dict) and count == 2 and "x" in value and "y" in value:
        value = [value["x"], value["y"]]
    wrong = ActionError(f"action {index}: `{name}` must be {_SHAPES[count]}, a list of {count} numbers")
    if not isinstance(value, (list, tuple)) or len(value) != count:
        raise wrong
    out = tuple(_finite(v) for v in value)
    if any(v is None for v in out):
        raise wrong
    return out  # type: ignore[return-value]


def _modifiers(value: Any, index: int) -> tuple[str, ...]:
    if value in (None, ""):
        return ()
    if not isinstance(value, str):
        raise ActionError(f"action {index}: `text` must be modifier keys such as \"ctrl\" or \"ctrl+shift\"")
    found: list[str] = []
    for token in value.split("+"):
        try:
            key = normalize_key(token)
        except KeyParseError:
            raise ActionError(f"action {index}: {token!r} is not a modifier key") from None
        if key not in MODIFIERS:
            raise ActionError(f"action {index}: {token!r} is not a modifier key (use shift, ctrl, alt or super)")
        if key not in found:
            found.append(key)
    return tuple(m for m in MODIFIERS if m in found)


def _number(item: dict, names: tuple[str, ...], default: float | None, index: int) -> float | None:
    for name in names:
        if item.get(name) is not None:
            number = _finite(item[name])
            if number is None:
                raise ActionError(f"action {index}: `{name}` must be a number")
            return number
    return default


def _limited(value: float, limit: float) -> tuple[float, float | None]:
    """(value to use, what was asked for when that was above the limit)."""
    return (limit, value) if value > limit else (value, None)


def _text(item: dict, index: int, kind: str, *, required: bool = True) -> str | None:
    value = item.get("text")
    if value is None and kind in ("open", "focus_window", "key", "hold_key"):
        for alt in ("target", "value", "keys", "key", "title", "name", "url", "path"):
            if isinstance(item.get(alt), str):
                value = item[alt]
                break
    if value is None:
        if required:
            raise ActionError(f"action {index}: `{kind}` needs `text`")
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ActionError(f"action {index}: `text` must be a string")
    if not isinstance(value, str):
        value = str(value)  # a number the model did not put in quotes
    if required and value == "":
        raise ActionError(f"action {index}: `text` is empty")
    return value


def _given(item: dict, key: str) -> bool:
    return item.get(key) is not None


def _point(item: dict, index: int) -> tuple[float, float] | None:
    """The one position of a click, mouse_move or scroll, or the end of a drag.

    `coordinate` is the documented name. `coordinates`, `position`, `point`, `location` and
    `x` with `y` can only mean the same, so they are read the same way; a position is never
    dropped.
    """
    found: list[tuple[str, tuple[float, ...]]] = []
    for name in ("coordinate", *_COORDINATE_NAMES):
        if _given(item, name):
            try:
                found.append((f"`{name}`", _numbers(item[name], 2, name, index)))
            except ActionError as e:
                raise (e if name == "coordinate" else ActionError(f"{e}; the usual name is `coordinate`")) from None
    if _given(item, "x") or _given(item, "y"):
        x, y = _finite(item.get("x")), _finite(item.get("y"))
        if x is None or y is None:
            raise ActionError(f"action {index}: give the position as `coordinate`: [x, y] (`x` and `y` must both be numbers)")
        found.append(("`x`/`y`", (x, y)))
    if not found:
        return None
    point = found[0][1]
    if any(other != point for _, other in found[1:]):
        names = " and ".join(name for name, _ in found)
        raise ActionError(f"action {index}: {names} give different positions; send one, as `coordinate`: [x, y]")
    return point  # type: ignore[return-value]


def _refuse_position(item: dict, index: int, kind: str) -> None:
    """An action that acts where the pointer or the keyboard focus already is gets no position."""
    given = [key for key in _POSITION_KEYS if _given(item, key)]
    if not given:
        return
    key = "x`/`y" if given[0] in ("x", "y") and {"x", "y"} <= set(given) else given[0]
    reason, advice = _NO_POSITION.get(kind, ("takes no position", ""))
    if "{at}" in advice:
        try:
            point = _point(item, index)
        except ActionError:
            point = None
        advice = advice.format(at=f"[{point[0]:g}, {point[1]:g}]" if point else "[x, y]")
    raise ActionError(f"action {index}: {kind} {reason}, so it takes no `{key}`" + (f": {advice}" if advice else ""))


def parse_action(item: Any, index: int) -> Action:
    if isinstance(item, str):
        try:
            item = json.loads(item)
        except ValueError:
            raise ActionError(f"action {index} must be an object like {{\"action\": \"left_click\", ...}}") from None
    if not isinstance(item, dict):
        raise ActionError(f"action {index} must be an object like {{\"action\": \"left_click\", ...}}")
    raw_kind = item.get("action") or item.get("type") or item.get("name")
    if not isinstance(raw_kind, str) or not raw_kind.strip():
        raise ActionError(f"action {index} has no `action` name")
    kind = raw_kind.strip().lower().replace("-", "_").replace(" ", "_")
    kind = _ALIASES.get(kind, kind)
    if kind not in ACTION_NAMES:
        raise ActionError(f"action {index}: unknown action {raw_kind!r}. Known: {', '.join(ACTION_NAMES)}")

    if kind in POINT_ACTIONS and _given(item, "start_coordinate"):
        raise ActionError(
            f"action {index}: `start_coordinate` is only for left_click_drag; {kind} takes one position, `coordinate`: [x, y]"
        )
    if kind not in POINT_ACTIONS and kind != "left_click_drag":
        _refuse_position(item, index, kind)

    if kind in NO_ARG_ACTIONS:
        return Action(kind)

    if kind in CLICKS:
        return Action(kind, coordinate=_point(item, index), modifiers=_modifiers(item.get("text"), index))

    if kind == "mouse_move":
        coordinate = _point(item, index)
        if coordinate is None:
            raise ActionError(f"action {index}: `mouse_move` needs `coordinate`: [x, y]")
        return Action(kind, coordinate=coordinate)

    if kind == "left_click_drag":
        # Only the end may be spelled differently: a lone position could be either end.
        both = ActionError(
            f"action {index}: `left_click_drag` needs `start_coordinate` (where the drag starts) "
            "and `coordinate` (where it ends), each [x, y]"
        )
        if not _given(item, "start_coordinate"):
            raise both
        start = _numbers(item["start_coordinate"], 2, "start_coordinate", index)
        end = _point(item, index)
        if end is None:
            raise both
        return Action(kind, start_coordinate=start, coordinate=end, modifiers=_modifiers(item.get("text"), index))

    if kind == "scroll":
        direction = item.get("scroll_direction") or item.get("direction")
        if not isinstance(direction, str) or direction.strip().lower() not in _DIRECTIONS:
            raise ActionError(f"action {index}: `scroll_direction` must be up, down, left or right")
        amount = _number(item, ("scroll_amount", "amount"), 3, index)
        assert amount is not None
        if amount != int(amount) or amount < 1:
            raise ActionError(
                f"action {index}: `scroll_amount` must be a whole number of wheel clicks, at least 1 "
                f"(at most {MAX_SCROLL} per scroll)"
            )
        amount, limited_from = _limited(amount, MAX_SCROLL)
        return Action(
            kind, coordinate=_point(item, index), direction=direction.strip().lower(), amount=int(amount),
            modifiers=_modifiers(item.get("text"), index), limited_from=limited_from,
        )

    if kind == "type":
        text = _text(item, index, kind)
        assert text is not None
        if len(text) > MAX_TYPE_CHARS:
            raise ActionError(f"action {index}: text is too long ({len(text)} characters, limit {MAX_TYPE_CHARS})")
        return Action(kind, text=text)

    if kind in ("key", "hold_key"):
        text = _text(item, index, kind)
        assert text is not None
        try:
            combo = parse_combo(text)
        except KeyParseError as e:
            raise ActionError(f"action {index}: {e}. Use names like Return, Tab, Escape, ctrl+s, alt+F4.") from None
        if kind == "key":
            repeat = _number(item, ("repeat",), 1, index)
            assert repeat is not None
            if repeat != int(repeat) or repeat < 1:
                raise ActionError(
                    f"action {index}: `repeat` must be a whole number, at least 1 (at most {MAX_REPEAT} presses per key action)"
                )
            repeat, limited_from = _limited(repeat, MAX_REPEAT)
            return Action(kind, text=text, combo=combo, repeat=int(repeat), limited_from=limited_from)
        duration = _number(item, ("duration",), None, index)
        if duration is None:
            raise ActionError(f"action {index}: `hold_key` needs `duration` in seconds (at most {MAX_HOLD:g})")
        if duration <= 0:
            raise ActionError(f"action {index}: `duration` must be more than 0 seconds")
        duration, limited_from = _limited(duration, MAX_HOLD)
        return Action(kind, text=text, combo=combo, duration=duration, limited_from=limited_from)

    if kind == "wait":
        duration = _number(item, ("duration", "seconds"), 1.0, index)
        assert duration is not None
        if duration <= 0:
            raise ActionError(
                f"action {index}: `duration` must be more than 0 seconds (a single wait lasts at most {MAX_WAIT:g})"
            )
        duration, limited_from = _limited(duration, MAX_WAIT)
        return Action(kind, duration=duration, limited_from=limited_from)

    if kind == "zoom":
        if item.get("region") is None:
            raise ActionError(f"action {index}: `zoom` needs `region` as [x0, y0, x1, y1]")
        region = _numbers(item["region"], 4, "region", index)
        if abs(region[2] - region[0]) < 2 or abs(region[3] - region[1]) < 2:
            raise ActionError(f"action {index}: `region` is empty")
        return Action(kind, region=region)  # type: ignore[arg-type]

    # open, focus_window, write_clipboard
    text = _text(item, index, kind, required=kind != "write_clipboard")
    if kind == "write_clipboard":
        if text is None:
            raise ActionError(f"action {index}: `write_clipboard` needs `text`")
        if len(text) > MAX_TYPE_CHARS * 10:
            raise ActionError(f"action {index}: text is too long")
    return Action(kind, text=text)


def _check_button_pairs(actions: list[Action]) -> None:
    """left_mouse_down and left_mouse_up come in pairs within one call.

    The executor lets go of every button when a call ends, so a press left open would act
    as a click and the release sent in the next call would find nothing held.
    """
    pressed_at: int | None = None
    for index, action in enumerate(actions, start=1):
        if action.kind == "left_mouse_down":
            if pressed_at is not None:
                raise ActionError(
                    f"action {index}: the left button is already down (action {pressed_at}); "
                    "send left_mouse_up before pressing it again"
                )
            pressed_at = index
        elif action.kind == "left_mouse_up":
            if pressed_at is None:
                raise ActionError(
                    f"action {index}: left_mouse_up needs a left_mouse_down earlier in the same call: "
                    f"nothing stays held between calls. {_PAIR_ADVICE}"
                )
            pressed_at = None
    if pressed_at is not None:
        raise ActionError(
            f"action {pressed_at}: left_mouse_down needs a left_mouse_up later in the same call: "
            f"nothing stays held between calls, so the press would end as a click. {_PAIR_ADVICE}"
        )


def parse_actions(raw: Any) -> list[Action]:
    if raw is None:
        raise ActionError('`actions` is missing: send the actions as a list, e.g. {"actions": [{"action": "screenshot"}]}')
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ActionError("`actions` must be a list of action objects") from None
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise ActionError("`actions` must be a list of action objects")
    if not raw:
        raise ActionError("`actions` is empty: send at least one action")
    if len(raw) > MAX_ACTIONS:
        raise ActionError(f"too many actions in one call ({len(raw)}); send at most {MAX_ACTIONS}")
    actions = [parse_action(item, i) for i, item in enumerate(raw, start=1)]
    _check_button_pairs(actions)
    return actions
