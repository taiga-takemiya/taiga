"""The agent controller: one long-lived Claude Code session, driven from its own thread.

Threads
-------
* the *agent thread* (owned here) runs an asyncio loop: it talks to Claude Code through
  the Agent SDK and hosts the tool handlers;
* the *desktop worker* thread does everything that touches the screen, mouse and
  keyboard;
* the *guard* thread watches the Esc key and the human's pointer;
* the UI thread calls the public methods of ``AgentController`` (all thread-safe) and
  receives events through ``emit`` (which may be called from any of the threads above).

Billing
-------
The session authenticates with the Claude plan sign-in of the bundled Claude Code. With
``plan_only`` on (the default) the controller works only when the plan sign-in is proven
(by the sign-in check of the same connection attempt, or by what the session reports about
itself), stops a task as soon as Claude Code reports that usage credits beyond the plan are
being spent, and from then on hands nothing to Claude Code until the plan's limit resets.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import concurrent.futures
import datetime as _dt
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Collection

from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from .. import strings as S
from ..config import Settings, SettingsStore, app_dir
from ..desktop.base import BackendError, DesktopBackend, Rect
from ..events import (
    AssistantDelta,
    AssistantText,
    ConfirmRequested,
    Emit,
    Notice,
    Outcome,
    Phase,
    PhaseChanged,
    QuestionAsked,
    RequestClosed,
    SessionReady,
    TaskFinished,
    TaskStarted,
    UsageChanged,
)
from ..safety.guard import RunGuard, StopReason
from ..safety.policy import Policy
from . import prompts
from .auth import (
    AuthStatus,
    account_is_plan,
    auth_status,
    find_cli,
    login_command,
    no_cli_for_this_cpu,
    restore_environment,
    sanitize_environment,
    start_login,
)
from .executor import ActionExecutor, DesktopWorker, Timing, UiBridge
from .observe import ScreenObserver
from .tools import ALLOWED_TOOLS, SERVER_NAME, ToolRuntime, build_server
from .winproc import hide_child_consoles

log = logging.getLogger("hayate.session")

HOUSEKEEPING_INTERVAL = 5.0  # s between idle checks
CONNECT_TIMEOUT = 90.0
DISCONNECT_TIMEOUT = 5.0  # then the session goes on closing in the background
QUERY_TIMEOUT = 30.0  # for handing a request to Claude Code (a frozen process stops reading)
INTERRUPT_TIMEOUT = 5.0
INTERRUPT_GRACE = 10.0  # a turn must end this soon after it was stopped
WATCHDOG_TICK = 0.25
DESKTOP_TIMEOUT = 20.0  # for the desktop work before a request reaches Claude
HAND_BACK_TIMEOUT = 5.0  # for releasing keys and restoring the clipboard and IME after a request
ABANDONED_CALL_WAIT = 0.5  # the hand-back wait when a desktop call of the request is still running
SILENCE_TIMEOUT = 150.0  # no sign of life from Claude Code for this long = failed
SHUTDOWN_TIMEOUT = 3.0  # shutdown() returns after this long, whatever still runs
TEARDOWN_TIME = 2.5  # what the agent thread spends on closing things at shutdown
MAX_IMAGES_PER_CONVERSATION = 40  # start a fresh conversation (with a recap) after this many
RECAP_TURNS = 3
LOGIN_POLL_INTERVAL = 2.0
LOGIN_POLL_TIMEOUT = 600.0
EXPIRY_WARNING_DAYS = 3.0
SIGN_IN_RECHECK_INTERVAL = 3 * 3600.0  # s between sign-in checks while one session stays open (expiry warning)
CREDITS_HOLD_GUESS = 5 * 3600.0  # how long to hold off when Claude Code gave no reset time
CREDITS_HOLD_MODEL_GUESS = 7 * 86400.0  # the same for a model that credits pay for although the plan is not used up
CREDITS_HOLD_LONGEST = 8 * 86400.0  # a reset time further away than this is not believed
CREDITS_HOLD_FILE = "credits_hold.json"  # in the work folder: a hold outlasts a restart
RESET_SHOWN_LONGEST = 400 * 86400.0  # a reset further away than this is not passed to the panel (a monthly window is)
CLOCK_JUMP = 60.0  # s the PC's clock may move against _awake() before it counts as moved
PROFILE_DIR_NAME = "anthropic_profiles"  # in the work folder: kept empty while "plan only" is on

#: Rate-limit windows that belong to one model, with that model's alias.
_MODEL_WINDOWS = {"seven_day_opus": "opus", "seven_day_sonnet": "sonnet"}

#: Environment for the Claude Code process: nothing but the conversation and our tools.
#: Not CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: besides telemetry it also turns off fetches
#: Claude Code needs (the organization's managed settings among them), and its effect on the
#: rate-limit reports Hayate's billing guard reads is not known.
SESSION_ENV = {
    "ENABLE_TOOL_SEARCH": "false",
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",  # the owner's claude.ai connectors stay out
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
    "CLAUDE_CODE_DISABLE_FAST_MODE": "1",  # fast mode is billed outside the plan
    "DISABLE_TELEMETRY": "1",  # no usage statistics (this also turns feature-flag evaluation off)
    "DISABLE_ERROR_REPORTING": "1",  # no crash reports, which can carry parts of the conversation
    # Belt and braces: it keeps the transcript out of ~/.claude/projects, which
    # --no-session-persistence already does; in SDK mode Claude Code (2.1.348) writes no
    # ~/.claude/history.jsonl with or without it.
    "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
}


def build_options(settings: Settings, *, server: Any, prompt_path: Path, cwd: Path, stderr: Callable[[str], None], cli_path: str | None = None) -> Any:
    """Options for a session that can do nothing except talk and use our two tools."""
    from claude_agent_sdk import ClaudeAgentOptions

    return ClaudeAgentOptions(
        system_prompt={"type": "file", "path": str(prompt_path)},
        tools=[],  # no built-in tools: no shell, no file access, no web
        mcp_servers={SERVER_NAME: server},
        allowed_tools=list(ALLOWED_TOOLS),
        model=settings.model,  # always explicit: never a saved default
        effort=None if settings.effort == "auto" else settings.effort,  # type: ignore[arg-type]
        setting_sources=[],  # the owner's Claude Code settings are not loaded
        strict_mcp_config=True,
        include_partial_messages=True,
        max_buffer_size=64 * 1024 * 1024,  # screenshots exceed the default 1 MiB
        cwd=str(cwd),
        cli_path=cli_path,
        extra_args={"no-session-persistence": None},  # no transcript (and no screenshots) on disk
        stderr=stderr,
        env=dict(SESSION_ENV),
    )


def using_overage(info: Any) -> bool:
    """True when a rate-limit report says usage credits beyond the plan are being spent.

    ``isUsingOverage``: the plan's window is used up and credits carry the requests;
    ``overageInUse``: credits carry them although the plan is not used up (a model the plan
    does not cover, say), which the report's status alone does not show.
    """
    raw = getattr(info, "raw", None)
    if isinstance(raw, dict) and (raw.get("isUsingOverage") is True or raw.get("overageInUse") is True):
        return True
    if getattr(info, "rate_limit_type", None) == "overage":
        return True
    return getattr(info, "status", None) == "rejected" and getattr(info, "overage_status", None) in ("allowed", "allowed_warning")


def clock_text(moment: int | float | None, now: _dt.datetime | None = None) -> str:
    """"15:00" today, "12/18 15:00" on another day; empty for no (or an impossible) time."""
    if not moment:
        return ""
    try:
        when = _dt.datetime.fromtimestamp(float(moment))
    except (OverflowError, OSError, ValueError):
        return ""
    today = (now or _dt.datetime.now()).date()
    return f"{when:%H:%M}" if when.date() == today else f"{when.month}/{when.day} {when:%H:%M}"


def reset_text(resets_at: int | float | None, now: _dt.datetime | None = None) -> str:
    label = clock_text(resets_at, now)
    return S.LIMIT_RESET_AT.format(time=label) if label else ""


def _found(source: str) -> str:
    """What authenticates, in words for NOT_PLAN_LOGIN / NOT_PLAN_WARNING (nothing when it has no name)."""
    name = S.AUTH_SOURCES.get(source)
    return S.AUTH_FOUND.format(name=name) if name else ""


def _model_name(alias: str) -> str:
    return S.MODEL_NAMES.get(alias, alias)


def _plan_windows_open(raw: dict[str, Any]) -> bool:
    """A rate-limit report shows the plan's 5-hour and weekly windows, and neither is used up."""
    windows = raw.get("unifiedWindows")
    if not isinstance(windows, dict):
        return False
    for name in ("five_hour", "seven_day"):
        window = windows.get(name)
        used = window.get("utilization") if isinstance(window, dict) else None
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used < 1:
            return False
    return True


def _number(value: Any) -> float | None:
    """A real number as a float; None for anything else, a bool, infinity or NaN (Python's json reads those)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # an int beyond the float range
        return None
    return number if math.isfinite(number) else None


def _reset_time(value: Any, longest: float = RESET_SHOWN_LONGEST) -> int | None:
    """A reset time for the panel: after 1970 and at most ``longest`` seconds from now, else None.

    Anything else (1e18, say) is no reset Claude Code could mean, and the panel's clock text
    cannot show it.
    """
    moment = _number(value)
    return int(moment) if moment is not None and 0 < moment <= time.time() + longest else None


def _awake_clock() -> Callable[[], float]:
    """Seconds on a clock that runs on while the PC sleeps and does not move with the PC's clock.

    Not ``time.monotonic()``: it stops while Linux is suspended (and on Windows it depends on
    the Python version), and a hold would then outlast its reset by as long as the PC slept.
    """
    if sys.platform == "win32":
        try:
            import ctypes

            ticks = ctypes.windll.kernel32.GetTickCount64  # counts sleep and hibernation
            ticks.restype, ticks.argtypes = ctypes.c_uint64, []
            return lambda: ticks() / 1000.0
        except (AttributeError, OSError):
            return time.monotonic
    boot = getattr(time, "CLOCK_BOOTTIME", None)  # Linux: counts suspend
    if boot is not None:
        return lambda: time.clock_gettime(boot)
    return time.monotonic


_awake = _awake_clock()


def _boot_id() -> str:
    """This boot's identifier, which moving the PC's clock does not change; "" where there is none.

    Linux has one. Windows has no documented equivalent (its boot time moves with the clock, so
    a moved clock and a restart look alike there): a hold kept over a restart then goes by the
    PC's clock alone.
    """
    if not sys.platform.startswith("linux"):
        return ""
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return ""
    return text if 0 < len(text) <= 64 else ""


async def _user_message(text: str, jpeg: bytes) -> AsyncIterator[dict[str, Any]]:
    yield {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(jpeg).decode("ascii")}},
            ],
        },
        "parent_tool_use_id": None,
    }


class _Requests:
    """Confirmations and questions waiting for the user, answered from the UI thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next = 0
        self._open: dict[int, concurrent.futures.Future] = {}

    def open(self) -> tuple[int, concurrent.futures.Future]:
        with self._lock:
            self._next += 1
            future: concurrent.futures.Future = concurrent.futures.Future()
            self._open[self._next] = future
            return self._next, future

    def answer(self, request_id: int, value: Any) -> bool:
        with self._lock:
            future = self._open.pop(request_id, None)
        if future is None or future.done():
            return False
        future.set_result(value)
        return True

    def close(self, request_id: int) -> None:
        with self._lock:
            self._open.pop(request_id, None)

    def cancel_all(self) -> None:
        with self._lock:
            futures = list(self._open.values())
            self._open.clear()
        for future in futures:
            if not future.done():
                future.set_result(None)


@dataclass
class _Request:
    """A submitted request, from the moment it is accepted until its turn starts (or it is dropped)."""

    seq: int  # submission order: Stop ends every request submitted before it
    text: str
    task_id: int = 0  # given when the panel is told about the request (TaskStarted)
    started: float = field(default_factory=time.monotonic)

    @property
    def announced(self) -> bool:
        return self.task_id != 0


@dataclass
class _Turn:
    task_id: int
    text: str
    seq: int = 0
    started: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    in_flight: bool = False  # the request has been handed to Claude Code
    got_message: bool = False
    stopped_at: float | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted_at: float | None = None
    begun: bool = False  # the desktop side has taken the request (guard and executor)
    abandoned: concurrent.futures.Future | None = None  # a desktop call the turn stopped waiting for
    hand_back: concurrent.futures.Future | None = None  # executor.end_task, queued when the turn was stopped
    handed_over: StopReason | None = None  # the guard went to the request replacing this one; how this one had stopped
    abort: str = ""  # set by the watchdog when it cancels the turn
    final_text: str = ""
    error_kind: str = ""  # AssistantMessage.error, or "desktop" / "desktop_stuck" / "connection"
    error_text: str = ""
    limit_rejected: bool = False
    limit_reset: int | None = None
    holds_begun: set[str] = field(default_factory=set)  # credits holds this turn began (see _plan_serves)
    forced: tuple[Outcome, str] | None = None  # outcome decided by a safety check
    result: Any = None
    finished: bool = False


@dataclass
class _Hold:
    """Usage credits would pay for requests: with "plan only", none is handed to Claude Code before it ends.

    For every model (``model`` ""), or for one model when only that one is paid from credits.
    It ends once ``_awake()`` has reached ``deadline`` and the PC's clock ``until``
    (the same moment as a time of day, for the texts and for keeping the hold over a
    restart): moving the PC's clock does not end it early (see ``_note_clock_jump``).
    """

    until: float  # unix time
    deadline: float  # _awake() at that moment
    reset_known: bool  # ``until`` is Claude Code's reset time, not a guess
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)  # the UsageChanged the panel shows meanwhile
    # (until, reset_known) as the hold began: the reset Claude Code gave (a time that does not
    # depend on the PC's clock), or the guess made then. ``until`` follows the PC's clock while
    # Hayate runs (``_note_clock_jump``); the work folder keeps both, and a restart holds until
    # the later of the two (``restored``): the clock may since have been set right, or not.
    kept_end: tuple[float, bool] | None = None

    def kept(self, boot: str = "") -> dict[str, Any]:
        until, known = self.kept_end if self.kept_end is not None else (self.until, self.reset_known)
        usage = self.usage
        if known and usage.get("status") == "rejected" and usage.get("resets_at") is None:
            usage = {**usage, "resets_at": int(until)}  # dropped while the clock was moved; shown again once it is right
        entry = {"until": until, "reset_known": known, "held_to": self.until, "model": self.model, "usage": usage}
        if boot:  # the end on _awake() means something only within the same boot (see restored)
            entry.update(boot=boot, deadline=self.deadline)
        return entry

    @classmethod
    def restored(cls, entry: Any, now: float, clock: float, boot: str = "") -> _Hold | None:
        """A hold as kept in the work folder; None when it is over, not believable or broken.

        Kept in the same boot (``boot``), its end on ``_awake()`` still holds: the PC's clock
        moved while Hayate was closed does not end it early. It ends at the later of the two
        ends, as ``_note_clock_jump`` has it while Hayate runs.
        """
        if not isinstance(entry, dict):
            return None
        until, model, usage = _number(entry.get("until")), entry.get("model"), entry.get("usage")
        known, moved = bool(entry.get("reset_known")), False
        began = (until, known)  # the end as the hold began (see kept_end)
        deadline = _number(entry.get("deadline"))
        if until is not None and boot and entry.get("boot") == boot and deadline is not None and clock < deadline <= clock + CREDITS_HOLD_LONGEST:
            later = now + deadline - clock
            if later > until + 1.0 or until > now + CREDITS_HOLD_LONGEST:
                until, known, moved = later, False, True  # no longer the reset time Claude Code gave
        held = _number(entry.get("held_to"))  # the end it had while running, by the PC's clock then
        if until is None:
            return None

        def within(end: float | None) -> bool:
            return end is not None and now < end <= now + CREDITS_HOLD_LONGEST

        def believed(end: float | None) -> bool:
            return end is not None and now < end <= now + RESET_SHOWN_LONGEST

        if within(held) and (not within(until) or held > until + 1.0):
            # The clock was moved while Hayate ran (ahead, or put right after a guess made on a
            # wrong clock) and may still be: the later of the two ends. Taken the earlier, the
            # next request could be billed before the reset.
            until, known, moved = held, False, True
        elif not within(until) and (believed(until) or believed(held)):
            # Kept by a clock ahead of the PC's now (set back since, or kept while it ran ahead):
            # it holds for the longest believed.
            until, known, moved = now + CREDITS_HOLD_LONGEST, False, True
        if not now < until <= now + CREDITS_HOLD_LONGEST or not isinstance(model, str) or not isinstance(usage, dict):
            return None
        if usage.get("status") not in ("allowed", "allowed_warning", "rejected"):
            return None
        limit = usage.get("limit_type")
        shown: dict[str, Any] = {"status": usage["status"], "limit_type": limit if isinstance(limit, str) else ""}
        utilization = _number(usage.get("utilization"))
        if utilization is not None:
            shown["utilization"] = utilization
        reset = _reset_time(usage.get("resets_at"), CREDITS_HOLD_LONGEST)
        if reset is not None and not (moved and usage["status"] == "rejected"):  # the hold's own reset moved; the plan's stays
            shown["resets_at"] = reset
        return cls(until, clock + until - now, known, model, shown, began)  # type: ignore[arg-type]  # began[0] is a number here


class _GaveUp(Exception):
    """The turn stopped waiting for a desktop call: it was stopped, or the desktop did not answer."""


async def _in_thread(fn: Callable[..., Any], *args: Any) -> Any:
    """``fn(*args)`` on a new daemon thread.

    Not ``asyncio.to_thread``: the default executor's threads are joined when the loop and
    the interpreter shut down, so a slow sign-in check would hold up quitting.
    """
    future: concurrent.futures.Future = concurrent.futures.Future()

    def work() -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            future.set_result(fn(*args))
        except BaseException as e:
            future.set_exception(e)

    threading.Thread(target=work, name="hayate-call", daemon=True).start()
    return await asyncio.wrap_future(future)


async def _wait_for(future: concurrent.futures.Future, timeout: float) -> bool:
    """Wait for a desktop worker call without cancelling it when the time is up."""
    waiter = asyncio.wrap_future(future)
    waiter.add_done_callback(_retrieve)
    if timeout > 0:
        await asyncio.wait({waiter}, timeout=timeout)
    return future.done()


def _retrieve(future: Any) -> None:
    """Done callback for results nobody waits for any more: failures are logged, not lost."""
    if future.cancelled():
        return
    error = future.exception()
    if error is not None:
        _log_failure("a call failed after it was given up", error, logging.DEBUG)


class AgentController:
    """Owns the Claude session and runs the user's requests. All public methods are thread-safe."""

    def __init__(
        self,
        store: SettingsStore,
        emit: Emit,
        *,
        backend_factory: Callable[[], DesktopBackend] | None = None,
        bridge: UiBridge | None = None,
        own_rects: Callable[[], list[Rect]] | None = None,
        timing: Timing | None = None,
        client_factory: Callable[[Any], Any] | None = None,
        auth_check: Callable[[], AuthStatus] | None = None,
        work_dir: Path | None = None,
        housekeeping_interval: float = HOUSEKEEPING_INTERVAL,
    ):
        self.store = store
        self._emit_raw = emit
        self._backend_factory = backend_factory or _default_backend
        self._bridge = bridge
        self._own_rects = own_rects
        self._timing = timing
        self._client_factory = client_factory or _default_client
        self._auth_check = auth_check  # None: ``auth_status`` on the executable the session is started with
        self._work_dir = work_dir or (app_dir() / "work")
        self._prompt_path = self._work_dir / "system_prompt.txt"
        self._tick = housekeeping_interval

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._inbox: asyncio.Queue | None = None
        self._main_task: asyncio.Task | None = None
        self._loop_ready = threading.Event()
        self._closing = False
        self._cancelled_main = False
        self._started = False  # the start-up (desktop and first connect) is over, however it went

        # Numbering of submitted requests, kept on the calling thread so that a Stop covers
        # exactly the requests the user had submitted when they pressed it.
        self._seq_lock = threading.Lock()
        self._submitted = 0
        self._stop_upto = 0  # every request up to this number was stopped or replaced

        self._phase_lock = threading.Lock()
        self._phase = Phase.STARTING
        self._phase_detail = ""

        self._worker = DesktopWorker()
        self._requests = _Requests()
        self._backend: DesktopBackend | None = None
        self._observer: ScreenObserver | None = None
        self._guard: RunGuard | None = None
        self._executor: ActionExecutor | None = None
        self._runtime: ToolRuntime | None = None

        self._client: Any = None
        self._auth: AuthStatus | None = None
        self._plan_login = False
        self._plan_name = ""
        self._cli_version = ""
        self._model_alias = ""
        self._model_id = ""
        self._effort = ""
        self._plan_only = True  # the mode of the latest connection attempt
        self._env_plan_only: bool | None = None  # the mode the environment is set up for
        self._kept_env: dict[str, str | None] = {}  # what "plan only" took out of the environment
        self._profile_dir = self._work_dir / PROFILE_DIR_NAME
        self._last_sign_in_check = 0.0
        self._expiry_check: asyncio.Task | None = None
        self._expiry_warned: tuple[float, str] | None = None  # (expiry, kind) of the last warning
        # Claude Code reported usage credits: with "plan only", nothing is handed to it until
        # the hold ends (a fresh process would only find out from its first billed response).
        self._holds: dict[str, _Hold] = {}  # by model alias; "" for every model
        self._clock_offset: float | None = None  # time.time() - _awake() when last looked at

        self._turn_task: asyncio.Task | None = None
        self._turn: _Turn | None = None
        self._queued: _Request | None = None  # the request that runs next
        self._task_seq = 0
        self._side_tasks: set[asyncio.Task] = set()
        self._closings: set[asyncio.Task] = set()  # sessions that are still being closed
        self._login_poll: asyncio.Task | None = None

        self._history: collections.deque[tuple[str, str]] = collections.deque(maxlen=RECAP_TURNS)
        self._recap_pending = False
        self._conversation_turns = 0
        self._last_task_end = time.monotonic()
        self._needs_reconnect = False
        self._settings_dirty = False
        self._new_after_turn = False
        self._retry: _Request | None = None  # to run again (same task) after a reconnect
        self._retry_used = False
        self._drop_after: tuple[Phase, str] | None = None  # close the session after this turn
        self._warned: set[str] = set()
        self._focus_hint: int | None = None  # the window that was in front before our panel took focus
        self._user_holding = False  # the user holds one of our hot keys down (hold_for_user)
        self._hold_lock = threading.Lock()  # the flag and the guard hand-over (hold_for_user)

    # ================================================================ public
    @property
    def phase(self) -> Phase:
        with self._phase_lock:
            return self._phase

    def start(self) -> None:
        """Start the agent thread; returns once it accepts commands."""
        if self._thread is not None:
            return
        _gate_sdk_log()
        self._thread = threading.Thread(target=self._thread_main, name="hayate-agent", daemon=True)
        self._thread.start()
        self._loop_ready.wait(10.0)

    def submit(self, text: str) -> None:
        """Run a request. While another one is running, it is stopped and replaced."""
        text = (text or "").strip()
        if not text:
            return
        with self._seq_lock:
            self._stop_upto = self._submitted  # the new request replaces everything submitted before
            self._submitted += 1
            self._call(self._on_submit, _Request(self._submitted, text))

    def stop(self) -> None:
        """Stop the running request (the Stop button), and one that is waiting to run."""
        with self._seq_lock:
            self._stop_upto = self._submitted
            self._call(self._on_user_stop, self._submitted)
        guard = self._guard
        if guard is not None:
            guard.cancel("stopped")

    def answer_confirm(self, request_id: int, approved: bool) -> None:
        self._requests.answer(request_id, bool(approved))

    def answer_question(self, request_id: int, text: str | None) -> None:
        """Answer a question from the model; ``None`` dismisses it and stops the request."""
        answer = (text or "").strip()
        if answer:
            self._requests.answer(request_id, answer)
        else:
            self.stop()

    def set_focus_hint(self, handle: int | None) -> None:
        """Tell the agent which window the user was in before the panel took keyboard focus.

        When a request starts while the panel is the active window, focus goes back to this
        window first (falling back to the front-most other window).
        """
        self._focus_hint = handle

    def hold_for_user(self) -> None:
        """One of our hot keys went down: the agent's input waits until it comes up.

        The summon key (also the push-to-talk key when held) is Ctrl+Alt+Space by default: a
        click the agent makes while the user holds it arrives as Ctrl+Alt+click, and letters it
        types as Ctrl+Alt letters (AltGr characters on many layouts). The guard holds the
        worker's next key or button press until ``release_user_hold()``, or for
        ``USER_HOLD_LONGEST`` seconds (hayate.safety.guard) if the release is never reported.
        """
        # One lock with the hand-over in _create_desktop: a key that goes down while the desktop
        # is being created still holds the new guard, and one that comes up meanwhile leaves no
        # hold behind (the guard never calls back into the controller under its own lock).
        with self._hold_lock:
            self._user_holding = True
            guard = self._guard
            if guard is not None:
                guard.hold_for_user()

    def release_user_hold(self) -> None:
        """The hot key held down came up: the agent's input goes on."""
        with self._hold_lock:
            self._user_holding = False
            guard = self._guard
            if guard is not None:
                guard.release_user_hold()

    def new_conversation(self) -> None:
        self._post("new")

    def apply_settings(self) -> None:
        """Call after ``SettingsStore.update`` so the running session picks the changes up."""
        self._post("settings")

    def recheck_login(self) -> None:
        self._post("recheck")

    def open_login(self) -> None:
        """Open the Claude sign-in (browser) and connect once it has completed."""
        self._post("login")

    def shutdown(self, timeout: float = SHUTDOWN_TIMEOUT) -> None:
        """Stop everything and close the session. Returns after ``timeout`` at the latest."""
        self._closing = True
        guard = self._guard
        if guard is not None:
            guard.cancel("stopped")
        self._requests.cancel_all()
        loop, main = self._loop, self._main_task
        if loop is not None and main is not None and not self._cancelled_main:
            self._cancelled_main = True
            try:
                # Interrupts whatever the main task is waiting for (a connect, say); see _main.
                loop.call_soon_threadsafe(main.cancel)
            except RuntimeError:  # the loop has already closed
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    # ============================================================= plumbing
    def _post(self, command: str, arg: Any = None) -> None:
        loop, inbox = self._loop, self._inbox
        if loop is None or inbox is None or self._closing:
            return
        try:
            loop.call_soon_threadsafe(inbox.put_nowait, (command, arg))
        except RuntimeError:  # the loop has already closed
            pass

    def _call(self, fn: Callable[..., None], *args: Any) -> None:
        """Run ``fn(*args)`` on the agent loop as soon as it is free, even while the main task waits."""
        loop = self._loop
        if loop is None or self._closing:
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # the loop has already closed
            pass

    def _on_worker(self, fn: Callable[..., Any], *args: Any) -> None:
        """Queue desktop work without waiting for it; it runs before anything queued later."""
        try:
            future = self._worker.submit(fn, *args)
        except RuntimeError:  # the worker has been shut down
            return
        future.add_done_callback(_log_worker_failure)

    def _emit(self, event: Any) -> None:
        try:
            self._emit_raw(event)
        except Exception as e:
            _log_failure("event handler failed", e)

    def _set_phase(self, phase: Phase, detail: str = "") -> None:
        with self._phase_lock:
            if self._phase == phase and self._phase_detail == detail:
                return
            self._phase, self._phase_detail = phase, detail
        self._emit(PhaseChanged(phase, detail))

    def _tool_phase(self, phase: Phase) -> None:
        """Phase changes from the tools apply only while a request is actively running."""
        turn = self._turn
        if turn is not None:
            turn.last_activity = time.monotonic()
        with self._phase_lock:
            if self._phase not in (Phase.THINKING, Phase.ACTING, Phase.CONFIRMING) or self._phase == phase:
                return
            self._phase, self._phase_detail = phase, ""
        self._emit(PhaseChanged(phase, ""))

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._side_tasks.add(task)
        task.add_done_callback(self._side_tasks.discard)
        return task

    def _on_cli_stderr(self, line: str) -> None:
        log.debug("claude: %s", line.rstrip())

    # ============================================================ main loop
    def _thread_main(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception as e:
            _log_failure("agent thread crashed", e)
            self._set_phase(Phase.ERROR, S.INTERNAL_ERROR_RESTART)
        finally:
            self._loop_ready.set()

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._main_task = asyncio.current_task()
        self._inbox = asyncio.Queue()
        self._loop_ready.set()
        try:
            await self._startup()
            while True:  # until shutdown() cancels the main task
                try:
                    command, arg = await asyncio.wait_for(self._inbox.get(), timeout=self._tick)
                except asyncio.TimeoutError:
                    try:
                        await self._housekeeping()
                    except Exception as e:
                        _log_failure("housekeeping failed", e)
                    continue
                try:
                    await self._dispatch(command, arg)
                except Exception as e:
                    _log_failure(f"command {command} failed", e)
        except asyncio.CancelledError:
            if not self._closing:
                raise
            # shutdown() cancelled whatever the main task was waiting for: close down now.
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
        finally:
            await self._teardown()

    async def _dispatch(self, command: str, arg: Any) -> None:
        if command == "start":
            await self._start_queued()
        elif command == "turn_done":
            await self._after_turn(arg)
        elif command == "new":
            self._history.clear()
            if self._turn_task is not None:
                self._new_after_turn = True
                if self._turn is not None:
                    self._stop_turn(self._turn)
            elif self._client is not None:
                await self._reconnect(recap=False)
        elif command == "settings":
            if self._turn_task is not None:
                # The confirm mode and the block list hold from the request's next batch on;
                # the rest (model, effort, plan, picture) waits for the request to end.
                if self._executor is not None:
                    self._on_worker(self._configure_safety, self.store.get())
                self._settings_dirty = True
                self._enforce_plan_only()  # does not wait for the request to end
            else:
                await self._apply_settings()
        elif command == "recheck":
            if self._turn_task is None and self._client is None:
                await self._ensure_session()
        elif command == "login":
            await self._begin_login()

    # ============================================================== startup
    async def _startup(self) -> None:
        self._set_phase(Phase.STARTING)
        # The SDK looks for this in our own environment, not in the session's: without it
        # every connect first starts Claude Code once more just to print its version.
        os.environ.setdefault("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
        settings = self.store.get()
        self._load_credits_holds()
        self._follow_plan_only(settings.plan_only)  # before anything starts Claude Code
        hide_child_consoles()
        try:
            self._work_dir.mkdir(parents=True, exist_ok=True)
            self._prompt_path.write_text(prompts.system_prompt(), encoding="utf-8")
            await self._worker.run(self._create_desktop, settings)
        except Exception as e:
            _log_failure("desktop setup failed", e)
            self._set_phase(Phase.ERROR, S.DESKTOP_SETUP_FAILED)
            self._started = True
            return
        await self._ensure_session()
        self._started = True

    def _follow_plan_only(self, plan_only: bool) -> None:
        """Set this process's environment (and so Claude Code's) up for the mode.

        With "plan only", what would make Claude Code authenticate with anything but the plan
        sign-in is taken out, and kept to be put back once the mode is switched off.
        """
        if plan_only == self._env_plan_only:
            return
        self._env_plan_only = plan_only
        self._warned.discard("not_plan")  # said again after each switch
        if plan_only:
            removed = sanitize_environment(kept=self._kept_env, profile_dir=self._profile_dir)
            if removed:
                log.warning("removed from the environment: %s", ", ".join(removed))
                self._emit(Notice("warn", S.API_KEY_REMOVED.format(names="、".join(removed))))
            hold = self._credits_hold()
            if hold is not None:
                self._show_credits_hold(hold)  # reported while "plan only" was off, or before a restart
            return
        restored = restore_environment(self._kept_env)
        if restored:
            log.info("given back to the environment: %s", ", ".join(restored))
        # The holds stay: not heeded while the mode is off, they still are if it is switched
        # on again before the plan has reset (the user changed their mind about paying).

    def _create_desktop(self, settings: Settings) -> None:
        """Runs on the desktop worker thread, which owns the backend from here on."""
        backend = self._backend_factory()
        policy = Policy(settings.blocked_windows)
        observer = ScreenObserver(
            backend, policy, quality=settings.image_quality, target_monitor=settings.target_monitor, own_rects=self._own_rects,
        )
        guard = RunGuard(backend, on_stop=self._guard_stopped)
        guard.stop_on_mouse = settings.stop_on_mouse
        executor = ActionExecutor(
            backend, observer, policy, guard, self._emit,
            confirm=self._confirm, bridge=self._bridge, timing=self._timing,
            confirm_every_step=settings.confirm_mode == "every_step",
        )
        runtime = ToolRuntime(
            executor, self._worker,
            max_steps=lambda: self.store.get().max_steps,
            ask=self._ask_user, on_phase=self._tool_phase, on_stuck=self._tools_stuck,
        )
        guard.start()
        with self._hold_lock:  # see hold_for_user
            self._backend, self._observer, self._guard, self._executor, self._runtime = backend, observer, guard, executor, runtime
            if self._user_holding:  # the key went down before this guard existed
                guard.hold_for_user()

    def _configure_desktop(self, settings: Settings) -> None:
        assert self._observer is not None
        self._configure_safety(settings)
        self._observer.configure(quality=settings.image_quality, target_monitor=settings.target_monitor)

    def _configure_safety(self, settings: Settings) -> None:
        """The confirm mode and the block list (on the worker, so between two batches)."""
        assert self._executor is not None
        self._executor.configure(policy=Policy(settings.blocked_windows), confirm_every_step=settings.confirm_mode == "every_step")
        if self._guard is not None:
            self._guard.stop_on_mouse = settings.stop_on_mouse

    # ============================================================== session
    async def _ensure_session(self) -> bool:
        """Connect to Claude Code if needed. Sets NEEDS_LOGIN / ERROR and returns False on failure.

        Every connection asks Claude Code how it is signed in, alongside starting the session
        (so it adds no waiting): both answers are in before the session is used, and a
        session the answers do not allow is closed unused. The session always runs the
        executable that the check of the same attempt examined.
        """
        if self._client is not None:
            return True
        settings = self.store.get()
        self._plan_only = settings.plan_only
        self._follow_plan_only(settings.plan_only)  # before the check: both see the same environment
        if self._executor is None:
            return False

        # Claude Code starts alongside the check only with the executable the check asks. An
        # injected check names its executable in its answer alone: until it has answered once,
        # nothing starts before it has.
        known = self._auth.cli_path if self._auth is not None and self._auth.cli_found else None
        cli_path = known or (find_cli() if self._auth_check is None else None)
        started = time.monotonic()
        opening = self._start_opening(settings, cli_path) if cli_path is not None else None
        try:
            status = await _in_thread(self._check_sign_in, cli_path)
        except BaseException:
            if opening is not None:
                self._discard(opening)
            raise
        self._auth = status
        self._last_sign_in_check = time.monotonic()
        if opening is not None and status.cli_path != cli_path:
            log.warning("the sign-in check asked %s, not %s: starting that one instead", status.cli_path, cli_path)
            self._discard(opening)
            opening = None
        refusal = self._refusal(status)
        if refusal is not None:
            self._set_phase(*refusal)
            if opening is not None:
                self._discard(opening)
            return False
        self._warn_expiry(status)
        if opening is None:
            opening = self._start_opening(settings, status.cli_path)

        try:
            client, info = await opening
        except Exception as e:
            _log_failure("could not start the Claude session", e)
            if type(e).__name__ == "CLINotFoundError":
                self._set_phase(Phase.ERROR, _cli_missing_text())
            elif isinstance(e, TimeoutError):
                self._set_phase(Phase.ERROR, S.CONNECT_TIMED_OUT)
            else:
                self._set_phase(Phase.ERROR, S.CONNECT_FAILED_RETRY)
            return False

        # What the session reports about itself; when it says nothing either way, the
        # sign-in check of this same attempt has to have proven the plan.
        is_plan, named = account_is_plan(info.get("account"), proven=status.plan_login)
        if is_plan and status.denies_plan:
            is_plan, named = False, status.source  # the check found what really authenticates: name that
        if not is_plan:
            source = named or (status.source if status.logged_in else "")
            log.warning("the session does not prove the plan sign-in (%s)", source or "nothing named")
            if self.store.get().plan_only:
                await self._close_client(client)
                self._set_phase(Phase.ERROR, S.NOT_PLAN_LOGIN.format(found=_found(source)))
                return False
            self._warn_not_plan(source)
        else:
            self._warned.discard("not_plan")
        self._adopt(client, info, settings, is_plan=is_plan, plan_name=named if is_plan else "")
        log.info(
            "session ready in %.2fs (model=%s plan=%s cli=%s)",
            time.monotonic() - started, self._model_id or self._model_alias, is_plan, self._cli_version,
        )
        self._emit(SessionReady(self._model_id or self._model_alias, self._plan_login, self._cli_version, self._plan_name))
        if self.phase in (Phase.STARTING, Phase.NEEDS_LOGIN, Phase.ERROR):
            self._set_phase(Phase.IDLE)
        return True

    def _cli_path(self) -> str | None:
        """The Claude Code executable of the sessions: the one the last sign-in check asked."""
        auth = self._auth
        return auth.cli_path if auth is not None and auth.cli_found else find_cli()

    def _check_sign_in(self, cli_path: str | None) -> AuthStatus:
        """Ask how ``cli_path`` is signed in (blocks: runs on a thread of its own).

        An injected check decides by itself which executable it asks, and says so in its answer.
        """
        check = self._auth_check
        return auth_status(cli_path) if check is None else check()

    def _start_opening(self, settings: Settings, cli_path: str | None) -> asyncio.Task:
        opening = self._spawn(self._open_client(settings, cli_path))
        opening.add_done_callback(_retrieve)
        return opening

    def _refusal(self, status: AuthStatus) -> tuple[Phase, str] | None:
        """Why the sign-in check alone rules this connection out (None: the session decides)."""
        if not status.cli_found:
            return Phase.ERROR, _cli_missing_text()
        if not status.logged_in and not status.error:
            return Phase.NEEDS_LOGIN, S.NEED_LOGIN
        if self.store.get().plan_only and status.denies_plan:
            return Phase.ERROR, S.NOT_PLAN_LOGIN.format(found=_found(status.source))
        return None

    async def _open_client(self, settings: Settings, cli_path: str | None) -> tuple[Any, dict[str, Any]]:
        """Start a Claude Code session; returns it with its server info."""
        assert self._runtime is not None
        options = build_options(
            settings, server=build_server(self._runtime), prompt_path=self._prompt_path, cwd=self._work_dir,
            stderr=self._on_cli_stderr, cli_path=cli_path,
        )
        client = self._client_factory(options)
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await client.connect()
                info = await client.get_server_info() or {}
        except BaseException:
            await self._close_client(client)
            raise
        return client, info if isinstance(info, dict) else {}

    def _discard(self, opening: asyncio.Task) -> None:
        """Drop a session that was being started for a refused connection, without waiting for it."""
        if not opening.done():
            opening.cancel()  # _open_client closes what it has started (in the background)
        elif not opening.cancelled() and opening.exception() is None:
            self._begin_close(opening.result()[0])

    def _adopt(self, client: Any, info: dict[str, Any], settings: Settings, *, is_plan: bool, plan_name: str) -> None:
        assert self._runtime is not None
        self._client = client
        self._plan_login = is_plan
        self._plan_name = plan_name
        self._cli_version = str(info.get("claude_code_version") or "")
        self._model_alias = settings.model
        self._effort = settings.effort
        self._model_id = _resolve_model(info, settings.model)
        self._conversation_turns = 0
        self._needs_reconnect = False
        self._runtime.new_conversation()

    def _warn_not_plan(self, source: str) -> None:
        """Without "plan only": say once (until the plan is proven again) that the plan may not pay."""
        if "not_plan" in self._warned:
            return
        self._warned.add("not_plan")
        self._emit(Notice("warn", S.NOT_PLAN_WARNING.format(found=_found(source))))

    def _warn_expiry(self, status: AuthStatus) -> None:
        """Warn before the stored sign-in runs out: once per expiry date and stage."""
        days = status.days_left()
        if days is None or days >= EXPIRY_WARNING_DAYS or status.expires_at is None:
            return
        kind = "expired" if days < 0 else "soon" if days < 1 else "days"
        if self._expiry_warned == (status.expires_at, kind):
            return
        self._expiry_warned = (status.expires_at, kind)
        if kind == "expired":
            text = S.LOGIN_EXPIRED
        elif kind == "soon":
            text = S.LOGIN_EXPIRING_SOON
        else:
            text = S.LOGIN_EXPIRING.format(days=int(days))
        self._emit(Notice("warn", text))

    async def _recheck_sign_in(self) -> None:
        """The periodic check while one session stays open: only for the expiry warning."""
        self._last_sign_in_check = time.monotonic()
        status = await _in_thread(self._check_sign_in, self._cli_path())
        if status.logged_in and not status.error:
            self._warn_expiry(status)

    async def _close_client(self, client: Any) -> None:
        """Close a session, waiting DISCONNECT_TIMEOUT at most (not at all while shutting down).

        What is not done by then goes on in the background: the SDK first waits for Claude Code
        to exit, then terminates and finally kills it, and cutting that short would leave the
        process running until Hayate quits. Teardown waits for (or cancels) what is left.
        """
        closing = self._begin_close(client)
        if not self._closing:
            await asyncio.wait({closing}, timeout=DISCONNECT_TIMEOUT)

    def _begin_close(self, client: Any) -> asyncio.Task:
        closing = asyncio.ensure_future(self._disconnect(client))
        self._closings.add(closing)
        closing.add_done_callback(self._closings.discard)
        return closing

    @staticmethod
    async def _disconnect(client: Any) -> None:
        try:
            await client.disconnect()
        except Exception as e:
            _log_failure("disconnect failed", e, logging.DEBUG)

    async def _reconnect(self, *, recap: bool) -> bool:
        """Start a fresh conversation (new Claude Code process). Must run on the main task."""
        client, self._client = self._client, None
        if client is not None:
            await self._close_client(client)
        if self._executor is not None:
            self._on_worker(self._executor.forget_screen)  # before the next request's first look
        self._recap_pending = recap and bool(self._history)
        return await self._ensure_session()

    async def _apply_settings(self, *, connect: bool = True) -> None:
        settings = self.store.get()
        if self._executor is not None:
            self._on_worker(self._configure_desktop, settings)  # before the next request's first action
        self._follow_plan_only(settings.plan_only)  # also without a session: the next check needs it
        switched = settings.plan_only != self._plan_only
        if self._client is None:
            if switched and connect and self.phase in (Phase.NEEDS_LOGIN, Phase.ERROR):
                await self._ensure_session()  # what refused the last attempt may allow this one
            return
        if switched or settings.effort != self._effort:
            await self._reconnect(recap=True)
            return
        if settings.model != self._model_alias:
            try:
                await self._client.set_model(settings.model)
            except Exception as e:
                _log_failure("could not switch the model", e)
                await self._reconnect(recap=True)
                return
            self._model_alias = settings.model
            self._model_id = ""
            self._emit(SessionReady(settings.model, self._plan_login, self._cli_version, self._plan_name))
            hold = self._credits_hold() if settings.plan_only else None
            if hold is not None and hold.model:
                self._show_credits_hold(hold)  # switched to the one model credits would pay for

    async def _housekeeping(self) -> None:
        self._expire_credits_holds()
        if self._turn_task is not None or self._queued is not None or self._client is None:
            return
        if self._conversation_stale():
            self._history.clear()
            await self._reconnect(recap=False)  # with a sign-in check of its own
            return
        if self._needs_reconnect:
            await self._reconnect(recap=True)
            return
        if time.monotonic() - self._last_sign_in_check >= SIGN_IN_RECHECK_INTERVAL and (
            self._expiry_check is None or self._expiry_check.done()
        ):
            self._expiry_check = self._spawn(self._recheck_sign_in())

    def _conversation_stale(self) -> bool:
        if self._conversation_turns == 0:
            return False
        window = self.store.get().keep_context_minutes * 60
        return time.monotonic() - self._last_task_end > window

    # ---------------------------------------------------------------- login
    async def _begin_login(self) -> None:
        cli_path = self._auth.cli_path if self._auth is not None else None
        opened = await _in_thread(start_login, cli_path)
        if opened:
            self._emit(Notice("info", S.LOGIN_STARTED))
        else:
            # A warning stays until it is closed: the user needs the time to type the command.
            hint = S.LOGIN_COMMAND_HINT_WINDOWS if sys.platform == "win32" else S.LOGIN_COMMAND_HINT_OTHER
            self._emit(Notice("warn", hint.format(command=login_command(cli_path))))
        if self._login_poll is None or self._login_poll.done():
            self._login_poll = self._spawn(self._poll_login())

    async def _poll_login(self) -> None:
        """Connect once the sign-in has completed: one the current mode accepts, not just any."""
        deadline = time.monotonic() + LOGIN_POLL_TIMEOUT
        while time.monotonic() < deadline and not self._closing:
            await asyncio.sleep(LOGIN_POLL_INTERVAL)
            if self._client is not None:
                return
            status = await _in_thread(self._check_sign_in, self._cli_path())
            if status.logged_in and (status.plan_login or not self.store.get().plan_only):
                self._post("recheck")
                return

    # ============================================================= requests
    # A request is accepted and stopped by callbacks that run on the loop as soon as it is
    # free, not by commands for the main task: the main task may be busy connecting for a
    # while, and a Stop pressed meanwhile must hold at once, and for that request only.
    def _on_submit(self, request: _Request) -> None:
        if self._closing:
            return
        if self._turn_task is not None:
            # It replaces the running request and starts once that one has ended.
            dropped, self._queued = self._queued, request
            if dropped is not None:
                self._end_request(dropped, "stopped", S.OUTCOME_STOPPED)
            self._requests.cancel_all()  # an open confirmation or question of the old request
            turn = self._turn
            if turn is not None and not turn.finished:
                self._stopping(turn)
            guard = self._guard
            if guard is not None:
                if turn is not None and turn.handed_over is None:
                    turn.handed_over = guard.reason or "stopped"
                # Standing by ends what the replaced request still runs on the worker, and
                # Esc pressed while that request winds down stops the new one as well.
                guard.stand_by()
            return
        dropped, self._queued = self._queued, request
        if dropped is not None:  # it was still waiting for the session
            self._end_request(dropped, "stopped", S.OUTCOME_STOPPED)
        if self._guard is not None:
            self._guard.stand_by()  # Esc stops it while it waits; nothing runs for it yet
        self._announce(request)
        self._post("start")

    def _on_user_stop(self, upto: int, reason: StopReason = "stopped") -> None:
        """Stop, Esc, the mouse taken or a question dismissed: ends every request submitted up to ``upto``.

        Scheduled in submission order, so the guard belongs to one of those requests (or
        to none) when this runs, never to a request submitted afterwards.
        """
        self._requests.cancel_all()
        summary = S.OUTCOME_ESCAPE if reason == "escape" else S.OUTCOME_STOPPED
        request = self._queued
        if request is not None and request.seq <= upto:
            self._queued = None
            self._end_request(request, "stopped", summary)
        retry = self._retry
        if retry is not None and retry.seq <= upto:
            self._retry = None
            self._end_request(retry, "stopped", summary)
        turn = self._turn
        if turn is not None and turn.seq <= upto and not turn.finished:
            if reason == "stopped" and self._guard is not None:
                self._guard.cancel("stopped")  # Esc and the mouse have stopped the guard themselves
            self._stopping(turn)  # also when the guard had already been stopped for another reason
        self._settle()

    def _is_stopped(self, seq: int) -> bool:
        return seq <= self._stop_upto

    def _stopped_summary(self) -> str:
        """For a request found stopped later than its stop came: by Esc, or by Stop or a new request."""
        guard = self._guard
        return S.OUTCOME_ESCAPE if guard is not None and guard.reason == "escape" else S.OUTCOME_STOPPED

    def _announce(self, request: _Request, *, now: bool = False) -> None:
        """Tell the panel the request has started, even while it waits (for the app to start, say).

        Not while signed out or in error: such a request only runs if connecting works now,
        and otherwise ends with a notice that says why.
        """
        if request.announced or (not now and self.phase in (Phase.NEEDS_LOGIN, Phase.ERROR)):
            return
        self._task_seq += 1
        request.task_id = self._task_seq
        request.started = time.monotonic()
        self._emit(TaskStarted(request.task_id, request.text))
        self._set_phase(Phase.THINKING)

    def _end_request(self, request: _Request, outcome: Outcome, summary: str) -> None:
        """A request that never ran: stopped, replaced, or impossible to start."""
        if request.announced:
            log.info("task %d: %s before it ran", request.task_id, outcome)
            self._emit(TaskFinished(request.task_id, outcome, summary, time.monotonic() - request.started, 0))
        elif outcome == "error":
            self._emit(Notice("error", summary))
        elif outcome == "limit":
            self._emit(Notice("warn", summary))

    def _refuse_for_credits(self) -> None:
        """With "plan only", the waiting request ends unsent while usage credits would pay for it."""
        request = self._queued
        if request is None:
            return
        why = self._credits_hold_text()
        if why:
            self._queued = None
            log.info("request not sent: the plan's limit is reached and usage credits would pay for it")
            self._end_request(request, "limit", why)

    def _drop_pending(self, detail: str) -> None:
        request, self._queued = self._queued, None
        if request is not None:
            self._end_request(request, "error", detail)

    def _settle(self) -> None:
        """When nothing runs and nothing waits: Esc is not watched, and the phase is not busy."""
        if self._closing or self._turn_task is not None or self._queued is not None or self._retry is not None:
            return
        if self._guard is not None:
            self._guard.end_task()
        with self._phase_lock:
            busy = self._phase in (Phase.THINKING, Phase.ACTING, Phase.CONFIRMING, Phase.STOPPING)
        if busy:
            self._set_phase(Phase.IDLE if self._started else Phase.STARTING)

    # ================================================================ turns
    async def _start_queued(self) -> None:
        if self._turn_task is not None:
            return
        if self._queued is not None:
            self._announce(self._queued)
            self._refuse_for_credits()
        if self._queued is not None and self._client is not None:
            if self._conversation_stale():
                self._history.clear()
                await self._reconnect(recap=False)
            elif self._needs_reconnect:
                await self._reconnect(recap=True)
        if self._queued is not None and self._client is None and not await self._ensure_session():
            self._drop_pending(self._phase_detail or S.NOT_READY)
        self._refuse_for_credits()  # connecting takes a while: the mode may have changed meanwhile
        request = self._queued
        if request is None or self._turn_task is not None:
            self._settle()
            return
        self._queued = None
        self._announce(request, now=True)
        turn = _Turn(request.task_id, request.text, seq=request.seq, started=request.started)
        self._turn = turn
        self._set_phase(Phase.THINKING)
        task = asyncio.ensure_future(self._run_turn(turn))
        self._turn_task = task
        task.add_done_callback(lambda t: self._inbox.put_nowait(("turn_done", t)) if self._inbox is not None else None)

    async def _after_turn(self, task: asyncio.Task) -> None:
        if task is self._turn_task:
            self._turn_task = None
        if not task.cancelled() and task.exception() is not None:
            _log_failure("turn crashed", task.exception())  # type: ignore[arg-type]
            turn, self._turn = self._turn, None
            if turn is not None:
                turn.finished = True
                self._emit(TaskFinished(turn.task_id, "error", S.INTERNAL_ERROR, time.monotonic() - turn.started, 0))
            self._needs_reconnect = True
            self._set_phase(Phase.IDLE)
        if self._closing:
            return
        retry, self._retry = self._retry, None
        if retry is not None:
            if self._queued is None and not self._is_stopped(retry.seq):
                self._queued = retry  # the process was gone before we asked: try once more
            else:  # replaced or stopped while the turn was ending
                self._end_request(retry, "stopped", self._stopped_summary())
        # Esc already stops a request queued here while the session restarts: the guard stood
        # by for it when it was submitted (_on_submit), or for the retry when the failed turn
        # ended (_run_turn), and nothing ends that until the request starts.
        if self._drop_after is not None:
            (phase, detail), self._drop_after = self._drop_after, None
            client, self._client = self._client, None
            if client is not None:
                await self._close_client(client)
            self._needs_reconnect = False
            if self._new_after_turn:
                self._new_after_turn = False
                self._history.clear()
            if self._settings_dirty:
                self._settings_dirty = False
                await self._apply_settings(connect=False)  # the desktop side and the environment only
            self._drop_pending(detail)
            self._set_phase(phase, detail)
            self._settle()
            return
        if self._queued is not None:
            self._announce(self._queued)  # so the wait for a new session is visible
        runtime = self._runtime
        connected = True
        if self._new_after_turn:
            self._new_after_turn = False
            self._history.clear()
            connected = await self._reconnect(recap=False)
        elif self._needs_reconnect or (runtime is not None and runtime.images_sent >= MAX_IMAGES_PER_CONVERSATION):
            connected = await self._reconnect(recap=True)
        if self._settings_dirty:
            self._settings_dirty = False
            await self._apply_settings()
        if not connected:  # the next request cannot run now; the phase says why
            self._drop_pending(self._phase_detail or S.NOT_READY)
        await self._start_queued()

    async def _run_turn(self, turn: _Turn) -> None:
        """One request, from the first screenshot to ``TaskFinished``."""
        assert self._guard is not None and self._executor is not None and self._runtime is not None
        guard, runtime, client = self._guard, self._runtime, self._client
        settings = self.store.get()
        watchdog = self._spawn(self._watch_turn(turn, asyncio.current_task()))
        reason: StopReason | None = None
        try:
            if await self._begin_desktop(turn):
                runtime.begin_task()
                looked = await self._first_look(turn)
                hold = self._credits_hold_text() if looked is not None else ""
                if hold and turn.forced is None:
                    turn.forced = ("limit", hold)  # the last moment before anything is sent
                if looked is not None and not hold and not self._turn_stopped(turn):
                    observation, state = looked
                    recap = list(self._history) if self._recap_pending else None
                    body = prompts.request_text(turn.text, state, recap=recap)
                    async with asyncio.timeout(QUERY_TIMEOUT):
                        await client.query(_user_message(body, observation.jpeg))
                    turn.in_flight = True
                    turn.last_activity = time.monotonic()
                    self._recap_pending = False
                    self._conversation_turns += 1
                    runtime.note_screenshot()
                    if self._turn_stopped(turn):
                        self._stopping(turn)  # stopped while it was handed over: wind it down at once
                    async for message in client.receive_response():
                        turn.last_activity = time.monotonic()
                        turn.got_message = True
                        self._on_message(turn, message)
        except asyncio.CancelledError:
            if not turn.abort:
                raise  # shutting down
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
        except _GaveUp:
            pass  # stopped, or the desktop did not answer (turn.error_kind says which)
        except BackendError as e:
            _log_failure("the desktop failed", e, logging.WARNING)
            turn.error_kind, turn.error_text = "desktop", error_text(e)
        except Exception as e:
            _log_failure("turn failed", e)
            turn.error_kind, turn.error_text = "connection", error_text(e)
            self._needs_reconnect = True
        finally:
            watchdog.cancel()
            if turn.handed_over is None:
                # From here on the guard stops whatever is left of this request on the worker.
                reason = guard.end_task()
                if reason is None and self._may_retry(turn):
                    # The same request runs again once the session has restarted. Esc must stop
                    # it meanwhile (handing the desktop back and reconnecting take a while), and
                    # the grace for an Esc that closed the panel belongs to the submit, not to this.
                    guard.stand_by(grace=False)
            else:
                # The guard stands by for the request that replaced this one, which stops what
                # is left of this one too; it goes on watching Esc for the new request.
                reason = turn.handed_over
            self._requests.cancel_all()
            turn.finished = True
        await self._hand_back_desktop(turn)
        self._finish_turn(turn, settings, reason)

    def _turn_stopped(self, turn: _Turn) -> bool:
        return turn.stop_event.is_set() or self._is_stopped(turn.seq) or (self._guard is not None and self._guard.stopped)

    def _may_retry(self, turn: _Turn) -> bool:
        """The process was gone before Claude had answered anything: the same request may run once more."""
        return (
            turn.error_kind == "connection" and not turn.got_message and turn.forced is None and turn.stopped_at is None
            and not self._retry_used and not self._closing and not self._is_stopped(turn.seq)
        )

    async def _begin_desktop(self, turn: _Turn) -> bool:
        """Start the request on the desktop worker thread, after whatever still runs there.

        A batch of an earlier request may still be inside a slow backend call. Taking the
        guard and the executor for this request on the worker, in order, keeps that batch
        from seeing this request's fresh start: it sees its own request ended, and stops.
        """
        guard, executor = self._guard, self._executor
        assert guard is not None and executor is not None
        claim = threading.Lock()

        def begin() -> bool:
            if not claim.acquire(blocking=False):
                return False  # the turn gave up waiting: this request never starts
            guard.begin_task(keep_stop=True)  # a stop that came while it waited still holds
            executor.begin_task(turn.task_id)
            return True

        try:
            turn.begun = await self._desktop_call(turn, begin)
        except BaseException:
            if not claim.acquire(blocking=False) and turn.abandoned is not None:
                # begin() got the worker just now: it is quick, let it finish so that the
                # guard is not begun again after this turn has ended it.
                turn.begun = await _wait_for(turn.abandoned, 1.0)
            raise
        return turn.begun and not self._turn_stopped(turn)

    async def _first_look(self, turn: _Turn) -> tuple[Any, str] | None:
        """Give the user's window the focus back and take the first screenshot.

        Nothing has reached Claude yet, so any failure here is the desktop's (the session
        is fine); returns None when the request cannot go on.
        """
        executor = self._executor
        assert executor is not None
        try:
            await self._desktop_call(turn, executor.restore_focus, self._focus_hint)
        except _GaveUp:
            raise
        except Exception as e:  # best effort: the model can still click the window itself
            log.debug("could not restore focus: %s", e)
        if self._turn_stopped(turn):
            return None
        try:
            return await self._desktop_call(turn, executor.look, list_windows=True)
        except _GaveUp:
            raise
        except Exception as e:
            _log_failure("could not take the first screenshot", e, logging.WARNING)
            turn.error_kind, turn.error_text = "desktop", error_text(e)
            return None

    async def _desktop_call(self, turn: _Turn, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """``fn`` on the desktop worker, for a turn that has not reached Claude yet.

        Gives up (``_GaveUp``) as soon as the turn is stopped, or when the worker has not
        answered within DESKTOP_TIMEOUT; the call itself may still run, or never return.
        Time the user holds the talk key does not count: the worker waits for that on purpose.
        """
        future = self._worker.submit(fn, *args, **kwargs)
        waiter = asyncio.wrap_future(future)
        stopped = asyncio.ensure_future(turn.stop_event.wait())
        guard = self._guard
        deadline = time.monotonic() + DESKTOP_TIMEOUT
        try:
            while not waiter.done() and not stopped.done():
                if guard is not None and guard.user_hold:
                    deadline = max(deadline, time.monotonic() + DESKTOP_TIMEOUT)
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                await asyncio.wait({waiter, stopped}, timeout=min(left, WATCHDOG_TICK), return_when=asyncio.FIRST_COMPLETED)
        except BaseException:  # the turn itself was cancelled
            waiter.cancel()
            turn.abandoned = future
            raise
        finally:
            stopped.cancel()
        if waiter.done():
            return waiter.result()
        waiter.cancel()  # drops the call if it has not started; a running one goes on alone
        turn.abandoned = future
        if not turn.stop_event.is_set():
            log.warning("turn %d: the desktop did not answer within %.0fs", turn.task_id, DESKTOP_TIMEOUT)
            turn.error_kind = "desktop_stuck"
        raise _GaveUp()

    async def _hand_back_desktop(self, turn: _Turn | None = None, timeout: float | None = None) -> None:
        """After a request, however it ended: no key held, the user's clipboard and IME as they were.

        Queued behind whatever the request left on the worker (which stops at its next step,
        the guard having ended the request), so waiting for it also means that nothing of the
        request can follow its TaskFinished. A call the turn gave up on, or a batch stuck in a
        backend call, may not return for a long time: then the hand-back is only waited for
        briefly and happens whenever the worker is free. The ended guard keeps that leftover
        work from injecting anything meanwhile.
        """
        if turn is not None and not turn.begun:
            return  # a request that never began has not touched the desktop
        future = turn.hand_back if turn is not None and turn.hand_back is not None else self._queue_hand_back()
        if future is None:
            return
        timeout = HAND_BACK_TIMEOUT if timeout is None else timeout
        if turn is not None and ((turn.abandoned is not None and not turn.abandoned.done()) or self._tools_busy()):
            timeout = min(timeout, ABANDONED_CALL_WAIT)
        if not await _wait_for(future, timeout):
            log.debug("the desktop was not handed back within %.1fs", timeout)

    def _queue_hand_back(self) -> concurrent.futures.Future | None:
        executor = self._executor
        if executor is None:
            return None
        try:
            return self._worker.submit(executor.end_task)
        except RuntimeError:  # the worker has been shut down
            return None

    async def _send_interrupt(self, turn: _Turn) -> None:
        if turn.interrupted_at is not None or turn.finished:
            return
        turn.interrupted_at = time.monotonic()
        client = self._client
        if client is None:
            return
        try:
            async with asyncio.timeout(INTERRUPT_TIMEOUT):
                await client.interrupt()
        except Exception as e:
            _log_failure("interrupt failed", e, logging.WARNING)

    async def _watch_turn(self, turn: _Turn, task: asyncio.Task | None) -> None:
        """Cancel a turn that does not end soon after it was stopped, or that went silent."""
        while not turn.finished:
            await asyncio.sleep(WATCHDOG_TICK)
            now = time.monotonic()
            if turn.stopped_at is not None and now - turn.stopped_at > INTERRUPT_GRACE:
                turn.abort = "interrupt_timeout"
            elif turn.in_flight and not self._tools_busy() and now - turn.last_activity > SILENCE_TIMEOUT:
                turn.abort = "no_response"
            else:
                continue
            log.warning("turn %d aborted: %s", turn.task_id, turn.abort)
            self._needs_reconnect = True
            if task is not None:
                task.cancel()
            return

    def _tools_busy(self) -> bool:
        return self._runtime is not None and self._runtime.busy

    # ------------------------------------------------------------- messages
    def _on_message(self, turn: _Turn, message: Any) -> None:
        if isinstance(message, StreamEvent):
            if message.parent_tool_use_id is None:
                event = message.event if isinstance(message.event, dict) else {}
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        self._emit(AssistantDelta(turn.task_id, delta["text"]))
            return
        if isinstance(message, UserMessage):
            # The answers Claude Code gives to the model's calls, also to those that never reached
            # a handler of ours: they count towards the step limit too.
            if message.parent_tool_use_id is None and isinstance(message.content, list) and self._runtime is not None:
                for block in message.content:
                    if isinstance(block, ToolResultBlock):
                        self._runtime.note_tool_result(block.tool_use_id)
            return
        if isinstance(message, AssistantMessage):
            if message.parent_tool_use_id is not None:
                return
            if self._runtime is not None:
                for block in message.content:
                    if isinstance(block, ToolUseBlock):
                        self._runtime.note_tool_use(block.id, block.name)
            text = "".join(block.text for block in message.content if isinstance(block, TextBlock)).strip()
            if message.error:
                turn.error_kind = str(message.error)
                turn.error_text = text
                return
            if message.model and message.model != self._model_id and not message.model.startswith("<"):
                self._model_id = message.model
                self._emit(SessionReady(self._model_id, self._plan_login, self._cli_version, self._plan_name))
            if any(isinstance(block, ToolUseBlock) for block in message.content):
                turn.final_text = ""  # text before a tool call is not the final answer
            elif text:
                turn.final_text = text
            if text:
                self._emit(AssistantText(turn.task_id, text))
            return
        if isinstance(message, RateLimitEvent):
            self._on_rate_limit(turn, message.rate_limit_info)
            return
        if isinstance(message, SystemMessage):
            if message.subtype == "init":
                self._on_init(turn, message.data if isinstance(message.data, dict) else {})
            return
        if isinstance(message, ResultMessage):
            turn.result = message

    # The mode is read when a report arrives, not when the request started: switching
    # "plan only" on holds for the request that is running.
    def _on_init(self, turn: _Turn, data: dict[str, Any]) -> None:
        source = data.get("apiKeySource")
        if source not in (None, "", "none"):
            log.warning("session authenticates with %s", source)
            if self.store.get().plan_only:
                turn.forced = ("error", S.NOT_PLAN_LOGIN.format(found=_found(str(source))))
                self._needs_reconnect = True
                self._stop_turn(turn)
            elif self._plan_login:
                self._plan_login, self._plan_name = False, ""
                self._emit(SessionReady(self._model_id or self._model_alias, False, self._cli_version, ""))
                self._warn_not_plan(str(source))
        extra = [name for name in (data.get("tools") or []) if name not in ALLOWED_TOOLS]
        if extra:
            log.warning("unexpected tools in the session: %s", ", ".join(map(str, extra[:20])))

    def _on_rate_limit(self, turn: _Turn, info: Any) -> None:
        overage = using_overage(info)
        utilization = info.utilization
        if isinstance(utilization, (int, float)) and utilization > 1.5:
            utilization = utilization / 100.0  # reported as a percentage
        hold = self._begin_credits_hold(info, utilization) if overage else None
        if hold is not None:
            turn.holds_begun.add(hold.model)
        if not overage and info.status != "rejected":
            self._plan_serves(self._model_alias, keep=turn.holds_begun)
        self._emit(UsageChanged(
            status=info.status, limit_type=info.rate_limit_type or "", utilization=utilization,
            resets_at=_reset_time(info.resets_at), using_overage=overage,
        ))
        if hold is not None:
            if self.store.get().plan_only:
                log.warning("usage credits in use; stopping (plan only)")
                if turn.forced is None or turn.forced[0] != "error":  # what was paid matters more than why it stopped
                    template = S.OVERAGE_STOPPED_MODEL if hold.model else S.OVERAGE_STOPPED
                    turn.forced = ("limit", template.format(until=self._until_text(hold), model=_model_name(hold.model)))
                self._stop_turn(turn)
                self._refuse_for_credits()  # one that waits to replace it would pay too
                self._show_credits_hold(hold)
            elif "credits" not in self._warned:
                self._warned.add("credits")
                self._emit(Notice("warn", S.CREDITS_IN_USE))
            return  # what the credits carry is not a limit reached (the request goes on)
        if info.status == "rejected":
            turn.limit_rejected = True
            turn.limit_reset = info.resets_at
        elif info.status == "allowed_warning":
            key = f"limit:{info.rate_limit_type or ''}"
            if key not in self._warned:
                self._warned.add(key)
                text = S.LIMIT_WARNING.format(percent=round(utilization * 100)) if isinstance(utilization, (int, float)) else S.LIMIT_WARNING_PLAIN
                if info.overage_status in ("allowed", "allowed_warning"):
                    text += S.CREDITS_ENABLED_NOTE
                self._emit(Notice("warn", text))

    # -------------------------------------------------------------- credits
    # Claude Code learns that usage credits pay only from the response to a request already
    # made, and reports it again only when the state changes. So the report is remembered
    # here (and in the work folder, over a restart): with "plan only", nothing more is handed
    # to Claude Code until the plan's limit resets (any process would pay for its first
    # request again). When credits pay for one model only, the other models go on.
    def _credits_scope(self, info: Any) -> str:
        """The model a credits report concerns alone; "" when it may concern every model.

        A report names no model, and can come from another request than the session's (a side
        request, or the start-up quota probe on the small model): it is one model's only when
        it names the session's model's own limit. Credits that pay beside an open plan
        (overageInUse) do not say for which model, so they hold every model (fail closed).
        Claude Code 2.1.348 describes a per-model usage scope (read from the
        anthropic-ratelimit-unified-usage-scopes header), but where it appears in the report
        and how it names a model is unconfirmed: it is not relied on.
        """
        raw = getattr(info, "raw", None)
        model = self._model_alias
        if not isinstance(raw, dict) or not model:
            return ""
        if _MODEL_WINDOWS.get(info.rate_limit_type) == model and _plan_windows_open(raw):
            # This model's own weekly limit. Claude Code names the used-up window that resets
            # last, which can hide a used-up 5-hour window: the plan's own windows must be
            # shown open as well, or the hold is for every model.
            return model
        return ""

    def _begin_credits_hold(self, info: Any, utilization: Any) -> _Hold:
        self._note_clock_jump()  # for the holds already there; this one is reckoned on the clocks as they are now
        now, clock = time.time(), _awake()
        scope = self._credits_scope(info)
        reset = _number(info.resets_at)
        # Billed to credits although the limiting window is open (a model the plan covers only
        # up to a point): the report's reset is the plan's, not that of what credits pay for.
        raw = getattr(info, "raw", None)
        beside_plan = isinstance(raw, dict) and raw.get("overageInUse") is True and raw.get("isUsingOverage") is not True
        plan_open = info.status != "rejected" and (bool(scope) or beside_plan)
        if not plan_open and reset is not None and now < reset < now + CREDITS_HOLD_LONGEST:
            until, known = reset, True
        else:
            # A model's own limit, and a weekly one, can last up to a week (a weekly reset is not
            # believed when the PC's clock is days off). So can one whose reset lies further away
            # than the longest: the PC's clock is days behind. Not the credits window's own reset,
            # which is the end of the credits period and says nothing of the plan's.
            kind = str(info.rate_limit_type or "")
            weekly = kind.startswith("seven_day") or (reset is not None and reset >= now + CREDITS_HOLD_LONGEST and kind != "overage")
            until, known = now + (CREDITS_HOLD_MODEL_GUESS if scope or plan_open or weekly else CREDITS_HOLD_GUESS), False
        if plan_open:
            # The panel goes on showing the plan's own figures: its limit is not reached.
            usage: dict[str, Any] = {
                "status": info.status, "limit_type": info.rate_limit_type or "", "utilization": _number(utilization),
                "resets_at": _reset_time(reset),
            }
        else:
            limit = info.rate_limit_type if info.rate_limit_type and info.rate_limit_type != "overage" else ""
            earlier = self._holds.get(scope)
            if not limit and earlier is not None:
                limit = str(earlier.usage.get("limit_type") or "")
            # The plan's limit is reached (and nothing is spent on credits); a guess is no reset time.
            usage = {"status": "rejected", "limit_type": limit, "resets_at": int(until) if known else None}
        hold = _Hold(until, clock + until - now, known, scope, usage, (until, known))
        earlier = self._holds.get(scope)
        if earlier is not None and not known:  # a guess never ends a hold that is there sooner
            hold.until, hold.deadline = max(hold.until, earlier.until), max(hold.deadline, earlier.deadline)
            if earlier.kept_end is not None and earlier.kept_end[0] > until:
                hold.kept_end = earlier.kept_end
        self._holds[scope] = hold
        self._save_credits_holds()
        log.info("usage credits reported%s; holding off with \"plan only\" until %s", f" for {scope}" if scope else "", clock_text(until))
        return hold

    def _plan_serves(self, model: str, keep: Collection[str] = ()) -> None:
        """A report that the plan carries this model's requests: the holds it answers end.

        Not the holds in ``keep``, which the running turn began: a report later in the same
        turn can be another request's (a side request on another model, see _credits_scope),
        so it does not show that the plan serves what credits were paying for a moment ago.
        With "plan only" no request is sent while a hold is in force, so these are the only
        holds such a report could otherwise end.
        """
        held = self._holds.get("")
        if "" in keep:
            held = None
        owner = _MODEL_WINDOWS.get(str(held.usage.get("limit_type") or "")) if held is not None else None
        if held is not None and owner and owner != model:
            # Held for every model on another model's own weekly limit, as the plan's windows
            # were not shown open then. They are open now; that model's limit may not be.
            kept = self._holds.get(owner)
            if kept is None or kept.until < held.until:
                self._holds[owner] = replace(held, model=owner, usage=dict(held.usage))
        ended = [scope for scope in dict.fromkeys(("", model)) if scope not in keep and self._holds.pop(scope, None) is not None]
        if not ended:
            return
        self._warned.discard("credits")
        self._save_credits_holds()
        log.info("usage credits hold ended (%s): the plan serves again", ", ".join(scope or "every model" for scope in ended))

    def _expire_credits_holds(self) -> None:
        """End the holds whose time has come, by ``_awake()`` and the PC's clock both."""
        self._note_clock_jump()
        now, clock = time.time(), _awake()
        ended = [scope for scope, hold in self._holds.items() if clock >= hold.deadline and now >= hold.until]
        if not ended:
            return
        for scope in ended:
            del self._holds[scope]
        self._warned.discard("credits")
        self._save_credits_holds()
        log.info("usage credits hold ended (%s): its time has come", ", ".join(scope or "every model" for scope in ended))
        model = self._next_model()
        if "" not in ended and model not in ended:
            return  # only another model's hold: nothing changes for the next request
        hold = self._holds.get("") or self._holds.get(model)
        self._emit(UsageChanged(**hold.usage) if hold is not None else UsageChanged(status="allowed"))  # nothing known about the new window yet
        if self.store.get().plan_only:
            # This process would not report again what it has reported, were credits still
            # to pay: the next request goes to a fresh one, which reports its first response.
            self._needs_reconnect = True

    def _note_clock_jump(self) -> None:
        """When the PC's clock has been moved, every hold ends at the later of the two clocks' ends.

        Moved forward, the PC's clock would end a hold early; moved back, it may have been
        set right after it ran ahead when the report came, and then the deadline on
        ``_awake()`` would end the hold before the reset. Neither is told apart, so neither
        ends it. (Sleep moves neither: ``_awake()`` counts it.)
        """
        now, clock = time.time(), _awake()
        offset, last = now - clock, self._clock_offset
        self._clock_offset = offset
        if last is None or abs(offset - last) <= CLOCK_JUMP:
            return
        log.warning("the PC's clock moved by %+.0f s", offset - last)
        # Neither end goes further than CREDITS_HOLD_LONGEST from now, the furthest a kept hold
        # is believed after a restart (_Hold.restored): a clock set back by days would otherwise
        # hold for that long while running, and then be dropped as not believable.
        longest_until, longest_deadline = now + CREDITS_HOLD_LONGEST, clock + CREDITS_HOLD_LONGEST
        for hold in self._holds.values():
            later = min(now + hold.deadline - clock, longest_until)
            if later > hold.until + 1.0 or hold.until > longest_until:
                # For this run only: the work folder keeps the end as the hold began (_Hold.kept).
                hold.until, hold.reset_known = max(later, min(hold.until, longest_until)), False  # no longer the reset time Claude Code gave
                if hold.usage.get("status") == "rejected":
                    hold.usage["resets_at"] = None
            hold.deadline = max(hold.deadline, min(clock + hold.until - now, longest_deadline))
        if self._holds:
            self._save_credits_holds()

    def _next_model(self) -> str:
        """The model the next request runs on: the session's, or the settings' for a session still to start."""
        return self._model_alias if self._client is not None else self.store.get().model

    def _credits_hold(self) -> _Hold | None:
        """The hold the next request would be refused for (with "plan only"), if any."""
        self._expire_credits_holds()
        return self._holds.get("") or self._holds.get(self._next_model())

    def _credits_hold_text(self) -> str:
        """Why nothing may be handed to Claude Code now; empty when it may."""
        hold = self._credits_hold() if self.store.get().plan_only else None
        if hold is None:
            return ""
        template = S.CREDITS_HOLD_MODEL if hold.model else S.CREDITS_HOLD
        return template.format(until=self._until_text(hold), model=_model_name(hold.model))

    @staticmethod
    def _until_text(hold: _Hold) -> str:
        if hold.model:
            template = S.CREDITS_MODEL_UNTIL_RESET if hold.reset_known else S.CREDITS_MODEL_UNTIL_GUESS
        else:
            template = S.CREDITS_UNTIL_RESET if hold.reset_known else S.CREDITS_UNTIL_GUESS
        return template.format(time=clock_text(hold.until), model=_model_name(hold.model))

    def _show_credits_hold(self, hold: _Hold) -> None:
        """The panel's usage line while the hold is on."""
        self._emit(UsageChanged(**hold.usage))

    def _save_credits_holds(self) -> None:
        path = self._work_dir / CREDITS_HOLD_FILE
        try:
            if not self._holds:
                path.unlink(missing_ok=True)
                return
            self._work_dir.mkdir(parents=True, exist_ok=True)
            part = path.with_name(path.name + ".part")
            boot = _boot_id()
            part.write_text(json.dumps([hold.kept(boot) for hold in self._holds.values()]), encoding="utf-8")
            os.replace(part, path)  # never half a file: a broken one would lose the hold
        except OSError as e:
            log.warning("could not keep the usage credits hold in %s: %s", path, e)

    def _load_credits_holds(self) -> None:
        """The holds of the last run that are still on: a restart must not hand Claude Code a request credits pay for."""
        path = self._work_dir / CREDITS_HOLD_FILE
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as e:  # RecursionError: nested too deep
            log.warning("could not read the usage credits hold in %s: %s", path, error_text(e))
            entries = []
        if not isinstance(entries, list):
            entries = []
        now, clock, boot = time.time(), _awake(), _boot_id()
        for entry in entries:
            try:
                hold = _Hold.restored(entry, now, clock, boot)
            except Exception as e:  # a value nobody foresaw: the entry is broken, and goes from the file
                _log_failure("a kept usage credits hold could not be read", e, logging.WARNING)
                hold = None
            if hold is not None and (hold.model not in self._holds or self._holds[hold.model].until < hold.until):
                self._holds[hold.model] = hold
                log.info("usage credits hold from the last run%s: until %s", f" for {hold.model}" if hold.model else "", clock_text(hold.until))
        if not self._holds or len(self._holds) != len(entries):
            self._save_credits_holds()  # what is over or broken goes

    def _enforce_plan_only(self) -> None:
        """"Plan only" switched on while a request runs: it holds for that request at once."""
        turn = self._turn
        if turn is None or turn.finished or not self.store.get().plan_only:
            return
        hold = self._credits_hold()
        if hold is not None:
            forced: tuple[Outcome, str] = ("limit", S.CREDITS_STOPPED_FOR_PLAN_ONLY.format(until=self._until_text(hold)))
            self._show_credits_hold(hold)
        elif not self._plan_login:
            forced = ("stopped", S.STOPPED_FOR_PLAN_ONLY)
        else:
            return
        log.warning("\"plan only\" switched on: stopping the running request")
        if turn.forced is None and turn.stopped_at is None:  # not one that is ending anyway
            turn.forced = forced
        self._stop_turn(turn)

    # -------------------------------------------------------------- outcome
    def _finish_turn(self, turn: _Turn, settings: Settings, reason: StopReason | None) -> None:
        """``reason`` is how the guard was stopped when the turn ended (a later stop is not this turn's)."""
        assert self._executor is not None and self._runtime is not None
        if reason is None and (turn.stopped_at is not None or (turn.result is None and self._is_stopped(turn.seq))):
            # Stopped before the guard had taken the request, or in the moment between the stop
            # (or the replacing submit) and its reaching the loop: the turn gave up unanswered.
            reason = self._guard.reason if self._guard is not None and self._guard.reason else "stopped"
        result = turn.result
        steps = self._executor.steps if turn.begun else 0
        need_login = False
        if turn.got_message:
            self._retry_used = False

        if turn.forced is not None:
            outcome, summary = turn.forced
        elif reason == "mouse":
            outcome, summary = "takeover", S.OUTCOME_TAKEOVER
        elif reason == "escape":
            outcome, summary = "stopped", S.OUTCOME_ESCAPE
        elif reason == "stopped":
            outcome, summary = "stopped", S.OUTCOME_STOPPED
        elif turn.abort == "no_response":
            outcome, summary = "error", S.NO_RESPONSE
        elif turn.error_kind == "desktop_stuck":
            outcome, summary = "error", S.DESKTOP_NOT_RESPONDING
        elif turn.error_kind == "desktop":
            outcome, summary = "error", S.SCREEN_UNREADABLE  # what failed is in the log
        elif turn.error_kind == "connection":
            if self._may_retry(turn):
                self._retry_used = True
                # The process was gone before we asked: the same task runs once more.
                self._retry = _Request(turn.seq, turn.text, task_id=turn.task_id, started=turn.started)
            outcome, summary = "error", S.SESSION_LOST
        elif turn.limit_rejected and self._plan_login:
            outcome, summary = "limit", S.LIMIT_REACHED.format(reset=reset_text(turn.limit_reset)).strip()
        elif turn.limit_rejected or turn.error_kind == "rate_limit":
            outcome, summary = "limit", S.MODEL_ERROR["rate_limit"]  # not known to be the plan's limit
        elif turn.error_kind:
            need_login = turn.error_kind == "authentication_failed"
            outcome, summary = "error", S.MODEL_ERROR.get(turn.error_kind, S.MODEL_ERROR["unknown"])
        elif result is not None and (result.is_error or (result.terminal_reason not in (None, "completed") and not turn.final_text)):
            outcome, summary = _result_error(result)
        elif self._runtime.limit_hit:
            note = S.OUTCOME_MAX_STEPS.format(n=settings.max_steps)
            outcome, summary = "limit", f"{turn.final_text}\n\n{note}" if turn.final_text else note
        else:
            final = turn.final_text or (result.result if result is not None and isinstance(result.result, str) else "") or ""
            outcome, summary = "done", final.strip() or S.OUTCOME_DONE

        duration = time.monotonic() - turn.started
        self._last_task_end = time.monotonic()
        self._turn = None
        if self._retry is None:
            self._history.append((turn.text, summary))
        log.info("task %d: %s in %.1fs, %d steps", turn.task_id, outcome, duration, steps)
        if self._retry is not None:
            self._set_phase(Phase.THINKING)
            return  # the retry reports the outcome
        self._emit(TaskFinished(turn.task_id, outcome, summary, duration, steps))
        if need_login:
            # The session must not be used any more: the sign-in is gone.
            self._drop_after = (Phase.NEEDS_LOGIN, S.MODEL_ERROR["authentication_failed"])
            self._set_phase(*self._drop_after)
        elif turn.forced is not None and turn.forced[0] == "error":
            self._drop_after = (Phase.ERROR, turn.forced[1])  # not on the plan
            self._set_phase(*self._drop_after)
        elif self._queued is None:
            self._set_phase(Phase.IDLE)

    # ----------------------------------------------------------- stop paths
    def _guard_stopped(self, reason: StopReason) -> None:
        """Called by the guard from whichever thread requested the stop."""
        loop = self._loop
        if loop is None:
            return
        try:
            if reason in ("escape", "mouse"):
                # The user's own stop ends every request submitted so far, like the Stop
                # button, also one that is still waiting: numbered when it happens, and
                # ordered on the loop with the submits.
                with self._seq_lock:
                    self._stop_upto = self._submitted
                    loop.call_soon_threadsafe(self._on_user_stop, self._submitted, reason)
            else:  # by Hayate itself, or by the Stop button (see stop()): for the request running now
                loop.call_soon_threadsafe(self._on_stop, self._turn)
        except RuntimeError:  # the loop has already closed
            pass

    def _on_stop(self, turn: _Turn | None) -> None:
        """``turn`` is the request that was running when the guard was stopped."""
        self._requests.cancel_all()
        if turn is not None and turn is self._turn:
            self._stopping(turn)
        self._settle()

    def _stopping(self, turn: _Turn) -> None:
        """The running request has to end: show it, and have Claude Code wind the turn down."""
        if turn.finished:
            return
        if turn.stopped_at is None:
            turn.stopped_at = time.monotonic()
            turn.stop_event.set()  # desktop waits before the request reached Claude end at once
            if turn.begun:
                # Nothing of the request runs any more: give the desktop back now, not only
                # once Claude Code has wound the turn down.
                turn.hand_back = self._queue_hand_back()
        with self._phase_lock:
            changed = self._phase != Phase.STOPPING
            self._phase, self._phase_detail = Phase.STOPPING, ""
        if changed:
            self._emit(PhaseChanged(Phase.STOPPING, ""))
        if turn.in_flight:
            self._spawn(self._send_interrupt(turn))

    def _tools_stuck(self) -> None:
        """The model keeps calling tools after the step limit: end the request, and say why."""
        turn = self._turn
        if turn is None or turn.stopped_at is not None:
            return  # it is ending already (and how it was stopped is what the user is told)
        if turn.forced is None:
            turn.forced = ("limit", S.OUTCOME_MAX_STEPS.format(n=self.store.get().max_steps))
        self._stop_turn(turn)

    def _stop_turn(self, turn: _Turn) -> None:
        """Hayate itself ends ``turn`` (step limit, credits, sign-in, new conversation).

        Through the guard, which stops what runs on the worker and leads to ``_stopping``;
        not once the guard has gone to the request that replaces the turn.
        """
        if turn.handed_over is None and not turn.finished and self._guard is not None:
            self._guard.cancel("stopped")

    # ------------------------------------------------- questions to the user
    def _confirm(self, title: str, detail: str, source: str) -> bool:
        """Blocks the desktop worker until the user answers (or the request is stopped)."""
        guard = self._guard
        request_id, future = self._requests.open()
        self._emit(ConfirmRequested(request_id, title, detail, source))  # type: ignore[arg-type]
        self._tool_phase(Phase.CONFIRMING)
        value: Any = None
        try:
            while True:
                try:
                    value = future.result(timeout=0.05)
                    break
                except concurrent.futures.TimeoutError:
                    if self._closing or (guard is not None and (guard.stopped or guard.ended)):
                        break
        finally:
            self._requests.close(request_id)
            self._emit(RequestClosed(request_id))
            self._tool_phase(Phase.ACTING)
        return value is True

    async def _ask_user(self, question: str, options: tuple[str, ...]) -> str | None:
        guard = self._guard
        if guard is not None and (guard.stopped or guard.ended):
            return None  # the request is stopped or over: nothing left to ask
        request_id, future = self._requests.open()
        self._emit(QuestionAsked(request_id, question, options))
        self._tool_phase(Phase.CONFIRMING)
        try:
            value = await asyncio.wrap_future(future)
        finally:
            self._requests.close(request_id)
            self._emit(RequestClosed(request_id))
            self._tool_phase(Phase.THINKING)
        return value if isinstance(value, str) and value else None

    # ============================================================= teardown
    async def _teardown(self) -> None:
        """Close everything, within TEARDOWN_TIME: shutdown() does not wait longer.

        What does not finish in time is left behind: a desktop call that never returns stays
        on its daemon thread, and a Claude Code process that does not exit is killed by the
        SDK's exit handler.
        """
        self._closing = True
        deadline = time.monotonic() + TEARDOWN_TIME
        self._requests.cancel_all()
        if self._guard is not None:
            self._guard.cancel("stopped")
        tasks = [t for t in (self._turn_task, *self._side_tasks) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=_left(deadline))
        client, self._client = self._client, None
        if client is not None:
            await self._close_client(client)  # closes in the background; waited for below
        # A request cut short by the shutdown never got to hand the desktop back.
        await self._hand_back_desktop(timeout=min(HAND_BACK_TIMEOUT, _left(deadline)))
        if self._guard is not None:
            self._guard.close(timeout=min(1.0, _left(deadline)))
        if self._backend is not None:
            try:
                closed = await _wait_for(self._worker.submit(self._backend.close), _left(deadline))
            except RuntimeError:  # the worker has been shut down
                closed = False
            if not closed:
                log.debug("the desktop backend was not closed in time")
        self._worker.shutdown()
        closings = [t for t in self._closings if not t.done()]
        if closings:
            await asyncio.wait(closings, timeout=_left(deadline))
            for task in closings:
                task.cancel()
        restore_environment(self._kept_env)  # the process as it was before "plan only"
        self._env_plan_only = None


def _default_backend() -> DesktopBackend:
    from ..desktop.factory import create_backend

    return create_backend()


def _default_client(options: Any) -> Any:
    from claude_agent_sdk import ClaudeSDKClient

    return ClaudeSDKClient(options)


def _resolve_model(info: Any, alias: str) -> str:
    """The concrete model behind an alias, from the session's model list (empty if unknown)."""
    models = info.get("models") if isinstance(info, dict) else None
    if not isinstance(models, list):
        return ""
    for entry in models:
        if isinstance(entry, dict) and entry.get("value") == alias:
            resolved = entry.get("resolvedModel") or entry.get("model") or ""
            return str(resolved)
    return ""


def _left(deadline: float) -> float:
    return max(deadline - time.monotonic(), 0.0)


def _log_worker_failure(future: concurrent.futures.Future) -> None:
    if not future.cancelled() and future.exception() is not None:
        _log_failure("desktop call failed", future.exception())  # type: ignore[arg-type]


def _cli_missing_text() -> str:
    """No Claude Code to run: on an ARM PC that is no install step the user skipped."""
    return S.CLI_NOT_FOR_THIS_PC if no_cli_for_this_cpu() else S.CLI_NOT_FOUND


def _result_error(result: Any) -> tuple[Outcome, str]:
    """A turn Claude Code ended with an error: what the user is told (the detail goes to the log)."""
    status = getattr(result, "api_error_status", None)
    log.warning(
        "the turn ended with an error: subtype=%s terminal_reason=%s status=%s errors=%d: %s",
        result.subtype, result.terminal_reason, status, len(result.errors or []),
        _clean(str(result.result or ""), 160),
    )
    if status == 429:
        return "limit", S.MODEL_ERROR["rate_limit"]
    if isinstance(status, int) and status >= 500:
        return "error", S.MODEL_ERROR["server_error"]
    return "error", S.CLAUDE_FAILED


class _SdkLogGate(logging.Handler):
    """The Agent SDK's own log records, without what they quote.

    The SDK logs some failures itself, with the exception's message ("Fatal error in message
    reader: {e}", which for a broken line holds part of it) or its traceback. Passed on under
    "hayate.sdk": its fixed wording up to the first colon, and the exception's type.
    """

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.WARNING:
            return  # the SDK's info and debug records quote messages, paths and options
        try:
            text = record.getMessage()
        except Exception:
            text = str(record.msg)
        kind = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else ""
        logging.getLogger("hayate.sdk").log(record.levelno, "%s%s", _clean(text.split(":", 1)[0], 160), f" ({kind})" if kind else "")


def _gate_sdk_log() -> None:
    """Route the SDK's log through ``_SdkLogGate`` instead of straight to the log file."""
    sdk = logging.getLogger("claude_agent_sdk")
    if not any(isinstance(handler, _SdkLogGate) for handler in sdk.handlers):
        sdk.addHandler(_SdkLogGate())
    sdk.propagate = False


def _log_failure(what: str, error: BaseException, level: int = logging.ERROR) -> None:
    """Log a failure by its kind and where it happened (see ``error_text``; no raw message)."""
    frames = _frames(error)
    if frames:
        log.log(level, "%s: %s\n%s", what, error_text(error), frames)
    else:
        log.log(level, "%s: %s", what, error_text(error))


def _brief(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean(text: str, limit: int) -> str:
    """One line without terminal escapes or control characters, at most ``limit`` characters."""
    return _brief(_CONTROLS.sub(" ", _ESCAPES.sub("", text)), limit)


def error_text(error: BaseException, limit: int = 160) -> str:
    """An exception for the log: its type and a short, cleaned message, never Claude Code's output.

    A ProcessError carries Claude Code's error output and a CLIJSONDecodeError part of a line
    it printed, either of which can hold the conversation: of those only the type (and the
    exit code) is kept.
    """
    name = type(error).__name__
    names = {cls.__name__ for cls in type(error).__mro__}
    if "ProcessError" in names:
        code = getattr(error, "exit_code", None)
        return f"{name} (exit code {code})" if code is not None else name
    if "CLIJSONDecodeError" in names or "MessageParseError" in names:
        return name
    text = _clean(str(error), limit)
    return f"{name}: {text}" if text else name


def _frames(error: BaseException) -> str:
    """Where an exception was raised, for the log: files, lines and functions only.

    Not the source lines either: the line that raised can hold what the exception carries.
    """
    return "\n".join(f'  File "{f.filename}", line {f.lineno}, in {f.name}' for f in traceback.extract_tb(error.__traceback__))
