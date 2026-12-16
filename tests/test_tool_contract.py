"""What the model reads when it gets a `computer` call wrong.

The calls go to the server that hayate.agent.tools.build_server() hands the Agent SDK, the
way the CLI's calls reach it: as JSON-RPC through the SDK's bridge to the in-process MCP
server (the SDK routes the CLI's ``mcp_message`` requests through the same bridge). Before
Hayate's handler runs, the SDK checks the arguments against COMPUTER_TOOL_SCHEMA
(``jsonschema.validate`` in ``create_sdk_mcp_server``) and answers a refusal itself as
"Input validation error: <message>", naming neither the action nor the parameter; such a
call never reaches ToolRuntime's handler (the session still counts it as a step, from the
tool use and its result in the transcript). These tests pin
which mistakes still end there and which ones reach Hayate's parser, whose answers say
which action is wrong and what to send instead.
"""

import json
from dataclasses import dataclass

import pytest

# The SDK's own route from the CLI's `mcp_message` requests to an in-process server
# (Query._handle_sdk_mcp_request hands every message to it). It is internal to the SDK: if an
# upgrade moves it, use what that method uses then. Calling ToolRuntime.computer directly
# instead would skip the SDK's schema check that these tests are about.
from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

from hayate.agent import prompts
from hayate.agent import tools as T
from hayate.agent.actions import ACTION_NAMES, MAX_ACTIONS
from hayate.agent.executor import ActionExecutor, DesktopWorker, Timing
from hayate.agent.observe import ScreenObserver
from hayate.agent.tools import ToolRuntime
from hayate.desktop.base import Rect
from hayate.desktop.fake import FakeBackend
from hayate.events import EventLog
from hayate.safety.guard import RunGuard
from hayate.safety.policy import Policy

SDK_REFUSAL = "Input validation error: "


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


@dataclass
class Reply:
    text: str  # the text parts, joined
    is_error: bool
    images: int


class ModelSide:
    """The model's end of the `computer` tool, wired with stand-ins as in tests/test_tools.py."""

    def __init__(self, *, max_steps: int = 60):
        self.fb = FakeBackend(1000, 800)
        self.fb.add_window("メモ帳", Rect(0, 0, 900, 700), "notepad.exe")
        policy = Policy([])
        self.guard = RunGuard(self.fb, interval=0.005, escape_grace=0.05)
        self.confirms: list[str] = []
        observer = ScreenObserver(self.fb, policy, quality="max", own_pid=4242)
        self.executor = ActionExecutor(
            self.fb, observer, policy, self.guard, EventLog(), timing=Timing.instant(),
            confirm=lambda title, detail, source: (self.confirms.append(title), True)[1],
        )
        self.worker = DesktopWorker()
        self.clock = Clock()

        async def ask(question, options):
            return "はい"

        self.runtime = ToolRuntime(self.executor, self.worker, max_steps=lambda: max_steps, ask=ask, clock=self.clock)
        self.guard.begin_task()
        self.executor.begin_task(1)
        self.executor.look()
        self.runtime.begin_task()
        config = T.build_server(self.runtime)
        self.bridge = SdkMcpBridge(config["name"], config["instance"])
        self._next_id = 0

    async def request(self, method: str, params: dict) -> dict:
        self._next_id += 1
        response = await self.bridge.handle({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        assert response is not None and "error" not in response, response
        return response["result"]

    async def start(self) -> None:
        await self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "contract-test", "version": "0"},
        })
        await self.bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def call(self, arguments: dict) -> Reply:
        self.clock.now += 5.0  # a model round trip later, so the 0.25 s rule never applies
        result = await self.request("tools/call", {"name": "computer", "arguments": arguments})
        content = result["content"]
        return Reply(
            text="\n".join(c["text"] for c in content if c["type"] == "text"),
            is_error=bool(result.get("isError")),
            images=sum(c["type"] == "image" for c in content),
        )

    async def close(self) -> None:
        await self.bridge.aclose()
        self.worker.shutdown()


@pytest.fixture
async def model():
    side = ModelSide()
    await side.start()
    yield side
    await side.close()


def first_line(reply: Reply) -> str:
    return reply.text.splitlines()[0]


def inputs(fb: FakeBackend) -> list[tuple]:
    """What reached the mouse and the keyboard."""
    return [e for e in fb.events if e[0] in ("move", "down", "up", "scroll", "key_down", "key_up", "type")]


async def test_the_model_is_offered_the_description_and_schema_from_prompts(model):
    listed = await model.request("tools/list", {})
    (computer,) = [t for t in listed["tools"] if t["name"] == "computer"]
    assert computer["description"] == prompts.COMPUTER_TOOL_DESCRIPTION
    assert computer["inputSchema"] == prompts.COMPUTER_TOOL_SCHEMA


async def test_a_correct_call_runs_and_counts_as_a_step(model):
    reply = await model.call({"actions": [{"action": "left_click", "coordinate": [300, 200]}]})
    assert first_line(reply) == "1. left_click (300, 200) → OK" and reply.images == 1 and not reply.is_error
    assert model.fb.clicks() == [(300, 200, "left")] and model.runtime.calls == 1


# ---- the typical mistakes ------------------------------------------------------------------
async def test_too_many_actions_are_explained_by_hayate(model):
    reply = await model.call({"actions": [{"action": "key", "text": "Down"}] * (MAX_ACTIONS + 1)})
    assert reply.text == f"Nothing was run: too many actions in one call ({MAX_ACTIONS + 1}); send at most {MAX_ACTIONS}"
    assert model.fb.events_of("key_down") == []


@pytest.mark.parametrize("coordinate", ["[300, 200]", "300, 200", {"x": 300, "y": 200}, ["300", "200"]])
async def test_a_coordinate_given_as_text_or_as_x_y_is_used(model, coordinate):
    reply = await model.call({"actions": [{"action": "left_click", "coordinate": coordinate}]})
    assert first_line(reply) == "1. left_click (300, 200) → OK"
    assert model.fb.clicks() == [(300, 200, "left")]


@pytest.mark.parametrize("name", ["teleport", "click", "Left_Click"])
async def test_an_unknown_action_name_is_refused_by_the_sdk_with_the_known_names(model, name):
    """The enum stays in the schema so the model sees the exact names; the SDK's refusal lists them."""
    reply = await model.call({"actions": [{"action": name, "coordinate": [300, 200]}]})
    assert reply.is_error and reply.text.startswith(f"{SDK_REFUSAL}{name!r} is not one of ['left_click', ")
    assert all(repr(known) in reply.text for known in ACTION_NAMES)
    assert model.runtime.calls == 0 and inputs(model.fb) == []  # never reached Hayate: not a step


async def test_scroll_amount_0_is_explained_by_hayate(model):
    reply = await model.call({"actions": [{"action": "scroll", "scroll_direction": "down", "scroll_amount": 0}]})
    assert reply.text == (
        "Nothing was run: action 1: `scroll_amount` must be a whole number of wheel clicks, at least 1 (at most 50 per scroll)"
    )


async def test_missing_actions_are_explained_by_hayate_and_a_lone_action_is_run(model):
    reply = await model.call({})
    assert reply.text.startswith("Nothing was run: `actions` is missing: send the actions as a list, e.g. {\"actions\": [")
    assert (await model.call({"actions": []})).text == "Nothing was run: `actions` is empty: send at least one action"
    lone = await model.call({"action": "key", "text": "ctrl+s"})
    assert first_line(lone) == "1. key ctrl+s → OK"


# ---- nothing Hayate accepts is refused by the SDK first --------------------------------------
@pytest.mark.parametrize(
    "arguments,line",
    [
        ({"actions": '[{"action": "key", "text": "Tab"}]'}, "1. key tab → OK"),
        ({"actions": {"action": "key", "text": "Tab"}}, "1. key tab → OK"),
        ({"actions": ['{"action": "key", "text": "Tab"}']}, "1. key tab → OK"),
        ({"actions": [{"type": "key", "text": "Tab"}]}, "1. key tab → OK"),
        ({"actions": [{"action": "key", "text": "Tab", "repeat": "2"}]}, "1. key tab x2 → OK"),
        ({"actions": [{"action": "scroll", "scroll_direction": "Down", "scroll_amount": "3"}]}, "1. scroll down 3 → OK"),
        ({"actions": [{"action": "wait", "duration": "0.01"}]}, "1. wait 0.01s → OK"),
        ({"actions": [{"action": "type", "text": 2024}]}, '1. type "2024" → OK'),
        ({"actions": [{"action": "zoom", "region": "[0, 0, 200, 100]"}]},
         "1. zoom (0, 0, 200, 100) → OK — see the enlarged image"),
        ({"actions": [{"action": "screenshot"}], "confirm": None}, "1. screenshot → OK"),
    ],
)
async def test_lenient_shapes_reach_hayate_and_run(model, arguments, line):
    reply = await model.call(arguments)
    assert first_line(reply) == line and not reply.is_error


async def test_confirm_that_is_not_text_is_still_refused_by_the_sdk(model):
    """tools.py ignores a `confirm` that is not text, so the call would run without asking."""
    reply = await model.call({"actions": [{"action": "left_click", "coordinate": [300, 200]}], "confirm": True})
    assert reply.is_error and reply.text == f"{SDK_REFUSAL}True is not of type 'string', 'null'"
    assert model.fb.clicks() == [] and model.confirms == []


async def test_a_model_repeating_a_malformed_call_runs_into_the_step_limit():
    side = ModelSide(max_steps=2)
    await side.start()
    try:
        bad = {"actions": [{"action": "key", "text": "Down"}] * (MAX_ACTIONS + 1)}
        replies = [await side.call(bad) for _ in range(3)]
        assert [r.text.startswith("Nothing was run: too many actions") for r in replies] == [True, True, False]
        assert replies[2].text == T.MSG_STEP_LIMIT and side.runtime.limit_hit
    finally:
        await side.close()


# ---- the parser's decisions, as the model reads them ------------------------------------------
async def test_a_press_left_open_and_a_release_without_a_press_run_nothing(model):
    """A drag split over two calls: each call is refused whole and counts as a step."""
    reply = await model.call({"actions": [{"action": "mouse_move", "coordinate": [300, 200]}, {"action": "left_mouse_down"}]})
    assert reply.text.startswith(
        "Nothing was run: action 2: left_mouse_down needs a left_mouse_up later in the same call: "
        "nothing stays held between calls"
    )
    reply = await model.call({"actions": [{"action": "mouse_move", "coordinate": [400, 300]}, {"action": "left_mouse_up"}]})
    assert reply.text.startswith(
        "Nothing was run: action 2: left_mouse_up needs a left_mouse_down earlier in the same call"
    )
    assert inputs(model.fb) == [] and model.runtime.calls == 2


RIGHT_CLICK = {"action": "click", "button": "right", "x": 300, "y": 200}


@pytest.mark.parametrize(
    "arguments",
    [
        RIGHT_CLICK,
        {"actions": [{"type": "click", "button": "right", "x": 300, "y": 200}]},
        {"actions": [json.dumps(RIGHT_CLICK)]},
        {"actions": json.dumps([RIGHT_CLICK])},
        {"actions": RIGHT_CLICK},
    ],
    ids=["lone action", "name under type", "action as JSON text", "actions as JSON text", "actions as one object"],
)
async def test_a_click_with_button_right_is_a_right_click_on_every_route_past_the_enum(model, arguments):
    """The schema's list of names applies only to {"actions": [{"action": ...}]}; on the other
    routes the bare name "click" reaches the parser, and `button` must not be dropped there."""
    reply = await model.call(arguments)
    assert first_line(reply) == "1. right_click (300, 200) → OK" and not reply.is_error
    assert [e for e in model.fb.events if e[0] in ("down", "up")] == [("down", "right", 300, 200), ("up", "right", 300, 200)]


async def test_a_click_whose_button_disagrees_with_its_name_runs_nothing(model):
    reply = await model.call({"actions": [{"action": "left_click", "button": "right", "coordinate": [300, 200]}]})
    assert reply.text == (
        "Nothing was run: action 1: left_click clicks the left button once; to click the right button once, send right_click"
    )
    assert inputs(model.fb) == [] and model.runtime.calls == 1


async def test_a_position_under_a_key_that_is_not_read_runs_nothing(model):
    reply = await model.call({"actions": [{"action": "left_click", "coords": [300, 200]}]})
    assert reply.text == (
        "Nothing was run: action 1: give the position as `coordinate`: [300, 200] (`coords` is not a parameter of left_click)"
    )
    assert inputs(model.fb) == []


async def test_a_misnamed_position_is_used_and_a_position_where_none_is_taken_is_refused(model):
    reply = await model.call({"actions": [{"action": "left_click", "x": 300, "y": 200}]})
    assert first_line(reply) == "1. left_click (300, 200) → OK" and model.fb.clicks() == [(300, 200, "left")]
    reply = await model.call({"actions": [{"action": "type", "text": "abc", "coordinate": [300, 200]}]})
    assert reply.text == (
        "Nothing was run: action 1: type types where the keyboard focus is, so it takes no `coordinate`: click the field first"
    )
    assert model.fb.typed == []


async def test_a_scroll_above_the_limit_runs_at_the_limit_and_says_so(model):
    reply = await model.call({"actions": [
        {"action": "scroll", "coordinate": [500, 400], "scroll_direction": "down", "scroll_amount": 100},
    ]})
    assert first_line(reply) == (
        "1. scroll (500, 400) down 50 (limited from 100: the most for one scroll; send another scroll for more) → OK"
    )
    assert len(model.fb.events_of("scroll")) == 50
