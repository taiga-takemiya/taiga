"""User settings (a small JSON file) and app directories."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from . import APP_NAME

log = logging.getLogger("hayate.config")

MODELS = ("haiku", "sonnet", "opus")
CONFIRM_MODES = ("standard", "every_step")
IMAGE_QUALITIES = ("auto", "saver", "max")
EFFORTS = ("auto", "low", "medium", "high")
PANEL_ANCHORS = ("tl", "tr", "bl", "br")

#: Window-title fragments the agent must never look at or operate (case-insensitive).
DEFAULT_BLOCKED_WINDOWS = ["1Password", "Bitwarden", "KeePass", "LastPass", "Dashlane", "Keeper"]

#: Written into the settings file. Version 1 (files without it) had Ctrl+Alt+V as the default
#: hold-to-talk key; since version 2 the summon key is held to talk and the talk key is empty.
SETTINGS_VERSION = 2
_OLD_TALK_DEFAULT = ("alt", "ctrl", "v")


def app_dir() -> Path:
    """Per-user directory for settings, logs, speech models and the agent's work dir."""
    override = os.environ.get("HAYATE_HOME")
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / APP_NAME
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / APP_NAME.lower()
    base.mkdir(parents=True, exist_ok=True)
    return base


@dataclass
class Settings:
    # --- model / behaviour
    model: str = "sonnet"  # haiku (最速) / sonnet (標準) / opus (高精度)
    effort: str = "auto"  # how much the model deliberates; "auto" leaves it to Claude Code
    confirm_mode: str = "standard"  # standard: risky steps only, every_step: approve each batch
    plan_only: bool = True  # stop rather than spend usage credits beyond the plan
    max_steps: int = 60  # model turns allowed for one request
    keep_context_minutes: int = 5  # a follow-up within this window continues the conversation
    # --- screen
    image_quality: str = "auto"
    target_monitor: str = "auto"  # "auto" = the active window's monitor when the request starts, else its number
    blocked_windows: list[str] = field(default_factory=lambda: list(DEFAULT_BLOCKED_WINDOWS))
    show_pointer_effects: bool = True
    show_screen_border: bool = False  # thin frame around the monitor being operated
    # --- hotkeys
    hotkey_summon: str = "ctrl+alt+space"  # tap: show or hide the panel; hold: talk while it is down
    hotkey_talk: str = ""  # an extra key that is held to talk; "" = none
    # --- voice
    voice_enabled: bool = True
    voice_auto_send: bool = True
    voice_device: str = ""  # "" = system default microphone
    # --- window
    stop_on_mouse: bool = False  # moving the mouse while the agent operates stops it (else: Stop button and Esc only)
    compact_while_working: bool = True  # shrink the panel to a slim bar while the agent operates
    panel_anchor: str = "br"  # the corner of the panel that stays put when it changes size
    panel_pos: list[int] | None = None  # physical px [x, y] of that corner; None = near the screen corner
    first_run_done: bool = False
    # --- file
    settings_version: int = SETTINGS_VERSION  # see SettingsStore._load

    def validated(self) -> "Settings":
        """Return a copy in which every value of the wrong type or out of range is replaced by its default.

        The file may have been edited by hand or written by another version: one bad field
        must never stop the app or the settings window. The names of the replaced fields
        are logged, never their values.
        """
        d = Settings()
        out = Settings(**asdict(self))
        replaced: list[str] = []

        def check(name: str, valid: bool) -> None:
            if not valid:
                setattr(out, name, getattr(d, name))
                replaced.append(name)

        for name, choices in (
            ("model", MODELS), ("effort", EFFORTS), ("confirm_mode", CONFIRM_MODES),
            ("image_quality", IMAGE_QUALITIES), ("panel_anchor", PANEL_ANCHORS),
        ):
            value = getattr(out, name)
            check(name, isinstance(value, str) and value in choices)
        check("max_steps", _is_int(out.max_steps) and 5 <= out.max_steps <= 300)
        check("keep_context_minutes", _is_int(out.keep_context_minutes) and 0 <= out.keep_context_minutes <= 120)
        monitor = _monitor_value(out.target_monitor)
        check("target_monitor", monitor is not None)
        if monitor is not None:
            out.target_monitor = monitor  # a number written as 1 instead of "1" is still understood
        check("blocked_windows", isinstance(out.blocked_windows, list) and all(isinstance(s, str) for s in out.blocked_windows))
        out.blocked_windows = [s.strip() for s in out.blocked_windows if s.strip()]
        check("panel_pos", out.panel_pos is None or (
            isinstance(out.panel_pos, list) and len(out.panel_pos) == 2 and all(_is_int(v) for v in out.panel_pos)
        ))
        check("settings_version", _is_int(out.settings_version) and out.settings_version >= 1)
        for name in ("hotkey_summon", "hotkey_talk", "voice_device"):
            check(name, isinstance(getattr(out, name), str))
        for name in (
            "plan_only", "show_pointer_effects", "show_screen_border", "voice_enabled", "voice_auto_send",
            "compact_while_working", "first_run_done", "stop_on_mouse",
        ):
            check(name, isinstance(getattr(out, name), bool))
        if replaced:
            log.warning("settings: not valid, the default is used for %s", ", ".join(replaced))
        return out


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)  # JSON's true is no number


def _monitor_value(value: Any) -> str | None:
    """``target_monitor`` as "auto" or plain ASCII digits; None when it is neither.

    ``"²".isdigit()`` and ``"１".isdigit()`` are true as well, but ``int()`` of the first
    fails: only ASCII decimal digits count.
    """
    if isinstance(value, str):
        if value == "auto":
            return value
        return str(int(value)) if value.isascii() and value.isdecimal() else None
    if _is_int(value) and value >= 0:
        return str(value)
    return None


def _up_to_date(values: dict[str, Any]) -> dict[str, Any]:
    """The fields of a settings file, brought up to ``SETTINGS_VERSION``.

    Version 1 registered Ctrl+Alt+V as the hold-to-talk key by default. Version 2 talks
    while the summon key is held, and a file that still holds that old default would keep
    the key away from every other program for no use: it becomes empty. A key the user chose
    instead is kept, and so is Ctrl+Alt+V chosen again later (the file is version 2 then).
    Nothing is written here: the next change of a setting stores the new version.
    """
    version = values.get("settings_version")
    if _is_int(version) and version >= SETTINGS_VERSION:
        return values  # up to date, or written by a newer Hayate: left as it is
    out = {**values, "settings_version": SETTINGS_VERSION}
    talk = values.get("hotkey_talk")
    if isinstance(talk, str) and tuple(sorted(part.strip().lower() for part in talk.split("+"))) == _OLD_TALK_DEFAULT:
        out["hotkey_talk"] = ""
        log.info("settings: the old default talk key was switched off (the summon key is held to talk now)")
    return out


class SettingsStore:
    """Loads and saves ``Settings``; safe to read from any thread."""

    def __init__(self, path: Path | None = None):
        self.path = path or (app_dir() / "settings.json")
        self._lock = threading.Lock()
        self._settings = self._load()

    def _load(self) -> Settings:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return Settings()
        if not isinstance(raw, dict):
            return Settings()
        known = {f.name for f in fields(Settings)}
        values = _up_to_date({k: v for k, v in raw.items() if k in known})
        try:
            return Settings(**values).validated()
        except TypeError:
            return Settings()

    def get(self) -> Settings:
        with self._lock:
            return Settings(**asdict(self._settings))

    def update(self, **changes) -> Settings:
        with self._lock:
            merged = Settings(**{**asdict(self._settings), **changes}).validated()
            self._settings = merged
            tmp = self.path.with_suffix(".tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(asdict(merged), ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                pass  # settings stay in memory for this run
            return Settings(**asdict(merged))
