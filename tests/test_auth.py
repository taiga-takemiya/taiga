import datetime as dt
import json
import os
import stat
import sys

import pytest

from hayate.agent import auth
from hayate.agent.auth import AuthStatus, account_is_plan, parse_auth_status, parse_expiry, sanitize_environment


def test_sanitize_removes_everything_that_redirects_billing_or_models():
    env = {
        "ANTHROPIC_API_KEY": "x", "ANTHROPIC_AUTH_TOKEN": "x", "ANTHROPIC_BASE_URL": "https://proxy.example",
        "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDE_CODE_USE_FOUNDRY": "1",
        "CLAUDE_CODE_USE_MANTLE": "1", "CLAUDE_CODE_SIMPLE": "1", "ANTHROPIC_PROFILE": "work",
        "ANTHROPIC_MODEL": "claude-fable-5-2", "ANTHROPIC_DEFAULT_SONNET_MODEL": "something-else",
        "CLAUDE_CODE_OAUTH_TOKEN": "subscription-token", "PATH": "/usr/bin", "HOME": "/home/u",
    }
    removed = sanitize_environment(env)
    assert set(removed) == {
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_SIMPLE",
        "ANTHROPIC_PROFILE",
    }
    # The subscription token from `claude setup-token` and ordinary variables stay.
    assert env == {"CLAUDE_CODE_OAUTH_TOKEN": "subscription-token", "PATH": "/usr/bin", "HOME": "/home/u"}
    assert sanitize_environment(env) == []


@pytest.mark.parametrize("data, plan", [
    ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}, True),
    ({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"}, True),
    ({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty", "apiKeySource": "ANTHROPIC_API_KEY"}, False),
    ({"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"}, False),
    ({"loggedIn": True, "authMethod": "api_key_helper", "apiProvider": "firstParty"}, False),
    ({"loggedIn": True, "authMethod": "third_party", "apiProvider": "bedrock"}, False),
    ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "vertex"}, False),
    ({"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}, False),
])
def test_plan_login_from_auth_status(data, plan):
    status = parse_auth_status(json.dumps(data), 0, "/x/claude")
    assert status.cli_found and status.plan_login is plan
    assert status.logged_in is data["loggedIn"]


def test_auth_status_output_variants():
    noisy = 'warning: something\n{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty", "loginExpiresAt": "2027-01-10T00:00:00Z", "subscriptionType": "Claude Max"}\n'
    status = parse_auth_status(noisy, 0, "/x/claude")
    assert status.plan_login and status.subscription == "Claude Max"
    assert status.expires_at == dt.datetime(2027, 1, 10, tzinfo=dt.timezone.utc).timestamp()
    assert parse_auth_status("", 1, "/x/claude") == AuthStatus("/x/claude", logged_in=False)  # signed out, old build
    assert parse_auth_status("", 0, "/x/claude").error == "unreadable"
    assert parse_auth_status("{not json}", 0, "/x/claude").error == "unreadable"
    assert parse_auth_status("[1, 2]", 0, "/x/claude").error == "unreadable"


def test_source_names_what_authenticates():
    assert AuthStatus("c", True, "api_key", "firstParty", api_key_source="ANTHROPIC_API_KEY").source == "ANTHROPIC_API_KEY"
    assert AuthStatus("c", True, "third_party", "bedrock").source == "bedrock"
    assert AuthStatus("c", True, "api_key_helper", "firstParty").source == "api_key_helper"


def test_parse_expiry_and_days_left():
    moment = dt.datetime(2027, 1, 10, 12, 0, tzinfo=dt.timezone.utc).timestamp()
    assert parse_expiry("2027-01-10T12:00:00Z") == moment
    assert parse_expiry("2027-01-10T12:00:00+00:00") == moment
    assert parse_expiry(moment) == moment and parse_expiry(int(moment * 1000)) == pytest.approx(moment, abs=1)
    assert parse_expiry(str(int(moment))) == int(moment)
    for bad in (None, "", "soon", True, [1]):
        assert parse_expiry(bad) is None
    status = AuthStatus("c", True, "claude.ai", "firstParty", expires_at=moment)
    assert status.days_left(now=moment - 86400 * 2) == pytest.approx(2.0)
    assert AuthStatus("c", True).days_left() is None


@pytest.mark.parametrize("account, key_source, expected", [
    ({"subscriptionType": "Claude Max", "apiProvider": "firstParty", "apiKeySource": None}, "none", (True, "Claude Max")),
    ({"subscriptionType": "Claude Pro", "apiProvider": "firstParty"}, None, (True, "Claude Pro")),
    ({"subscriptionType": "Claude API", "apiProvider": "firstParty"}, "none", (False, "Claude API")),
    ({"subscriptionType": "Claude Max", "apiProvider": "firstParty", "apiKeySource": "ANTHROPIC_API_KEY"}, None, (False, "ANTHROPIC_API_KEY")),
    ({"subscriptionType": "Claude Max", "apiProvider": "firstParty"}, "apiKeyHelper", (False, "apiKeyHelper")),
    ({"subscriptionType": "", "apiProvider": "bedrock"}, None, (False, "bedrock")),
    (None, None, (True, "")),
    ("garbage", "", (True, "")),
])
def test_account_is_plan(account, key_source, expected):
    assert account_is_plan(account, key_source) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as a stand-in for the CLI")
def test_auth_status_runs_the_cli_and_never_raises(tmp_path):
    cli = tmp_path / "claude"
    cli.write_text('#!/bin/sh\necho \'{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty"}\'\n')
    cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
    status = auth.auth_status(str(cli))
    assert status.plan_login and status.cli_path == str(cli)

    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\nsleep 5\n")
    slow.chmod(slow.stat().st_mode | stat.S_IEXEC)
    assert auth.auth_status(str(slow), timeout=0.2).error == "timeout"

    assert auth.auth_status(str(tmp_path / "missing")).error.startswith("spawn")


def test_cli_lookup_and_login_command(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "_bundled_cli", lambda: None)
    monkeypatch.setattr(auth.shutil, "which", lambda name: None)
    monkeypatch.setattr(auth.Path, "home", classmethod(lambda cls: tmp_path))
    if sys.platform != "win32":
        assert auth.find_cli() in (None, "/usr/local/bin/claude")
    assert auth.auth_status().error in ("not_found", "") or auth.auth_status().cli_found
    assert auth.login_command("/opt/claude") == "/opt/claude auth login"
    assert auth.login_command("C:/Program Files/claude.exe") == '"C:/Program Files/claude.exe" auth login'


def test_bundled_cli_is_preferred():
    path = auth.find_cli()
    assert path is not None and os.path.isfile(path)  # the SDK wheel ships Claude Code
