import datetime as dt

from hayate.agent import actions, prompts


def test_system_prompt_states_the_safety_rules():
    text = prompts.system_prompt("Windows 11")
    assert "Windows 11" in text
    for needle in ("untrusted", "confirm", "passwords", "ask_user", "took over"):
        assert needle in text


def test_tool_schema_lists_every_action_the_parser_accepts():
    listed = prompts.COMPUTER_TOOL_SCHEMA["properties"]["actions"]["items"]["properties"]["action"]["enum"]
    assert listed == list(actions.ACTION_NAMES)
    for name in actions.ACTION_NAMES:
        assert name in prompts.COMPUTER_TOOL_DESCRIPTION
    assert prompts.ASK_USER_TOOL_SCHEMA["required"] == ["question"]


def _checks(schema: dict, path: str = "") -> dict[str, dict]:
    """Every keyword of the schema that can refuse a call, by where it sits."""
    found: dict[str, dict] = {}
    own = {k: v for k, v in schema.items() if k not in ("description", "properties", "items")}
    if own:
        found[path or "/"] = own
    for name, sub in schema.get("properties", {}).items():
        found.update(_checks(sub, f"{path}/{name}"))
    if "items" in schema:
        found.update(_checks(schema["items"], f"{path}[]"))
    return found


def test_the_sdk_checks_only_what_hayate_cannot_explain_better():
    """The Agent SDK refuses a call that breaks the schema before Hayate sees it, with a message
    that names neither the action nor the parameter (and the call is not counted as a step).
    So the schema keeps only the action names and the type of `confirm` (any other value would
    be ignored and the call would run without asking); tests/test_tool_contract.py shows what
    the model reads."""
    assert _checks(prompts.COMPUTER_TOOL_SCHEMA) == {
        "/": {"type": "object"},
        "/actions[]/action": {"type": "string", "enum": list(actions.ACTION_NAMES)},
        "/confirm": {"type": ["string", "null"]},
    }


def test_the_description_states_the_limits_and_how_to_drag_by_hand():
    text = prompts.COMPUTER_TOOL_DESCRIPTION
    assert f"(at most {actions.MAX_ACTIONS})" in text
    assert f"`scroll_amount` (wheel clicks, default 3, at most {actions.MAX_SCROLL})" in text
    assert f"optional `repeat` (at most {actions.MAX_REPEAT})" in text
    assert f"`duration` in seconds (at most {actions.MAX_HOLD:g})" in text
    assert f"`duration` in seconds (default 1, at most {actions.MAX_WAIT:g} per wait" in text
    assert "reduced to the limit, and the result line says so" in text
    assert "Both go in the same call, because nothing stays held between calls" in text
    assert "no `coordinate`: move there with mouse_move first" in text
    items = prompts.COMPUTER_TOOL_SCHEMA["properties"]["actions"]["items"]["properties"]
    assert f"from 1 to {actions.MAX_SCROLL}" in items["scroll_amount"]["description"]
    assert f"from 1 to {actions.MAX_REPEAT}" in items["repeat"]["description"]
    assert f"at most {actions.MAX_WAIT:g}" in items["duration"]["description"]
    assert f"at most {actions.MAX_HOLD:g}" in items["duration"]["description"]


def test_request_text_layout():
    now = dt.datetime(2026, 12, 16, 9, 5)  # a Wednesday
    text = prompts.request_text("  メモ帳を開いて \n", "Screenshot: 1459x821 px", now=now)
    assert text.startswith("<user_request>\nメモ帳を開いて\n</user_request>")
    assert "Now: 2026-12-16 (水) 09:05\nScreenshot: 1459x821 px" in text
    assert "Earlier in this session" not in text


def test_request_text_recap_is_short():
    recap = [("メモ帳を開いて", "開きました"), ("x" * 500, ""), ("保存して", "保存\nしました")]
    text = prompts.request_text("続けて", "state", recap=recap)
    head = text.split("<user_request>")[0]
    assert "- User: メモ帳を開いて\n  You: 開きました" in head
    assert "x" * 199 + "…" in head and "x" * 201 not in head
    assert "  You: 保存 しました" in head
