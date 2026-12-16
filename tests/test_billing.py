"""The billing guards of the agent controller ("plan only"), against the scripted session."""

import asyncio
import os
import threading
import time

import pytest

from hayate import strings as S
from hayate.agent import auth as auth_module
from hayate.agent import session as session_module
from hayate.agent.auth import BILLING_ENV_VARS, MODEL_ENV_VARS, AuthStatus
from hayate.events import Notice, Phase, PhaseChanged, SessionReady, TaskStarted, UsageChanged
from test_session import MODEL, PLAN_AUTH, PLAN_INFO, Rig, assistant, hello, rate, result, tool_use


@pytest.fixture
def make_rig(tmp_path, monkeypatch):
    rigs = []

    def make(**kw):
        made = Rig(tmp_path, monkeypatch, **kw)
        rigs.append(made)
        return made

    yield make
    for made in rigs:
        made.close()


@pytest.fixture
def rig(make_rig):
    return make_rig().start()


KEY_ACCOUNT = {"apiKeySource": "ANTHROPIC_API_KEY", "apiProvider": "firstParty"}
PROFILE_ACCOUNT = {"apiProvider": "firstParty"}  # all a session on an Anthropic profile says about itself
PROFILE_STATUS = AuthStatus("/fake/claude", logged_in=True, method="oauth_token", provider="firstParty")


def credits_report(resets_at=None, **kw):
    """What Claude Code reports once usage credits pay for the requests (the plan's window is used up)."""
    return rate("rejected", rate_limit_type="five_hour", overage_status="allowed", resets_at=resets_at, raw={"isUsingOverage": True}, **kw)


def switch(rig, **settings):
    rig.store.update(**settings)
    rig.controller.apply_settings()


def until_reset(reset):
    return S.CREDITS_UNTIL_RESET.format(time=session_module.clock_text(reset))


def unused(rig):
    return rig.log.of(SessionReady) == [] and all(c.sent == [] and not c.connected for c in rig.hub.clients)


# ---- usage credits ------------------------------------------------------------------
def test_after_credits_were_reported_nothing_more_is_sent_until_the_reset(rig):
    reset = int(time.time()) + 3 * 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        yield assistant("続けます")
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    first = rig.finished(1)
    assert (first.outcome, first.summary) == ("limit", S.OVERAGE_STOPPED.format(until=until_reset(reset)))
    rig.idle()
    rig.controller.submit("二つ目")  # 「続けて」 or anything else: it would be paid from credits
    second = rig.finished(2)
    assert (second.outcome, second.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1  # the second request never reached Claude Code
    rig.idle()
    paused = rig.log.of(UsageChanged)[-1]
    assert (paused.status, paused.limit_type, paused.resets_at, paused.using_overage) == ("rejected", "five_hour", reset, False)


def test_a_request_waiting_behind_the_billed_one_is_dropped_at_the_stop(rig):
    reset = int(time.time()) + 3600

    @rig.script
    async def billed(client):
        yield assistant("作業中")
        await client.wait_interrupt()  # replaced by the second request
        yield credits_report(reset)  # the response that was already on its way

    rig.controller.submit("一つ目")
    rig.wait(lambda: rig.log.of(TaskStarted) and rig.hub.sent_texts, what="the first request sent")
    rig.controller.submit("二つ目")
    first = rig.finished(1)
    assert (first.outcome, first.summary) == ("limit", S.OVERAGE_STOPPED.format(until=until_reset(reset)))
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.CREDITS_HOLD.format(until=until_reset(reset))], what="why")
    rig.idle()
    assert len(rig.hub.sent_texts) == 1 and [t.text for t in rig.log.of(TaskStarted)] == ["一つ目"]


def test_credits_in_use_without_the_window_used_up_stop_the_task(rig):
    # overageInUse: credits pay although the plan is not used up (a model the plan does not cover).
    @rig.script
    async def billed(client):
        yield rate("allowed", rate_limit_type="five_hour", raw={"isUsingOverage": False, "overageInUse": True})
        yield assistant("終わりました")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    done = rig.finished()
    assert done.outcome == "limit" and done.summary.startswith(S.OVERAGE_STOPPED.split("{")[0])
    assert rig.hub.clients[0].interrupts == 1 and rig.log.of(UsageChanged)[0].using_overage is True


def test_the_hold_ends_when_its_time_has_come(rig):
    reset = int(time.time()) + 2

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.wait(lambda: rig.log.of(UsageChanged)[-1].status == "allowed", timeout=5, what="the hold to end")
    assert time.time() >= reset
    # A fresh Claude Code takes the next request: the old one would not report again what it
    # has reported, were credits still to pay.
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="a fresh session")
    rig.script(hello)
    rig.controller.submit("二つ目")
    assert rig.finished(2).outcome == "done" and len(rig.hub.clients[1].sent) == 1


def test_with_plan_only_off_a_task_carried_by_credits_is_done(make_rig):
    rig = make_rig(plan_only=False).start()
    reset = int(time.time()) + 3600

    @rig.script
    async def on_credits(client):
        yield credits_report(reset)  # the real shape: status "rejected" while credits carry the requests
        yield tool_use()
        await rig.hub.runtime.computer({"actions": [{"action": "left_click", "coordinate": [460, 320]}]})
        yield credits_report(reset)
        yield assistant("OKを押しました")

    rig.controller.submit("OKを押して")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("done", "OKを押しました") and rig.pressed == ["OK"]
    assert rig.hub.clients[0].interrupts == 0
    rig.script(hello)
    rig.controller.submit("もう一度")
    assert rig.finished(2).outcome == "done"
    (notice,) = [n for n in rig.log.of(Notice) if n.message == S.CREDITS_IN_USE]  # once, not per report
    assert notice.level == "warn"


def test_switching_plan_only_off_lets_credits_pay_and_on_again_holds(rig):
    reset = int(time.time()) + 3600

    @rig.script
    async def billed(client):
        yield credits_report(reset)
        await client.wait_interrupt()

    rig.controller.submit("一つ目")
    assert rig.finished(1).outcome == "limit"
    rig.idle()
    switch(rig, plan_only=False)  # what OVERAGE_STOPPED tells the user to do
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session without plan only")

    @rig.script
    async def on_credits(client):
        yield credits_report(reset)
        yield assistant("続きをやりました")

    rig.controller.submit("続けて")
    assert rig.finished(2).summary == "続きをやりました"
    rig.idle()
    switch(rig, plan_only=True)
    rig.wait(lambda: len(rig.hub.clients) == 3 and rig.hub.clients[2].connected, what="the session with plan only")
    rig.controller.submit("三つ目")
    third = rig.finished(3)
    assert (third.outcome, third.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 2


def test_a_report_of_the_plan_serving_again_ends_the_hold(make_rig):
    rig = make_rig(plan_only=False).start()

    @rig.script
    async def on_credits(client):
        yield credits_report(int(time.time()) + 3600)
        yield assistant("一つ目")

    @rig.script
    async def on_plan(client):
        yield rate("allowed", rate_limit_type="five_hour", utilization=0.05)  # a new window
        yield assistant("二つ目")

    rig.controller.submit("一")
    rig.finished(1)
    rig.controller.submit("二")
    rig.finished(2)
    rig.idle()
    switch(rig, plan_only=True)
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session with plan only")
    rig.script(hello)
    rig.controller.submit("三")
    assert rig.finished(3).outcome == "done"


# ---- switching "plan only" on while a request runs ---------------------------------------
def test_switching_plan_only_on_holds_for_the_running_request(make_rig):
    rig = make_rig(plan_only=False).start()
    switched = threading.Event()

    @rig.script
    async def working(client):
        yield assistant("作業中")
        while not switched.is_set():
            await asyncio.sleep(0.005)
        yield credits_report(int(time.time()) + 3600)
        yield assistant("終わりました")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.hub.sent_texts, what="the request sent")
    switch(rig, plan_only=True)
    rig.wait(lambda: rig.controller._settings_dirty, what="the change noted")
    switched.set()
    done = rig.finished()
    assert done.outcome == "limit" and done.summary.startswith(S.OVERAGE_STOPPED.split("{")[0])
    assert rig.hub.clients[0].interrupts == 1


def test_switching_plan_only_on_stops_a_request_running_on_credits_at_once(make_rig):
    rig = make_rig(plan_only=False).start()
    reset = int(time.time()) + 3600

    @rig.script
    async def on_credits(client):
        yield credits_report(reset)
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.CREDITS_IN_USE], what="credits in use")
    switch(rig, plan_only=True)  # no further report needed
    done = rig.finished()
    assert (done.outcome, done.summary) == ("limit", S.CREDITS_STOPPED_FOR_PLAN_ONLY.format(until=until_reset(reset)))
    assert rig.hub.clients[0].interrupts == 1
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the session with plan only")
    rig.controller.submit("次")
    nxt = rig.finished(2)
    assert (nxt.outcome, nxt.summary) == ("limit", S.CREDITS_HOLD.format(until=until_reset(reset)))
    assert len(rig.hub.sent_texts) == 1


def test_switching_plan_only_on_stops_a_request_on_another_credential(make_rig):
    rig = make_rig(plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": KEY_ACCOUNT}
    rig.start()

    @rig.script
    async def working(client):
        yield assistant("作業中")
        await client.wait_interrupt()

    rig.controller.submit("やって")
    rig.wait(lambda: rig.hub.sent_texts, what="the request sent")
    switch(rig, plan_only=True)
    done = rig.finished()
    assert (done.outcome, done.summary) == ("stopped", S.STOPPED_FOR_PLAN_ONLY)
    rig.wait(lambda: rig.controller.phase == Phase.ERROR, what="the next connection refused")
    assert rig.log.of(PhaseChanged)[-1].detail == S.NOT_PLAN_LOGIN.format(found="（環境変数 ANTHROPIC_API_KEY の APIキー）")


# ---- proof of the plan --------------------------------------------------------------
def test_an_unproven_token_is_refused_when_plan_only(make_rig):
    rig = make_rig(auth=PROFILE_STATUS)
    rig.hub.server_info = {**PLAN_INFO, "account": PROFILE_ACCOUNT}
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.NOT_PLAN_LOGIN.format(found="（種類を確認できないトークン）")
    rig.wait(lambda: unused(rig), what="the session closed unused")
    rig.controller.submit("やって")
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.level == "error"], what="error notice")
    assert rig.hub.sent_texts == []


def test_an_unproven_token_runs_with_a_warning_without_plan_only(make_rig):
    rig = make_rig(auth=PROFILE_STATUS, plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": PROFILE_ACCOUNT}
    rig.start()
    ready = rig.log.of(SessionReady)[-1]
    assert ready.plan_login is False
    assert [n for n in rig.log.of(Notice) if n.message == S.NOT_PLAN_WARNING.format(found="（種類を確認できないトークン）")]


def test_an_unreadable_sign_in_check_leaves_the_proof_to_the_session(make_rig):
    rig = make_rig(auth=AuthStatus("/fake/claude", error="unreadable"))
    rig.hub.server_info = {**PLAN_INFO, "account": PROFILE_ACCOUNT}
    rig.start(Phase.ERROR)
    assert rig.log.of(PhaseChanged)[-1].detail == S.NOT_PLAN_LOGIN.format(found="")
    rig.hub.server_info = dict(PLAN_INFO)  # a plan's name in the session's own report
    rig.controller.recheck_login()
    rig.idle()
    assert rig.log.of(SessionReady)[-1] == SessionReady(MODEL, True, "2.1.350", "Claude Max")


def test_a_plan_claude_code_has_no_name_for_is_proven_by_the_sign_in_check(make_rig):
    rig = make_rig()  # the check says: the stored claude.ai sign-in
    rig.hub.server_info = {**PLAN_INFO, "account": {"subscriptionType": "Claude API", "apiProvider": "firstParty"}}
    rig.start()
    ready = rig.log.of(SessionReady)[-1]
    assert ready.plan_login is True and ready.plan == ""


def test_the_setup_token_is_the_plan(make_rig):
    auth = AuthStatus("/fake/claude", logged_in=True, method="oauth_token", provider="firstParty", oauth_token_env=True)
    rig = make_rig(auth=auth)
    rig.hub.server_info = {**PLAN_INFO, "account": {"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN", "apiProvider": "firstParty"}}
    rig.start()
    assert rig.log.of(SessionReady)[-1].plan_login is True


def test_plan_only_hides_anthropic_profiles_from_claude_code(rig):
    (call,) = rig.sanitized
    assert call["profile_dir"] == rig.controller._work_dir / session_module.PROFILE_DIR_NAME
    assert call["kept"] is rig.controller._kept_env


# ---- the sign-in check --------------------------------------------------------------
def test_the_sign_in_check_runs_alongside_the_connect_on_the_same_executable(make_rig, monkeypatch):
    asked, seen = [], []

    def auth_status(cli_path=None, timeout=20.0):
        asked.append(cli_path)
        time.sleep(0.3)
        seen.append([c.connected for c in rig.hub.clients])
        return AuthStatus(cli_path, logged_in=True, method="claude.ai", provider="firstParty")

    monkeypatch.setattr(session_module, "find_cli", lambda: "/found/claude")
    monkeypatch.setattr(session_module, "auth_status", auth_status)
    rig = make_rig()
    rig.controller._auth_check = None  # as in the app: `claude auth status` of the executable found
    rig.start()
    assert seen == [[True]]  # Claude Code had started while the check ran
    assert asked == ["/found/claude"] and rig.hub.clients[0].options.cli_path == "/found/claude"
    assert rig.log.of(SessionReady)[-1].plan_login


def test_the_first_session_runs_the_executable_the_sign_in_check_asked(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "find_cli", lambda: "/somewhere/else/claude")
    checked = AuthStatus("/stand-in/claude", logged_in=True, method="claude.ai", provider="firstParty")
    rig = make_rig(auth=checked)
    seen = []
    check = rig._auth

    def slow_check():
        time.sleep(0.2)
        seen.append(len(rig.hub.clients))
        return check()

    rig.controller._auth_check = slow_check
    rig.start()
    assert seen == [0]  # nothing was started before the check had named its executable
    assert [c.options.cli_path for c in rig.hub.clients] == ["/stand-in/claude"]


def test_a_session_started_on_another_executable_than_the_check_asked_is_not_used(rig):
    rig.auth = AuthStatus("/other/claude", logged_in=True, method="claude.ai", provider="firstParty")
    rig.controller.new_conversation()
    rig.wait(lambda: [c for c in rig.hub.clients if c.options.cli_path == "/other/claude" and c.connected], what="the session on the checked executable")
    rig.wait(lambda: all(not c.connected for c in rig.hub.clients if c.options.cli_path != "/other/claude"), what="the others closed")
    rig.idle()
    rig.script(hello)
    rig.controller.submit("やって")
    assert rig.finished().outcome == "done"
    assert [c.options.cli_path for c in rig.hub.clients if c.sent] == ["/other/claude"]


def test_a_refused_sign_in_closes_the_session_started_alongside(rig):
    def slow_check():
        time.sleep(0.2)
        return AuthStatus("/fake/claude", logged_in=False)

    rig.controller._auth_check = slow_check
    rig.controller.new_conversation()  # the executable is known now: it starts alongside the check
    rig.wait(lambda: rig.controller.phase == Phase.NEEDS_LOGIN, what="signed out")
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].disconnected, what="the session closed")
    assert rig.hub.clients[1].sent == [] and len(rig.log.of(SessionReady)) == 1


def test_every_connection_checks_the_sign_in(rig):
    calls = rig.auth_calls
    rig.controller.new_conversation()
    rig.wait(lambda: len(rig.hub.clients) == 2 and rig.hub.clients[1].connected, what="the fresh session")
    assert rig.auth_calls == calls + 1


def test_the_expiry_is_checked_again_while_idle(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "SIGN_IN_RECHECK_INTERVAL", 0.2)
    rig = make_rig().start()
    assert not [n for n in rig.log.of(Notice) if "有効期限" in n.message]
    rig.auth = AuthStatus("/fake/claude", logged_in=True, method="claude.ai", provider="firstParty", expires_at=time.time() + 3600)
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.LOGIN_EXPIRING_SOON], what="the warning")
    time.sleep(0.5)
    assert len([n for n in rig.log.of(Notice) if "有効期限" in n.message]) == 1  # once per stage
    assert len(rig.hub.clients) == 1  # no new session for it


@pytest.mark.parametrize("days, text", [
    (2.5, S.LOGIN_EXPIRING.format(days=2)),
    (0.4, S.LOGIN_EXPIRING_SOON),  # not "あと0日ほど"
    (-0.1, S.LOGIN_EXPIRED),
])
def test_expiry_warning_wording(make_rig, days, text):
    auth = AuthStatus("/fake/claude", logged_in=True, method="claude.ai", provider="firstParty", expires_at=time.time() + days * 86400)
    rig = make_rig(auth=auth).start()
    assert [n.message for n in rig.log.of(Notice) if "有効期限" in n.message] == [text]


def test_the_sign_in_from_hayate_is_awaited_until_it_is_the_plan(make_rig, monkeypatch):
    monkeypatch.setattr(session_module, "LOGIN_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(session_module, "start_login", lambda cli_path=None: True)
    console = AuthStatus("/fake/claude", logged_in=True, method="api_key", provider="firstParty", api_key_source="/login managed key")
    rig = make_rig(auth=console).start(Phase.ERROR)
    rig.controller.open_login()
    rig.wait(lambda: [n for n in rig.log.of(Notice) if n.message == S.LOGIN_STARTED], what="the sign-in opened")
    calls = rig.auth_calls
    rig.wait(lambda: rig.auth_calls >= calls + 3, what="the poll going on")
    assert rig.controller.phase == Phase.ERROR and rig.log.of(SessionReady) == []
    rig.auth = PLAN_AUTH  # the browser sign-in to the plan has completed
    rig.idle()
    assert rig.log.of(SessionReady)[-1].plan_login


# ---- the environment ----------------------------------------------------------------
def test_switching_plan_only_off_gives_the_environment_back(make_rig, monkeypatch):
    for name in (*BILLING_ENV_VARS, *MODEL_ENV_VARS, auth_module.PROFILE_DIR_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-key")
    rig = make_rig()
    monkeypatch.setattr(session_module, "sanitize_environment", auth_module.sanitize_environment)  # the real one

    def check():
        if os.environ.get("ANTHROPIC_API_KEY"):
            return AuthStatus("/fake/claude", logged_in=True, method="api_key", provider="firstParty", api_key_source="ANTHROPIC_API_KEY")
        return AuthStatus("/fake/claude", logged_in=False)

    rig.controller._auth_check = check
    rig.hub.server_info = {**PLAN_INFO, "account": KEY_ACCOUNT}
    rig.start(Phase.NEEDS_LOGIN)
    profiles = rig.controller._work_dir / session_module.PROFILE_DIR_NAME
    assert "ANTHROPIC_API_KEY" not in os.environ and os.environ[auth_module.PROFILE_DIR_VAR] == str(profiles)
    assert [n for n in rig.log.of(Notice) if n.message == S.API_KEY_REMOVED.format(names="ANTHROPIC_API_KEY")]

    switch(rig, plan_only=False)  # no session exists: the key comes back before the check
    rig.idle()
    assert os.environ.get("ANTHROPIC_API_KEY") == "sk-ant-test-not-a-key" and auth_module.PROFILE_DIR_VAR not in os.environ
    assert rig.log.of(SessionReady)[-1].plan_login is False

    switch(rig, plan_only=True)
    rig.wait(lambda: rig.controller.phase == Phase.NEEDS_LOGIN, what="signed out without the key")
    assert "ANTHROPIC_API_KEY" not in os.environ


# ---- wording --------------------------------------------------------------------------
def test_a_rate_limit_outside_the_plan_is_not_called_the_plans_limit(make_rig):
    rig = make_rig(plan_only=False)
    rig.hub.server_info = {**PLAN_INFO, "account": KEY_ACCOUNT}
    rig.start()

    @rig.script
    async def limited(client):
        yield assistant("Rate limited", error="rate_limit", model="<synthetic>")
        yield result(is_error=True)

    rig.controller.submit("やって")
    done = rig.finished()
    assert (done.outcome, done.summary) == ("limit", S.MODEL_ERROR["rate_limit"])
