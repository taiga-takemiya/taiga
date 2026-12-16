"""Events sent from the agent side to the UI, and the phases of the app.

The agent runs on its own thread with an asyncio loop; the UI lives on the Qt main
thread. Everything crossing that boundary is one of these immutable dataclasses, handed
to a single ``emit(event)`` callable that must be thread-safe (the UI wraps it in a
queued Qt signal).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Literal


class Phase(str, Enum):
    STARTING = "starting"  # launching Claude Code in the background
    NEEDS_LOGIN = "needs_login"  # no usable Claude sign-in found
    IDLE = "idle"  # ready for a request
    THINKING = "thinking"  # waiting for the model
    ACTING = "acting"  # moving the mouse / typing
    CONFIRMING = "confirming"  # waiting for the user's approval or answer
    STOPPING = "stopping"  # interrupt requested, winding down
    ERROR = "error"  # cannot work until something is fixed


Outcome = Literal["done", "stopped", "takeover", "limit", "error"]
NoticeLevel = Literal["info", "warn", "error"]
PointerKind = Literal["click", "double", "right", "drag", "scroll", "move"]


@dataclass(frozen=True)
class PhaseChanged:
    phase: Phase
    detail: str = ""


@dataclass(frozen=True)
class SessionReady:
    model: str  # resolved model id, as Claude Code reports it
    plan_login: bool  # True when the Claude subscription login is what authenticates
    cli_version: str = ""
    plan: str = ""  # plan name as Claude Code reports it, e.g. "Claude Max"


@dataclass(frozen=True)
class TaskStarted:
    task_id: int
    text: str


@dataclass(frozen=True)
class AssistantDelta:
    """A streamed fragment of the assistant's visible text."""

    task_id: int
    text: str


@dataclass(frozen=True)
class AssistantText:
    """A completed block of assistant text (replaces the deltas shown so far)."""

    task_id: int
    text: str


@dataclass(frozen=True)
class StepStarted:
    """One user-visible action is about to run, e.g. title="クリック", detail="「送信」".

    The same ``step_id`` may be sent again with a better ``detail`` (for example once the
    name of the control under the pointer is known); the UI then updates the entry.
    """

    task_id: int
    step_id: int
    kind: str  # click, type, key, scroll, drag, wait, open, focus, screenshot, zoom, clipboard
    title: str
    detail: str = ""


@dataclass(frozen=True)
class StepFinished:
    task_id: int
    step_id: int
    ok: bool
    note: str = ""


@dataclass(frozen=True)
class PointerFeedback:
    """Where the agent is pointing, in physical screen pixels, for the on-screen ripple."""

    x: int
    y: int
    kind: PointerKind = "click"
    to_x: int | None = None
    to_y: int | None = None


@dataclass(frozen=True)
class ConfirmRequested:
    """The run is paused until ``AgentController.answer_confirm`` is called."""

    request_id: int
    title: str  # short, e.g. "メールを送信"
    detail: str = ""  # what exactly will happen
    source: Literal["model", "policy", "every_step"] = "model"


@dataclass(frozen=True)
class QuestionAsked:
    """The model needs information from the user; answered via ``answer_question``."""

    request_id: int
    question: str
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class RequestClosed:
    """A pending confirmation/question is no longer needed (answered or cancelled)."""

    request_id: int


@dataclass(frozen=True)
class TaskFinished:
    task_id: int
    outcome: Outcome
    summary: str = ""
    duration_s: float = 0.0
    steps: int = 0


@dataclass(frozen=True)
class UsageChanged:
    """Plan allowance information reported by Claude Code."""

    status: Literal["allowed", "allowed_warning", "rejected"]
    limit_type: str = ""  # five_hour, seven_day, seven_day_opus, seven_day_sonnet, overage
    utilization: float | None = None  # 0.0 .. 1.0 when known
    resets_at: int | None = None  # unix seconds
    using_overage: bool = False  # True when usage credits beyond the plan are being spent


@dataclass(frozen=True)
class Notice:
    level: NoticeLevel
    message: str


Event = (
    PhaseChanged | SessionReady | TaskStarted | AssistantDelta | AssistantText | StepStarted | StepFinished
    | PointerFeedback | ConfirmRequested | QuestionAsked | RequestClosed | TaskFinished | UsageChanged
    | Notice
)

Emit = Callable[[Event], None]


@dataclass
class EventLog:
    """Collects events in tests and headless runs."""

    events: list = field(default_factory=list)

    def __call__(self, event: Event) -> None:
        self.events.append(event)

    def of(self, kind: type) -> list:
        return [e for e in self.events if isinstance(e, kind)]
