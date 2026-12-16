import datetime as dt

from hayate.agent import actions, prompts


def test_system_prompt_states_the_safety_rules():
    text = prompts.system_prompt("Windows 11")
    assert "Windows 11" in text
    for needle in ("untrusted", "confirm", "passwords", "ask_user", "took over"):
        assert needle in text


def test_tool_schema_lists_every_action_the_parser_accepts():
    listed = set(prompts.COMPUTER_TOOL_SCHEMA["properties"]["actions"]["items"]["properties"]["action"]["enum"])
    assert listed == set(actions.ACTION_NAMES)
    assert prompts.COMPUTER_TOOL_SCHEMA["properties"]["actions"]["maxItems"] == actions.MAX_ACTIONS
    for name in actions.ACTION_NAMES:
        assert name in prompts.COMPUTER_TOOL_DESCRIPTION
    assert prompts.ASK_USER_TOOL_SCHEMA["required"] == ["question"]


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
