"""AgentController against a scripted stand-in for the Claude Code session."""

import asyncio
import logging
import os
import sys
import threading
import time

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    CLIJSONDecodeError,
    ProcessError,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from hayate import strings as S
from hayate.agent import session as session_module
from hayate.agent import tools as tools_module
from hayate.agent.auth import AuthStatus
from hayate.agent.executor import Timing
from hayate.agent.session import AgentController, reset_text, using_overage
from hayate.config import SettingsStore
from hayate.desktop.base import Rect, WindowInfo
from hayate.desktop.fake import FakeBackend
from hayate.events import (
    AssistantDelta,
    AssistantText,
    ConfirmRequested,
    EventLog,
    Notice,
    Phase,
    PhaseChanged,
    QuestionAsked,
    RequestClosed,
    SessionReady,
    StepFinished,
    StepStarted,
    TaskFinished,
    TaskStarted,
    UsageChanged,
)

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


def tool_call(tool_id, name="mcp__pc__computer", **arguments):
    return AssistantMessage(content=[ToolUseBlock(id=tool_id, name=name, input=arguments)], model=MODEL)


def tool_answer(tool_id, text, *, is_error=None):
    """Claude Code's report of what a tool call returned (a user message in its output)."""
    return UserMessage(content=[ToolResultBlock(tool_use_id=tool_id, content=[{"type": "text", "text": text}], is_error=is_error)])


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


class Rig:
    def __init__(self, tmp_path, monkeypatch, *, auth=PLAN_AUTH, tick=0.05, **settings):
        self.sanitized = []  # the keyword arguments of every call
        monkeypatch.setattr(session_module, "sanitize_environment", lambda environ=None, **kw: self.sanitized.append(kw) or list(self.removed))
        self.removed = []
        self.fb = FakeBackend(1000, 800)
        self.fb.add_window("メモ帳", Rect(0, 0, 900, 700), "notepad.exe")
        self.pressed = []
        self.fb.add_button(Rect(400, 300, 120, 40), "OK", lambda b: self.pressed.append("OK"))
        self.store = SettingsStore(tmp_path / "settings.json")
        if settings:
            self.store.update(**settings)
        self.log = EventLog()
        self.hub = Hub()
        self.auth = auth
        self.auth_calls = 0
        self.auth_threads = []
        self.controller = AgentController(
            self.store, self.log, backend_factory=lambda: self.fb, timing=Timing.instant(),
            client_factory=self.hub.factory, auth_check=self._auth, work_dir=tmp_path / "work",
            housekeeping_interval=tick,
        )
        self.hub.controller = self.controller

    def _auth(self):
        self.auth_calls += 1
        self.auth_threads.append(threading.current_thread())
        return self.auth

    def start(self, phase=Phase.IDLE):
        self.controller.start()
        self.wait(lambda: self.controller.phase == phase, what=f"phase {phase}")
        return self

    def wait(self, condition, timeout=5.0, what="condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = condition()
            if value:
                return value
            time.sleep(0.005)
        raise AssertionError(f"timed out waiting for {what}; events: {[type(e).__name__ for e in self.log.events][-25:]}")

    def finished(self, count=1):
        self.wait(lambda: len(self.log.of(TaskFinished)) >= count, what=f"{count} finished task(s)")
        return self.log.of(TaskFinished)[count - 1]

    def idle(self):
        self.wait(lambda: self.controller.phase == Phase.IDLE, what="idle")

    def script(self, fn):
        self.hub.scripts.append(fn)
        return fn

    def phases(self):
        return [e.phase for e in self.log.of(PhaseChanged)]

    def close(self):
        self.controller.shutdown()


@pytest.fixture
def make_rig(tmp_path, monkeypatch):
    rigs = []

    def make(**kw):
        rig = Rig(tmp_path, monkeypatch, **kw)
        rigs.append(rig)
        return rig

    yield make
    for rig in rigs:
        rig.close()


@pytest.fixture
def rig(make_rig):
    return make_rig().start()


async def hello(client):
    yield init()
    yield delta("こん")
    yield delta("にちは")
    yield assistant("こんにちは")


def past_escape_grace(rig):
    """Wait until an Esc counts: the one that closed the panel just before a submit is ignored for a moment."""
    guard = rig.controller._guard
    rig.wait(lambda: time.monotonic() >= guard._ignore_escape_until, what="the end of the Esc grace")


# ---- start-up -----------------------------------------------------------------------
def test_startup_reaches_idle_and_reports_the_session(rig):
    assert rig.phases()[0] == Phase.STARTING or rig.controller.phase == Phase.IDLE
    (ready,) = rig.log.of(SessionReady)
    assert ready == SessionReady(MODEL, True, "2.1.350", "Claude Max")
    assert rig.sanitized  # plan-only is the default: the environment was cleaned
    (client,) = rig.hub.clients
    options = client.options
    assert options.tools == [] and options.allowed_tools == ["mcp__pc__computer", "mcp__pc__ask_user"]
    assert options.setting_sources == [] and options.strict_mcp_config is True
    assert options.model == "sonnet" and options.effort is None
    assert options.env["CLAUDE_CODE_DISABLE_FAST_MODE"] == "1" and options.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    # Nothing about the conversation leaves the PC or is kept on disk beyond what the request needs.
    assert options.env["DISABLE_TELEMETRY"] == "1" and options.env["DISABLE_ERROR_REPORTING"] == "1"
    assert options.env["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] == "1"
    assert "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in options.env  # not shown to leave the rate-limit reports alone
    assert "no-session-persistence" in options.extra_args
    assert "Hayate" in (rig.controller._prompt_path).read_text(encoding="utf-8")


def test_removed_api_key_variables_are_reported(make_rig):
    rig = make_rig()
    rig.removed = ["ANTHROPIC_API_KEY"]
    rig.start()
    (notice,) = [n for n in rig.log.of(Notice) if "ANTHROPIC_API_KEY" in n.message]
    assert notice.level == "warn"


def _unused(rig):
    """No session was taken into use: any Claude Code started alongside the sign-in check was closed unused."""
    return rig.log.of(SessionReady) == [] and all(c.sent == [] and not c.connected for c in rig.hub.clients)


def test_not_signed_in_then_signed_in(make_rig):
    rig = make_rig(auth=AuthStatus("/fake/claude", logged_in=False)).start(Phase.NEEDS_LOGIN)
    rig.wait(lambda: _unused(rig), what="nothing in use")
    rig.controller.submit("こんにちは")  # must not run, and must not be kept for later
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.level == "error"], what="error notice")
    assert rig.log.of(TaskStarted) == []
    rig.auth = PLAN_AUTH
    rig.controller.recheck_login()
    rig.idle()
    assert rig.log.of(TaskStarted) == [] and [c.connected for c in rig.hub.clients].count(True) == 1
    rig.script(hello)
    rig.controller.submit("次")  # runs after anything that was still queued: only this one runs
    assert rig.finished().task_id == 1
    assert [t.text for t in rig.log.of(TaskStarted)] == ["次"] and len(rig.hub.sent_texts) == 1


def test_cli_missing_is_an_error(make_rig):
    rig = make_rig(auth=AuthStatus(None, error="not_found")).start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.CLI_NOT_FOUND


def test_api_key_login_is_refused_when_plan_only(make_rig):
    auth = AuthStatus("/fake/claude", logged_in=True, method="api_key", provider="firstParty", api_key_source="ANTHROPIC_API_KEY")
    rig = make_rig(auth=auth).start(Phase.ERROR)
    detail = rig.log.of(PhaseChanged)[-1].detail
    assert detail == S.NOT_PLAN_LOGIN.format(found="（環境変数 ANTHROPIC_API_KEY の APIキー）")
    rig.wait(lambda: _unused(rig), what="nothing in use")


def test_session_that_reports_api_billing_is_refused_when_plan_only(make_rig):
    rig = make_rig()
    rig.hub.server_info = {**PLAN_INFO, "account": {"apiKeySource": "/login managed key", "tokenSource": "none", "apiProvider": "firstParty"}}
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.NOT_PLAN_LOGIN.format(found="（Claude Console の APIキー）")
    assert rig.hub.clients[0].disconnected and _unused(rig)


def test_without_plan_only_a_non_plan_session_runs_with_a_warning(make_rig):
    rig = make_rig(plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": {"apiKeySource": "/login managed key", "tokenSource": "none", "apiProvider": "firstParty"}}
    rig.start()
    assert not rig.sanitized
    (ready,) = rig.log.of(SessionReady)
    assert ready.plan_login is False and ready.plan == ""
    (warning,) = [n for n in rig.log.of(Notice) if n.level == "warn"]
    assert warning.message == S.NOT_PLAN_WARNING.format(found="（Claude Console の APIキー）")


def test_connect_failure_is_an_error_and_a_later_request_retries(make_rig):
    rig = make_rig()
    rig.hub.connect_error = RuntimeError("spawn failed")
    rig.start(Phase.ERROR)
    # In Japanese, with what to do; the exception's own text stays in the log.
    assert rig.log.of(PhaseChanged)[-1].detail == S.CONNECT_FAILED_RETRY
    rig.hub.connect_error = None
    rig.script(hello)
    rig.controller.submit("こんにちは")
    assert rig.finished().outcome == "done"


def test_login_expiry_warning(make_rig):
    soon = time.time() + 86400 * 1.5
    rig = make_rig(auth=AuthStatus("/fake/claude", logged_in=True, method="claude.ai", provider="firstParty", expires_at=soon)).start()
    assert [n for n in rig.log.of(Notice) if n.level == "warn" and "有効期限" in n.message]


# ---- plain turns --------------------------------------------------------------------
def test_a_question_is_answered_with_streaming_text(rig):
    rig.script(hello)
    rig.controller.submit("  今何が見えてる？ ")
    done = rig.finished()
    assert (done.outcome, done.summary, done.steps) == ("done", "こんにちは", 0)
    assert rig.log.of(TaskStarted) == [TaskStarted(1, "今何が見えてる？")]
    assert [d.text for d in rig.log.of(AssistantDelta)] == ["こん", "にちは"]
    assert rig.log.of(AssistantText) == [AssistantText(1, "こんにちは")]
    rig.idle()
    (message,) = rig.hub.clients[0].sent
    text, image = message["message"]["content"]
    assert "<user_request>\n今何が見えてる？\n</user_request>" in text["text"]
    assert "Screenshot: 1000x800 px" in text["text"] and "メモ帳" in text["text"]
    assert image["source"]["media_type"] == "image/jpeg" and len(image["source"]["data"]) > 1000
    phases = rig.phases()
    assert phases.index(Phase.THINKING) < len(phases) - 1 and phases[-1] == Phase.IDLE


def test_tool_calls_operate_the_desktop_and_report_steps(rig):
    @rig.script
    async def click_ok(client):
        yield assistant("押します")
        yield tool_use()
        out = await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}]})
        assert out["content"][-1]["type"] == "image"
        yield assistant("OKを押しました")

    rig.controller.submit("OKを押して")
    done = rig.finished()
    assert (done.outcome, done.summary, done.steps) == ("done", "OKを押しました", 1)
    assert rig.pressed == ["OK"] and rig.fb.clicks() == [(460, 320, "left")]
    steps = rig.log.of(StepStarted)
    assert {s.step_id for s in steps} == {1} and steps[-1].detail == "「OK」"  # re-sent once the control's name is known
    assert rig.log.of(StepFinished)[0].ok
    assert Phase.ACTING in rig.phases()
    assert [t.text for t in rig.log.of(AssistantText)] == ["押します", "OKを押しました"]


def test_text_before_a_tool_call_is_not_the_final_answer(rig):
    @rig.script
    async def narrate_then_fail(client):
        yield assistant("確認します")
        yield tool_use()
        yield result(terminal_reason="api_error")

    rig.controller.submit("やって")
    done = rig.finished()
    assert done.outcome == "error" and "確認します" not in done.summary


def test_focus_returns_to_the_users_app_before_the_first_look(rig):
    browser = rig.fb.add_window("ブラウザー", Rect(50, 50, 600, 500), "browser.exe")
    editor = rig.fb.list_windows()[1]
    rig.fb.add_window("Hayate", Rect(700, 700, 280, 60), "python.exe", pid=os.getpid(), color=None)
    assert rig.fb.foreground_window().title == "Hayate"
    rig.controller.set_focus_hint(editor.handle)
    rig.script(hello)
    rig.controller.submit("続きを書いて")
    rig.finished()
    assert rig.fb.foreground_window().handle == editor.handle
    assert "メモ帳" in rig.hub.sent_texts[0] and browser.handle != editor.handle


def test_a_talk_key_held_as_the_request_starts_is_not_taken_for_a_frozen_desktop(rig, monkeypatch):
    """The user holds the talk key while the request starts (to add something by voice): giving
    the focus back waits for the key to come up, and that wait is not the desktop failing."""
    monkeypatch.setattr(session_module, "DESKTOP_TIMEOUT", 0.3)
    editor = rig.fb.list_windows()[0]
    rig.fb.add_window("Hayate", Rect(700, 700, 280, 60), "python.exe", pid=os.getpid(), color=None)
    assert rig.fb.foreground_window().title == "Hayate"  # the request was typed into the panel
    guard = rig.controller._guard
    guard.hold_for_user()
    rig.script(hello)
    rig.controller.submit("メモ帳を開いて")
    time.sleep(1.0)  # three times DESKTOP_TIMEOUT: nothing may have failed meanwhile
    assert rig.log.of(TaskFinished) == [] and rig.hub.sent_texts == []
    assert rig.fb.foreground_window().title == "Hayate"  # and nothing was done while the key is down
    guard.release_user_hold()
    done = rig.finished()
    assert done.outcome == "done" and done.summary == "こんにちは"
    assert rig.fb.foreground_window().handle == editor.handle and len(rig.hub.sent_texts) == 1


def test_a_desktop_that_does_not_answer_still_fails_the_request_after_a_hold(rig, monkeypatch):
    monkeypatch.setattr(session_module, "DESKTOP_TIMEOUT", 0.3)
    guard = rig.controller._guard
    started = time.monotonic()
    guard.hold_for_user(0.8)  # a hold whose release was never reported lapses
    release = hold_the_desktop(rig)  # and the desktop is stuck as well
    rig.controller.submit("メモ帳を開いて")
    done = rig.finished()
    took = time.monotonic() - started
    release.set()
    assert done.outcome == "error" and done.summary == S.DESKTOP_NOT_RESPONDING
    # Not after DESKTOP_TIMEOUT alone: the hold did not count (looked at every WATCHDOG_TICK).
    assert 0.8 - session_module.WATCHDOG_TICK <= took < 3.0


def test_a_hot_key_held_down_holds_the_agent_through_the_controller(rig):
    """The app reports its hot keys going down and up; the controller holds the guard meanwhile."""
    guard = rig.controller._guard
    rig.controller.hold_for_user()
    assert guard.user_hold
    rig.controller.release_user_hold()
    assert not guard.user_hold
    rig.controller.release_user_hold()  # a release with nothing held changes nothing
    assert not guard.user_hold


def test_the_agent_clicks_only_once_the_held_hot_key_comes_up(rig):
    """Ctrl+Alt+Space held (the panel or push-to-talk) while the agent is about to click: the click
    waits for the key, so it never arrives as Ctrl+Alt+click."""
    clicked = threading.Event()
    rig.fb.add_button(Rect(600, 500, 120, 40), "Next", lambda b: clicked.set())

    @rig.script
    async def click_next(client):
        yield tool_use()
        await client.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [660, 520]}]})
        yield assistant("押しました")

    rig.controller.hold_for_user()
    rig.controller.submit("次へを押して")
    rig.wait(lambda: rig.controller.phase == Phase.ACTING, what="acting")
    time.sleep(0.3)
    assert not clicked.is_set() and rig.log.of(TaskFinished) == []
    rig.controller.release_user_hold()
    assert rig.finished().outcome == "done" and clicked.is_set()


def test_a_hot_key_that_went_down_before_the_desktop_existed_holds_its_guard(make_rig):
    rig = make_rig()
    rig.controller.hold_for_user()  # down while the controller has no desktop yet
    rig.start()
    assert rig.controller._guard.user_hold
    rig.controller.release_user_hold()
    assert not rig.controller._guard.user_hold


def test_a_hot_key_that_came_up_before_the_desktop_existed_holds_nothing(make_rig):
    rig = make_rig()
    rig.controller.hold_for_user()
    rig.controller.release_user_hold()
    rig.start()
    assert not rig.controller._guard.user_hold


def test_a_hot_key_that_comes_up_while_the_desktop_is_handed_over_holds_nothing(make_rig, monkeypatch):
    # The key comes up at the worst moment: the new guard is published and the flag read, and the
    # worker is about to hold the guard. The release waits for the hand-over and then undoes it,
    # instead of finding nothing to release and leaving a 60 s hold behind with the key up.
    released: list[threading.Thread] = []

    class Guard(session_module.RunGuard):
        def hold_for_user(self, *args, **kwargs):
            if not released:  # the hand-over in _create_desktop, not a later press
                key_up = threading.Thread(target=rig.controller.release_user_hold, name="gui")
                released.append(key_up)
                key_up.start()
                key_up.join(0.3)
                assert key_up.is_alive(), "the release went through in the middle of the hand-over"
            return super().hold_for_user(*args, **kwargs)

    monkeypatch.setattr(session_module, "RunGuard", Guard)
    rig = make_rig()
    rig.controller.hold_for_user()  # down while the controller has no desktop yet
    rig.start()
    rig.wait(lambda: released and not released[0].is_alive(), what="the release after the hand-over")
    assert not rig.controller._user_holding and not rig.controller._guard.user_hold


def test_follow_up_requests_reuse_the_conversation(rig):
    rig.script(hello)
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished(1)
    rig.controller.submit("二つ目")
    rig.finished(2)
    assert len(rig.hub.clients) == 1 and len(rig.hub.clients[0].sent) == 2
    assert [t.task_id for t in rig.log.of(TaskStarted)] == [1, 2]


# ---- stopping -----------------------------------------------------------------------
def test_stop_interrupts_and_releases_everything(rig):
    @rig.script
    async def long_wait(client):
        yield tool_use()
        out = await rig.hub.runtime.computer({"actions": [{"action": "key", "text": "ctrl+a"}, {"action": "wait", "duration": 5}]})
        assert "Stopped" in out["content"][0]["text"] and len(out["content"]) == 1
        await client.wait_interrupt()

    rig.controller.submit("待って")
    rig.wait(lambda: rig.controller.phase == Phase.ACTING, what="acting")
    started = time.monotonic()
    rig.controller.stop()
    done = rig.finished()
    assert done.outcome == "stopped" and done.summary == S.OUTCOME_STOPPED
    assert time.monotonic() - started < 2.0
    assert rig.hub.clients[0].interrupts == 1
    assert rig.fb.held_keys == [] and rig.fb.held_buttons == []
    assert Phase.STOPPING in rig.phases()
    rig.idle()


def test_the_desktop_is_handed_back_after_every_request(rig):
    """Whatever a request did to the keyboard state or the clipboard is undone when it ends."""
    rig.fb.set_clipboard_text("ユーザーがコピーしていた文章")

    @rig.script
    async def write_memo(client):
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "type", "text": "1行目\n2行目"}]})
        assert rig.fb.get_clipboard_text() == "1行目\n2行目"  # still ours while the request runs
        yield assistant("書きました")

    rig.controller.submit("メモを書いて")
    assert rig.finished().outcome == "done"
    assert rig.fb.get_clipboard_text() == "ユーザーがコピーしていた文章"
    names = [e[0] for e in rig.fb.events]
    assert names.index("prepare_input") < names.index("restore_input")

    @rig.script
    async def stopped_half_way(client):
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "type", "text": "3行目\n4行目"}, {"action": "wait", "duration": 5}]})
        await client.wait_interrupt()

    rig.fb.events.clear()
    rig.controller.submit("もう一度")
    rig.wait(lambda: rig.fb.get_clipboard_text() == "3行目\n4行目", what="the paste")
    rig.controller.stop()
    assert rig.finished(2).outcome == "stopped"
    assert rig.fb.get_clipboard_text() == "ユーザーがコピーしていた文章"
    assert ("restore_input",) in rig.fb.events


def test_shutdown_in_the_middle_of_a_request_hands_the_desktop_back(rig):
    rig.fb.set_clipboard_text("ユーザーがコピーしていた文章")

    @rig.script
    async def working(client):
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "type", "text": "a\nb"}]})
        await asyncio.sleep(30)

    rig.controller.submit("やって")
    rig.wait(lambda: rig.fb.get_clipboard_text() == "a\nb", what="the paste")
    rig.controller.shutdown()
    assert rig.fb.get_clipboard_text() == "ユーザーがコピーしていた文章"
    assert ("restore_input",) in rig.fb.events


def test_stop_before_the_request_was_sent_never_reaches_claude(rig, monkeypatch):
    original = rig.controller._executor.look
    looking, release = threading.Event(), threading.Event()

    def slow_look(**kw):
        looking.set()
        release.wait(5)
        return original(**kw)

    monkeypatch.setattr(rig.controller._executor, "look", slow_look)
    rig.script(hello)
    rig.controller.submit("やって")
    assert looking.wait(5)  # the first screenshot is being taken
    rig.controller.stop()
    assert rig.finished().outcome == "stopped"
    release.set()
    rig.idle()
    assert rig.hub.clients[0].sent == [] and len(rig.hub.scripts) == 1


def test_a_new_request_replaces_the_running_one(rig):
    @rig.script
    async def never_ends(client):
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.wait(lambda: rig.log.of(AssistantText), what="first reply")
    rig.controller.submit("やっぱり二つ目")
    first, second = rig.finished(1), rig.finished(2)
    assert (first.task_id, first.outcome) == (1, "stopped")
    assert (second.task_id, second.outcome, second.summary) == (2, "done", "こんにちは")
    assert len(rig.hub.clients) == 1  # same conversation
    assert "やっぱり二つ目" in rig.hub.sent_texts[1]
    rig.idle()


def test_mouse_takeover_stops_the_task(make_rig):
    rig = make_rig(stop_on_mouse=True).start()

    @rig.script
    async def working(client):
        yield tool_use()
        out = await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [100, 100]}, {"action": "wait", "duration": 5}]})
        assert "Stopped" in out["content"][0]["text"]
        await client.wait_interrupt()

    rig.controller.submit("やって")
    # The click is over (and the pointer watched) once it is seen: the batch waits next.
    rig.wait(lambda: rig.fb.clicks() and rig.controller._guard.armed, what="the click, with the pointer watched")
    rig.fb.user_moves_mouse(700, 600)
    done = rig.finished()
    assert (done.outcome, done.summary) == ("takeover", S.OUTCOME_TAKEOVER)
    assert rig.hub.clients[0].interrupts == 1


def test_moving_the_mouse_does_not_stop_the_task_unless_the_setting_says_so(rig):
    """By default only the Stop button and Esc stop a request: the user may move the mouse while it runs. The
    setting takes effect for the next request without a restart."""
    assert rig.store.get().stop_on_mouse is False

    @rig.script
    async def working(client):
        yield tool_use()
        out = await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [100, 100]}, {"action": "wait", "duration": 0.3}]})
        assert "Stopped" not in out["content"][0]["text"]
        yield assistant("終わりました")
        yield result()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.fb.clicks() and rig.controller._guard.armed, what="the click, with the pointer watched")
    rig.fb.user_moves_mouse(700, 600)
    done = rig.finished()
    assert done.outcome == "done"
    rig.idle()
    rig.store.update(stop_on_mouse=True)
    rig.controller.apply_settings()
    rig.wait(lambda: rig.controller._guard.stop_on_mouse, what="the setting to reach the guard")


def test_escape_stops_the_task(rig):
    @rig.script
    async def working(client):
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(AssistantText), what="reply")
    past_escape_grace(rig)
    rig.fb.user_holds_escape(True)
    done = rig.finished()
    assert (done.outcome, done.summary) == ("stopped", S.OUTCOME_ESCAPE)


# ---- confirmations and questions ----------------------------------------------------
def test_confirmation_approved(rig):
    @rig.script
    async def send(client):
        yield tool_use()
        out = await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}], "confirm": "メールを送信します"})
        assert "→ OK" in out["content"][0]["text"]
        yield assistant("送信しました")

    rig.controller.submit("送って")
    request = rig.wait(lambda: rig.log.of(ConfirmRequested), what="confirmation")[0]
    assert request.source == "model" and "メールを送信します" in request.title + request.detail
    assert rig.controller.phase == Phase.CONFIRMING and rig.pressed == []
    rig.controller.answer_confirm(request.request_id, True)
    assert rig.finished().outcome == "done" and rig.pressed == ["OK"]
    assert rig.log.of(RequestClosed) == [RequestClosed(request.request_id)]


def test_confirmation_declined(rig):
    @rig.script
    async def send(client):
        yield tool_use()
        out = await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}], "confirm": "メールを送信します"})
        assert "Nothing was run" in out["content"][0]["text"]
        yield assistant("送信をやめました")

    rig.controller.submit("送って")
    request = rig.wait(lambda: rig.log.of(ConfirmRequested), what="confirmation")[0]
    rig.controller.answer_confirm(request.request_id, False)
    done = rig.finished()
    assert (done.outcome, done.summary) == ("done", "送信をやめました") and rig.pressed == []


def test_stop_while_confirming_closes_the_request(rig):
    @rig.script
    async def send(client):
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}], "confirm": "削除します"})
        await client.wait_interrupt()

    rig.controller.submit("消して")
    request = rig.wait(lambda: rig.log.of(ConfirmRequested), what="confirmation")[0]
    rig.controller.stop()
    assert rig.finished().outcome == "stopped" and rig.pressed == []
    assert RequestClosed(request.request_id) in rig.log.of(RequestClosed)
    rig.controller.answer_confirm(request.request_id, True)  # a late click on the card does nothing
    rig.idle()
    nothing_ran_since(rig, 1)  # a request after it runs alone: nothing of the old one came first


def test_question_to_the_user(rig):
    seen = {}

    @rig.script
    async def ask(client):
        yield tool_use()
        out = await rig.hub.runtime.ask_user({"question": "どちらのファイルですか？", "options": ["A", "B"]})
        seen["text"] = out["content"][0]["text"]
        yield assistant("Bにしました")

    rig.controller.submit("ファイルを開いて")
    question = rig.wait(lambda: rig.log.of(QuestionAsked), what="question")[0]
    assert question.question == "どちらのファイルですか？" and question.options == ("A", "B")
    assert rig.controller.phase == Phase.CONFIRMING
    rig.controller.answer_question(question.request_id, " B ")
    assert rig.finished().outcome == "done"
    assert "<user_answer>\nB\n</user_answer>" in seen["text"]


def test_dismissing_a_question_stops_the_task(rig):
    @rig.script
    async def ask(client):
        yield tool_use()
        out = await rig.hub.runtime.ask_user({"question": "続けますか？"})
        assert "did not answer" in out["content"][0]["text"]
        await client.wait_interrupt()

    rig.controller.submit("やって")
    question = rig.wait(lambda: rig.log.of(QuestionAsked), what="question")[0]
    rig.controller.answer_question(question.request_id, None)
    assert rig.finished().outcome == "stopped"


# ---- limits and billing guards ------------------------------------------------------
def test_plan_limit_reached(rig):
    reset = int(time.time()) + 3600

    @rig.script
    async def limited(client):
        yield rate("rejected", rate_limit_type="five_hour", resets_at=reset, utilization=1.0)
        yield assistant("You've hit your session limit", error="rate_limit", model="<synthetic>")
        yield result(is_error=True)

    rig.controller.submit("やって")
    done = rig.finished()
    assert done.outcome == "limit" and done.summary == S.LIMIT_REACHED.format(reset=reset_text(reset))
    (usage,) = rig.log.of(UsageChanged)
    assert (usage.status, usage.limit_type, usage.utilization, usage.resets_at, usage.using_overage) == ("rejected", "five_hour", 1.0, reset, False)
    assert rig.log.of(AssistantText) == []  # Claude Code's own error text is not shown as an answer
    rig.idle()


def test_usage_credits_stop_the_task_when_plan_only(rig):
    @rig.script
    async def overage(client):
        yield rate("rejected", rate_limit_type="five_hour", overage_status="allowed", raw={"isUsingOverage": True})
        yield assistant("続けます")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    done = rig.finished()
    # No reset time came with the report: Hayate holds off for the length of a plan window.
    until = S.CREDITS_UNTIL_GUESS.format(time=session_module.clock_text(rig.controller._holds[""].until))
    assert (done.outcome, done.summary) == ("limit", S.OVERAGE_STOPPED.format(until=until))
    assert rig.hub.clients[0].interrupts == 1
    assert rig.log.of(UsageChanged)[0].using_overage is True
    # The panel then shows the plan's limit as reached, and no credits as in use.
    paused = rig.log.of(UsageChanged)[-1]
    assert (paused.status, paused.using_overage, paused.resets_at) == ("rejected", False, None)


def test_usage_credits_are_allowed_without_plan_only(make_rig):
    rig = make_rig(plan_only=False).start()

    @rig.script
    async def overage(client):
        yield rate("allowed", rate_limit_type="overage")
        yield assistant("終わりました")

    rig.controller.submit("やって")
    assert rig.finished().outcome == "done" and rig.hub.clients[0].interrupts == 0


def test_limit_warning_is_shown_once_with_a_credits_note(rig):
    for _ in range(2):
        @rig.script
        async def warned(client):
            yield rate("allowed_warning", rate_limit_type="seven_day", utilization=0.9, overage_status="allowed")
            yield assistant("はい")

    rig.controller.submit("一")
    rig.finished(1)
    rig.controller.submit("二")
    rig.finished(2)
    warnings = [n for n in rig.log.of(Notice) if "90%" in n.message]
    assert len(warnings) == 1 and warnings[0].level == "warn" and "クレジット" in warnings[0].message


def test_api_key_seen_in_the_session_stops_everything_when_plan_only(rig):
    @rig.script
    async def keyed(client):
        yield init(source="ANTHROPIC_API_KEY")
        yield assistant("こんにちは")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    done = rig.finished()
    assert done.outcome == "error" and "ANTHROPIC_API_KEY" in done.summary
    rig.wait(lambda: rig.controller.phase == Phase.ERROR and rig.hub.clients[0].disconnected, what="session dropped")


def test_expired_sign_in_asks_for_login(rig):
    @rig.script
    async def expired(client):
        yield assistant("Invalid API key · Please run /login", error="authentication_failed", model="<synthetic>")
        yield result(is_error=True)

    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("error", S.MODEL_ERROR["authentication_failed"])
    rig.wait(lambda: rig.controller.phase == Phase.NEEDS_LOGIN and rig.hub.clients[0].disconnected, what="needs login")


def test_step_limit_ends_the_task(make_rig):
    rig = make_rig(max_steps=5).start()

    @rig.script
    async def busy(client):
        for i in range(7):
            yield tool_use()
            out = await rig.hub.runtime.computer({"actions": [{"action": "screenshot"}]})
            await asyncio.sleep(0.3)  # a model round trip
            if "step limit" in out["content"][0]["text"]:
                break
        yield assistant("途中までやりました")

    rig.controller.submit("たくさんやって")
    done = rig.finished(1)
    assert done.outcome == "limit" and done.summary.startswith("途中までやりました") and "5回" in done.summary


# ---- connection problems ------------------------------------------------------------
def test_dead_session_is_restarted_and_the_request_retried_once(rig):
    rig.hub.query_errors.append(ConnectionError("pipe closed"))
    rig.script(hello)
    rig.controller.submit("こんにちは")
    done = rig.finished()
    assert (done.task_id, done.outcome, done.summary) == (1, "done", "こんにちは")
    assert len(rig.log.of(TaskStarted)) == 1 and len(rig.log.of(TaskFinished)) == 1
    assert len(rig.hub.clients) == 2 and rig.hub.clients[0].disconnected
    rig.idle()


def test_repeated_connection_failure_gives_up(rig):
    rig.hub.query_errors += [ConnectionError("pipe closed"), ConnectionError("pipe closed")]
    rig.controller.submit("こんにちは")
    done = rig.finished()
    assert (done.task_id, done.outcome, done.summary) == (1, "error", S.SESSION_LOST)
    assert len(rig.log.of(TaskFinished)) == 1
    rig.idle()


def test_a_silent_session_is_abandoned(rig, monkeypatch):
    monkeypatch.setattr(session_module, "SILENCE_TIMEOUT", 0.3)

    @rig.script
    async def silent(client):
        yield init()
        await asyncio.sleep(30)
        yield assistant("遅すぎ")

    rig.script(hello)
    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("error", S.NO_RESPONSE)
    rig.wait(lambda: len(rig.hub.clients) == 2, what="reconnect")
    rig.controller.submit("もう一度")
    assert rig.finished(2).outcome == "done"


def test_a_turn_that_ignores_the_interrupt_is_cancelled(rig, monkeypatch):
    monkeypatch.setattr(session_module, "INTERRUPT_GRACE", 0.3)

    @rig.script
    async def stubborn(client):
        yield assistant("作業中")
        await asyncio.sleep(30)

    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(AssistantText), what="reply")
    rig.controller.stop()
    assert rig.finished().outcome == "stopped"
    rig.wait(lambda: len(rig.hub.clients) == 2, what="reconnect")


# ---- conversation housekeeping ------------------------------------------------------
def test_new_conversation_starts_a_fresh_session(rig):
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished()
    rig.controller.new_conversation()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="second session")
    assert rig.hub.clients[0].disconnected
    rig.script(hello)
    rig.controller.submit("二つ目")
    rig.finished(2)
    assert "Earlier in this session" not in rig.hub.sent_texts[1]


def test_idle_conversation_is_replaced_in_the_background(make_rig, monkeypatch):
    rig = make_rig(keep_context_minutes=0).start()
    passes = []
    housekeeping = rig.controller._housekeeping

    async def counted():
        await housekeeping()
        passes.append(len(rig.hub.clients))

    monkeypatch.setattr(rig.controller, "_housekeeping", counted)
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="fresh session")
    assert rig.controller.phase == Phase.IDLE
    seen = len(passes)
    rig.wait(lambda: len(passes) >= seen + 3, what="three more idle checks")
    assert len(rig.hub.clients) == 2  # an unused conversation is not replaced again


def test_long_conversation_is_restarted_with_a_recap(rig, monkeypatch):
    monkeypatch.setattr(session_module, "MAX_IMAGES_PER_CONVERSATION", 1)
    rig.script(hello)
    rig.controller.submit("メモ帳を開いて")
    rig.finished()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="fresh session")
    rig.script(hello)
    rig.controller.submit("続けて")
    rig.finished(2)
    text = rig.hub.sent_texts[1]
    assert "Earlier in this session" in text and "メモ帳を開いて" in text and "こんにちは" in text
    assert "Windows:" in text or "window" in text.lower()  # the fresh conversation gets the window list again


def test_model_change_applies_without_reconnecting(rig):
    rig.store.update(model="haiku")
    rig.controller.apply_settings()
    rig.wait(lambda: rig.hub.clients[0].models == ["haiku"], what="set_model")
    # The session takes the model first and says so right after it.
    rig.wait(lambda: rig.log.of(SessionReady)[-1].model == "haiku", what="the session ready on the new model")
    assert len(rig.hub.clients) == 1


def test_settings_changed_during_a_task_apply_afterwards(rig):
    @rig.script
    async def working(client):
        yield assistant("作業中")
        await asyncio.sleep(0.3)
        yield assistant("終わり")

    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(AssistantText), what="reply")
    rig.store.update(model="opus", blocked_windows=["秘密"])
    rig.controller.apply_settings()
    rig.finished()
    rig.wait(lambda: rig.hub.clients[0].models == ["opus"], what="set_model")
    secret = WindowInfo(1, "秘密のメモ", "notepad.exe", Rect(0, 0, 10, 10))
    rig.wait(lambda: rig.controller._executor.policy.is_blocked_window(secret), what="new policy")
    assert rig.controller._observer.policy is rig.controller._executor.policy


def test_effort_change_restarts_the_session(rig):
    rig.store.update(effort="low")
    rig.controller.apply_settings()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="second session")
    assert rig.hub.clients[1].options.effort == "low"


def test_shutdown_during_a_task(rig):
    @rig.script
    async def working(client):
        yield assistant("作業中")
        await asyncio.sleep(30)

    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(AssistantText), what="reply")
    started = time.monotonic()
    rig.controller.shutdown()
    assert time.monotonic() - started < 3.0
    assert not rig.controller._thread.is_alive()
    assert rig.hub.clients[0].disconnected


# ---- stopping at awkward moments ----------------------------------------------------
async def click_ok(client):
    yield tool_use()
    await client.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}]})
    yield assistant("OKを押しました")


def gate_connect(monkeypatch, hub, *, first=0):
    """Clients number ``first`` and later wait in connect() until the returned event is set."""
    gate = threading.Event()
    original = FakeClient.connect

    async def connect(self):
        if hub.clients.index(self) >= first:
            while not gate.is_set():
                await asyncio.sleep(0.005)
        await original(self)

    monkeypatch.setattr(FakeClient, "connect", connect)
    return gate


def nothing_ran_since(rig, mark):
    """Run one more plain request: everything queued before it has had its chance to run by then."""
    rig.hub.scripts.clear()
    rig.script(hello)
    rig.controller.submit("最後")
    last = rig.finished(len(rig.log.of(TaskFinished)) + 1)
    assert last.outcome == "done"
    assert rig.pressed == [] and rig.fb.typed == []
    assert [t for t in rig.hub.sent_texts[mark:] if "最後" not in t] == []


def test_stop_while_the_app_is_still_starting_drops_the_request(make_rig, monkeypatch):
    rig = make_rig()
    gate = gate_connect(monkeypatch, rig.hub)
    rig.controller.start()
    rig.wait(lambda: rig.hub.clients, what="connecting")
    rig.controller.submit("OKを押して")
    rig.wait(lambda: rig.log.of(TaskStarted), what="the request is shown at once")
    rig.controller.stop()
    done = rig.finished()
    assert (done.task_id, done.outcome, done.steps) == (1, "stopped", 0)
    rig.wait(lambda: rig.controller.phase == Phase.STARTING, what="back to starting")
    gate.set()
    rig.idle()
    nothing_ran_since(rig, 0)


def test_enter_pressed_twice_while_the_conversation_is_renewed_runs_once(make_rig, monkeypatch):
    rig = make_rig(keep_context_minutes=0).start()
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished()
    gate = gate_connect(monkeypatch, rig.hub, first=1)
    rig.wait(lambda: len(rig.hub.clients) == 2, what="the renewal")
    rig.script(click_ok)
    rig.controller.submit("OKを押して")
    rig.controller.submit("OKを押して")  # nothing seems to happen, so the user presses Enter again
    first = rig.finished(2)
    assert (first.task_id, first.outcome) == (2, "stopped")
    assert [s.task_id for s in rig.log.of(TaskStarted)] == [1, 2, 3]
    gate.set()
    assert rig.finished(3).outcome == "done"
    assert rig.pressed == ["OK"]  # once, not twice


def test_stop_while_the_conversation_is_renewed(make_rig, monkeypatch):
    rig = make_rig(keep_context_minutes=0).start()
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished()
    gate = gate_connect(monkeypatch, rig.hub, first=1)
    rig.wait(lambda: len(rig.hub.clients) == 2, what="the renewal")
    rig.script(click_ok)
    rig.controller.submit("OKを押して")
    rig.wait(lambda: len(rig.log.of(TaskStarted)) == 2, what="the request is shown at once")
    rig.controller.stop()
    assert rig.finished(2).outcome == "stopped"
    rig.idle()
    gate.set()
    nothing_ran_since(rig, 1)


def test_stop_during_the_reconnect_before_a_retry(rig, monkeypatch):
    gate = gate_connect(monkeypatch, rig.hub, first=1)
    rig.hub.query_errors.append(ConnectionError("pipe closed"))
    rig.script(click_ok)
    rig.controller.submit("OKを押して")
    rig.wait(lambda: len(rig.hub.clients) == 2, what="the reconnect")
    assert rig.controller.phase == Phase.THINKING and not rig.log.of(TaskFinished)
    rig.controller.stop()
    done = rig.finished()
    assert (done.task_id, done.outcome) == (1, "stopped")
    rig.idle()
    gate.set()
    nothing_ran_since(rig, 0)
    assert len(rig.log.of(TaskStarted)) == 2 and len(rig.log.of(TaskFinished)) == 2


def test_escape_while_a_failed_request_hands_the_desktop_back_stops_its_retry(rig, monkeypatch):
    in_hand_back, release, handed_back = threading.Event(), threading.Event(), threading.Event()
    executor = rig.controller._executor
    end_task = executor.end_task

    def slow_end_task():  # keys released, clipboard and IME put back: it takes a moment
        in_hand_back.set()
        release.wait(30)  # until the test lets it finish (far beyond its own waits)
        end_task()
        handed_back.set()

    monkeypatch.setattr(executor, "end_task", slow_end_task)
    monkeypatch.setattr(session_module, "HAND_BACK_TIMEOUT", 30.0)  # the loop waits for the whole hand-back
    rig.hub.query_errors.append(ConnectionError("pipe closed"))
    rig.script(click_ok)
    rig.controller.submit("OKを押して")
    assert in_hand_back.wait(5)
    past_escape_grace(rig)
    rig.fb.user_holds_escape(True)
    try:
        # Noticed while the desktop is still being handed back, not once that is over.
        rig.wait(lambda: rig.controller._guard.stopped, timeout=2.0, what="Esc noticed during the hand-back")
        assert not handed_back.is_set()
    finally:
        rig.fb.user_holds_escape(False)
        release.set()
    done = rig.finished()
    assert (done.task_id, done.outcome, done.summary) == (1, "stopped", S.OUTCOME_ESCAPE)
    rig.idle()
    assert rig.hub.sent_texts == [] and rig.pressed == []
    nothing_ran_since(rig, 0)


def test_escape_at_once_after_a_failed_request_is_queued_again(rig, monkeypatch):
    gate = gate_connect(monkeypatch, rig.hub, first=1)
    query = FakeClient.query

    async def dies_a_while_later(self, prompt):
        if self is rig.hub.clients[0]:
            await asyncio.sleep(0.5)  # well after the submit and its grace period
            raise ConnectionError("pipe closed")
        await query(self, prompt)

    monkeypatch.setattr(FakeClient, "query", dies_a_while_later)
    rig.script(click_ok)
    rig.controller.submit("OKを押して")
    rig.wait(lambda: len(rig.hub.clients) == 2, what="the reconnect for the retry")
    guard = rig.controller._guard
    # The retry is the request submitted half a second ago: an Esc now is meant for it.
    assert guard.watching and guard._ignore_escape_until < time.monotonic()
    rig.fb.user_holds_escape(True)
    rig.wait(lambda: guard.stopped, what="Esc noticed")
    rig.fb.user_holds_escape(False)
    done = rig.finished()
    assert (done.task_id, done.outcome, done.summary) == (1, "stopped", S.OUTCOME_ESCAPE)
    rig.idle()
    gate.set()
    nothing_ran_since(rig, 0)


def test_escape_just_before_the_retry_is_queued_is_reported_as_escape(rig, monkeypatch):
    # Esc is numbered (on the guard's thread) right before the loop takes up the failed request,
    # and its own callback has not run yet: the retry is dropped where it would be queued.
    rig.hub.query_errors.append(ConnectionError("pipe closed"))
    rig.script(click_ok)
    after_turn = rig.controller._after_turn

    async def escape_first(task):
        if rig.controller._retry is not None:
            rig.controller._guard.cancel("escape")  # what the guard's thread does on Esc
        await after_turn(task)

    monkeypatch.setattr(rig.controller, "_after_turn", escape_first)
    rig.controller.submit("OKを押して")
    done = rig.finished()
    assert (done.task_id, done.outcome, done.summary) == (1, "stopped", S.OUTCOME_ESCAPE)
    rig.idle()
    assert rig.hub.sent_texts == [] and rig.pressed == [] and len(rig.log.of(TaskFinished)) == 1


def test_escape_that_reaches_the_loop_while_the_retry_waits_is_reported_as_escape(rig, monkeypatch):
    # Esc's own callback runs while the failed request waits to be run again: that callback
    # drops the retry, and says it was Esc.
    rig.hub.query_errors.append(ConnectionError("pipe closed"))
    rig.script(click_ok)
    after_turn = rig.controller._after_turn
    left = []

    async def escape_then_take_up(task):
        if rig.controller._retry is not None:
            rig.controller._guard.cancel("escape")  # what the guard's thread does on Esc
            await asyncio.sleep(0)  # its callback runs before the loop takes up the failed request
            left.append(rig.controller._retry)
        await after_turn(task)

    monkeypatch.setattr(rig.controller, "_after_turn", escape_then_take_up)
    rig.controller.submit("OKを押して")
    done = rig.finished()
    assert left == [None]  # dropped by the callback, not where it would have been queued
    assert (done.task_id, done.outcome, done.summary) == (1, "stopped", S.OUTCOME_ESCAPE)
    rig.idle()
    assert rig.hub.sent_texts == [] and rig.pressed == [] and len(rig.log.of(TaskFinished)) == 1


def test_a_stop_numbered_while_the_request_is_handed_over_winds_the_turn_down_at_once(rig, monkeypatch):
    # Stop is pressed while Claude Code takes the request; its callbacks run only once the loop
    # is free. The turn is wound down before anything from Claude Code is read.
    seen = []
    query = FakeClient.query

    async def stopped_meanwhile(self, prompt):
        await query(self, prompt)
        rig.controller.stop()  # numbered now: the loop has not run its callbacks yet

    monkeypatch.setattr(FakeClient, "query", stopped_meanwhile)

    @rig.script
    async def answer(client):
        seen.append((rig.controller.phase, rig.controller._turn.hand_back is not None))
        await client.wait_interrupt()
        yield assistant("止まりました")

    rig.controller.submit("OKを押して")
    done = rig.finished()
    assert seen == [(Phase.STOPPING, True)]  # STOPPING shown and the desktop's hand-back queued at once
    assert (done.outcome, done.summary) == ("stopped", S.OUTCOME_STOPPED) and rig.hub.clients[0].interrupts == 1
    rig.idle()
    assert rig.pressed == []


def test_the_awake_clock_counts_the_time_the_pc_sleeps(monkeypatch):
    # A hold must end at its reset however long the PC slept: time.monotonic() stops during a
    # suspend on Linux, CLOCK_BOOTTIME (and Windows' GetTickCount64) does not.
    if sys.platform == "win32":
        assert session_module._awake is not time.monotonic
        return
    if not hasattr(time, "CLOCK_BOOTTIME"):  # neither Windows nor Linux: nothing better there
        assert session_module._awake is time.monotonic
        return
    asked = []
    monkeypatch.setattr(time, "clock_gettime", lambda clock: asked.append(clock) or 12345.0)
    assert session_module._awake() == 12345.0 and asked == [time.CLOCK_BOOTTIME]


def hold_the_desktop(rig):
    """Keep the desktop worker busy until the returned event is set: no request can begin before."""
    release = threading.Event()
    rig.controller._worker.submit(release.wait, 10)
    return release


def test_stop_or_a_new_request_right_after_submit(rig):
    rig.script(click_ok)
    release = hold_the_desktop(rig)  # "right after": however slowly this thread gets to stop()
    rig.controller.submit("OKを押して")
    rig.controller.stop()
    release.set()
    done = rig.finished()
    assert (done.task_id, done.outcome) == (1, "stopped")
    rig.idle()
    assert rig.hub.sent_texts == [] and rig.pressed == []

    release = hold_the_desktop(rig)
    rig.controller.submit("OKを押して")
    rig.controller.submit("こんにちは")  # replaces the first before it ran
    release.set()
    first, second = rig.finished(2), rig.finished(3)
    assert (first.task_id, first.outcome) == (2, "stopped") and (second.task_id, second.outcome) == (3, "done")
    assert len(rig.hub.sent_texts) == 1 and "こんにちは" in rig.hub.sent_texts[0]


def test_a_stop_that_has_not_reached_the_loop_yet_is_not_reported_as_done(rig):
    # Stop and a replacing submit number the requests they end at once, on the calling
    # thread; the rest follows on the agent loop. A turn that sees the number first gives
    # up unsent, and must say that it was stopped, not that it was done.
    rig.script(click_ok)
    release = hold_the_desktop(rig)
    rig.controller.submit("OKを押して")
    rig.wait(lambda: rig.controller._turn is not None, what="the turn waiting for the desktop")
    with rig.controller._seq_lock:
        rig.controller._stop_upto = rig.controller._submitted  # what stop() does first
    release.set()
    done = rig.finished()
    assert (done.task_id, done.outcome, done.summary, done.steps) == (1, "stopped", S.OUTCOME_STOPPED, 0)
    rig.controller.stop()  # the rest of it
    rig.idle()
    assert rig.hub.sent_texts == [] and list(rig.controller._history) == [("OKを押して", S.OUTCOME_STOPPED)]


def test_stop_while_a_replaced_request_winds_down(rig, monkeypatch):
    controller = rig.controller
    finish = controller._finish_turn

    def finish_then_stop(*args, **kwargs):
        finish(*args, **kwargs)
        controller.stop()  # lands after the old turn decided its outcome, before the next one starts

    monkeypatch.setattr(controller, "_finish_turn", finish_then_stop)

    @rig.script
    async def never_ends(client):
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.script(hello)
    controller.submit("一つ目")
    rig.wait(lambda: rig.log.of(AssistantText), what="first reply")
    controller.submit("二つ目")
    assert rig.finished().outcome == "stopped"
    rig.idle()
    assert len(rig.hub.sent_texts) == 1 and len(rig.log.of(TaskStarted)) == 1


def test_escape_while_a_replaced_request_winds_down_stops_the_new_one_too(rig):
    proceed = threading.Event()

    @rig.script
    async def slow_to_stop(client):
        yield assistant("作業中")
        await client.wait_interrupt()
        while not proceed.is_set():  # Claude Code takes its time to wind the turn down
            await asyncio.sleep(0.005)

    rig.script(click_ok)
    rig.controller.submit("一つ目")
    rig.wait(lambda: rig.log.of(AssistantText), what="first reply")
    rig.controller.submit("OKを押して")
    rig.wait(lambda: rig.controller.phase == Phase.STOPPING, what="the first request winds down")
    past_escape_grace(rig)
    rig.fb.user_holds_escape(True)
    rig.wait(lambda: rig.controller._guard.stopped, what="Esc noticed")
    rig.fb.user_holds_escape(False)
    proceed.set()
    assert rig.finished().outcome == "stopped"
    rig.idle()
    assert len(rig.log.of(TaskStarted)) == 1 and len(rig.hub.sent_texts) == 1
    nothing_ran_since(rig, 1)


def test_escape_while_a_request_waits_for_the_session(make_rig, monkeypatch):
    rig = make_rig(keep_context_minutes=0).start()
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished()
    gate = gate_connect(monkeypatch, rig.hub, first=1)
    rig.wait(lambda: len(rig.hub.clients) == 2, what="the renewal")
    rig.controller.submit("OKを押して")
    rig.wait(lambda: len(rig.log.of(TaskStarted)) == 2, what="the request is shown")
    past_escape_grace(rig)
    rig.fb.user_holds_escape(True)
    done = rig.finished(2)
    assert (done.outcome, done.summary) == ("stopped", S.OUTCOME_ESCAPE)
    rig.fb.user_holds_escape(False)
    rig.idle()
    gate.set()
    nothing_ran_since(rig, 1)


def test_a_replaced_batch_stuck_in_a_backend_call_does_not_go_on(rig, monkeypatch):
    monkeypatch.setattr(session_module, "ABANDONED_CALL_WAIT", 0.05)  # the stuck call outlasts the hand-back wait
    inside, release = threading.Event(), threading.Event()
    hit_test = rig.fb.element_at

    def slow_element_at(x, y):  # UI Automation on a busy application, say
        inside.set()
        release.wait(5)
        return hit_test(x, y)

    monkeypatch.setattr(rig.fb, "element_at", slow_element_at)

    @rig.script
    async def click_and_type(client):
        yield tool_use()
        call = asyncio.ensure_future(rig.hub.runtime.computer({"actions": [
            {"action": "left_click", "coordinate": [460, 320]}, {"action": "type", "text": "text of the replaced request"},
        ]}))
        await client.wait_interrupt()
        call.cancel()  # Claude Code abandons the tool call when it is interrupted

    rig.script(hello)
    rig.controller.submit("送信して")
    assert inside.wait(5)
    rig.controller.submit("やっぱりやめて")
    rig.wait(lambda: len(rig.log.of(TaskStarted)) == 2, what="the second request")
    release.set()
    assert rig.finished(2).outcome == "done"
    assert rig.pressed == [] and rig.fb.typed == []
    assert {s.task_id for s in rig.log.of(StepStarted)} == {1}


def test_a_replaced_batch_whose_backend_call_returns_while_its_turn_winds_down_does_not_go_on(rig, monkeypatch):
    monkeypatch.setattr(session_module, "ABANDONED_CALL_WAIT", 0.05)
    inside, release = threading.Event(), threading.Event()
    hit_test = rig.fb.element_at

    def slow_element_at(x, y):
        inside.set()
        release.wait(5)
        return hit_test(x, y)

    monkeypatch.setattr(rig.fb, "element_at", slow_element_at)

    @rig.script
    async def click_and_type(client):
        yield tool_use()
        call = asyncio.ensure_future(rig.hub.runtime.computer({"actions": [
            {"action": "left_click", "coordinate": [460, 320]}, {"action": "type", "text": "text of the replaced request"},
        ]}))
        await client.wait_interrupt()
        call.cancel()
        release.set()  # back from the hit test before the new request is even shown
        await asyncio.sleep(0.3)  # Claude Code still winding the turn down

    rig.script(hello)
    rig.controller.submit("送信して")
    assert inside.wait(5)
    rig.controller.submit("やっぱりやめて")
    assert rig.finished(2).outcome == "done"
    assert rig.pressed == [] and rig.fb.typed == []


def test_a_batch_left_behind_by_a_dead_session_stops(rig):
    @rig.script
    async def dies(client):
        yield tool_use()
        asyncio.ensure_future(rig.hub.runtime.computer({"actions": [
            {"action": "wait", "duration": 5}, {"action": "type", "text": "too late"},
            {"action": "left_click", "coordinate": [460, 320]},
        ]}))
        while not rig.log.of(StepStarted):
            await asyncio.sleep(0.005)
        raise ConnectionError("Command failed with exit code 1")

    rig.controller.submit("やって")
    started = time.monotonic()
    done = rig.finished()
    # S11: the batch is stopped for an internal reason; what the user is told stays "connection lost".
    assert (done.outcome, done.summary) == ("error", S.SESSION_LOST) and time.monotonic() - started < 3.0
    rig.idle()
    rig.script(hello)
    rig.controller.submit("次")
    assert rig.finished(2).outcome == "done"
    assert rig.fb.typed == [] and rig.pressed == []
    events = rig.log.events
    end = events.index(done)
    assert not any(isinstance(e, (StepStarted, ConfirmRequested)) and e.task_id == 1 for e in events[end:])


def test_stop_ends_a_request_stuck_on_its_way_to_claude(rig, monkeypatch):
    monkeypatch.setattr(session_module, "INTERRUPT_GRACE", 0.2)
    monkeypatch.setattr(session_module, "WATCHDOG_TICK", 0.02)
    entered = threading.Event()

    async def frozen(self, prompt):  # Claude Code alive but no longer reading its input
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeClient, "query", frozen)
    rig.controller.submit("やって")
    assert entered.wait(5)
    rig.controller.stop()
    assert rig.finished().outcome == "stopped"
    rig.idle()


def test_claude_code_that_stops_reading_is_replaced(rig, monkeypatch):
    monkeypatch.setattr(session_module, "QUERY_TIMEOUT", 0.2)
    query = FakeClient.query

    async def frozen_first(self, prompt):
        if self is rig.hub.clients[0]:
            await asyncio.Event().wait()
        await query(self, prompt)

    monkeypatch.setattr(FakeClient, "query", frozen_first)
    rig.script(hello)
    rig.controller.submit("こんにちは")
    done = rig.finished()
    assert (done.task_id, done.outcome) == (1, "done") and len(rig.hub.clients) == 2


def test_a_desktop_that_stops_answering(rig, monkeypatch):
    monkeypatch.setattr(session_module, "DESKTOP_TIMEOUT", 0.3)
    monkeypatch.setattr(session_module, "ABANDONED_CALL_WAIT", 0.05)
    inside, release = threading.Event(), threading.Event()
    capture = rig.fb.capture

    def hung_capture(rect):
        inside.set()
        release.wait(10)
        return capture(rect)

    monkeypatch.setattr(rig.fb, "capture", hung_capture)
    rig.controller.submit("やって")
    assert inside.wait(5)
    rig.controller.stop()
    assert rig.finished().outcome == "stopped"  # without waiting for the screenshot
    rig.idle()
    rig.controller.submit("もう一度")  # the desktop is still stuck
    second = rig.finished(2)
    assert (second.outcome, second.summary) == ("error", S.DESKTOP_NOT_RESPONDING)
    rig.idle()
    release.set()
    rig.script(hello)
    rig.controller.submit("三回目")
    assert rig.finished(3).outcome == "done"
    assert len(rig.hub.clients) == 1 and len(rig.hub.sent_texts) == 1


def test_stop_ends_a_stuck_first_look_at_once(rig, monkeypatch):
    # With the real DESKTOP_TIMEOUT: Stop must not wait for it.
    inside, release = threading.Event(), threading.Event()
    capture = rig.fb.capture

    def hung_capture(rect):
        inside.set()
        release.wait(30)
        return capture(rect)

    monkeypatch.setattr(rig.fb, "capture", hung_capture)
    try:
        rig.controller.submit("やって")
        assert inside.wait(5)
        started = time.monotonic()
        rig.controller.stop()
        done = rig.finished()
        assert done.outcome == "stopped" and time.monotonic() - started < 2.0
    finally:
        release.set()


def test_escape_while_the_request_takes_the_desktop_is_reported_as_escape(rig, monkeypatch):
    guard = rig.controller._guard
    in_begin, go = threading.Event(), threading.Event()
    begin_task = guard.begin_task

    def slow_begin_task(**kwargs):  # the worker is about to begin the request
        in_begin.set()
        go.wait(5)
        begin_task(**kwargs)

    monkeypatch.setattr(guard, "begin_task", slow_begin_task)
    rig.script(hello)
    rig.controller.submit("やって")
    assert in_begin.wait(5)
    past_escape_grace(rig)  # the grace the submit gave, for the Esc that closed the panel
    rig.fb.user_holds_escape(True)
    rig.wait(lambda: guard.stopped, what="Esc noticed")
    rig.fb.user_holds_escape(False)
    go.set()
    done = rig.finished()
    assert (done.outcome, done.summary) == ("stopped", S.OUTCOME_ESCAPE)
    rig.idle()
    assert rig.hub.sent_texts == []


def test_a_confirmation_asked_after_the_request_ended_closes_itself(rig):
    rig.controller._guard.end_task()  # the request is over (as at the end of every turn)
    answer = []
    asker = threading.Thread(target=lambda: answer.append(rig.controller._confirm("送信", "詳細", "model")), daemon=True)
    asker.start()
    asker.join(2.0)
    assert not asker.is_alive() and answer == [False]


def test_a_failing_first_screenshot_is_a_desktop_error(rig, monkeypatch):
    def broken(rect):
        raise OSError("screen grab failed")

    monkeypatch.setattr(rig.fb, "capture", broken)
    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("error", S.SCREEN_UNREADABLE)  # no English: the detail is in the log
    rig.idle()
    assert len(rig.hub.clients) == 1 and not rig.hub.clients[0].disconnected and rig.hub.sent_texts == []


def test_a_model_that_ignores_the_step_limit_is_told_about_the_limit(make_rig, monkeypatch):
    from hayate.agent import tools as tools_module

    monkeypatch.setattr(tools_module, "MIN_GAP", 0.0)
    rig = make_rig(max_steps=5).start()

    @rig.script
    async def stubborn(client):
        for _ in range(8):  # five steps, then three calls past the limit
            yield tool_use()
            await rig.hub.runtime.computer({"actions": [{"action": "screenshot"}]})
        yield assistant("まだ続けます")

    rig.controller.submit("たくさんやって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("limit", S.OUTCOME_MAX_STEPS.format(n=5))


def test_settings_changed_before_the_sign_in_is_lost_still_apply(rig):
    proceed = threading.Event()

    @rig.script
    async def expires(client):
        yield assistant("作業中")
        while not proceed.is_set():
            await asyncio.sleep(0.005)
        yield assistant("Invalid API key · Please run /login", error="authentication_failed", model="<synthetic>")
        yield result(is_error=True)

    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(AssistantText), what="reply")
    rig.store.update(confirm_mode="every_step")
    rig.controller.apply_settings()
    rig.wait(lambda: rig.controller._settings_dirty, what="the change noted for after the request")
    proceed.set()
    rig.finished()
    rig.wait(lambda: rig.controller.phase == Phase.NEEDS_LOGIN, what="needs login")
    rig.wait(lambda: rig.controller._executor.confirm_every_step, what="the new setting on the desktop side")


def test_new_conversation_before_the_session_is_dropped_is_not_carried_over(rig):
    proceed = threading.Event()

    @rig.script
    async def api_key(client):
        yield assistant("作業中")
        while not proceed.is_set():
            await asyncio.sleep(0.005)
        yield init(source="ANTHROPIC_API_KEY")  # not on the plan: the session is dropped

    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(AssistantText), what="reply")
    rig.controller.new_conversation()
    rig.wait(lambda: rig.controller._new_after_turn, what="the new conversation noted for after the request")
    proceed.set()
    assert rig.finished().outcome == "error"
    rig.wait(lambda: rig.controller.phase == Phase.ERROR, what="error")
    rig.controller.recheck_login()
    rig.idle()
    for n in (2, 3):
        rig.script(hello)
        rig.controller.submit(f"依頼{n}")
        assert rig.finished(n).outcome == "done"
    assert len(rig.hub.clients) == 2  # no fresh conversation that nobody asked for


# ---- round 2B: action safety (S1, S10, S11 verified; S21, S22) ------------------------
def test_stop_while_a_stale_conversation_is_renewed_for_the_first_request_after_a_pause(make_rig, monkeypatch):
    """S1, third trigger: the request itself renews the conversation (no idle check ran before it)."""
    rig = make_rig(keep_context_minutes=0, tick=60).start()
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished()
    rig.idle()
    gate = gate_connect(monkeypatch, rig.hub, first=1)
    rig.script(click_ok)
    rig.controller.submit("OKを押して")
    rig.wait(lambda: len(rig.hub.clients) == 2, what="the renewal for the request")
    assert len(rig.log.of(TaskFinished)) == 1  # still waiting for the new conversation
    rig.controller.stop()
    assert rig.finished(2).outcome == "stopped"
    rig.idle()
    gate.set()
    rig.wait(lambda: rig.hub.clients[1].connected, what="the new conversation")
    nothing_ran_since(rig, 1)


def test_a_batch_stuck_past_the_hand_back_wait_stays_stopped_when_a_new_request_comes(rig, monkeypatch):
    """S10: Stop while a backend call hangs longer than the hand-back wait, then a new request."""
    monkeypatch.setattr(session_module, "HAND_BACK_TIMEOUT", 0.1)
    monkeypatch.setattr(session_module, "ABANDONED_CALL_WAIT", 0.05)
    inside, release = threading.Event(), threading.Event()
    hit_test = rig.fb.element_at

    def slow_element_at(x, y):
        inside.set()
        release.wait(5)
        return hit_test(x, y)

    monkeypatch.setattr(rig.fb, "element_at", slow_element_at)

    @rig.script
    async def click_and_type(client):
        yield tool_use()
        call = asyncio.ensure_future(rig.hub.runtime.computer({"actions": [
            {"action": "left_click", "coordinate": [460, 320]}, {"action": "type", "text": "text of the stopped request"},
        ]}))
        await client.wait_interrupt()
        call.cancel()

    @rig.script
    async def type_hello(client):
        yield tool_use()
        await client.hub.runtime.computer({"actions": [{"action": "type", "text": "こんにちは"}]})
        yield assistant("入力しました")

    rig.controller.submit("送信して")
    assert inside.wait(5)
    rig.controller.stop()
    assert rig.finished().outcome == "stopped"  # without waiting for the stuck call
    rig.controller.submit("こんにちはと入力して")
    rig.wait(lambda: len(rig.log.of(TaskStarted)) == 2, what="the new request")
    release.set()  # the stuck call returns while the new request waits for the desktop
    assert rig.finished(2).outcome == "done"
    assert rig.pressed == [] and rig.fb.typed == ["こんにちは"]
    events = rig.log.events
    second = events.index(rig.log.of(TaskStarted)[1])
    assert not [e for e in events[second:] if isinstance(e, StepStarted) and e.task_id == 1]


def test_a_computer_call_while_a_question_is_open_does_not_run(rig):
    """S21, through the session: the question stays open and nothing is typed."""
    seen = {}

    @rig.script
    async def ask_and_act(client):
        yield tool_use()
        question = asyncio.ensure_future(rig.hub.runtime.ask_user({"question": "どちらのファイルですか？", "options": ["A", "B"]}))
        while not rig.log.of(QuestionAsked):
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.3)  # a later call, not one sent together with the question
        out = await rig.hub.runtime.computer({"actions": [{"action": "key", "text": "ctrl+a"}, {"action": "key", "text": "delete"}]})
        seen["refused"] = out
        answer = await question
        seen["answer"] = answer["content"][0]["text"]
        yield assistant("Aにしました")

    rig.controller.submit("ファイルを開いて")
    question = rig.wait(lambda: rig.log.of(QuestionAsked), what="question")[0]
    rig.wait(lambda: "refused" in seen, what="the call during the question")
    assert seen["refused"]["content"][0]["text"] == tools_module.MSG_QUESTION_OPEN and seen["refused"]["is_error"] is True
    assert rig.fb.events_of("key_down") == [] and rig.controller.phase == Phase.CONFIRMING
    rig.controller.answer_question(question.request_id, "A")
    assert rig.finished().outcome == "done" and "<user_answer>\nA\n</user_answer>" in seen["answer"]


def test_desktop_settings_changed_during_a_task_apply_to_its_next_batch(rig):
    """S22: the confirm mode and the block list hold from the next batch; the model waits for the request to end."""
    proceed = threading.Event()

    @rig.script
    async def two_batches(client):
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [100, 100]}]})
        while not proceed.is_set():
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.3)  # a model round trip
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}]})
        yield assistant("押しました")

    rig.controller.submit("やって")
    rig.wait(lambda: rig.fb.clicks(), what="the first batch")
    rig.store.update(confirm_mode="every_step", blocked_windows=["秘密"], model="opus")
    rig.controller.apply_settings()
    rig.wait(lambda: rig.controller._executor.confirm_every_step, what="the confirm mode applied at once")
    secret = WindowInfo(1, "秘密のメモ", "notepad.exe", Rect(0, 0, 10, 10))
    assert rig.controller._executor.policy.is_blocked_window(secret)
    assert rig.controller._observer.policy is rig.controller._executor.policy
    assert rig.hub.clients[0].models == [] and rig.controller._settings_dirty  # the model: after the request
    proceed.set()
    request = rig.wait(lambda: rig.log.of(ConfirmRequested), what="the next batch asked first")[0]
    assert request.source == "every_step" and rig.pressed == []
    rig.controller.answer_confirm(request.request_id, True)
    assert rig.finished().outcome == "done" and rig.pressed == ["OK"]
    rig.wait(lambda: rig.hub.clients[0].models == ["opus"], what="the model switched after the request")


# ---- round 2B: the step limit counts every call (C8, C14) -------------------------------
def test_calls_the_sdk_refuses_before_hayate_sees_them_count_towards_the_step_limit(make_rig):
    rig = make_rig(max_steps=5).start()
    sent = []

    @rig.script
    async def malformed(client):
        for n in range(1, 30):
            yield tool_call(f"bad{n}", actions=[{"action": "click", "coordinate": [1, 2]}])
            yield tool_answer(f"bad{n}", "Input validation error: 'click' is not one of [...]", is_error=True)
            sent.append(n)
            await asyncio.sleep(0.01)
            if client._interrupted.is_set():
                break
        await client.wait_interrupt()

    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("limit", S.OUTCOME_MAX_STEPS.format(n=5))  # C14: the reason reaches the panel
    assert sent[-1] == 5 + 4  # the limit, then the three calls the handler also lets through
    assert rig.hub.clients[0].interrupts == 1


def test_a_call_the_sdk_refused_takes_one_step_of_the_limit(make_rig, monkeypatch):
    monkeypatch.setattr(tools_module, "MIN_GAP", 0.0)
    rig = make_rig(max_steps=5).start()  # the smallest limit the settings allow
    seen = []

    @rig.script
    async def one_bad_then_good(client):
        yield tool_call("bad", actions=[{"action": "click"}])
        yield tool_answer("bad", "Input validation error: 'click' is not one of [...]", is_error=True)
        yield tool_call("question", name="mcp__pc__ask_user", question="?")
        answer = await rig.hub.runtime.ask_user({"question": "?"})
        yield tool_answer("question", answer["content"][0]["text"])  # a question put to the user is not a step
        for n in range(5):
            yield tool_call(f"ok{n}", actions=[{"action": "screenshot"}])
            out = await rig.hub.runtime.computer({"actions": [{"action": "screenshot"}]})
            seen.append(out["content"][0]["text"])
            yield tool_answer(f"ok{n}", out["content"][0]["text"], is_error=out.get("is_error"))
        yield assistant("途中までやりました")

    rig.controller.submit("やって")
    question = rig.wait(lambda: rig.log.of(QuestionAsked), what="question")[0]
    rig.controller.answer_question(question.request_id, "はい")
    done = rig.finished()
    assert [text == tools_module.MSG_STEP_LIMIT for text in seen] == [False, False, False, False, True]
    assert done.outcome == "limit" and done.summary.startswith("途中までやりました") and "5回" in done.summary


def test_questions_claude_code_refuses_count_towards_the_step_limit(make_rig):
    """Five options break the schema: Claude Code answers without asking, every time."""
    rig = make_rig(max_steps=5).start()
    sent = []

    @rig.script
    async def five_options(client):
        for n in range(1, 30):
            yield tool_call(f"q{n}", name="mcp__pc__ask_user", question="どれですか？", options=["a", "b", "c", "d", "e"])
            yield tool_answer(f"q{n}", "Input validation error: ['a', 'b', 'c', 'd', 'e'] is too long", is_error=True)
            sent.append(n)
            await asyncio.sleep(0.01)
            if client._interrupted.is_set():
                break
        await client.wait_interrupt()

    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("limit", S.OUTCOME_MAX_STEPS.format(n=5))
    assert sent[-1] == 5 + 4 and rig.log.of(QuestionAsked) == []
    assert rig.hub.clients[0].interrupts == 1


# ---- round 2B: what the panel is told when something fails ------------------------------
ENGLISH = ("error", "Error", "internal", "failed", "Traceback", "terminal", "api_error")


def japanese_only(text):
    return text and not any(word in text for word in ENGLISH)


def test_a_turn_that_crashes_is_reported_in_japanese(rig, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="hayate")
    finish = rig.controller._finish_turn
    calls = []

    def crash_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom in the outcome")
        return finish(*args, **kwargs)

    monkeypatch.setattr(rig.controller, "_finish_turn", crash_once)
    rig.script(hello)
    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("error", S.INTERNAL_ERROR) and japanese_only(done.summary)
    assert "RuntimeError: boom in the outcome" in caplog.text  # the detail is in the log
    rig.idle()


def test_an_agent_thread_that_crashes_says_to_restart(make_rig, monkeypatch):
    rig = make_rig()

    async def broken_main():
        raise RuntimeError("loop exploded")

    monkeypatch.setattr(rig.controller, "_main", broken_main)
    rig.controller.start()
    rig.wait(lambda: rig.controller.phase == Phase.ERROR, what="error")
    assert rig.log.of(PhaseChanged)[-1].detail == S.INTERNAL_ERROR_RESTART


def test_a_desktop_that_cannot_be_set_up_is_reported_in_japanese(make_rig):
    rig = make_rig()

    def no_display():
        raise OSError("cannot open display :0 (Xlib: connection refused)")

    rig.controller._backend_factory = no_display
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.DESKTOP_SETUP_FAILED


def test_claude_code_that_does_not_start_in_time_is_reported_in_japanese(make_rig):
    rig = make_rig()
    rig.hub.connect_error = TimeoutError()
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.CONNECT_TIMED_OUT


@pytest.mark.parametrize("fields, outcome, summary", [
    (dict(is_error=True, subtype="error_during_execution", terminal_reason="api_error", result="API Error: Connection error."),
     "error", S.CLAUDE_FAILED),
    (dict(is_error=False, terminal_reason="max_turns", subtype="error_max_turns"), "error", S.CLAUDE_FAILED),
    (dict(is_error=True, api_error_status=529, result="API Error: 529 Overloaded"), "error", S.MODEL_ERROR["server_error"]),
    (dict(is_error=True, api_error_status=429, result="API Error: 429 rate limited"), "limit", S.MODEL_ERROR["rate_limit"]),
])
def test_an_error_result_is_told_in_japanese_with_what_to_do(rig, fields, outcome, summary):
    @rig.script
    async def failing(client):
        yield result(**fields)

    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == (outcome, summary) and japanese_only(done.summary)


# ---- round 2B: the log holds no output of Claude Code --------------------------------
def test_a_failed_start_logs_the_kind_of_error_not_claude_codes_output(make_rig, caplog):
    caplog.set_level(logging.DEBUG, logger="hayate")
    rig = make_rig()
    rig.hub.connect_error = ProcessError("Command failed", exit_code=1, stderr="the user's secret request text")
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.CONNECT_FAILED_RETRY
    assert "ProcessError" in caplog.text and "exit code 1" in caplog.text
    assert "secret" not in caplog.text


def test_a_turn_that_fails_on_a_broken_line_logs_no_part_of_it(rig, caplog):
    caplog.set_level(logging.DEBUG, logger="hayate")

    @rig.script
    async def broken(client):
        yield init()
        raise CLIJSONDecodeError('{"type": "assistant", "message": "the user\'s secret request text', ValueError("bad"))
        yield assistant("unreachable")

    rig.controller.submit("やって")
    done = rig.finished()
    assert done.outcome == "error" and japanese_only(done.summary)
    assert "CLIJSONDecodeError" in caplog.text and "secret" not in caplog.text


def test_the_sdks_own_log_keeps_its_wording_but_not_what_it_quotes(rig):
    # The SDK logs the same errors itself, message included ("Fatal error in message reader: {e}"),
    # and the log file (a handler on the root logger) takes every logger's warnings and errors.
    # Not caplog: pytest also attaches it to loggers that do not propagate, which the file is not.
    seen = []

    class LogFile(logging.Handler):
        def emit(self, record):
            if record.name.startswith(("claude_agent_sdk", "hayate.sdk")):
                seen.append((record.name, self.format(record)))

    handler = LogFile(logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s"))  # with the traceback, if there is one
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        reader = logging.getLogger("claude_agent_sdk._internal.query")
        reader.error("Fatal error in message reader: Failed to decode JSON: {\"text\": \"the user's secret request\"}...")
        try:
            raise ValueError("secret in the tool")
        except ValueError:
            logging.getLogger("claude_agent_sdk._internal.sdk_mcp_bridge").exception("SDK MCP server %r failed", "pc")
        logging.getLogger("claude_agent_sdk._internal.transport.subprocess_cli").info("Using bundled Claude Code CLI: /home/secret/claude")
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    assert seen == [
        ("hayate.sdk", "hayate.sdk Fatal error in message reader"),
        ("hayate.sdk", "hayate.sdk SDK MCP server 'pc' failed (ValueError)"),
    ]


def test_what_claude_code_writes_to_stderr_stays_out_of_the_log_file(rig, caplog):
    # It can quote the conversation; the log file takes INFO and up (debug only with HAYATE_DEBUG=1).
    caplog.set_level(logging.DEBUG, logger="hayate")
    rig.hub.clients[0].options.stderr("Error: could not send 'the user's secret request'\n")
    lines = [r for r in caplog.records if "secret" in r.getMessage()]
    assert lines and all(r.levelno < logging.INFO for r in lines)


@pytest.mark.parametrize("error, expected", [
    (ProcessError("Command failed", exit_code=2, stderr="secret\nlines"), "ProcessError (exit code 2)"),
    (CLIJSONDecodeError("secret line", ValueError("x")), "CLIJSONDecodeError"),
    (RuntimeError("two\n  lines\x1b[31m red\x07"), "RuntimeError: two lines red"),
    (TimeoutError(), "TimeoutError"),
])
def test_error_text(error, expected):
    assert session_module.error_text(error) == expected
    assert len(session_module.error_text(RuntimeError("x" * 1000))) < 220


# ---- round 2B: signing in from Hayate ------------------------------------------------
def test_the_sign_in_opens_claude_codes_login_for_the_executable_that_was_checked(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "LOGIN_POLL_INTERVAL", 0.05)
    opened = []
    monkeypatch.setattr(session_module, "start_login", lambda cli_path=None: opened.append(cli_path) or True)
    rig = make_rig(auth=AuthStatus("/fake/claude", logged_in=False)).start(Phase.NEEDS_LOGIN)
    rig.controller.open_login()
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.LOGIN_STARTED], what="the sign-in opened")
    assert opened == ["/fake/claude"]
    rig.auth = PLAN_AUTH  # signed in in the browser
    rig.idle()
    assert rig.log.of(SessionReady)[-1].plan_login


def test_a_sign_in_window_that_cannot_open_leaves_a_warning_with_the_command(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "LOGIN_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(session_module, "start_login", lambda cli_path=None: False)
    rig = make_rig(auth=AuthStatus("/fake/claude", logged_in=False)).start(Phase.NEEDS_LOGIN)
    rig.controller.open_login()
    (hint,) = rig.wait(lambda: [n for n in rig.log.of(Notice) if "auth login" in n.message], what="the command shown")
    assert hint.level == "warn"  # stays until closed: the user has to copy it
    template = S.LOGIN_COMMAND_HINT_WINDOWS if sys.platform == "win32" else S.LOGIN_COMMAND_HINT_OTHER
    assert hint.message == template.format(command=session_module.login_command("/fake/claude"))
    assert "ターミナル" not in hint.message
    rig.auth = PLAN_AUTH  # the user ran it by hand: Hayate notices
    rig.idle()


def test_no_claude_code_for_an_arm_pc_is_said_plainly(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "no_cli_for_this_cpu", lambda: True)
    rig = make_rig(auth=AuthStatus(None, error="not_found")).start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.CLI_NOT_FOR_THIS_PC


# ---- closing ------------------------------------------------------------------------
def test_shutdown_while_connecting_returns_at_once(make_rig, monkeypatch):
    rig = make_rig()
    gate_connect(monkeypatch, rig.hub)  # never opens: Claude Code takes forever to start
    rig.controller.start()
    rig.wait(lambda: rig.hub.clients, what="connecting")
    started = time.monotonic()
    rig.controller.shutdown()
    assert time.monotonic() - started < 1.5
    assert not rig.controller._thread.is_alive()
    assert rig.hub.clients[0].disconnected and rig.fb.closed


def test_a_session_that_closes_slowly_finishes_closing_in_the_background(rig, monkeypatch):
    monkeypatch.setattr(session_module, "DISCONNECT_TIMEOUT", 0.05)
    release = threading.Event()
    disconnect = FakeClient.disconnect

    async def slow_disconnect(self):  # the SDK waits for the process, then terminates it
        while not release.is_set():
            await asyncio.sleep(0.005)
        await disconnect(self)

    monkeypatch.setattr(FakeClient, "disconnect", slow_disconnect)
    rig.controller.new_conversation()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the next session")
    assert not rig.hub.clients[0].disconnected
    release.set()
    rig.wait(lambda: rig.hub.clients[0].disconnected, what="the old session closed, not abandoned")


def test_the_sdk_version_probe_is_skipped(make_rig, monkeypatch):
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "")
    monkeypatch.delenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK")
    make_rig().start()
    assert os.environ.get("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK") == "1"  # read by the SDK from this process


def test_the_sign_in_check_does_not_hold_up_quitting(rig):
    assert rig.auth_threads and all(t.daemon for t in rig.auth_threads)


def test_quitting_while_the_sign_in_check_hangs(make_rig):
    rig = make_rig()
    entered, never = threading.Event(), threading.Event()
    auth = rig._auth

    def hanging_auth():  # `claude auth status` that does not return
        entered.set()
        never.wait(30)
        return auth()

    rig.controller._auth_check = hanging_auth
    try:
        rig.controller.start()
        assert entered.wait(5)
        rig.controller.shutdown()
        rig.controller._thread.join(1.0)
        assert not rig.controller._thread.is_alive()
    finally:
        never.set()


# ---- helpers ------------------------------------------------------------------------
def test_using_overage():
    assert using_overage(RateLimitInfo(status="allowed", raw={"isUsingOverage": True}))
    # Credits carry the requests although the plan is not used up (a model the plan does not cover).
    assert using_overage(RateLimitInfo(status="allowed", raw={"isUsingOverage": False, "overageInUse": True}))
    assert not using_overage(RateLimitInfo(status="allowed", raw={"isUsingOverage": False, "overageInUse": False}))
    assert using_overage(RateLimitInfo(status="allowed", rate_limit_type="overage"))
    assert using_overage(RateLimitInfo(status="rejected", overage_status="allowed"))
    assert not using_overage(RateLimitInfo(status="rejected", overage_status="rejected"))
    assert not using_overage(RateLimitInfo(status="allowed_warning", rate_limit_type="five_hour", overage_status="allowed"))


def test_reset_text():
    import datetime as dt

    now = dt.datetime(2026, 12, 16, 10, 0)
    assert reset_text(None) == ""
    assert reset_text(dt.datetime(2026, 12, 16, 15, 45).timestamp(), now) == S.LIMIT_RESET_AT.format(time="15:45")
    assert reset_text(dt.datetime(2026, 12, 18, 9, 5).timestamp(), now) == S.LIMIT_RESET_AT.format(time="12/18 09:05")
