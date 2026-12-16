"""動作チェック: verify on the user's own PC that everything Hayate needs is in place.

The real desktop can only be checked on the machine itself, so this is what the user
runs (``hayate --selftest``, or 設定 → 情報 → 動作チェック) when something does not work.
It looks, but never clicks, types or changes anything; only ``--input-test`` moves the
pointer by a few pixels and back. Every check is isolated: one that crashes or hangs is
reported as failed and the others still run.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import platform
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping

from .config import Settings, SettingsStore
from .ui import shell_strings as T

if TYPE_CHECKING:
    from .desktop.base import DesktopBackend
    from .ui.bridge import GuiCalls

log = logging.getLogger("hayate.selftest")

Status = Literal["ok", "warn", "fail", "skip"]

MIN_BUILD = 19041  # Windows 10 2004: needed to keep the panel out of screenshots
DESKTOP_TIMEOUT = 15.0  # s for one desktop check before it counts as hung
VOICE_TIMEOUT = 10.0  # s for the speech model or microphone query (a stalled audio driver)
VOICE_IMPORT_TIMEOUT = 30.0  # s for loading the voice packages in a child process (a cold disk is slow)
ACCESSIBILITY_SLOW = 1.0  # s; the backend promises a fraction of a second
EXPIRY_WARNING_DAYS = 3.0
VOICE_PACKAGES = ("sounddevice", "numpy", "sherpa_onnx")
HOTKEY_FIELDS = ("hotkey_summon", "hotkey_talk")
_PROBE_HOTKEY_ID = 0xB7F0  # only used for a register / unregister round trip


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str = ""
    hint: str = ""  # what the user can do about a warning or failure


class _Hung(Exception):
    """A check did not come back in time (``seconds``), or an earlier one on its thread never did (None)."""

    def __init__(self, seconds: float | None = None):
        super().__init__("the system did not answer")
        self.seconds = seconds


class _CheckThread:
    """Runs checks on one thread of their own, each with a time limit.

    One for the desktop checks (a backend belongs to one thread), one for the voice
    checks. The thread is a daemon: if a check hangs inside the operating system or a
    driver, the report is still produced and the process can still exit.
    """

    def __init__(self, name: str) -> None:
        self._jobs: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()
        self.hung = False

    def call(self, fn: Callable[[], Any], timeout: float = DESKTOP_TIMEOUT) -> Any:
        if self.hung:
            raise _Hung()  # the thread is still stuck in the earlier check
        box: dict[str, Any] = {}
        done = threading.Event()
        self._jobs.put((fn, box, done))
        if not done.wait(timeout):
            self.hung = True
            raise _Hung(timeout)
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def close(self) -> None:
        self._jobs.put(None)

    def _loop(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            fn, box, done = job
            try:
                box["value"] = fn()
            except BaseException as e:  # reported by the caller as that check's failure
                box["error"] = e
            done.set()


@dataclass
class _Context:
    settings: Settings
    input_test: bool
    gui: "GuiCalls | None"
    hotkeys_active: Mapping[str, bool] | None
    start_audio: bool = True
    in_app: bool = False
    desktop: _CheckThread = field(default_factory=lambda: _CheckThread("hayate-selftest-desktop"))
    voice: _CheckThread | None = None  # started when the voice packages are there
    backend: "DesktopBackend | None" = None


def run_selftest(
    *,
    input_test: bool = False,
    gui: "GuiCalls | None" = None,
    hotkeys_active: Mapping[str, bool] | None = None,
    store: SettingsStore | None = None,
    start_audio: bool = True,
    in_app: bool = False,
) -> list[Check]:
    """Run every check and return the results in report order.

    ``gui`` (a ``GuiCalls`` of a running ``QApplication``) enables the capture-exclusion
    probe; call this from a thread other than the GUI thread then. ``hotkeys_active``
    is given by the running app (settings field -> registered?), because its own hot
    keys cannot be registered a second time. ``start_audio=False`` (the running app)
    lists microphones only when the sound system is already running: the self-test's
    short-lived thread must not be the one that starts it. ``in_app``: the report is
    shown in the settings window, so its advice never names a command-line flag.
    """
    settings = (store or SettingsStore()).get()
    ctx = _Context(settings, input_test, gui, hotkeys_active, start_audio=start_audio, in_app=in_app)
    checks: list[Check] = []
    try:
        for name, check in _CHECKS:
            checks.extend(_guarded(name, check, ctx))
    finally:
        backend = ctx.backend
        if backend is not None and not ctx.desktop.hung:
            try:
                ctx.desktop.call(backend.close, timeout=3.0)
            except Exception:
                log.debug("closing the self-test backend failed", exc_info=True)
        ctx.desktop.close()
        if ctx.voice is not None:
            ctx.voice.close()
    return checks


def _guarded(
    name: str, check: Callable[[_Context], "Check | list[Check]"], ctx: _Context, *, hint_if_hung: str = T.HINT_BACKEND,
) -> list[Check]:
    try:
        result = check(ctx)
    except _Hung as e:
        if e.seconds is None:
            return [Check(name, "skip", T.DETAIL_AFTER_HANG)]
        return [Check(name, "fail", T.DETAIL_HUNG.format(seconds=round(e.seconds)), hint_if_hung)]
    except Exception as e:
        log.exception("self-test check %s crashed", name)
        return [Check(name, "fail", T.DETAIL_ERROR.format(error=_brief(e)))]
    return result if isinstance(result, list) else [result]


def _brief(value: object, limit: int = 160) -> str:
    text = " ".join(str(value).split()) or type(value).__name__
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ====================================================================== system
def _check_os(ctx: _Context) -> Check:
    if sys.platform != "win32":
        return Check(T.CHECK_OS, "skip", T.DETAIL_OS_OTHER.format(system=platform.system() or sys.platform))
    build = int(sys.getwindowsversion().build)
    if build < MIN_BUILD:
        return Check(T.CHECK_OS, "warn", T.DETAIL_OS_OLD.format(build=build), T.HINT_OS_OLD)
    return Check(T.CHECK_OS, "ok", T.DETAIL_OS_WINDOWS.format(build=build))


def _check_python(ctx: _Context) -> Check:
    return Check(T.CHECK_PYTHON, "ok", T.DETAIL_PYTHON.format(version=platform.python_version()))


# ================================================================= Claude Code
def _cli_version(cli: str) -> str:
    from .agent.winproc import no_window_kwargs

    try:
        proc = subprocess.run(
            [cli, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15.0, stdin=subprocess.DEVNULL, **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    lines = (proc.stdout or "").strip().splitlines()
    return lines[0].strip() if lines else ""


def _check_cli(ctx: _Context) -> list[Check]:
    from . import strings as S
    from .agent.auth import auth_status, find_cli, no_cli_for_this_cpu

    cli = find_cli()
    if cli is None:
        # On an Arm Python on Windows the SDK brings no Claude Code: installing again would not help.
        if no_cli_for_this_cpu():
            missing = Check(T.CHECK_CLI, "fail", T.DETAIL_CLI_NOT_FOR_THIS_PC, S.CLI_NOT_FOR_THIS_PC)
        else:
            missing = Check(T.CHECK_CLI, "fail", T.DETAIL_CLI_MISSING, T.HINT_CLI)
        return [missing, Check(T.CHECK_LOGIN, "skip", T.DETAIL_NEEDS_CLI)]
    version = _cli_version(cli)
    found = Check(T.CHECK_CLI, "ok", version or T.DETAIL_CLI_FOUND)

    status = auth_status(cli)
    if status.error:
        return [found, Check(T.CHECK_LOGIN, "warn", T.DETAIL_LOGIN_UNKNOWN.format(error=status.error), T.HINT_LOGIN)]
    if not status.logged_in:
        return [found, Check(T.CHECK_LOGIN, "fail", T.DETAIL_LOGIN_NONE, T.HINT_LOGIN)]
    if not status.plan_login:
        level: Status = "fail" if ctx.settings.plan_only else "warn"
        return [found, Check(T.CHECK_LOGIN, level, T.DETAIL_LOGIN_NOT_PLAN.format(source=status.source), T.HINT_NOT_PLAN)]
    method = status.method or "claude.ai"
    detail = (
        T.DETAIL_LOGIN_PLAN_NAMED.format(method=method, plan=status.subscription)
        if status.subscription else T.DETAIL_LOGIN_PLAN.format(method=method)
    )
    days = status.days_left()
    if days is not None:
        detail = T.DETAIL_LOGIN_EXPIRES.format(base=detail, days=max(0, int(days)))
        if days < EXPIRY_WARNING_DAYS:
            return [found, Check(T.CHECK_LOGIN, "warn", detail, T.HINT_LOGIN_EXPIRING)]
    return [found, Check(T.CHECK_LOGIN, "ok", detail)]


def _check_billing_env(ctx: _Context) -> Check:
    from .agent.auth import BILLING_ENV_VARS

    present = [name for name in BILLING_ENV_VARS if os.environ.get(name)]  # names only, never values
    if not present:
        return Check(T.CHECK_BILLING_ENV, "ok", T.DETAIL_ENV_NONE)
    return Check(T.CHECK_BILLING_ENV, "warn", T.DETAIL_ENV_FOUND.format(names="、".join(present)), T.HINT_BILLING_ENV)


# ===================================================================== desktop
def _needs_backend(name: str) -> Check:
    return Check(name, "skip", T.DETAIL_NEEDS_BACKEND)


def _check_backend(ctx: _Context) -> Check:
    from .desktop.factory import create_backend

    try:
        ctx.backend = ctx.desktop.call(create_backend)
    except _Hung:
        raise
    except Exception as e:
        return Check(T.CHECK_BACKEND, "fail", T.DETAIL_ERROR.format(error=_brief(e)), T.HINT_BACKEND)
    return Check(T.CHECK_BACKEND, "ok", T.DETAIL_BACKEND.format(name=ctx.backend.name))


def _check_elevation(ctx: _Context) -> Check:
    """Started with raised rights (「管理者として実行」)? Then what Hayate opens gets them too, without a prompt.

    The backend knows (it read its token when it was made; ``is_elevated`` may be asked from
    any thread and never raises); without one, Windows is asked directly. Where every program
    of the account has those rights (UAC off), no other way of starting helps: the hint says so.
    """
    if sys.platform != "win32":
        return Check(T.CHECK_ELEVATION, "skip", T.DETAIL_WINDOWS_ONLY)
    from .ui import native

    hook = getattr(ctx.backend, "is_elevated", None)
    elevated = bool(hook()) if callable(hook) else native.is_elevated()
    if not elevated:
        return Check(T.CHECK_ELEVATION, "ok", T.DETAIL_NOT_ELEVATED)
    if native.always_elevated():
        hint = T.HINT_ELEVATED_ALWAYS
    else:
        hint = T.HINT_ELEVATED_APP if ctx.in_app else T.HINT_ELEVATED
    return Check(T.CHECK_ELEVATION, "warn", T.DETAIL_ELEVATED, hint)


def _check_monitors(ctx: _Context) -> Check:
    backend = ctx.backend
    if backend is None:
        return _needs_backend(T.CHECK_MONITORS)
    monitors = ctx.desktop.call(backend.monitors)
    items = "、".join(
        T.DETAIL_MONITOR_ITEM.format(width=m.rect.width, height=m.rect.height, scale=round(m.scale * 100))
        for m in monitors
    )
    return Check(T.CHECK_MONITORS, "ok" if monitors else "fail", T.DETAIL_MONITORS.format(count=len(monitors), items=items))


def _check_capture(ctx: _Context) -> Check:
    backend = ctx.backend
    if backend is None:
        return _needs_backend(T.CHECK_CAPTURE)

    def grab() -> tuple[int, int, bool]:
        image = backend.capture(backend.primary_monitor().rect)
        black = all(high == 0 for _, high in image.convert("RGB").getextrema())
        return image.width, image.height, black

    width, height, black = ctx.desktop.call(grab)
    if black:
        return Check(T.CHECK_CAPTURE, "fail", T.DETAIL_CAPTURE_BLACK.format(width=width, height=height), T.HINT_CAPTURE_BLACK)
    return Check(T.CHECK_CAPTURE, "ok", T.DETAIL_CAPTURE.format(width=width, height=height))


def _check_windows(ctx: _Context) -> list[Check]:
    backend = ctx.backend
    if backend is None:
        return [_needs_backend(T.CHECK_WINDOWS), _needs_backend(T.CHECK_FOREGROUND)]
    count = len(ctx.desktop.call(backend.list_windows))  # titles stay out of the report
    listed = Check(T.CHECK_WINDOWS, "ok", T.DETAIL_WINDOWS.format(count=count))
    if ctx.desktop.call(backend.foreground_window) is None:
        return [listed, Check(T.CHECK_FOREGROUND, "warn", T.DETAIL_FOREGROUND_NONE, T.HINT_FOREGROUND)]
    return [listed, Check(T.CHECK_FOREGROUND, "ok", T.DETAIL_FOREGROUND_FOUND)]


def _check_accessibility(ctx: _Context) -> Check:
    backend = ctx.backend
    if backend is None:
        return _needs_backend(T.CHECK_ACCESSIBILITY)

    def query() -> tuple[bool, float]:
        x, y = backend.primary_monitor().rect.center
        started = time.monotonic()
        element = backend.element_at(x, y)
        return element is not None, time.monotonic() - started

    found, seconds = ctx.desktop.call(query, timeout=10.0)
    ms = round(seconds * 1000)
    if seconds > ACCESSIBILITY_SLOW:
        return Check(T.CHECK_ACCESSIBILITY, "warn", T.DETAIL_ACCESSIBILITY_SLOW.format(ms=ms), T.HINT_ACCESSIBILITY)
    detail = T.DETAIL_ACCESSIBILITY if found else T.DETAIL_ACCESSIBILITY_NONE
    return Check(T.CHECK_ACCESSIBILITY, "ok", detail.format(ms=ms))


def _check_exclusion(ctx: _Context) -> Check:
    backend = ctx.backend
    if sys.platform != "win32":
        return Check(T.CHECK_EXCLUSION, "skip", T.DETAIL_WINDOWS_ONLY)
    if backend is None:
        return _needs_backend(T.CHECK_EXCLUSION)
    if not backend.supports_capture_exclusion:
        return Check(T.CHECK_EXCLUSION, "warn", T.DETAIL_EXCLUSION_UNSUPPORTED, T.HINT_EXCLUSION)
    if ctx.gui is None:
        return Check(T.CHECK_EXCLUSION, "skip", T.DETAIL_NO_GUI)
    from .ui.bridge import ExclusionProbe

    if ctx.desktop.call(lambda: ExclusionProbe(ctx.gui).run(backend.capture)):
        return Check(T.CHECK_EXCLUSION, "ok", T.DETAIL_EXCLUSION_OK)
    return Check(T.CHECK_EXCLUSION, "warn", T.DETAIL_EXCLUSION_FAILED, T.HINT_EXCLUSION)


def _check_input(ctx: _Context) -> Check:
    if not ctx.input_test:
        return Check(T.CHECK_INPUT, "skip", T.DETAIL_INPUT_SKIPPED_APP if ctx.in_app else T.DETAIL_NOT_REQUESTED)
    backend = ctx.backend
    if backend is None:
        return _needs_backend(T.CHECK_INPUT)

    def nudge() -> bool:
        start = backend.cursor_pos()
        area = backend.monitor_at(*start).rect
        step = 12 if start[0] + 12 < area.right else -12
        target = area.clamp_point(start[0] + step, start[1])
        try:
            backend.move(*target)
            time.sleep(0.05)
            arrived = backend.cursor_pos() == target
        finally:
            backend.move(*start)
        time.sleep(0.05)
        return arrived and backend.cursor_pos() == start

    if ctx.desktop.call(nudge):
        return Check(T.CHECK_INPUT, "ok", T.DETAIL_INPUT_OK)
    return Check(T.CHECK_INPUT, "fail", T.DETAIL_INPUT_FAILED, T.HINT_INPUT)


# ==================================================================== hot keys
def _check_hotkeys(ctx: _Context) -> Check:
    if sys.platform != "win32":
        return Check(T.CHECK_HOTKEYS, "skip", T.DETAIL_WINDOWS_ONLY)
    from .ui import native
    from .ui.hotkeys import HotkeyError, parse_hotkey

    parts: list[str] = []
    worst: Status = "ok"
    for field_name in HOTKEY_FIELDS:
        text = getattr(ctx.settings, field_name)
        if field_name == "hotkey_talk" and not text.strip():
            continue  # no extra talk key (the default): holding the summon key talks
        try:
            hotkey = parse_hotkey(text)
        except HotkeyError:
            parts.append(T.DETAIL_HOTKEY_ITEM_INVALID.format(text=text))
            worst = "fail"
            continue
        if ctx.hotkeys_active is not None and field_name in ctx.hotkeys_active:
            usable = bool(ctx.hotkeys_active[field_name])  # the running app holds it already
        else:
            usable = native.register_hotkey(_PROBE_HOTKEY_ID, hotkey.modifiers, hotkey.vk)
            if usable:
                native.unregister_hotkey(_PROBE_HOTKEY_ID)
        if usable:
            parts.append(T.DETAIL_HOTKEY_ITEM_OK.format(label=hotkey.label))
        else:
            parts.append(T.DETAIL_HOTKEY_ITEM_TAKEN.format(label=hotkey.label))
            worst = "fail"
    hint = (T.HINT_HOTKEYS_APP if ctx.in_app else T.HINT_HOTKEYS) if worst != "ok" else ""
    return Check(T.CHECK_HOTKEYS, worst, "、".join(parts), hint)


# ======================================================================= voice
def _check_voice(ctx: _Context) -> list[Check]:
    missing = [name for name in VOICE_PACKAGES if importlib.util.find_spec(name) is None]
    if missing:
        return [
            Check(T.CHECK_VOICE_PACKAGES, "warn", T.DETAIL_VOICE_PACKAGES_MISSING.format(names="、".join(missing)), T.HINT_VOICE_PACKAGES),
            Check(T.CHECK_VOICE_MODEL, "skip", T.DETAIL_VOICE_OFF),
            Check(T.CHECK_MICROPHONE, "skip", T.DETAIL_VOICE_OFF),
        ]
    # Installed is not enough: a missing or blocked DLL shows only when the package is loaded.
    # (Those the running app has loaded already are known to load.)
    unloaded = [name for name in VOICE_PACKAGES if name not in sys.modules]
    try:
        broken = _unloadable(unloaded) if unloaded else []
    except _ImportHung as e:  # a stalled audio driver, say (importing sounddevice starts the sound system)
        seconds = round(VOICE_IMPORT_TIMEOUT)
        detail = T.DETAIL_VOICE_IMPORT_HUNG.format(name=e.package, seconds=seconds) if e.package else T.DETAIL_HUNG.format(seconds=seconds)
        return [
            Check(T.CHECK_VOICE_PACKAGES, "warn", detail, T.HINT_VOICE_IMPORT_HUNG),
            Check(T.CHECK_VOICE_MODEL, "skip", T.DETAIL_AFTER_HANG),
            Check(T.CHECK_MICROPHONE, "skip", T.DETAIL_AFTER_HANG),
        ]
    if broken:
        items = "、".join(T.DETAIL_VOICE_PACKAGE_ITEM.format(name=name, reason=reason) for name, reason in broken)
        if all(reason.startswith("PortAudioError") for _name, reason in broken):
            # Installed and loadable, but the sound system does not start: nothing to reinstall.
            return [
                Check(T.CHECK_VOICE_PACKAGES, "warn", T.DETAIL_VOICE_SOUND_SYSTEM.format(items=items), T.HINT_VOICE_SOUND_SYSTEM),
                Check(T.CHECK_VOICE_MODEL, "skip", T.DETAIL_VOICE_BROKEN),
                Check(T.CHECK_MICROPHONE, "skip", T.DETAIL_VOICE_BROKEN),
            ]
        return [
            Check(
                T.CHECK_VOICE_PACKAGES, "fail" if ctx.settings.voice_enabled else "warn",
                T.DETAIL_VOICE_PACKAGES_BROKEN.format(items=items), T.HINT_VOICE_PACKAGES_BROKEN,
            ),
            Check(T.CHECK_VOICE_MODEL, "skip", T.DETAIL_VOICE_BROKEN),
            Check(T.CHECK_MICROPHONE, "skip", T.DETAIL_VOICE_BROKEN),
        ]
    # A stalled audio driver (or disk) must not hold back the report: own thread, time limit.
    ctx.voice = voice = _CheckThread("hayate-selftest-voice")

    def limited(check: Callable[[_Context], Check]) -> Callable[[_Context], Check]:
        return lambda ctx: voice.call(lambda: check(ctx), timeout=VOICE_TIMEOUT)

    return [
        Check(T.CHECK_VOICE_PACKAGES, "ok", T.DETAIL_VOICE_PACKAGES_OK),
        *_guarded(T.CHECK_VOICE_MODEL, limited(_check_voice_model), ctx),
        *_guarded(T.CHECK_MICROPHONE, limited(_check_microphone), ctx, hint_if_hung=T.HINT_MICROPHONE),
    ]


#: Run by ``_unloadable`` in a child process: one JSON line before and one after each import.
_IMPORT_PROBE = """
import json, sys
for name in sys.argv[1:]:
    print(json.dumps(["try", name]), flush=True)
    try:
        __import__(name)
    except BaseException as e:
        print(json.dumps(["fail", name, type(e).__name__, " ".join(str(e).split())]), flush=True)
    else:
        print(json.dumps(["ok", name]), flush=True)
"""


class _ImportHung(Exception):
    """Loading the voice packages did not finish in time; ``package``: the one being loaded, if known."""

    def __init__(self, package: str | None):
        super().__init__(f"loading {package or 'the voice packages'} did not finish")
        self.package = package


def _unloadable(names: list[str]) -> list[tuple[str, str]]:
    """The packages among ``names`` that do not load, each with the reason; [] when all of them do.

    Tried in a child process: a native library that crashes while loading cannot take this
    process with it, and the running app's sound system is not started on this thread.
    Raises ``_ImportHung`` when loading does not finish in time.
    """
    if not names or not sys.executable or getattr(sys, "frozen", False):
        return []
    from .agent.winproc import no_window_kwargs

    try:
        done = subprocess.run(
            # -P: the folder Hayate was started from is not searched, so a file there that is named
            # like a package cannot stand in for it. PYTHONPATH counts, as it does for the app.
            [sys.executable, "-P", "-c", _IMPORT_PROBE, *names], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=VOICE_IMPORT_TIMEOUT, stdin=subprocess.DEVNULL, **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired as e:  # the child has been killed; what it printed tells where it stopped
        output = e.stdout or ""
        _, trying = _read_probe(output.decode("utf-8", "replace") if isinstance(output, bytes) else output)
        log.warning("loading the voice package %s did not finish in time", trying or "?")
        raise _ImportHung(trying) from e
    except OSError as e:
        log.warning("the voice packages could not be tried: %s", type(e).__name__)
        return []
    broken, trying = _read_probe(done.stdout)
    if trying is not None:  # the child process ended inside that import: a native crash
        broken.append((trying, T.DETAIL_VOICE_IMPORT_CRASHED.format(code=_exit_code(done.returncode))))
    for name, _reason in broken:  # (info: on the command line the report says it already)
        log.info("voice package %s does not load", name)  # the reason stays out: it can hold paths
    return broken


def _exit_code(code: int) -> str:
    """A Windows crash code as Windows writes it (0xC0000005, not 3221225477); others in decimal."""
    return f"0x{code:08X}" if code > 0x7FFFFFFF else str(code)


def _read_probe(output: str) -> tuple[list[tuple[str, str]], str | None]:
    """What ``_IMPORT_PROBE`` printed: the packages that failed (with the reason), and the one it was in."""
    broken: list[tuple[str, str]] = []
    trying = None
    for line in output.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # something a package printed while loading
        if not isinstance(entry, list) or len(entry) < 2 or not all(isinstance(part, str) for part in entry):
            continue
        if entry[0] == "try":
            trying = entry[1]
        elif entry[0] == "fail" and len(entry) == 4:
            trying = None
            text = _without_paths(entry[3])
            broken.append((entry[1], f"{entry[2]}: {text}" if text else entry[2]))
        elif entry[0] == "ok":
            trying = None
    return broken, trying


def _without_paths(text: str) -> str:
    """An error text without the file paths in it, which can hold the user's name."""
    return _brief(re.sub(r"\S*[\\/]\S*", "…", text), 120) if text.strip() else ""


def _voice_part_missing(name: str) -> Check:
    return Check(name, "warn", T.DETAIL_VOICE_UNAVAILABLE, T.HINT_VOICE_PACKAGES)


def _check_voice_model(ctx: _Context) -> Check:
    try:
        from .voice import models
    except ImportError:
        return _voice_part_missing(T.CHECK_VOICE_MODEL)
    if models.is_installed():
        return Check(T.CHECK_VOICE_MODEL, "ok", T.DETAIL_VOICE_MODEL_OK)
    return Check(T.CHECK_VOICE_MODEL, "warn", T.DETAIL_VOICE_MODEL_MISSING, T.HINT_VOICE_MODEL)


def _check_microphone(ctx: _Context) -> Check:
    if not ctx.start_audio and "sounddevice" not in sys.modules:
        # Importing sounddevice starts PortAudio, which sets up COM for the thread that
        # starts it; in the running app that must be the voice input's thread, not this one.
        detail = T.DETAIL_MICROPHONE_NOT_STARTED if ctx.settings.voice_enabled else T.DETAIL_MICROPHONE_VOICE_OFF
        return Check(T.CHECK_MICROPHONE, "skip", detail)
    try:
        from .voice import recorder
    except ImportError:
        return _voice_part_missing(T.CHECK_MICROPHONE)
    count = len(recorder.list_devices())  # lists devices only: the microphone is never opened
    if count:
        return Check(T.CHECK_MICROPHONE, "ok", T.DETAIL_MICROPHONE.format(count=count))
    return Check(T.CHECK_MICROPHONE, "warn", T.DETAIL_MICROPHONE_NONE, T.HINT_MICROPHONE)


_CHECKS: tuple[tuple[str, Callable[[_Context], "Check | list[Check]"]], ...] = (
    (T.CHECK_OS, _check_os),
    (T.CHECK_PYTHON, _check_python),
    (T.CHECK_CLI, _check_cli),
    (T.CHECK_BILLING_ENV, _check_billing_env),
    (T.CHECK_BACKEND, _check_backend),
    (T.CHECK_ELEVATION, _check_elevation),
    (T.CHECK_MONITORS, _check_monitors),
    (T.CHECK_CAPTURE, _check_capture),
    (T.CHECK_WINDOWS, _check_windows),
    (T.CHECK_ACCESSIBILITY, _check_accessibility),
    (T.CHECK_EXCLUSION, _check_exclusion),
    (T.CHECK_HOTKEYS, _check_hotkeys),
    (T.CHECK_VOICE_PACKAGES, _check_voice),
    (T.CHECK_INPUT, _check_input),
)


# ====================================================================== report
def format_report(checks: list[Check]) -> str:
    """The report shown to the user: one line per check, then what to do about problems."""
    lines = [T.SELFTEST_TITLE]
    for check in checks:
        mark = T.SELFTEST_MARK[check.status]
        lines.append(f"{mark} {check.name}: {check.detail}" if check.detail else f"{mark} {check.name}")
    failed = sum(1 for c in checks if c.status == "fail")
    warned = sum(1 for c in checks if c.status == "warn")
    lines.append("")
    if not failed and not warned:
        lines.append(T.SELFTEST_SUMMARY_OK)
        return "\n".join(lines)
    lines.append(T.SELFTEST_SUMMARY.format(fail=failed, warn=warned))
    advice = [c for c in checks if c.status in ("fail", "warn") and c.hint]
    if advice:
        lines.append("")
        lines.append(T.SELFTEST_ADVICE)
        for check in advice:
            lines.append(f"{T.SELFTEST_MARK[check.status]} {check.name}: {check.hint}")
    return "\n".join(lines)


def _existing_app() -> Any:
    widgets = sys.modules.get("PySide6.QtWidgets")
    return widgets.QApplication.instance() if widgets is not None else None


def _run_with_gui(input_test: bool) -> list[Check]:
    """Run the checks on a worker thread while this thread serves the Qt event loop.

    The capture-exclusion probe shows two tiny windows, which needs a live GUI thread.
    """
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    from .ui.bridge import GuiCalls

    app = _existing_app() or QApplication(sys.argv[:1])  # noqa: F841 (must stay alive while the loop runs)
    calls = GuiCalls()
    result: dict[str, Any] = {}

    def work() -> None:
        try:
            result["checks"] = run_selftest(input_test=input_test, gui=calls)
        except BaseException as e:
            result["error"] = e

    worker = threading.Thread(target=work, name="hayate-selftest", daemon=True)
    loop = QEventLoop()
    poll = QTimer()
    poll.setInterval(50)
    poll.timeout.connect(lambda: None if worker.is_alive() else loop.quit())
    worker.start()
    poll.start()
    loop.exec()
    poll.stop()
    calls.close()
    if "error" in result:
        raise result["error"]
    return result["checks"]


def main(argv: list[str] | None = None) -> int:
    """Print the report; exit code 0 when nothing failed, 1 otherwise."""
    parser = argparse.ArgumentParser(prog="hayate --selftest", add_help=False)
    parser.add_argument("--input-test", action="store_true")
    args, _ = parser.parse_known_args(argv or [])
    try:
        if sys.platform == "win32" or _existing_app() is not None:
            checks = _run_with_gui(args.input_test)
        else:
            checks = run_selftest(input_test=args.input_test)
    except Exception as e:
        log.exception("the self-test could not run")
        print(T.SELFTEST_CRASHED.format(error=_brief(e)))
        return 1
    print(format_report(checks))
    return 1 if any(check.status == "fail" for check in checks) else 0
