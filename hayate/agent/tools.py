"""The two tools Claude gets: ``computer`` and ``ask_user`` (in-process MCP server "pc").

``ToolRuntime`` holds the logic so it can be tested without Claude; ``build_server``
wraps it for the Agent SDK. The handlers run on the agent's asyncio loop and hand the
actual desktop work to the single desktop worker thread.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from concurrent.futures import Future
from typing import Any, Awaitable, Callable

from .. import __version__
from ..events import Phase
from . import prompts
from .executor import ActionExecutor, BatchResult, DesktopWorker

log = logging.getLogger("hayate.tools")

SERVER_NAME = "pc"
COMPUTER_TOOL = f"mcp__{SERVER_NAME}__computer"
ASK_USER_TOOL = f"mcp__{SERVER_NAME}__ask_user"
ALLOWED_TOOLS = [COMPUTER_TOOL, ASK_USER_TOOL]

#: A model round trip takes far longer than this. A call that arrives sooner after the
#: previous result was issued together with the previous call, i.e. before the model saw
#: that result, so its coordinates refer to a screen that no longer exists.
MIN_GAP = 0.25

MSG_OVERLAP = (
    "Not executed: another `computer` call is still running. Send one call at a time and put "
    "consecutive actions in its `actions` list."
)
MSG_TOO_SOON = (
    "Not executed: this call was sent together with the previous one, before you saw its result. "
    "Look at the screenshot the previous call returned and send the actions again if they still apply."
)
MSG_STEP_LIMIT = (
    "Not executed: the step limit for one request has been reached. Stop here and tell the user "
    "briefly what is done and what is left."
)
MSG_QUESTION_OPEN = (
    "Not run: a question to the user is still open. Wait for the answer; it comes with a fresh "
    "screenshot, then send the actions that still apply."
)
MSG_NO_ANSWER = "The user did not answer (the request was stopped). Do not continue."
MSG_FAILED = "The computer tool failed internally ({kind}). Tell the user and stop."

#: Calls Claude Code answers without Hayate (refused by the SDK's argument check, or for a tool
#: that does not exist) count as steps too; past the limit, this many more end the request,
#: as the handler ends it after this many calls refused for the limit.
STUCK_AFTER = 3

#: Asks the user a question; resolves to the answer, or None when the task was stopped.
AskFn = Callable[[str, tuple[str, ...]], Awaitable[str | None]]


def _text(message: str, *, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": message}]}
    if error:
        result["is_error"] = True
    return result


def _image(jpeg: bytes) -> dict[str, Any]:
    return {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"), "mimeType": "image/jpeg"}


def _refused_unseen(result: BatchResult, content: list[dict[str, Any]]) -> bool:
    """Nothing ran and there is no picture to go with it: the call itself was refused."""
    return result.failed and result.executed == 0 and result.stopped is None and all(c["type"] == "text" for c in content)


class ToolRuntime:
    def __init__(
        self,
        executor: ActionExecutor,
        worker: DesktopWorker,
        *,
        max_steps: Callable[[], int],
        ask: AskFn,
        on_phase: Callable[[Phase], None] | None = None,
        on_stuck: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._executor = executor
        self._worker = worker
        self._max_steps = max_steps
        self._ask = ask
        self._on_phase = on_phase or (lambda phase: None)
        self._on_stuck = on_stuck or (lambda: None)
        self._clock = clock
        self._running = False
        self._asking = 0
        self._refused = 0  # calls refused since the step limit was reached
        self._last_done = float("-inf")
        self.calls = 0  # `computer` calls accepted in the current task
        self.limit_hit = False  # the current task ran into the step limit
        self.images_sent = 0  # screenshots handed to the model in this conversation
        # What the session sees of the calls in the transcript, to count the ones that never
        # reached the handler (see note_tool_use).
        self._tool_uses: set[str] = set()  # calls of the current task, other than questions
        self._questions: set[str] = set()  # questions of the current task
        self._answered: set[str] = set()  # calls and questions Claude Code has answered
        self._calls_answered = 0
        self._questions_answered = 0
        self._invocations = 0  # times the `computer` handler ran in the current task
        self._questions_put = 0  # questions of the current task that reached the user
        self.rejected = 0  # calls and questions answered without reaching us: they count as steps

    # ------------------------------------------------------------- lifecycle
    @property
    def busy(self) -> bool:
        """A tool is running or waiting for the user (so silence from Claude is expected)."""
        return self._running or self._asking > 0

    def begin_task(self) -> None:
        self.calls = 0
        self.limit_hit = False
        self._refused = 0
        self._last_done = float("-inf")
        self._tool_uses.clear()
        self._questions.clear()
        self._answered.clear()
        self._calls_answered = self._questions_answered = 0
        self._invocations = self._questions_put = 0
        self.rejected = 0

    def new_conversation(self) -> None:
        self.images_sent = 0

    def note_screenshot(self) -> None:
        """The session attached a screenshot to a user message."""
        self.images_sent += 1

    # ------------------------------------------------ calls Hayate never sees
    def note_tool_use(self, tool_use_id: str, name: str) -> None:
        """The model called a tool (from the transcript).

        Claude Code answers some calls without running the handler: the SDK refuses arguments
        that break the schema (a question with five options, say), and a tool that does not
        exist gets an error. Without counting those, a model that keeps sending them would
        never reach the step limit. A question that reaches the user is not a step; one that
        does not (refused like that, or empty) is.
        """
        if tool_use_id:
            (self._questions if name == ASK_USER_TOOL else self._tool_uses).add(tool_use_id)

    def note_tool_result(self, tool_use_id: str) -> None:
        """Claude Code answered a call (from the transcript): one that did not reach us is a step."""
        if tool_use_id in self._answered:
            return
        if tool_use_id in self._tool_uses:
            self._calls_answered += 1
        elif tool_use_id in self._questions:
            self._questions_answered += 1
        else:
            return
        self._answered.add(tool_use_id)
        # Every handler run is answered before its result shows in the transcript, so what is
        # answered beyond the handler's runs (beyond the questions put to the user) never
        # reached it.
        self.rejected = max(0, self._calls_answered - self._invocations) + max(0, self._questions_answered - self._questions_put)
        if self.calls + self.rejected > self._max_steps() + STUCK_AFTER:
            self.limit_hit = True
            self._on_stuck()  # the model keeps sending calls that cannot run: end the request

    # ----------------------------------------------------------------- tools
    async def computer(self, args: dict[str, Any]) -> dict[str, Any]:
        self._invocations += 1
        if self._asking > 0:
            # Sent in the same message as the question: the answer may change what to do,
            # and the user is looking at the question, not at the screen.
            return _text(MSG_QUESTION_OPEN, error=True)
        if self._running:
            return _text(MSG_OVERLAP, error=True)
        if self._clock() - self._last_done < MIN_GAP:
            return _text(MSG_TOO_SOON, error=True)
        if self.calls + self.rejected >= self._max_steps():
            self.limit_hit = True
            self._refused += 1
            if self._refused > 2:  # the model ignores the limit: end the request
                self._on_stuck()
            return _text(MSG_STEP_LIMIT, error=True)

        actions = args.get("actions")
        if actions is None and "action" in args:  # a single action sent without the list
            actions = [args]
        confirm = args.get("confirm")
        confirm = confirm.strip() if isinstance(confirm, str) and confirm.strip() else None

        self._running = True
        self.calls += 1
        self._on_phase(Phase.ACTING)
        try:
            batch = self._worker.submit(self._executor.run, actions, confirm)
            # Claude Code abandons a call when it is interrupted and this handler is then
            # cancelled, but the batch may still be inside a backend call on the worker
            # thread. The tool counts as running until the batch itself is over.
            batch.add_done_callback(self._batch_done)
        except Exception as e:  # the worker is gone (shutting down)
            self._batch_done(None)
            self._on_phase(Phase.THINKING)
            log.warning("computer tool not started: %s", type(e).__name__)
            return _text(MSG_FAILED.format(kind=type(e).__name__), error=True)
        try:
            result: BatchResult = await asyncio.wrap_future(batch)
        except Exception as e:  # a bug or a backend failure outside the per-action handling
            log.exception("computer tool failed")
            # Not its message: it may name a window, a protected one too.
            return _text(MSG_FAILED.format(kind=type(e).__name__), error=True)
        finally:
            self._on_phase(Phase.THINKING)

        content: list[dict[str, Any]] = [{"type": "text", "text": result.text}]
        content.extend(_image(jpeg) for jpeg, _caption in result.extra_images)
        if result.observation is not None:
            content.append(_image(result.observation.jpeg))
            self.images_sent += 1
        if _refused_unseen(result, content):
            # A refusal with nothing to show (bad arguments): an error result, so the model reads
            # it as a failed call. One with a screenshot stays a plain result: Claude Code
            # (2.1.348) hands an error result with an image to the model as a plain result
            # anyway, picture kept, only with "This tool call failed." put before its text.
            return {"content": content, "is_error": True}
        return {"content": content}

    def _batch_done(self, batch: Future | None) -> None:
        """The batch has left the worker thread (called on that thread, or where it was dropped)."""
        self._running = False
        self._last_done = self._clock()

    async def ask_user(self, args: dict[str, Any]) -> dict[str, Any]:
        # A question that does not reach the user is a step (see note_tool_result).
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            return _text("Not asked: `question` is empty.", error=True)
        raw_options = args.get("options")
        options = tuple(str(o).strip() for o in raw_options if str(o).strip())[:4] if isinstance(raw_options, (list, tuple)) else ()
        self._asking += 1
        try:
            answer = await self._ask(question.strip(), options)
        except Exception as e:
            log.exception("ask_user failed")
            return _text(f"The question could not be shown ({type(e).__name__}). Tell the user and stop.", error=True)
        finally:
            self._asking -= 1
        self._questions_put += 1  # it reached the user (and its answer comes after this)
        if answer is None:
            return _text(MSG_NO_ANSWER)

        # The user may have touched the desktop while answering: show the screen again.
        content: list[dict[str, Any]] = []
        try:
            observation, state = await self._worker.run(self._executor.look)
        except Exception:
            log.exception("screenshot after ask_user failed")
            observation, state = None, ""
        text = f"The user answered:\n<user_answer>\n{answer}\n</user_answer>"
        if observation is not None:
            text += f"\nThe image is the screen now.\n{state}"
        content.append({"type": "text", "text": text})
        if observation is not None:
            content.append(_image(observation.jpeg))
            self.images_sent += 1
        self._last_done = self._clock()
        return {"content": content}


def build_server(runtime: ToolRuntime) -> Any:
    """The in-process MCP server config to pass as ``mcp_servers={"pc": ...}``."""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    @tool("computer", prompts.COMPUTER_TOOL_DESCRIPTION, prompts.COMPUTER_TOOL_SCHEMA)
    async def computer(args: dict[str, Any]) -> dict[str, Any]:
        return await runtime.computer(args)

    @tool("ask_user", prompts.ASK_USER_TOOL_DESCRIPTION, prompts.ASK_USER_TOOL_SCHEMA)
    async def ask_user(args: dict[str, Any]) -> dict[str, Any]:
        return await runtime.ask_user(args)

    return create_sdk_mcp_server(name=SERVER_NAME, version=__version__, tools=[computer, ask_user])
