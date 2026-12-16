import datetime as dt
import json
import os
import stat
import sys

import pytest

from hayate import strings as S
from hayate.agent import auth
from hayate.agent.auth import (
    AuthStatus,
    account_is_plan,
    describe_source,
    parse_auth_status,
    parse_expiry,
    restore_environment,
    sanitize_environment,
)


def test_sanitize_removes_everything_that_redirects_billing_or_models():
    env = {
        "ANTHROPIC_API_KEY": "x", "ANTHROPIC_AUTH_TOKEN": "x", "ANTHROPIC_BASE_URL": "https://proxy.example",
        "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDE_CODE_USE_FOUNDRY": "1",
        "CLAUDE_CODE_USE_MANTLE": "1", "CLAUDE_CODE_SIMPLE": "1", "ANTHROPIC_PROFILE": "work",
        "ANTHROPIC_CUSTOM_HEADERS": "Authorization: Bearer gateway", "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL": "1",
        "ANTHROPIC_FOUNDRY_AUTH_TOKEN": "x", "ANTHROPIC_AWS_API_KEY": "x", "ANTHROPIC_AWS_BASE_URL": "https://aws.example",
        "ANTHROPIC_GOOGLE_CLOUD_BASE_URL": "https://gcp.example", "ANTHROPIC_BEDROCK_MANTLE_BASE_URL": "https://mantle.example",
        "CLAUDE_CODE_USE_GATEWAY": "1", "ANTHROPIC_UNIX_SOCKET": "/tmp/fwd.sock", "CLAUDE_CODE_CUSTOM_OAUTH_URL": "https://sso.example",
        "ANTHROPIC_MODEL": "claude-fable-5-2", "ANTHROPIC_DEFAULT_SONNET_MODEL": "something-else",
        "CLAUDE_CODE_OAUTH_TOKEN": "subscription-token", "PATH": "/usr/bin", "HOME": "/home/u",
        # Merged into every request: fast mode, which usage credits pay for, can be asked for here.
        "CLAUDE_CODE_EXTRA_BODY": '{"speed": "fast"}', "ANTHROPIC_BETAS": "fast-mode",
        "CLAUDE_CODE_OPUS_4_6_FAST_MODE_OVERRIDE": "1",
        "CLAUDE_CODE_MODEL_CATALOG": "{}", "CLAUDE_CODE_MODEL_CATALOG_URL": "https://catalog.example",
        "CLAUDE_CODE_EXTRA_METADATA": "{}", "ANTHROPIC_LOG": "debug",  # a log of every request on standard error
    }
    removed = sanitize_environment(env)
    assert set(removed) == {
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_SIMPLE",
        "ANTHROPIC_PROFILE", "ANTHROPIC_CUSTOM_HEADERS", "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL",
        "ANTHROPIC_FOUNDRY_AUTH_TOKEN", "ANTHROPIC_AWS_API_KEY", "ANTHROPIC_AWS_BASE_URL",
        "ANTHROPIC_GOOGLE_CLOUD_BASE_URL", "ANTHROPIC_BEDROCK_MANTLE_BASE_URL",
        "CLAUDE_CODE_USE_GATEWAY", "ANTHROPIC_UNIX_SOCKET", "CLAUDE_CODE_CUSTOM_OAUTH_URL",
        "CLAUDE_CODE_EXTRA_BODY", "ANTHROPIC_BETAS", "CLAUDE_CODE_OPUS_4_6_FAST_MODE_OVERRIDE",
    }
    # The subscription token from `claude setup-token` and ordinary variables stay.
    assert env == {"CLAUDE_CODE_OAUTH_TOKEN": "subscription-token", "PATH": "/usr/bin", "HOME": "/home/u"}
    assert sanitize_environment(env) == []


def test_what_sanitize_removed_is_given_back(tmp_path):
    original = {"ANTHROPIC_API_KEY": "sk-x", "ANTHROPIC_MODEL": "m", "ANTHROPIC_CONFIG_DIR": "/home/u/.anthropic", "PATH": "/usr/bin"}
    env = dict(original)
    kept: dict = {}
    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / "active_config").write_text("work")
    (folder / "configs").mkdir()
    (folder / "configs" / "work.json").write_text("{}")
    (folder / "other.txt").write_text("not ours to remove")

    assert sanitize_environment(env, kept=kept, profile_dir=folder) == ["ANTHROPIC_API_KEY"]
    # Claude Code is pointed at a folder without a profile in it.
    assert env == {"ANTHROPIC_CONFIG_DIR": str(folder), "PATH": "/usr/bin"}
    assert sorted(p.name for p in folder.iterdir()) == ["other.txt"]
    sanitize_environment(env, kept=kept, profile_dir=folder)  # a second time keeps the first values
    assert restore_environment(kept, env) == ["ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_CONFIG_DIR"]
    assert env == original and kept == {}

    env = {"PATH": "/usr/bin"}  # nothing to keep: the folder variable goes again
    sanitize_environment(env, kept=kept, profile_dir=tmp_path / "new" / "profiles")
    assert env["ANTHROPIC_CONFIG_DIR"] == str(tmp_path / "new" / "profiles") and (tmp_path / "new" / "profiles").is_dir()
    assert restore_environment(kept, env) == []
    assert env == {"PATH": "/usr/bin"}


@pytest.mark.parametrize("data, token_env, plan, denied", [
    ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}, False, True, False),
    # "oauth_token" is any token but the stored claude.ai sign-in (an Anthropic profile, say)...
    ({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"}, False, False, False),
    # ...unless the subscription token of `claude setup-token` is set, which wins over all of them.
    ({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty"}, True, True, False),
    ({"loggedIn": True, "authMethod": "oauth_token", "apiProvider": "firstParty", "apiKeySource": "ANTHROPIC_API_KEY"}, True, False, True),
    ({"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"}, False, False, True),
    ({"loggedIn": True, "authMethod": "api_key_helper", "apiProvider": "firstParty"}, False, False, True),
    ({"loggedIn": True, "authMethod": "third_party", "apiProvider": "bedrock"}, False, False, True),
    ({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "vertex"}, False, False, True),
    ({"loggedIn": True, "authMethod": "claude.ai"}, False, False, False),  # no provider named: nothing proven
    ({"loggedIn": True, "authMethod": "", "apiProvider": "firstParty"}, False, False, False),
    ({"loggedIn": True, "authMethod": "something_new", "apiProvider": "firstParty"}, False, False, False),
    ({"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}, False, False, False),
])
def test_plan_login_from_auth_status(data, token_env, plan, denied):
    status = parse_auth_status(json.dumps(data), 0, "/x/claude", oauth_token_env=token_env)
    assert status.cli_found and status.plan_login is plan and status.denies_plan is denied
    assert status.logged_in is data["loggedIn"]


def test_an_unreadable_status_proves_nothing():
    for status in (parse_auth_status("", 0, "/x/claude"), AuthStatus("/x/claude", error="timeout")):
        assert not status.plan_login and not status.denies_plan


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


@pytest.mark.parametrize("source, words", [
    ("ANTHROPIC_API_KEY", "環境変数 ANTHROPIC_API_KEY の APIキー"),
    ("/login managed key", "Claude Console の APIキー"),
    ("oauth_token", "種類を確認できないトークン"),
    ("api_key_helper", "apiKeyHelper の設定で得る APIキー"),
    ("bedrock", "Amazon Bedrock"),
    ("firstParty", S.AUTH_SOURCE_UNKNOWN),
    ("something_new", S.AUTH_SOURCE_UNKNOWN),
])
def test_messages_name_the_credential_in_words(source, words):
    assert describe_source(source) == words
    # Claude Code's own internal values never reach the user's messages.
    for label in S.AUTH_SOURCES.values():
        assert not any(raw in label for raw in ("oauth_token", "firstParty", "api_key_helper", "/login managed key", "third_party"))


def test_source_label_of_a_status():
    assert AuthStatus("c", True, "oauth_token", "firstParty").source_label == "種類を確認できないトークン"
    assert AuthStatus("c", True, "third_party", "anthropicAws").source_label == "Claude Platform on AWS"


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


@pytest.mark.parametrize("account, key_source, expected, proven_expected", [
    # A plan's name proves the plan by itself.
    ({"subscriptionType": "Claude Max", "apiProvider": "firstParty", "apiKeySource": None}, "none", (True, "Claude Max"), (True, "Claude Max")),
    ({"subscriptionType": "Claude Pro", "apiProvider": "firstParty"}, None, (True, "Claude Pro"), (True, "Claude Pro")),
    # So does the subscription token of `claude setup-token` (no plan name comes with it).
    ({"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN", "apiProvider": "firstParty"}, None, (True, ""), (True, "")),
    # "Claude API" is Claude Code's name for a token it knows no plan for: it proves nothing either way.
    ({"subscriptionType": "Claude API", "apiProvider": "firstParty"}, "none", (False, ""), (True, "")),
    (None, None, (False, ""), (True, "")),
    ({}, None, (False, ""), (True, "")),
    ({"apiProvider": "firstParty"}, None, (False, ""), (True, "")),  # an Anthropic profile looks like this
    ("garbage", "", (False, ""), (True, "")),
    # Anything that names another credential rules the plan out, whatever else says otherwise.
    ({"subscriptionType": "Claude Max", "apiProvider": "firstParty", "apiKeySource": "ANTHROPIC_API_KEY"}, None, (False, "ANTHROPIC_API_KEY"), (False, "ANTHROPIC_API_KEY")),
    ({"subscriptionType": "Claude Max", "apiProvider": "firstParty"}, "apiKeyHelper", (False, "apiKeyHelper"), (False, "apiKeyHelper")),
    ({"apiKeySource": "/login managed key", "tokenSource": "none", "apiProvider": "firstParty"}, None, (False, "/login managed key"), (False, "/login managed key")),
    ({"tokenSource": "ANTHROPIC_AUTH_TOKEN", "apiProvider": "firstParty"}, None, (False, "ANTHROPIC_AUTH_TOKEN"), (False, "ANTHROPIC_AUTH_TOKEN")),
    ({"tokenSource": "none", "apiProvider": "firstParty"}, None, (False, "none"), (False, "none")),
    ({"subscriptionType": "", "apiProvider": "bedrock"}, None, (False, "bedrock"), (False, "bedrock")),
])
def test_account_is_plan(account, key_source, expected, proven_expected):
    assert account_is_plan(account, key_source) == expected
    assert account_is_plan(account, key_source, proven=True) == proven_expected


def _stand_in(folder, name, *, prints=None, when_args=None, otherwise=None, slow=False):
    """A stand-in for the Claude Code executable: a shell script, or a .cmd file on Windows.

    It prints ``prints``; or ``prints`` when its arguments are exactly ``when_args`` and
    ``otherwise`` when they are not; or, with ``slow``, takes a few seconds and prints nothing.
    """
    if sys.platform == "win32":  # cmd.exe runs it; `echo` prints the rest of its line as it is
        lines = ["@echo off"]
        if slow:
            lines.append("ping -n 3 127.0.0.1 >nul")  # `timeout` refuses to run without a console input
        elif when_args is not None:
            lines += [f'if "%*"=="{when_args}" goto matched', f"echo {otherwise}", "exit /b 0", ":matched", f"echo {prints}"]
        else:
            lines.append(f"echo {prints}")
        path = folder / f"{name}.cmd"
        path.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
        return str(path)
    if slow:
        body = "sleep 5\n"
    elif when_args is not None:
        body = f'if [ "$*" = "{when_args}" ]; then\n  echo \'{prints}\'\nelse\n  echo \'{otherwise}\'\nfi\n'
    else:
        body = f"echo '{prints}'\n"
    path = folder / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_auth_status_runs_the_cli_and_never_raises(tmp_path):
    cli = _stand_in(tmp_path, "claude", prints='{"loggedIn": true, "authMethod": "claude.ai", "apiProvider": "firstParty"}')
    status = auth.auth_status(cli)
    assert status.plan_login and status.cli_path == cli

    slow = _stand_in(tmp_path, "slow", slow=True)
    assert auth.auth_status(slow, timeout=0.2).error == "timeout"

    assert auth.auth_status(str(tmp_path / "missing")).error.startswith("spawn")


def test_auth_status_uses_the_sessions_settings_scope(tmp_path, monkeypatch):
    # Claude Code takes --setting-sources only before the subcommand: an apiKeyHelper or env
    # block in the owner's settings is not loaded by the session, so not by the check either.
    cli = _stand_in(
        tmp_path, "claude", when_args="--setting-sources= auth status --json",
        prints='{"loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty"}',
        otherwise='{"loggedIn": true, "authMethod": "api_key_helper", "apiProvider": "firstParty", "apiKeySource": "apiKeyHelper"}',
    )
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    status = auth.auth_status(cli)
    assert (status.method, status.api_key_source, status.oauth_token_env, status.plan_login) == ("oauth_token", "", False, False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-token")
    status = auth.auth_status(cli)
    assert status.oauth_token_env and status.plan_login


def test_cli_lookup_and_login_command(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "_bundled_cli", lambda: None)
    monkeypatch.setattr(auth.shutil, "which", lambda name: None)
    monkeypatch.setattr(auth.Path, "home", classmethod(lambda cls: tmp_path))
    if sys.platform != "win32":
        assert auth.find_cli() in (None, "/usr/local/bin/claude")
    assert auth.auth_status().error in ("not_found", "") or auth.auth_status().cli_found
    # What the user types by hand is what Hayate would have run: the sign-in to the plan.
    monkeypatch.setattr(auth.sys, "platform", "linux")
    assert auth.login_command("/opt/claude") == "/opt/claude auth login --claudeai"
    assert auth.login_command("/opt/my apps/claude") == "'/opt/my apps/claude' auth login --claudeai"
    monkeypatch.setattr(auth.sys, "platform", "win32")  # for cmd.exe
    assert auth.login_command("C:/Program Files/claude.exe") == '"C:/Program Files/claude.exe" auth login --claudeai'


class Spawned:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return object()


def test_start_login_opens_the_sign_in_to_the_plan_in_a_console_on_windows(monkeypatch):
    spawned = Spawned()
    monkeypatch.setattr(auth.sys, "platform", "win32")
    monkeypatch.setattr(auth.subprocess, "CREATE_NEW_CONSOLE", 0x10, raising=False)
    monkeypatch.setattr(auth.subprocess, "Popen", spawned)
    assert auth.start_login("C:/Hayate/claude.exe") is True
    ((argv, kwargs),) = spawned.calls
    assert argv == ["C:/Hayate/claude.exe", "auth", "login", "--claudeai"]
    assert kwargs.get("creationflags") == 0x10  # a console the user can see and read


def test_start_login_uses_a_terminal_elsewhere_and_says_when_there_is_none(monkeypatch):
    spawned = Spawned()
    monkeypatch.setattr(auth.sys, "platform", "linux")
    monkeypatch.setattr(auth.subprocess, "Popen", spawned)
    monkeypatch.setattr(auth.shutil, "which", lambda name: f"/usr/bin/{name}" if name == "gnome-terminal" else None)
    assert auth.start_login("/opt/claude") is True
    assert spawned.calls[0][0] == ["/usr/bin/gnome-terminal", "--", "/opt/claude", "auth", "login", "--claudeai"]
    monkeypatch.setattr(auth.shutil, "which", lambda name: "/usr/bin/xterm" if name == "xterm" else None)
    assert auth.start_login("/opt/claude") is True
    assert spawned.calls[1][0] == ["/usr/bin/xterm", "-e", "/opt/claude", "auth", "login", "--claudeai"]
    monkeypatch.setattr(auth.shutil, "which", lambda name: None)
    assert auth.start_login("/opt/claude") is False and len(spawned.calls) == 2  # the caller shows the command instead

    def refused(argv, **kwargs):
        raise OSError("no such file")

    monkeypatch.setattr(auth.shutil, "which", lambda name: "/usr/bin/xterm" if name == "xterm" else None)
    monkeypatch.setattr(auth.subprocess, "Popen", refused)
    assert auth.start_login("/opt/claude") is False


@pytest.mark.parametrize("platform, machine, bundled, expected", [
    ("win32", "ARM64", None, True),  # an ARM Python: the SDK has no Claude Code for it
    ("win32", "ARM64", "C:/sdk/_bundled/claude.exe", False),
    ("win32", "AMD64", None, False),  # an x64 Python, also under emulation on an ARM PC: an ordinary missing install
    ("linux", "aarch64", None, False),
])
def test_no_cli_for_this_cpu(monkeypatch, platform, machine, bundled, expected):
    monkeypatch.setattr(auth.sys, "platform", platform)
    monkeypatch.setattr(auth.platform, "machine", lambda: machine)
    monkeypatch.setattr(auth, "_bundled_cli", lambda: bundled)
    assert auth.no_cli_for_this_cpu() is expected


def test_bundled_cli_is_preferred():
    path = auth.find_cli()
    assert path is not None and os.path.isfile(path)  # the SDK wheel ships Claude Code
