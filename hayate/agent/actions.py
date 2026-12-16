"""The action vocabulary the model uses, and validation of what it sends.

Names and parameters follow Anthropic's computer-use toolset (``left_click``,
``scroll_direction``, ``start_coordinate`` ...), because that is the vocabulary Claude is
trained on. A few desktop conveniences are added (``open``, ``focus_window``, clipboard).
Everything is validated before the first action of a batch runs, so a malformed request
never leaves a half-executed batch behind.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ..desktop.keys import MODIFIERS, KeyCombo, KeyParseError, normalize_key, parse_combo

MAX_ACTIONS = 12
MAX_TYPE_CHARS = 10_000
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

_ALIASES = {
    "click": "left_click", "leftclick": "left_click", "rightclick": "right_click", "doubleclick": "double_click",
    "drag": "left_click_drag", "move": "mouse_move", "hover": "mouse_move", "press": "key", "keypress": "key",
    "sleep": "wait", "launch": "open", "open_app": "open", "open_application": "open", "open_url": "open",
    "focus": "focus_window", "activate_window": "focus_window", "switch_window": "focus_window",
    "get_clipboard": "read_clipboard", "set_clipboard": "write_clipboard",
}
_DIRECTIONS = {"up", "down", "left", "right"}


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
        return " ".join(parts)


def _pt(p: tuple[float, float] | None) -> str:
    return "(?)" if p is None else f"({p[0]:g}, {p[1]:g})"


def _numbers(value: Any, count: int, name: str, index: int) -> tuple[float, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [v for v in value.replace("(", "").replace(")", "").replace("[", "").replace("]", "").split(",")]
    if isinstance(value, dict) and count == 2 and "x" in value and "y" in value:
        value = [value["x"], value["y"]]
    if not isinstance(value, (list, tuple)) or len(value) != count:
        raise ActionError(f"action {index}: `{name}` must be a list of {count} numbers")
    try:
        out = tuple(float(v) for v in value)
    except (TypeError, ValueError):
        raise ActionError(f"action {index}: `{name}` must be a list of {count} numbers") from None
    if any(v != v or v in (float("inf"), float("-inf")) for v in out):
        raise ActionError(f"action {index}: `{name}` has an invalid number")
    return out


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
        if name in item and item[name] is not None:
            try:
                return float(item[name])
            except (TypeError, ValueError):
                raise ActionError(f"action {index}: `{name}` must be a number") from None
    return default


def _text(item: dict, index: int, kind: str, *, required: bool = True) -> str | None:
    value = item.get("text")
    if value is None:
        for alt in ("target", "value", "keys", "key", "title", "name", "url", "path"):
            if kind in ("open", "focus_window", "key", "hold_key") and isinstance(item.get(alt), str):
                value = item[alt]
                break
    if value is None:
        if required:
            raise ActionError(f"action {index}: `{kind}` needs `text`")
        return None
    if not isinstance(value, str):
        value = str(value)
    if required and value == "":
        raise ActionError(f"action {index}: `text` is empty")
    return value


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

    if kind in NO_ARG_ACTIONS:
        return Action(kind)

    if kind in CLICKS:
        coord = _numbers(item["coordinate"], 2, "coordinate", index) if item.get("coordinate") is not None else None
        return Action(kind, coordinate=coord, modifiers=_modifiers(item.get("text"), index))

    if kind == "mouse_move":
        if item.get("coordinate") is None:
            raise ActionError(f"action {index}: `mouse_move` needs `coordinate`")
        return Action(kind, coordinate=_numbers(item["coordinate"], 2, "coordinate", index))

    if kind == "left_click_drag":
        if item.get("start_coordinate") is None or item.get("coordinate") is None:
            raise ActionError(f"action {index}: `left_click_drag` needs `start_coordinate` and `coordinate`")
        return Action(
            kind,
            start_coordinate=_numbers(item["start_coordinate"], 2, "start_coordinate", index),
            coordinate=_numbers(item["coordinate"], 2, "coordinate", index),
            modifiers=_modifiers(item.get("text"), index),
        )

    if kind == "scroll":
        direction = item.get("scroll_direction") or item.get("direction")
        if not isinstance(direction, str) or direction.lower() not in _DIRECTIONS:
            raise ActionError(f"action {index}: `scroll_direction` must be up, down, left or right")
        amount = _number(item, ("scroll_amount", "amount"), 3, index)
        if amount is None or amount != int(amount) or not 1 <= amount <= MAX_SCROLL:
            raise ActionError(f"action {index}: `scroll_amount` must be a whole number from 1 to {MAX_SCROLL}")
        coord = _numbers(item["coordinate"], 2, "coordinate", index) if item.get("coordinate") is not None else None
        return Action(
            kind, coordinate=coord, direction=direction.lower(), amount=int(amount),
            modifiers=_modifiers(item.get("text"), index),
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
            if repeat is None or repeat != int(repeat) or not 1 <= repeat <= MAX_REPEAT:
                raise ActionError(f"action {index}: `repeat` must be a whole number from 1 to {MAX_REPEAT}")
            return Action(kind, text=text, combo=combo, repeat=int(repeat))
        duration = _number(item, ("duration",), None, index)
        if duration is None or not 0 < duration <= MAX_HOLD:
            raise ActionError(f"action {index}: `duration` must be seconds, more than 0 and at most {MAX_HOLD:g}")
        return Action(kind, text=text, combo=combo, duration=duration)

    if kind == "wait":
        duration = _number(item, ("duration", "seconds"), 1.0, index)
        if duration is None or not 0 < duration <= MAX_WAIT:
            raise ActionError(f"action {index}: `duration` must be seconds, more than 0 and at most {MAX_WAIT:g}")
        return Action(kind, duration=duration)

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


def parse_actions(raw: Any) -> list[Action]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raise ActionError("`actions` must be a list of action objects") from None
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ActionError("`actions` must be a non-empty list of action objects")
    if len(raw) > MAX_ACTIONS:
        raise ActionError(f"too many actions in one call ({len(raw)}); send at most {MAX_ACTIONS}")
    return [parse_action(item, i) for i, item in enumerate(raw, start=1)]
