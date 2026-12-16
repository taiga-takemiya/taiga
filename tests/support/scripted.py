"""A scripted stand-in for the Claude Code session.

``AgentController`` talks to Claude through a client object. Tests hand it ``Hub.factory``
instead: every request then runs the next script (an async generator that yields SDK messages
and may call the real tool handlers through ``hub.runtime``), so everything below Claude is
exercised for real while the conversation itself is fixed.
"""

from __future__ import annotations

import asyncio

from claude_agent_sdk import AssistantMessage, RateLimitEvent, RateLimitInfo, ResultMessage, StreamEvent, SystemMessage, TextBlock, ToolUseBlock

from hayate.agent.auth import AuthStatus

MODEL = "example-sonnet-model"
PLAN_INFO = {
    "account": {"subscriptionType": "Claude Max", "apiProvider": "firstParty", "apiKeySource": None},
    "models": [{"value": "sonnet", "resolvedModel": MODEL}, {"value": "haiku", "resolvedModel": "example-haiku-model"}],
    "claude_code_version": "2.1.350",
}
PLAN_AUTH = AuthStatus("/fake/claude", logged_in=True, method="claude.ai", provider="firstParty")


# ---- message builders ---------------------------------------------------------------
def delta(text):
    return StreamEvent(uuid="u", session_id="s", event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}})


def assistant(text, **kw):
    return AssistantMessage(content=[TextBlock(text)], model=kw.pop("model", MODEL), **kw)


def tool_use():
    return AssistantMessage(content=[ToolUseBlock(id="t1", name="mcp__pc__computer", input={})], model=MODEL)


def result(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s", terminal_reason="completed")
    base.update(kw)
    return ResultMessage(**base)


def init(source="none", tools=("mcp__pc__computer", "mcp__pc__ask_user")):
    return SystemMessage(subtype="init", data={"apiKeySource": source, "tools": list(tools), "model": MODEL})


def rate(status, **kw):
    return RateLimitEvent(rate_limit_info=RateLimitInfo(status=status, **kw), uuid="u", session_id="s")


# ---- the scripted client ------------------------------------------------------------
class Hub:
    """Shared by every FakeClient the controller creates."""

    def __init__(self):
        self.scripts = []
        self.clients = []
        self.server_info = dict(PLAN_INFO)
        self.connect_error = None
        self.query_errors = []
        self.controller = None

    def factory(self, options):
        client = FakeClient(options, self)
        self.clients.append(client)
        return client

    @property
    def runtime(self):
        return self.controller._runtime

    @property
    def sent_texts(self):
        return [m["message"]["content"][0]["text"] for c in self.clients for m in c.sent]


class FakeClient:
    def __init__(self, options, hub):
        self.options = options
        self.hub = hub
        self.connected = False
        self.disconnected = False
        self.interrupts = 0
        self.models = []
        self.sent = []
        self._script = None
        self._interrupted = None

    async def connect(self):
        if self.hub.connect_error is not None:
            raise self.hub.connect_error
        self._interrupted = asyncio.Event()
        self.connected = True

    async def get_server_info(self):
        return self.hub.server_info

    async def query(self, prompt):
        if self.hub.query_errors:
            raise self.hub.query_errors.pop(0)
        async for message in prompt:
            self.sent.append(message)
        self._script = self.hub.scripts.pop(0)
        self._interrupted.clear()

    async def receive_response(self):
        finished = False
        async for message in self._script(self):
            finished = finished or isinstance(message, ResultMessage)
            yield message
        if not finished:
            yield result(terminal_reason="aborted_tools" if self._interrupted.is_set() else "completed")

    async def interrupt(self):
        self.interrupts += 1
        self._interrupted.set()

    async def wait_interrupt(self):
        await self._interrupted.wait()

    async def set_model(self, model):
        self.models.append(model)

    async def disconnect(self):
        self.connected = False
        self.disconnected = True
