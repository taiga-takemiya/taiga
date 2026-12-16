"""AgentController against a scripted stand-in for the Claude Code session."""

import asyncio
import os
import time

import pytest
from claude_agent_sdk import AssistantMessage, RateLimitEvent, RateLimitInfo, ResultMessage, StreamEvent, SystemMessage, TextBlock, ToolUseBlock

from hayate import strings as S
from hayate.agent import session as session_module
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

MODEL = "claude-sonnet-5-5"
PLAN_INFO = {
    "account": {"subscriptionType": "Claude Max", "apiProvider": "firstParty", "apiKeySource": None},
    "models": [{"value": "sonnet", "resolvedModel": MODEL}, {"value": "haiku", "resolvedModel": "claude-haiku-5-5"}],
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


class Rig:
    def __init__(self, tmp_path, monkeypatch, *, auth=PLAN_AUTH, tick=0.05, **settings):
        self.sanitized = []
        monkeypatch.setattr(session_module, "sanitize_environment", lambda environ=None: self.sanitized.append(1) or list(self.removed))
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
        self.controller = AgentController(
            self.store, self.log, backend_factory=lambda: self.fb, timing=Timing.instant(),
            client_factory=self.hub.factory, auth_check=self._auth, work_dir=tmp_path / "work",
            housekeeping_interval=tick,
        )
        self.hub.controller = self.controller

    def _auth(self):
        self.auth_calls += 1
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
    assert "no-session-persistence" in options.extra_args
    assert "Hayate" in (rig.controller._prompt_path).read_text(encoding="utf-8")


def test_removed_api_key_variables_are_reported(make_rig):
    rig = make_rig()
    rig.removed = ["ANTHROPIC_API_KEY"]
    rig.start()
    (notice,) = [n for n in rig.log.of(Notice) if "ANTHROPIC_API_KEY" in n.message]
    assert notice.level == "warn"


def test_not_signed_in_then_signed_in(make_rig):
    rig = make_rig(auth=AuthStatus("/fake/claude", logged_in=False)).start(Phase.NEEDS_LOGIN)
    assert rig.hub.clients == []
    rig.controller.submit("こんにちは")  # must not run, and must not be kept for later
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.level == "error"], what="error notice")
    assert rig.log.of(TaskStarted) == []
    rig.auth = PLAN_AUTH
    rig.controller.recheck_login()
    rig.idle()
    time.sleep(0.1)
    assert rig.log.of(TaskStarted) == [] and len(rig.hub.clients) == 1


def test_cli_missing_is_an_error(make_rig):
    rig = make_rig(auth=AuthStatus(None, error="not_found")).start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.CLI_NOT_FOUND


def test_api_key_login_is_refused_when_plan_only(make_rig):
    auth = AuthStatus("/fake/claude", logged_in=True, method="api_key", provider="firstParty", api_key_source="ANTHROPIC_API_KEY")
    rig = make_rig(auth=auth).start(Phase.ERROR)
    assert "ANTHROPIC_API_KEY" in rig.log.of(PhaseChanged)[-1].detail
    assert rig.hub.clients == []  # Claude Code was never started


def test_session_that_reports_api_billing_is_refused_when_plan_only(make_rig):
    rig = make_rig()
    rig.hub.server_info = {**PLAN_INFO, "account": {"subscriptionType": "Claude API", "apiProvider": "firstParty"}}
    rig.start(Phase.ERROR)
    assert "Claude API" in rig.log.of(PhaseChanged)[-1].detail
    assert rig.hub.clients[0].disconnected and rig.log.of(SessionReady) == []


def test_without_plan_only_a_non_plan_session_runs_with_a_warning(make_rig):
    rig = make_rig(plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": {"subscriptionType": "Claude API", "apiProvider": "firstParty"}}
    rig.start()
    assert not rig.sanitized
    (ready,) = rig.log.of(SessionReady)
    assert ready.plan_login is False
    assert [n for n in rig.log.of(Notice) if n.level == "warn" and "Claude API" in n.message]


def test_connect_failure_is_an_error_and_a_later_request_retries(make_rig):
    rig = make_rig()
    rig.hub.connect_error = RuntimeError("spawn failed")
    rig.start(Phase.ERROR)
    assert "spawn failed" in rig.log.of(PhaseChanged)[-1].detail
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

    def slow_look(**kw):
        time.sleep(0.2)
        return original(**kw)

    monkeypatch.setattr(rig.controller._executor, "look", slow_look)
    rig.script(hello)
    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(TaskStarted), what="start")
    rig.controller.stop()
    assert rig.finished().outcome == "stopped"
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


def test_mouse_takeover_stops_the_task(rig):
    @rig.script
    async def working(client):
        yield tool_use()
        out = await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [100, 100]}, {"action": "wait", "duration": 5}]})
        assert "Stopped" in out["content"][0]["text"]
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.fb.clicks(), what="click")
    time.sleep(0.1)
    rig.fb.user_moves_mouse(700, 600)
    done = rig.finished()
    assert (done.outcome, done.summary) == ("takeover", S.OUTCOME_TAKEOVER)
    assert rig.hub.clients[0].interrupts == 1


def test_escape_stops_the_task(rig):
    @rig.script
    async def working(client):
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.log.of(AssistantText), what="reply")
    time.sleep(0.45)  # past the grace period that ignores the Esc which closed the panel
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
    time.sleep(0.05)
    assert rig.pressed == []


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
    assert (done.outcome, done.summary) == ("limit", S.OVERAGE_STOPPED)
    assert rig.hub.clients[0].interrupts == 1
    assert rig.log.of(UsageChanged)[0].using_overage is True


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


def test_idle_conversation_is_replaced_in_the_background(make_rig):
    rig = make_rig(keep_context_minutes=0).start()
    rig.script(hello)
    rig.controller.submit("一つ目")
    rig.finished()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="fresh session")
    assert rig.controller.phase == Phase.IDLE
    time.sleep(0.2)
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
    assert len(rig.hub.clients) == 1
    assert rig.log.of(SessionReady)[-1].model == "haiku"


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


# ---- helpers ------------------------------------------------------------------------
def test_using_overage():
    assert using_overage(RateLimitInfo(status="allowed", raw={"isUsingOverage": True}))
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
