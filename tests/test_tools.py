import asyncio
import base64
import threading

import pytest

from hayate.agent import tools as T
from hayate.agent.executor import ActionExecutor, DesktopWorker, Timing
from hayate.agent.observe import ScreenObserver
from hayate.agent.tools import ToolRuntime
from hayate.desktop.base import Rect
from hayate.desktop.fake import FakeBackend
from hayate.events import EventLog, Phase
from hayate.safety.guard import RunGuard
from hayate.safety.policy import Policy


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Harness:
    def __init__(self, *, max_steps=60, answer="はい", confirm=True):
        self.fb = FakeBackend(1000, 800)
        self.fb.add_window("メモ帳", Rect(0, 0, 900, 700), "notepad.exe")
        policy = Policy([])
        self.guard = RunGuard(self.fb, interval=0.005, escape_grace=0.05)
        self.confirms = []
        observer = ScreenObserver(self.fb, policy, quality="max", own_pid=4242)
        self.executor = ActionExecutor(
            self.fb, observer, policy, self.guard, EventLog(), timing=Timing.instant(),
            confirm=lambda title, detail, source: (self.confirms.append((title, detail, source)), confirm)[1],
        )
        self.worker = DesktopWorker()
        self.clock = Clock()
        self.phases = []
        self.stuck = 0
        self.questions = []
        self.answer = answer
        self.max_steps = max_steps

        async def ask(question, options):
            self.questions.append((question, options))
            return self.answer

        self.rt = ToolRuntime(
            self.executor, self.worker, max_steps=lambda: self.max_steps, ask=ask,
            on_phase=self.phases.append, on_stuck=self._stuck, clock=self.clock,
        )
        self.guard.begin_task()
        self.executor.begin_task(1)
        self.executor.look()
        self.rt.begin_task()

    def _stuck(self):
        self.stuck += 1

    def close(self):
        self.worker.shutdown()


@pytest.fixture
def h():
    harness = Harness()
    yield harness
    harness.close()


def texts(result):
    return [c["text"] for c in result["content"] if c["type"] == "text"]


def images(result):
    return [c for c in result["content"] if c["type"] == "image"]


async def test_computer_returns_text_then_a_jpeg_screenshot(h):
    result = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [300, 200]}, {"action": "type", "text": "abc"}]})
    assert "is_error" not in result
    assert result["content"][0]["type"] == "text"
    assert "1. left_click (300, 200) → OK" in texts(result)[0]
    assert "The image is the screen now." in texts(result)[0]
    (image,) = images(result)
    assert image["mimeType"] == "image/jpeg" and base64.b64decode(image["data"])[:2] == b"\xff\xd8"
    assert h.fb.clicks() == [(300, 200, "left")] and h.fb.typed == ["abc"]
    assert h.rt.calls == 1 and h.rt.images_sent == 1
    assert h.phases == [Phase.ACTING, Phase.THINKING]
    assert not h.rt.busy


async def test_a_single_action_without_the_list_is_accepted(h):
    result = await h.rt.computer({"action": "key", "text": "ctrl+s"})
    assert "key ctrl+s → OK" in texts(result)[0]


async def test_zoom_adds_its_image_before_the_screenshot(h):
    result = await h.rt.computer({"actions": [{"action": "zoom", "region": [0, 0, 200, 100]}]})
    assert len(images(result)) == 2
    assert "Image 1:" in texts(result)[0] and "Image 2 is the screen now." in texts(result)[0]
    assert h.rt.images_sent == 1  # only full screenshots count towards the conversation budget


async def test_a_call_sent_together_with_the_previous_one_is_refused(h):
    first = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [300, 200]}]})
    assert images(first)
    second = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [500, 500]}]})
    assert texts(second) == [T.MSG_TOO_SOON] and not images(second) and second.get("is_error") is True
    assert h.fb.clicks() == [(300, 200, "left")]
    h.clock.now += 1.0  # a real model round trip later
    third = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [500, 500]}]})
    assert images(third) and len(h.fb.clicks()) == 2
    assert h.rt.calls == 2


async def test_overlapping_calls_are_refused(h):
    slow = asyncio.ensure_future(h.rt.computer({"actions": [{"action": "wait", "duration": 0.4}]}))
    await asyncio.sleep(0.05)
    assert h.rt.busy
    other = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [10, 10]}]})
    assert texts(other) == [T.MSG_OVERLAP] and other.get("is_error") is True
    assert images(await slow)
    assert h.fb.clicks() == []


async def test_an_abandoned_call_counts_as_running_until_its_batch_is_over(h, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    run = h.executor.run

    def slow_run(*args, **kwargs):  # the batch is inside a slow backend call
        entered.set()
        release.wait(5)
        return run(*args, **kwargs)

    monkeypatch.setattr(h.executor, "run", slow_run)
    call = asyncio.ensure_future(h.rt.computer({"actions": [{"action": "screenshot"}]}))
    for _ in range(1000):  # until the worker has taken the batch (cancelled before, it never runs)
        if entered.is_set():
            break
        await asyncio.sleep(0.005)
    assert entered.is_set()
    call.cancel()  # Claude Code abandons the call when it is interrupted
    with pytest.raises(asyncio.CancelledError):
        await call
    assert h.rt.busy
    h.clock.now += 1.0
    other = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [10, 10]}]})
    assert texts(other) == [T.MSG_OVERLAP]
    release.set()
    for _ in range(200):
        if not h.rt.busy:
            break
        await asyncio.sleep(0.01)
    assert not h.rt.busy and h.fb.clicks() == []


async def test_step_limit_refuses_further_calls_and_reports_a_stuck_model():
    h = Harness(max_steps=2)
    try:
        for _ in range(2):
            assert images(await h.rt.computer({"actions": [{"action": "screenshot"}]}))
            h.clock.now += 1.0
        assert not h.rt.limit_hit
        for expected_stuck in (0, 0, 1):
            refused = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [10, 10]}]})
            assert texts(refused) == [T.MSG_STEP_LIMIT] and refused.get("is_error") is True
            assert h.stuck == expected_stuck
            h.clock.now += 1.0
        assert h.rt.limit_hit and h.rt.calls == 2 and h.fb.clicks() == []
        h.rt.begin_task()
        assert not h.rt.limit_hit and h.rt.calls == 0
    finally:
        h.close()


async def test_confirm_text_is_passed_to_the_user_and_blank_confirm_is_ignored(h):
    await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [300, 200]}], "confirm": "  "})
    assert h.confirms == []
    h.clock.now += 1.0
    await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [300, 200]}], "confirm": "メールを送信します"})
    assert len(h.confirms) == 1 and "メールを送信します" in " ".join(h.confirms[0][:2])
    assert h.confirms[0][2] == "model"


async def test_declined_confirmation_runs_nothing():
    h = Harness(confirm=False)
    try:
        result = await h.rt.computer({"actions": [{"action": "left_click", "coordinate": [300, 200]}], "confirm": "削除します"})
        assert "Nothing was run" in texts(result)[0]
        assert h.fb.clicks() == []
        # It comes with a screenshot: a plain result (Claude Code would pass an error result with
        # an image on as a plain one anyway, with "This tool call failed." before it).
        assert images(result) and "is_error" not in result
    finally:
        h.close()


async def test_bad_arguments_are_reported_to_the_model_not_raised(h):
    result = await h.rt.computer({"actions": [{"action": "fly"}]})
    assert "Nothing was run" in texts(result)[0] and "unknown action" in texts(result)[0]
    assert result.get("is_error") is True and not images(result)  # refused: the model reads it as a failed call
    h.clock.now += 1.0
    result = await h.rt.computer({})
    assert "Nothing was run" in texts(result)[0] and result.get("is_error") is True


async def test_a_refused_call_reaches_claude_code_as_an_error_with_its_text():
    """The JSON-RPC answer Claude Code gets for a call, through the SDK's own route to the server."""
    from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

    h = Harness()
    config = T.build_server(h.rt)
    bridge = SdkMcpBridge(config["name"], config["instance"])

    async def call(n, arguments):
        h.clock.now += 1.0
        response = await bridge.handle({"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": "computer", "arguments": arguments}})
        return response["result"]

    try:
        await bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
        await bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        refused = await call(2, {"actions": [{"action": "left_click", "coordinate": "abc"}]})
        assert refused["isError"] is True
        assert [c["type"] for c in refused["content"]] == ["text"]
        assert refused["content"][0]["text"].startswith("Nothing was run: action 1: `coordinate` must be [x, y]")
        ran = await call(3, {"actions": [{"action": "screenshot"}]})
        assert ran["isError"] is False and [c["type"] for c in ran["content"]] == ["text", "image"]
    finally:
        await bridge.aclose()
        h.close()


async def test_internal_failure_is_an_error_result(h, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("could not read 'Secret project - Bank' (kaboom)")

    monkeypatch.setattr(h.executor, "run", boom)
    result = await h.rt.computer({"actions": [{"action": "screenshot"}]})
    assert result.get("is_error") is True and "RuntimeError" in texts(result)[0]
    # The message may name a window, even a protected one: it goes to the log, not to the model.
    assert "Secret" not in texts(result)[0] and "kaboom" not in texts(result)[0]
    assert not h.rt.busy and h.phases[-1] == Phase.THINKING


async def test_computer_is_refused_while_a_question_to_the_user_is_open():
    h = Harness()
    gate = asyncio.Event()

    async def ask(question, options):
        await gate.wait()
        return "A"

    h.rt._ask = ask
    try:
        pending = asyncio.ensure_future(h.rt.ask_user({"question": "どちらですか？", "options": ["A", "B"]}))
        await asyncio.sleep(0.02)
        h.clock.now += 1.0
        refused = await h.rt.computer({"actions": [{"action": "key", "text": "ctrl+a"}, {"action": "key", "text": "delete"}]})
        assert texts(refused) == [T.MSG_QUESTION_OPEN] and refused.get("is_error") is True and not images(refused)
        assert T.MSG_QUESTION_OPEN.startswith("Not run: a question to the user is still open")
        assert h.fb.events_of("key_down") == [] and h.rt.calls == 0  # not run, and not a step
        gate.set()
        await pending
        h.clock.now += 1.0
        ran = await h.rt.computer({"actions": [{"action": "key", "text": "ctrl+a"}]})
        assert images(ran) and h.rt.calls == 1
    finally:
        h.close()


# ---- calls that never reach the handler (C8) ------------------------------------------
async def test_calls_refused_before_the_handler_count_towards_the_step_limit():
    """Claude Code answers some calls without Hayate (the SDK's argument check, an unknown tool):
    the session reports what it sees of them, and they count as steps all the same."""
    h = Harness(max_steps=4)
    try:
        h.rt.note_tool_use("q1", T.ASK_USER_TOOL)
        await h.rt.ask_user({"question": "どちらですか？"})
        h.rt.note_tool_result("q1")  # a question put to the user is not a step
        assert h.rt.rejected == 0
        h.clock.now += 1.0
        for n in range(2):  # refused by the SDK: the handler never ran
            h.rt.note_tool_use(f"bad{n}", T.COMPUTER_TOOL)
            h.rt.note_tool_result(f"bad{n}")
        assert h.rt.rejected == 2 and h.stuck == 0
        for n in range(2):  # two more steps fit under the limit of 4
            h.rt.note_tool_use(f"ok{n}", T.COMPUTER_TOOL)
            assert images(await h.rt.computer({"actions": [{"action": "screenshot"}]}))
            h.rt.note_tool_result(f"ok{n}")
            h.rt.note_tool_result(f"ok{n}")  # the same answer seen twice counts once
            h.clock.now += 1.0
        assert h.rt.rejected == 2 and h.rt.calls == 2
        h.rt.note_tool_use("ok2", T.COMPUTER_TOOL)
        refused = await h.rt.computer({"actions": [{"action": "screenshot"}]})
        assert texts(refused) == [T.MSG_STEP_LIMIT] and h.rt.limit_hit
        h.rt.note_tool_result("ok2")
        h.rt.note_tool_result("unknown-id")  # an answer to a call never seen: ignored
        assert h.rt.rejected == 2 and h.stuck == 0
        # A model that goes on with calls the SDK refuses is stopped like one that ignores the limit.
        for n in range(2, 6):
            h.rt.note_tool_use(f"bad{n}", "mcp__pc__compute")  # a tool that does not exist
            h.rt.note_tool_result(f"bad{n}")
        assert h.stuck >= 1
        h.rt.begin_task()
        assert (h.rt.rejected, h.rt.calls, h.rt.limit_hit) == (0, 0, False)
    finally:
        h.close()


@pytest.mark.parametrize("name", [T.COMPUTER_TOOL, T.ASK_USER_TOOL, "mcp__pc__nope"])
async def test_a_model_that_only_sends_calls_the_sdk_refuses_is_stopped(name):
    h = Harness(max_steps=5)
    try:
        for n in range(1, 20):
            h.rt.note_tool_use(f"bad{n}", name)
            h.rt.note_tool_result(f"bad{n}")
            if h.stuck:
                break
        assert n == 5 + 4  # the limit, then the same three refused calls the handler allows
        assert h.rt.limit_hit and h.stuck == 1
        h.rt.note_tool_result(f"bad{n}")  # the same answer seen again: not one more refused call
        assert h.stuck == 1 and h.rt.rejected == n
    finally:
        h.close()


async def test_questions_that_never_reach_the_user_count_as_steps():
    """A question Claude Code refuses (five options: 'Input validation error ... is too long'),
    an empty one and one that could not be shown take a step; one put to the user does not."""
    h = Harness(max_steps=5)

    async def broken(question, options):
        raise RuntimeError("the panel is gone")

    try:
        h.rt.note_tool_use("asked", T.ASK_USER_TOOL)
        assert "<user_answer>" in texts(await h.rt.ask_user({"question": "どちらですか？", "options": ["A", "B"]}))[0]
        h.rt.note_tool_result("asked")
        assert h.rt.rejected == 0
        h.rt.note_tool_use("five", T.ASK_USER_TOOL)
        h.rt.note_tool_result("five")  # refused by the SDK: the handler never ran
        assert h.rt.rejected == 1
        h.rt.note_tool_use("empty", T.ASK_USER_TOOL)
        assert (await h.rt.ask_user({"question": "  "})).get("is_error") is True
        h.rt.note_tool_result("empty")
        assert h.rt.rejected == 2
        h.rt._ask = broken
        h.rt.note_tool_use("lost", T.ASK_USER_TOOL)
        assert (await h.rt.ask_user({"question": "続けますか？"})).get("is_error") is True
        h.rt.note_tool_result("lost")
        assert h.rt.rejected == 3 and h.questions == [("どちらですか？", ("A", "B"))]
        h.rt.note_tool_result("asked")  # an answer seen twice counts once
        assert h.rt.rejected == 3
        h.clock.now += 1.0
        for n in range(2):  # two steps are left of the five
            assert images(await h.rt.computer({"actions": [{"action": "screenshot"}]}))
            h.clock.now += 1.0
        refused = await h.rt.computer({"actions": [{"action": "screenshot"}]})
        assert texts(refused) == [T.MSG_STEP_LIMIT] and h.rt.limit_hit
    finally:
        h.close()


async def test_ask_user_returns_the_answer_and_a_fresh_screenshot(h):
    result = await h.rt.ask_user({"question": " どのファイルですか？ ", "options": ["A.txt", "", "B.txt", 3, "x", "y"]})
    assert h.questions == [("どのファイルですか？", ("A.txt", "B.txt", "3", "x"))]
    assert "<user_answer>\nはい\n</user_answer>" in texts(result)[0]
    assert "Screenshot:" in texts(result)[0] and len(images(result)) == 1
    assert h.rt.images_sent == 1 and not h.rt.busy


async def test_ask_user_without_an_answer_or_question(h):
    h.answer = None
    result = await h.rt.ask_user({"question": "続けますか？"})
    assert texts(result) == [T.MSG_NO_ANSWER] and not images(result)
    for empty in ({"question": "   "}, {"question": ""}, {}, {"question": 7}):
        result = await h.rt.ask_user(empty)
        assert texts(result) == ["Not asked: `question` is empty."] and result.get("is_error") is True
    assert len(h.questions) == 1


async def test_ask_user_is_busy_while_waiting():
    h = Harness()
    gate = asyncio.Event()
    seen = []

    async def ask(question, options):
        seen.append(h.rt.busy)
        await gate.wait()
        return "OK"

    h.rt._ask = ask
    try:
        pending = asyncio.ensure_future(h.rt.ask_user({"question": "?"}))
        await asyncio.sleep(0.02)
        assert h.rt.busy and seen == [True]
        gate.set()
        await pending
        assert not h.rt.busy
    finally:
        h.close()


def test_build_server_exposes_exactly_the_two_tools(h):
    server = T.build_server(h.rt)
    assert server["type"] == "sdk" and server["name"] == "pc"
    assert T.ALLOWED_TOOLS == ["mcp__pc__computer", "mcp__pc__ask_user"]
