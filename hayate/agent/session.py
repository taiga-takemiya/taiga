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
``plan_only`` on (the default) the controller refuses to work when anything else would
authenticate, and stops a task as soon as Claude Code reports that usage credits beyond
the plan are being spent.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import concurrent.futures
import datetime as _dt
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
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
from .auth import AuthStatus, account_is_plan, auth_status, login_command, sanitize_environment, start_login
from .executor import ActionExecutor, DesktopWorker, Timing, UiBridge
from .observe import ScreenObserver
from .tools import ALLOWED_TOOLS, SERVER_NAME, ToolRuntime, build_server
from .winproc import hide_child_consoles

log = logging.getLogger("hayate.session")

HOUSEKEEPING_INTERVAL = 5.0  # s between idle checks
CONNECT_TIMEOUT = 90.0
DISCONNECT_TIMEOUT = 5.0
INTERRUPT_TIMEOUT = 5.0
INTERRUPT_GRACE = 10.0  # a turn must end this soon after an interrupt
HAND_BACK_TIMEOUT = 5.0  # for releasing keys and restoring the clipboard and IME after a request
SILENCE_TIMEOUT = 150.0  # no sign of life from Claude Code for this long = failed
MAX_IMAGES_PER_CONVERSATION = 40  # start a fresh conversation (with a recap) after this many
RECAP_TURNS = 3
LOGIN_POLL_INTERVAL = 2.0
LOGIN_POLL_TIMEOUT = 600.0
EXPIRY_WARNING_DAYS = 3.0

#: Environment for the Claude Code process: nothing but the conversation and our tools.
SESSION_ENV = {
    "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1",
    "ENABLE_TOOL_SEARCH": "false",
    "ENABLE_CLAUDEAI_MCP_SERVERS": "false",  # the owner's claude.ai connectors stay out
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
    "CLAUDE_CODE_DISABLE_FAST_MODE": "1",  # fast mode is billed outside the plan
}


class NotPlanLogin(Exception):
    """Something other than the Claude plan sign-in would authenticate the session."""

    def __init__(self, source: str):
        super().__init__(source)
        self.source = source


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
    """True when a rate-limit report says usage credits beyond the plan are being spent."""
    raw = getattr(info, "raw", None)
    if isinstance(raw, dict) and raw.get("isUsingOverage") is True:
        return True
    if getattr(info, "rate_limit_type", None) == "overage":
        return True
    return getattr(info, "status", None) == "rejected" and getattr(info, "overage_status", None) in ("allowed", "allowed_warning")


def reset_text(resets_at: int | float | None, now: _dt.datetime | None = None) -> str:
    if not resets_at:
        return ""
    try:
        when = _dt.datetime.fromtimestamp(float(resets_at))
    except (OverflowError, OSError, ValueError):
        return ""
    today = (now or _dt.datetime.now()).date()
    label = f"{when:%H:%M}" if when.date() == today else f"{when.month}/{when.day} {when:%H:%M}"
    return S.LIMIT_RESET_AT.format(time=label)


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
class _Turn:
    task_id: int
    text: str
    started: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    in_flight: bool = False  # the request has been handed to Claude Code
    got_message: bool = False
    interrupted_at: float | None = None
    abort: str = ""  # set by the watchdog when it cancels the turn
    final_text: str = ""
    error_kind: str = ""  # AssistantMessage.error, or "desktop" / "connection"
    error_text: str = ""
    limit_rejected: bool = False
    limit_reset: int | None = None
    forced: tuple[Outcome, str] | None = None  # outcome decided by a safety check
    result: Any = None
    finished: bool = False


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
        self._auth_check = auth_check or auth_status
        self._work_dir = work_dir or (app_dir() / "work")
        self._prompt_path = self._work_dir / "system_prompt.txt"
        self._tick = housekeeping_interval

        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._inbox: asyncio.Queue | None = None
        self._loop_ready = threading.Event()
        self._closing = False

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
        self._plan_only = True

        self._turn_task: asyncio.Task | None = None
        self._turn: _Turn | None = None
        self._queued: str | None = None
        self._task_seq = 0
        self._side_tasks: set[asyncio.Task] = set()
        self._login_poll: asyncio.Task | None = None

        self._history: collections.deque[tuple[str, str]] = collections.deque(maxlen=RECAP_TURNS)
        self._recap_pending = False
        self._conversation_turns = 0
        self._last_task_end = time.monotonic()
        self._needs_reconnect = False
        self._settings_dirty = False
        self._new_after_turn = False
        self._retry: tuple[str, int] | None = None  # (text, task id) to run again after a reconnect
        self._retry_used = False
        self._drop_after: tuple[Phase, str] | None = None  # close the session after this turn
        self._warned: set[str] = set()
        self._focus_hint: int | None = None  # the window that was in front before our panel took focus

    # ================================================================ public
    @property
    def phase(self) -> Phase:
        with self._phase_lock:
            return self._phase

    def start(self) -> None:
        """Start the agent thread; returns once it accepts commands."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._thread_main, name="hayate-agent", daemon=True)
        self._thread.start()
        self._loop_ready.wait(10.0)

    def submit(self, text: str) -> None:
        """Run a request. While another one is running, it is stopped and replaced."""
        text = (text or "").strip()
        if text:
            self._post("submit", text)

    def stop(self) -> None:
        """Stop the running request (the Stop button)."""
        self._post("stop")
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

    def shutdown(self, timeout: float = 6.0) -> None:
        self._closing = True
        guard = self._guard
        if guard is not None:
            guard.cancel("stopped")
        self._requests.cancel_all()
        self._post("shutdown", force=True)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    # ============================================================= plumbing
    def _post(self, command: str, arg: Any = None, *, force: bool = False) -> None:
        loop, inbox = self._loop, self._inbox
        if loop is None or inbox is None or (self._closing and not force):
            return
        try:
            loop.call_soon_threadsafe(inbox.put_nowait, (command, arg))
        except RuntimeError:  # the loop has already closed
            pass

    def _emit(self, event: Any) -> None:
        try:
            self._emit_raw(event)
        except Exception:
            log.exception("event handler failed")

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
        except Exception:
            log.exception("agent thread crashed")
            self._set_phase(Phase.ERROR, S.OUTCOME_ERROR.format(message="internal error"))
        finally:
            self._loop_ready.set()

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._inbox = asyncio.Queue()
        self._loop_ready.set()
        try:
            await self._startup()
            while True:
                try:
                    command, arg = await asyncio.wait_for(self._inbox.get(), timeout=self._tick)
                except asyncio.TimeoutError:
                    try:
                        await self._housekeeping()
                    except Exception:
                        log.exception("housekeeping failed")
                    continue
                if command == "shutdown":
                    break
                try:
                    await self._dispatch(command, arg)
                except Exception:
                    log.exception("command %s failed", command)
        finally:
            await self._teardown()

    async def _dispatch(self, command: str, arg: Any) -> None:
        if command == "submit":
            self._queued = arg
            if self._turn_task is not None:
                if self._guard is not None:
                    self._guard.cancel("stopped")  # the new request replaces the running one
                return
            await self._start_queued()
        elif command == "stop":
            self._queued = None
        elif command == "turn_done":
            await self._after_turn(arg)
        elif command == "new":
            self._history.clear()
            if self._turn_task is not None:
                self._new_after_turn = True
                if self._guard is not None:
                    self._guard.cancel("stopped")
            elif self._client is not None:
                await self._reconnect(recap=False)
        elif command == "settings":
            if self._turn_task is not None:
                self._settings_dirty = True
            else:
                await self._apply_settings()
        elif command == "recheck":
            if self._turn_task is None and self._client is None:
                await self._ensure_session(check_auth=True)
        elif command == "login":
            await self._begin_login()

    # ============================================================== startup
    async def _startup(self) -> None:
        self._set_phase(Phase.STARTING)
        settings = self.store.get()
        self._plan_only = settings.plan_only
        if settings.plan_only:
            removed = sanitize_environment()
            if removed:
                log.warning("removed from the environment: %s", ", ".join(removed))
                self._emit(Notice("warn", S.API_KEY_REMOVED.format(names="、".join(removed))))
        hide_child_consoles()
        try:
            self._work_dir.mkdir(parents=True, exist_ok=True)
            self._prompt_path.write_text(prompts.system_prompt(), encoding="utf-8")
            await self._worker.run(self._create_desktop, settings)
        except Exception as e:
            log.exception("desktop setup failed")
            self._set_phase(Phase.ERROR, S.DESKTOP_INIT_FAILED.format(message=e))
            return
        await self._ensure_session(check_auth=True)

    def _create_desktop(self, settings: Settings) -> None:
        """Runs on the desktop worker thread, which owns the backend from here on."""
        backend = self._backend_factory()
        policy = Policy(settings.blocked_windows)
        observer = ScreenObserver(
            backend, policy, quality=settings.image_quality, target_monitor=settings.target_monitor, own_rects=self._own_rects,
        )
        guard = RunGuard(backend, on_stop=self._guard_stopped)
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
        self._backend, self._observer, self._guard, self._executor, self._runtime = backend, observer, guard, executor, runtime

    def _configure_desktop(self, settings: Settings) -> None:
        assert self._executor is not None and self._observer is not None
        self._executor.configure(policy=Policy(settings.blocked_windows), confirm_every_step=settings.confirm_mode == "every_step")
        self._observer.configure(quality=settings.image_quality, target_monitor=settings.target_monitor)

    # ============================================================== session
    async def _ensure_session(self, *, check_auth: bool) -> bool:
        """Connect to Claude Code if needed. Sets NEEDS_LOGIN / ERROR and returns False on failure."""
        if self._client is not None:
            return True
        if self._executor is None:
            return False
        settings = self.store.get()
        if settings.plan_only and not self._plan_only:
            sanitize_environment()  # "plan only" was switched on while running
        self._plan_only = settings.plan_only

        cli_path = self._auth.cli_path if self._auth is not None else None
        if check_auth or self._auth is None:
            status = await asyncio.to_thread(self._auth_check)
            self._auth = status
            cli_path = status.cli_path
            if not status.cli_found:
                self._set_phase(Phase.ERROR, S.CLI_NOT_FOUND)
                return False
            if not status.logged_in and not status.error:
                self._set_phase(Phase.NEEDS_LOGIN, S.NEED_LOGIN)
                return False
            if status.logged_in and settings.plan_only and not status.plan_login:
                self._set_phase(Phase.ERROR, S.NOT_PLAN_LOGIN.format(source=status.source))
                return False
            days = status.days_left()
            if days is not None and days < EXPIRY_WARNING_DAYS and "expiry" not in self._warned:
                self._warned.add("expiry")
                self._emit(Notice("warn", S.LOGIN_EXPIRING.format(days=max(0, int(days)))))

        try:
            await self._connect(settings, cli_path)
        except NotPlanLogin as e:
            self._set_phase(Phase.ERROR, S.NOT_PLAN_LOGIN.format(source=e.source))
            return False
        except Exception as e:
            log.exception("could not start the Claude session")
            name = type(e).__name__
            if name == "CLINotFoundError":
                self._set_phase(Phase.ERROR, S.CLI_NOT_FOUND)
            else:
                self._set_phase(Phase.ERROR, S.CONNECT_FAILED.format(message=_brief(e)))
            return False

        self._emit(SessionReady(self._model_id or self._model_alias, self._plan_login, self._cli_version, self._plan_name))
        if self.phase in (Phase.STARTING, Phase.NEEDS_LOGIN, Phase.ERROR):
            self._set_phase(Phase.IDLE)
        return True

    async def _connect(self, settings: Settings, cli_path: str | None) -> None:
        assert self._runtime is not None
        options = build_options(
            settings, server=build_server(self._runtime), prompt_path=self._prompt_path, cwd=self._work_dir,
            stderr=self._on_cli_stderr, cli_path=cli_path,
        )
        client = self._client_factory(options)
        started = time.monotonic()
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await client.connect()
                info = await client.get_server_info() or {}
        except BaseException:
            await self._close_client(client)
            raise
        account = info.get("account") if isinstance(info, dict) else None
        is_plan, source = account_is_plan(account)
        if settings.plan_only and not is_plan:
            await self._close_client(client)
            raise NotPlanLogin(source)
        if not is_plan:
            self._emit(Notice("warn", S.NOT_PLAN_LOGIN.format(source=source)))

        self._client = client
        self._plan_login = is_plan and (self._auth is None or bool(self._auth.error) or self._auth.plan_login)
        self._plan_name = source if is_plan else ""
        self._cli_version = str(info.get("claude_code_version") or "") if isinstance(info, dict) else ""
        self._model_alias = settings.model
        self._effort = settings.effort
        self._model_id = _resolve_model(info, settings.model)
        self._conversation_turns = 0
        self._needs_reconnect = False
        self._runtime.new_conversation()
        log.info("session ready in %.2fs (model=%s plan=%s cli=%s)", time.monotonic() - started, self._model_id or self._model_alias, is_plan, self._cli_version)

    async def _close_client(self, client: Any) -> None:
        try:
            async with asyncio.timeout(DISCONNECT_TIMEOUT):
                await client.disconnect()
        except Exception:
            log.debug("disconnect failed", exc_info=True)

    async def _reconnect(self, *, recap: bool, check_auth: bool = False) -> bool:
        """Start a fresh conversation (new Claude Code process). Must run on the main task."""
        client, self._client = self._client, None
        if client is not None:
            await self._close_client(client)
        if self._executor is not None:
            await self._worker.run(self._executor.forget_screen)
        self._recap_pending = recap and bool(self._history)
        return await self._ensure_session(check_auth=check_auth)

    async def _apply_settings(self) -> None:
        settings = self.store.get()
        if self._executor is not None:
            await self._worker.run(self._configure_desktop, settings)
        if self._client is None:
            return
        if settings.plan_only != self._plan_only or settings.effort != self._effort:
            await self._reconnect(recap=True, check_auth=settings.plan_only)
            return
        if settings.model != self._model_alias:
            try:
                await self._client.set_model(settings.model)
            except Exception:
                log.exception("could not switch the model")
                await self._reconnect(recap=True)
                return
            self._model_alias = settings.model
            self._model_id = ""
            self._emit(SessionReady(settings.model, self._plan_login, self._cli_version, self._plan_name))

    async def _housekeeping(self) -> None:
        if self._turn_task is not None or self._client is None:
            return
        if self._conversation_stale():
            self._history.clear()
            await self._reconnect(recap=False)

    def _conversation_stale(self) -> bool:
        if self._conversation_turns == 0:
            return False
        window = self.store.get().keep_context_minutes * 60
        return time.monotonic() - self._last_task_end > window

    # ---------------------------------------------------------------- login
    async def _begin_login(self) -> None:
        cli_path = self._auth.cli_path if self._auth is not None else None
        opened = await asyncio.to_thread(start_login, cli_path)
        if opened:
            self._emit(Notice("info", S.LOGIN_STARTED))
        else:
            self._emit(Notice("info", S.LOGIN_COMMAND_HINT.format(command=login_command(cli_path))))
        if self._login_poll is None or self._login_poll.done():
            self._login_poll = self._spawn(self._poll_login())

    async def _poll_login(self) -> None:
        deadline = time.monotonic() + LOGIN_POLL_TIMEOUT
        while time.monotonic() < deadline and not self._closing:
            await asyncio.sleep(LOGIN_POLL_INTERVAL)
            if self._client is not None:
                return
            status = await asyncio.to_thread(self._auth_check)
            if status.logged_in:
                self._post("recheck")
                return

    # ================================================================ turns
    async def _start_queued(self) -> None:
        if self._queued is None or self._turn_task is not None:
            return
        if self._client is not None and self._conversation_stale():
            self._history.clear()
            await self._reconnect(recap=False)
        if self._client is None and not await self._ensure_session(check_auth=True):
            self._queued = None
            detail = self._phase_detail or S.NOT_READY
            self._emit(Notice("error", detail))
            return
        text, self._queued = self._queued, None
        retry, self._retry = self._retry, None
        task_id = retry[1] if retry is not None and retry[0] == text else None
        task = asyncio.ensure_future(self._run_turn(text, task_id))
        self._turn_task = task
        task.add_done_callback(lambda t: self._inbox.put_nowait(("turn_done", t)) if self._inbox is not None else None)

    async def _after_turn(self, task: asyncio.Task) -> None:
        if task is self._turn_task:
            self._turn_task = None
        if not task.cancelled() and task.exception() is not None:
            log.error("turn crashed", exc_info=task.exception())
            turn, self._turn = self._turn, None
            if turn is not None:
                self._emit(TaskFinished(turn.task_id, "error", S.OUTCOME_ERROR.format(message="internal error"), time.monotonic() - turn.started, 0))
            self._needs_reconnect = True
            self._set_phase(Phase.IDLE)
        if self._closing:
            return
        if self._drop_after is not None:
            (phase, detail), self._drop_after = self._drop_after, None
            client, self._client = self._client, None
            if client is not None:
                await self._close_client(client)
            self._queued = self._retry = None
            self._needs_reconnect = False
            self._set_phase(phase, detail)
            return
        runtime = self._runtime
        if self._new_after_turn:
            self._new_after_turn = False
            self._history.clear()
            await self._reconnect(recap=False)
        elif self._needs_reconnect or (runtime is not None and runtime.images_sent >= MAX_IMAGES_PER_CONVERSATION):
            await self._reconnect(recap=True)
        if self._settings_dirty:
            self._settings_dirty = False
            await self._apply_settings()
        if self._retry is not None:
            if self._queued is None and self._client is not None:
                self._queued = self._retry[0]
            else:  # a newer request replaces it, or reconnecting failed: report the failure
                text, task_id = self._retry
                self._retry = None
                self._emit(TaskFinished(task_id, "error", S.SESSION_LOST, 0.0, 0))
                if self._queued is None and self.phase == Phase.THINKING:
                    self._set_phase(Phase.IDLE)
        await self._start_queued()

    async def _run_turn(self, text: str, task_id: int | None = None) -> None:
        """One request, from the first screenshot to ``TaskFinished``. ``task_id`` is given for a retry."""
        assert self._guard is not None and self._executor is not None and self._runtime is not None
        guard, executor, runtime, client = self._guard, self._executor, self._runtime, self._client
        if task_id is None:
            self._task_seq += 1
            turn = _Turn(self._task_seq, text)
        else:
            turn = _Turn(task_id, text)
        self._turn = turn
        settings = self.store.get()
        guard.begin_task()
        executor.begin_task(turn.task_id)
        runtime.begin_task()
        if task_id is None:
            self._emit(TaskStarted(turn.task_id, text))
        self._set_phase(Phase.THINKING)
        watchdog = self._spawn(self._watch_turn(turn, asyncio.current_task()))
        try:
            try:
                await self._worker.run(executor.restore_focus, self._focus_hint)
            except BackendError as e:  # best effort: the model can still click the window itself
                log.debug("could not restore focus: %s", e)
            observation, state = await self._worker.run(executor.look, list_windows=True)
            if not guard.stopped:
                recap = list(self._history) if self._recap_pending else None
                body = prompts.request_text(text, state, recap=recap)
                await client.query(_user_message(body, observation.jpeg))
                turn.in_flight = True
                turn.last_activity = time.monotonic()
                self._recap_pending = False
                self._conversation_turns += 1
                runtime.note_screenshot()
                if guard.stopped:
                    await self._send_interrupt(turn)
                async for message in client.receive_response():
                    turn.last_activity = time.monotonic()
                    turn.got_message = True
                    self._on_message(turn, message, settings)
        except asyncio.CancelledError:
            if not turn.abort:
                raise  # shutting down
            current = asyncio.current_task()
            if current is not None:
                current.uncancel()
        except BackendError as e:
            turn.error_kind, turn.error_text = "desktop", str(e)
        except Exception as e:
            log.exception("turn failed")
            turn.error_kind, turn.error_text = "connection", _brief(e)
            self._needs_reconnect = True
        finally:
            watchdog.cancel()
            guard.end_task()
            self._requests.cancel_all()
            turn.finished = True
        await self._hand_back_desktop()
        self._finish_turn(turn, settings)

    async def _hand_back_desktop(self) -> None:
        """After a request, however it ended: no key held, the user's clipboard and IME as they were."""
        executor = self._executor
        if executor is None:
            return
        try:
            async with asyncio.timeout(HAND_BACK_TIMEOUT):
                await self._worker.run(executor.end_task)
        except Exception:
            log.debug("could not hand the desktop back cleanly", exc_info=True)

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
        except Exception:
            log.warning("interrupt failed", exc_info=True)

    async def _watch_turn(self, turn: _Turn, task: asyncio.Task | None) -> None:
        """Cancel a turn that does not end after an interrupt, or that went silent."""
        while not turn.finished:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            if turn.interrupted_at is not None and now - turn.interrupted_at > INTERRUPT_GRACE:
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
    def _on_message(self, turn: _Turn, message: Any, settings: Settings) -> None:
        if isinstance(message, StreamEvent):
            if message.parent_tool_use_id is None:
                event = message.event if isinstance(message.event, dict) else {}
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        self._emit(AssistantDelta(turn.task_id, delta["text"]))
            return
        if isinstance(message, AssistantMessage):
            if message.parent_tool_use_id is not None:
                return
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
            self._on_rate_limit(turn, message.rate_limit_info, settings)
            return
        if isinstance(message, SystemMessage):
            if message.subtype == "init":
                self._on_init(turn, message.data if isinstance(message.data, dict) else {}, settings)
            return
        if isinstance(message, ResultMessage):
            turn.result = message

    def _on_init(self, turn: _Turn, data: dict[str, Any], settings: Settings) -> None:
        source = data.get("apiKeySource")
        if source not in (None, "", "none"):
            log.warning("session authenticates with %s", source)
            if settings.plan_only:
                turn.forced = ("error", S.NOT_PLAN_LOGIN.format(source=source))
                self._needs_reconnect = True
                if self._guard is not None:
                    self._guard.cancel("stopped")
        extra = [name for name in (data.get("tools") or []) if name not in ALLOWED_TOOLS]
        if extra:
            log.warning("unexpected tools in the session: %s", ", ".join(map(str, extra[:20])))

    def _on_rate_limit(self, turn: _Turn, info: Any, settings: Settings) -> None:
        overage = using_overage(info)
        utilization = info.utilization
        if isinstance(utilization, (int, float)) and utilization > 1.5:
            utilization = utilization / 100.0  # reported as a percentage
        self._emit(UsageChanged(
            status=info.status, limit_type=info.rate_limit_type or "", utilization=utilization,
            resets_at=info.resets_at, using_overage=overage,
        ))
        if overage and settings.plan_only:
            log.warning("usage credits in use; stopping (plan only)")
            turn.forced = ("limit", S.OVERAGE_STOPPED)
            if self._guard is not None:
                self._guard.cancel("stopped")
            return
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

    # -------------------------------------------------------------- outcome
    def _finish_turn(self, turn: _Turn, settings: Settings) -> None:
        assert self._guard is not None and self._executor is not None and self._runtime is not None
        reason: StopReason | None = self._guard.reason
        result = turn.result
        steps = self._executor.steps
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
        elif turn.error_kind == "desktop":
            outcome, summary = "error", S.DESKTOP_ERROR.format(message=turn.error_text)
        elif turn.error_kind == "connection":
            if not turn.got_message and not self._retry_used and not self._closing:
                self._retry_used = True
                self._retry = (turn.text, turn.task_id)  # the process was gone before we asked: try once more
            outcome, summary = "error", S.SESSION_LOST
        elif turn.limit_rejected or turn.error_kind == "rate_limit":
            outcome, summary = "limit", S.LIMIT_REACHED.format(reset=reset_text(turn.limit_reset)).strip()
        elif turn.error_kind:
            need_login = turn.error_kind == "authentication_failed"
            outcome, summary = "error", S.MODEL_ERROR.get(turn.error_kind, S.MODEL_ERROR["unknown"])
        elif result is not None and (result.is_error or (result.terminal_reason not in (None, "completed") and not turn.final_text)):
            detail = _brief(result.result or " / ".join(result.errors or []) or result.terminal_reason or result.subtype)
            outcome, summary = "error", S.OUTCOME_ERROR.format(message=detail)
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
            loop.call_soon_threadsafe(self._on_stop, reason)
        except RuntimeError:
            pass

    def _on_stop(self, reason: StopReason) -> None:
        self._requests.cancel_all()
        turn = self._turn
        if turn is None or turn.finished:
            return
        with self._phase_lock:
            changed = self._phase != Phase.STOPPING
            self._phase, self._phase_detail = Phase.STOPPING, ""
        if changed:
            self._emit(PhaseChanged(Phase.STOPPING, ""))
        if turn.in_flight:
            self._spawn(self._send_interrupt(turn))

    def _tools_stuck(self) -> None:
        """The model keeps calling tools after the step limit: end the request."""
        if self._guard is not None:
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
                    if self._closing or (guard is not None and guard.stopped):
                        break
        finally:
            self._requests.close(request_id)
            self._emit(RequestClosed(request_id))
            self._tool_phase(Phase.ACTING)
        return value is True

    async def _ask_user(self, question: str, options: tuple[str, ...]) -> str | None:
        guard = self._guard
        if guard is not None and guard.stopped:
            return None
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
        self._closing = True
        self._requests.cancel_all()
        if self._guard is not None:
            self._guard.cancel("stopped")
        tasks = [t for t in (self._turn_task, *self._side_tasks) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        client, self._client = self._client, None
        if client is not None:
            await self._close_client(client)
        await self._hand_back_desktop()  # a request cut short by the shutdown never got there
        if self._guard is not None:
            self._guard.close()
        if self._backend is not None:
            try:
                async with asyncio.timeout(3.0):
                    await self._worker.run(self._backend.close)
            except Exception:
                log.debug("backend close failed", exc_info=True)
        self._worker.shutdown()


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


def _brief(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
