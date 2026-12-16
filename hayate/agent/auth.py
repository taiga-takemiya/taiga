"""Signing in with the Claude plan, and keeping API billing out of the picture.

Hayate is meant to run on the allowance of the user's Claude subscription. Claude Code
prefers an API key, a cloud-provider switch or a custom endpoint over the subscription
sign-in whenever one is present in the environment, which silently moves usage to
pay-as-you-go billing. Three independent checks keep that from happening:

1. ``sanitize_environment`` removes those variables from this process (and so from the
   Claude Code process it starts) before anything else runs, and hides any Anthropic
   profile from Claude Code;
2. ``auth_status`` asks Claude Code how it is signed in (``claude auth status``);
3. the session layer checks what the running session itself reports
   (``account_is_plan`` on the server info, and ``apiKeySource`` of the init message).

The plan is never assumed: it takes a positive proof from (2) or (3), and anything in
either that names another credential rules it out.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import strings as S
from .winproc import no_window_kwargs

#: Variables that make Claude Code authenticate with (and bill) something other than the plan.
BILLING_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL",
    "ANTHROPIC_CUSTOM_HEADERS",  # sent with every request, after (and over) the sign-in's own headers
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_GATEWAY",
    "ANTHROPIC_UNIX_SOCKET",  # all API traffic goes to a forwarder, which signs in its own way
    "CLAUDE_CODE_CUSTOM_OAUTH_URL",  # the sign-in of another deployment, not the user's plan
    "CLAUDE_CODE_SIMPLE",  # same as --bare: the plan sign-in is not used
    "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_BEDROCK_MANTLE_BASE_URL",
    "ANTHROPIC_VERTEX_BASE_URL",
    "ANTHROPIC_FOUNDRY_BASE_URL",
    "ANTHROPIC_FOUNDRY_API_KEY",
    "ANTHROPIC_FOUNDRY_AUTH_TOKEN",
    "ANTHROPIC_FOUNDRY_RESOURCE",
    "ANTHROPIC_AWS_BASE_URL",
    "ANTHROPIC_AWS_API_KEY",
    "ANTHROPIC_GOOGLE_CLOUD_BASE_URL",
    "AWS_BEARER_TOKEN_BEDROCK",
    # Merged into every request body (an effort given there is not even clamped): it can ask for
    # fast mode, which usage credits pay for although the plan has usage left.
    "CLAUDE_CODE_EXTRA_BODY",
    "ANTHROPIC_BETAS",  # extra beta features on every request (fast mode is one)
    "CLAUDE_CODE_OPUS_4_6_FAST_MODE_OVERRIDE",
)

#: Where Claude Code looks for Anthropic profiles (a Console or workload-identity sign-in,
#: which it prefers over the plan sign-in). With "plan only" it points at an empty folder.
PROFILE_DIR_VAR = "ANTHROPIC_CONFIG_DIR"

#: The variable of the subscription token from ``claude setup-token``.
OAUTH_TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"

#: Variables that would silently swap the model behind the "haiku / sonnet / opus" choice.
MODEL_ENV_VARS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_MODEL_CATALOG",  # what the model names stand for
    "CLAUDE_CODE_MODEL_CATALOG_URL",
)

#: Variables that add to what each request carries, or copy the requests out (a log of them on
#: Claude Code's standard error, which a debug log of Hayate's keeps).
REQUEST_ENV_VARS = (
    "CLAUDE_CODE_EXTRA_METADATA",
    "ANTHROPIC_LOG",
)

#: ``authMethod`` values of ``claude auth status`` that name a credential other than the plan.
_NON_PLAN_METHODS = {"api_key", "api_key_helper", "third_party"}

#: The ``subscriptionType`` Claude Code reports when it knows no plan for the sign-in. It
#: shows for any unshadowed token with the inference scope whose record carries no plan,
#: an injected one included, so unlike a plan's name it proves nothing.
_UNNAMED_PLAN = "Claude API"


def sanitize_environment(
    environ: dict[str, str] | None = None, *, kept: dict[str, str | None] | None = None, profile_dir: str | Path | None = None,
) -> list[str]:
    """Remove billing- and model-redirecting variables, and those that add to every request.

    Returns the billing ones removed.

    ``kept`` collects the values as they were before (``None``: not set) for
    ``restore_environment``. With ``profile_dir``, Claude Code is pointed at that folder
    for Anthropic profiles; it is created, and kept empty, so that none is found.
    """
    env = os.environ if environ is None else environ
    removed = []
    for name in (*BILLING_ENV_VARS, *MODEL_ENV_VARS, *REQUEST_ENV_VARS):
        value = env.pop(name, None)
        if value is None:
            continue
        if kept is not None:
            kept.setdefault(name, value)
        if name in BILLING_ENV_VARS:
            removed.append(name)
    if profile_dir is not None:
        folder = Path(profile_dir)
        _empty_folder(folder)
        if kept is not None:
            kept.setdefault(PROFILE_DIR_VAR, env.get(PROFILE_DIR_VAR))
        env[PROFILE_DIR_VAR] = str(folder)
    return removed


def restore_environment(kept: dict[str, str | None], environ: dict[str, str] | None = None) -> list[str]:
    """Put back what ``sanitize_environment`` changed. Returns the names given back."""
    env = os.environ if environ is None else environ
    for name, value in kept.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    names = [name for name, value in kept.items() if value is not None]
    kept.clear()
    return names


def _empty_folder(folder: Path) -> None:
    """Create ``folder`` without the two entries Claude Code reads a profile from."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        configs, active = folder / "configs", folder / "active_config"
        if configs.is_dir() and not configs.is_symlink():
            shutil.rmtree(configs, ignore_errors=True)
        elif configs.exists() or configs.is_symlink():
            configs.unlink(missing_ok=True)
        if active.exists() or active.is_symlink():
            active.unlink(missing_ok=True)
    except OSError:
        pass  # a folder that does not exist holds no profile either


def describe_source(source: str) -> str:
    """What authenticates, in words for messages (Claude Code's own names stay in the log)."""
    return S.AUTH_SOURCES.get(source, S.AUTH_SOURCE_UNKNOWN)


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
    oauth_token_env: bool = False  # CLAUDE_CODE_OAUTH_TOKEN was set when Claude Code was asked

    @property
    def cli_found(self) -> bool:
        return self.cli_path is not None

    @property
    def plan_login(self) -> bool:
        """Proven to be the subscription sign-in to Anthropic's own service.

        ``oauth_token`` stands for any token other than the stored claude.ai sign-in (an
        Anthropic profile, an injected token, ...): it counts only while the subscription
        token from ``claude setup-token`` is set, which Claude Code prefers to all of them.
        """
        if not self.logged_in or self.api_key_source or self.provider != "firstParty":
            return False
        return self.method == "claude.ai" or (self.method == "oauth_token" and self.oauth_token_env)

    @property
    def denies_plan(self) -> bool:
        """Signed in with something that is certainly not the subscription."""
        if not self.logged_in:
            return False
        return bool(self.api_key_source) or (bool(self.provider) and self.provider != "firstParty") or self.method in _NON_PLAN_METHODS

    @property
    def source(self) -> str:
        """What authenticates, as Claude Code names it (for the log; see ``source_label``)."""
        if self.api_key_source:
            return self.api_key_source
        if self.provider and self.provider != "firstParty":
            return self.provider
        return self.method or "unknown"

    @property
    def source_label(self) -> str:
        """What authenticates, in words for messages."""
        return describe_source(self.source)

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


def parse_auth_status(text: str, returncode: int, cli_path: str | None, *, oauth_token_env: bool = False) -> AuthStatus:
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
        oauth_token_env=oauth_token_env,
    )


def auth_status(cli_path: str | None = None, timeout: float = 20.0) -> AuthStatus:
    """Ask Claude Code whether (and how) it is signed in. Never raises.

    With the same settings scope as the session (``--setting-sources=``, which Claude Code
    accepts only before the subcommand): an ``apiKeyHelper`` or an ``env`` block in the
    owner's own settings is not used by the session, so it must not decide here either.
    """
    cli = cli_path or find_cli()
    if cli is None:
        return AuthStatus(None, error="not_found")
    token_set = bool(os.environ.get(OAUTH_TOKEN_VAR))
    try:
        proc = subprocess.run(
            [cli, "--setting-sources=", "auth", "status", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, stdin=subprocess.DEVNULL, **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return AuthStatus(cli, error="timeout")
    except OSError as e:
        return AuthStatus(cli, error=f"spawn: {e}")
    return parse_auth_status((proc.stdout or "").strip(), proc.returncode, cli, oauth_token_env=token_set)


def account_is_plan(account: Any, api_key_source: Any = None, *, proven: bool = False) -> tuple[bool, str]:
    """Judge what a running session reports about itself.

    ``account`` is the ``account`` entry of the SDK's server info and ``api_key_source``
    the ``apiKeySource`` of the session's init message. Returns ``(is_plan, source)``:
    ``source`` is the plan's name for a plan, else what authenticates as Claude Code names
    it ("" when the session says nothing either way).

    Claude Code reports ``subscriptionType`` only for the stored claude.ai sign-in of a
    subscriber, and ``tokenSource`` "CLAUDE_CODE_OAUTH_TOKEN" for the subscription token
    of ``claude setup-token``; any other token or key source, or another provider, rules
    the plan out. An account that says nothing either way is the plan only when the sign-in
    check of the same connection attempt proved it (``proven``).
    """
    info = account if isinstance(account, dict) else {}
    for value in (api_key_source, info.get("apiKeySource")):
        if value not in (None, "", "none"):
            return False, str(value)
    provider = str(info.get("apiProvider") or "")
    if provider and provider != "firstParty":
        return False, provider
    token = str(info.get("tokenSource") or "")
    if token and token != OAUTH_TOKEN_VAR:
        return False, token
    subscription = str(info.get("subscriptionType") or "")
    if subscription and subscription != _UNNAMED_PLAN:
        return True, subscription
    if token == OAUTH_TOKEN_VAR or proven:
        return True, ""
    return False, ""


def no_cli_for_this_cpu() -> bool:
    """An ARM Python on Windows: the Agent SDK brings no Claude Code for this processor.

    The SDK bundles Claude Code only in the wheels of the processors it is built for, and an
    ARM Python gets one without it (the installer uses an x64 Python there, which runs
    emulated and gets the x64 copy). A missing Claude Code is then no install step the user
    skipped, and installing Hayate again would not bring it.
    """
    if sys.platform != "win32" or platform.machine().upper() not in ("ARM64", "AARCH64"):
        return False
    return _bundled_cli() is None


def login_argv(cli: str) -> list[str]:
    """The sign-in to the plan: Claude Code's browser sign-in with the Claude subscription."""
    return [cli, "auth", "login", "--claudeai"]


#: Characters after which Command Prompt needs the path in quotes (as its own file-name completion does).
_CMD_SPECIAL = frozenset(" \t&()[]{}^=;!'+,`~%")


def login_command(cli_path: str | None = None) -> str:
    """The command line to show when the sign-in window cannot be opened automatically.

    Quoted for where the user types it: Command Prompt on Windows, a POSIX shell elsewhere.
    """
    argv = login_argv(cli_path or find_cli() or "claude")
    if sys.platform == "win32":
        cli = argv[0]
        return " ".join([f'"{cli}"' if any(c in _CMD_SPECIAL for c in cli) else cli, *argv[1:]])
    return shlex.join(argv)


def start_login(cli_path: str | None = None) -> bool:
    """Open a console window running ``claude auth login`` (browser sign-in to the plan).

    Returns False when no terminal could be opened; the caller then shows the command
    for the user to run by hand.
    """
    cli = cli_path or find_cli()
    if cli is None:
        return False
    command = login_argv(cli)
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
