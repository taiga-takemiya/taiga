"""The billing guards of the agent controller ("plan only"), against the scripted session."""

import os
import time

import pytest

from hayate import strings as S
from hayate.agent import auth as auth_module
from hayate.agent import session as session_module
from hayate.agent.auth import BILLING_ENV_VARS, MODEL_ENV_VARS, AuthStatus
from hayate.events import Notice, Phase, PhaseChanged, SessionReady
from test_session import MODEL, PLAN_AUTH, PLAN_INFO, Rig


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


def switch(rig, **settings):
    rig.store.update(**settings)
    rig.controller.apply_settings()


def unused(rig):
    return rig.log.of(SessionReady) == [] and all(c.sent == [] and not c.connected for c in rig.hub.clients)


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
def test_the_sign_in_check_runs_alongside_the_connect(make_rig):
    rig = make_rig()
    seen = []

    def slow_check():
        time.sleep(0.3)
        seen.append([c.connected for c in rig.hub.clients])
        return PLAN_AUTH

    rig.controller._auth_check = slow_check
    rig.start()
    assert seen == [[True]]  # Claude Code had started while the check ran
    assert rig.log.of(SessionReady)[-1].plan_login


def test_a_refused_sign_in_closes_the_session_started_alongside(make_rig):
    rig = make_rig()

    def slow_check():
        time.sleep(0.2)
        return AuthStatus("/fake/claude", logged_in=False)

    rig.controller._auth_check = slow_check
    rig.start(Phase.NEEDS_LOGIN)
    rig.wait(lambda: rig.hub.clients and rig.hub.clients[0].disconnected, what="the session closed")
    assert unused(rig)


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
