"""Signing in with the Claude plan, and keeping API billing out of the picture.

Hayate is meant to run on the allowance of the user's Claude subscription. Claude Code
prefers an API key, a cloud-provider switch or a custom endpoint over the subscription
sign-in whenever one is present in the environment, which silently moves usage to
pay-as-you-go billing. Three independent checks keep that from happening:

1. ``sanitize_environment`` removes those variables from this process (and so from the
   Claude Code process it starts) before anything else runs;
2. ``auth_status`` asks Claude Code how it is signed in (``claude auth status``);
3. the session layer checks what the running session itself reports
   (``account_is_plan`` on the server info, and ``apiKeySource`` of the init message).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .winproc import no_window_kwargs

#: Variables that make Claude Code authenticate with (and bill) something other than the plan.
BILLING_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_SIMPLE",  # same as --bare: the plan sign-in is not used
    "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_VERTEX_BASE_URL",
    "ANTHROPIC_FOUNDRY_BASE_URL",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_FOUNDRY_RESOURCE",
    "AWS_BEARER_TOKEN_BEDROCK",
)

#: Variables that would silently swap the model behind the "haiku / sonnet / opus" choice.
MODEL_ENV_VARS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

#: ``authMethod`` values of ``claude auth status`` that are not the subscription.
_NON_PLAN_METHODS = {"none", "api_key", "api_key_helper", "third_party"}


def sanitize_environment(environ: dict[str, str] | None = None) -> list[str]:
    """Remove billing- and model-redirecting variables. Returns the billing ones removed."""
    env = os.environ if environ is None else environ
    removed = [name for name in BILLING_ENV_VARS if env.pop(name, None) is not None]
    for name in MODEL_ENV_VARS:
        env.pop(name, None)
    return removed


def _bundled_cli() -> str | None:
    try:
        import claude_agent_sdk
    except Exception:
        return None
    name = "claude.exe" if sys.platform == "win32" else "claude"
    path = Path(claude_agent_sdk.__file__).parent / "_bundled" / name
    return str(path) if path.is_file() else None


def find_cli() -> str | None:
    """The Claude Code executable the Agent SDK will use (bundled copy first)."""
    bundled = _bundled_cli()
    if bundled:
        return bundled
    if sys.platform == "win32":
        for candidate in (shutil.which("claude.exe"), str(Path.home() / ".local" / "bin" / "claude.exe")):
            if candidate and Path(candidate).is_file() and candidate.lower().endswith(".exe"):
                return candidate
        return None
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (Path.home() / ".local/bin/claude", Path("/usr/local/bin/claude"), Path.home() / ".claude/local/claude"):
        if candidate.is_file():
            return str(candidate)
    return None


@dataclass(frozen=True)
class AuthStatus:
    cli_path: str | None
    logged_in: bool = False
    method: str = ""  # none, claude.ai, oauth_token, api_key, api_key_helper, third_party
    provider: str = ""  # "firstParty" for Anthropic's own service
    api_key_source: str = ""  # set when an API key would be used, e.g. "ANTHROPIC_API_KEY"
    subscription: str = ""  # plan name when Claude Code reports one
    expires_at: float | None = None  # unix seconds the stored sign-in is expected to end
    error: str = ""

    @property
    def cli_found(self) -> bool:
        return self.cli_path is not None

    @property
    def plan_login(self) -> bool:
        """Signed in to Anthropic's own service with the subscription, not an API key."""
        if not self.logged_in or self.api_key_source:
            return False
        if self.provider and self.provider != "firstParty":
            return False
        method = self.method.lower()
        return method not in _NON_PLAN_METHODS and "api" not in method and "console" not in method

    @property
    def source(self) -> str:
        """Short description of what authenticates, for messages."""
        if self.api_key_source:
            return self.api_key_source
        if self.provider and self.provider != "firstParty":
            return self.provider
        return self.method or "unknown"

    def days_left(self, now: float | None = None) -> float | None:
        if self.expires_at is None:
            return None
        current = _dt.datetime.now().timestamp() if now is None else now
        return (self.expires_at - current) / 86400.0


def parse_expiry(value: Any) -> float | None:
    """``loginExpiresAt`` as unix seconds; accepts ISO 8601 text or a (milli)second number."""
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return parse_expiry(float(text))
        except ValueError:
            pass
        try:
            parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_dt.timezone.utc)
        return parsed.timestamp()
    return None


def parse_auth_status(text: str, returncode: int, cli_path: str | None) -> AuthStatus:
    """Interpret the output of ``claude auth status --json``."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        # Older builds print nothing useful when signed out; a non-zero exit means "no".
        return AuthStatus(cli_path, logged_in=False, error="" if returncode else "unreadable")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return AuthStatus(cli_path, error="unreadable")
    if not isinstance(data, dict):
        return AuthStatus(cli_path, error="unreadable")
    key_source = data.get("apiKeySource")
    return AuthStatus(
        cli_path,
        logged_in=bool(data.get("loggedIn")),
        method=str(data.get("authMethod") or ""),
        provider=str(data.get("apiProvider") or ""),
        api_key_source="" if key_source in (None, "", "none") else str(key_source),
        subscription=str(data.get("subscriptionType") or ""),
        expires_at=parse_expiry(data.get("loginExpiresAt")),
    )


def auth_status(cli_path: str | None = None, timeout: float = 20.0) -> AuthStatus:
    """Ask Claude Code whether (and how) it is signed in. Never raises."""
    cli = cli_path or find_cli()
    if cli is None:
        return AuthStatus(None, error="not_found")
    try:
        proc = subprocess.run(
            [cli, "auth", "status", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, stdin=subprocess.DEVNULL, **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return AuthStatus(cli, error="timeout")
    except OSError as e:
        return AuthStatus(cli, error=f"spawn: {e}")
    return parse_auth_status((proc.stdout or "").strip(), proc.returncode, cli)


def account_is_plan(account: Any, api_key_source: Any = None) -> tuple[bool, str]:
    """Judge what a running session reports about itself.

    ``account`` is the ``account`` entry of the SDK's server info and ``api_key_source``
    the ``apiKeySource`` of the session's init message. Returns ``(is_plan, source)``
    where ``source`` names what authenticates when it is not the plan.
    """
    info = account if isinstance(account, dict) else {}
    for value in (api_key_source, info.get("apiKeySource")):
        if value not in (None, "", "none"):
            return False, str(value)
    provider = str(info.get("apiProvider") or "")
    if provider and provider != "firstParty":
        return False, provider
    subscription = str(info.get("subscriptionType") or "")
    if "api" in subscription.lower().split():
        return False, subscription
    return True, subscription


def start_login(cli_path: str | None = None) -> bool:
    """Open a console window running ``claude auth login`` (browser sign-in to the plan).

    Returns False when no terminal could be opened; the caller then shows the command
    for the user to run by hand.
    """
    cli = cli_path or find_cli()
    if cli is None:
        return False
    command = [cli, "auth", "login", "--claudeai"]
    try:
        if sys.platform == "win32":
            subprocess.Popen(command, creationflags=subprocess.CREATE_NEW_CONSOLE)
            return True
        for terminal in ("x-terminal-emulator", "gnome-terminal", "konsole", "xterm"):
            exe = shutil.which(terminal)
            if exe:
                separator = "--" if terminal == "gnome-terminal" else "-e"
                subprocess.Popen([exe, separator, *command])
                return True
    except OSError:
        return False
    return False


def login_command(cli_path: str | None = None) -> str:
    """The command line to show when the sign-in window cannot be opened automatically."""
    cli = cli_path or find_cli() or "claude"
    return f'"{cli}" auth login' if " " in cli else f"{cli} auth login"
