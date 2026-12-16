"""User settings (a small JSON file) and app directories."""

from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import APP_NAME

MODELS = ("haiku", "sonnet", "opus")
CONFIRM_MODES = ("standard", "every_step")
IMAGE_QUALITIES = ("auto", "saver", "max")
EFFORTS = ("auto", "low", "medium", "high")
PANEL_ANCHORS = ("tl", "tr", "bl", "br")

#: Window-title fragments the agent must never look at or operate (case-insensitive).
DEFAULT_BLOCKED_WINDOWS = ["1Password", "Bitwarden", "KeePass", "LastPass", "Dashlane", "Keeper"]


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
    target_monitor: str = "auto"  # "auto" = monitor under the mouse when the request starts, else index
    blocked_windows: list[str] = field(default_factory=lambda: list(DEFAULT_BLOCKED_WINDOWS))
    show_pointer_effects: bool = True
    show_screen_border: bool = False  # thin frame around the monitor being operated
    # --- hotkeys
    hotkey_summon: str = "ctrl+alt+space"
    hotkey_talk: str = "ctrl+alt+v"  # hold to talk
    # --- voice
    voice_enabled: bool = True
    voice_auto_send: bool = True
    voice_device: str = ""  # "" = system default microphone
    # --- window
    compact_while_working: bool = True  # shrink the panel to a slim bar while the agent operates
    panel_anchor: str = "br"  # the corner of the panel that stays put when it changes size
    panel_pos: list[int] | None = None  # physical px [x, y] of that corner; None = near the screen corner
    first_run_done: bool = False

    def validated(self) -> "Settings":
        """Return a copy with out-of-range values replaced by defaults."""
        d = Settings()
        out = Settings(**asdict(self))
        if out.model not in MODELS:
            out.model = d.model
        if out.effort not in EFFORTS:
            out.effort = d.effort
        if out.confirm_mode not in CONFIRM_MODES:
            out.confirm_mode = d.confirm_mode
        if out.image_quality not in IMAGE_QUALITIES:
            out.image_quality = d.image_quality
        if not isinstance(out.max_steps, int) or not 5 <= out.max_steps <= 300:
            out.max_steps = d.max_steps
        if not isinstance(out.keep_context_minutes, int) or not 0 <= out.keep_context_minutes <= 120:
            out.keep_context_minutes = d.keep_context_minutes
        if out.panel_anchor not in PANEL_ANCHORS:
            out.panel_anchor = d.panel_anchor
        if out.target_monitor != "auto" and not str(out.target_monitor).isdigit():
            out.target_monitor = "auto"
        if not isinstance(out.blocked_windows, list) or not all(isinstance(s, str) for s in out.blocked_windows):
            out.blocked_windows = list(d.blocked_windows)
        out.blocked_windows = [s.strip() for s in out.blocked_windows if s.strip()]
        if out.panel_pos is not None and not (
            isinstance(out.panel_pos, list) and len(out.panel_pos) == 2 and all(isinstance(v, int) for v in out.panel_pos)
        ):
            out.panel_pos = None
        for name in ("hotkey_summon", "hotkey_talk", "voice_device"):
            if not isinstance(getattr(out, name), str):
                setattr(out, name, getattr(d, name))
        for name in (
            "plan_only", "show_pointer_effects", "show_screen_border", "voice_enabled", "voice_auto_send",
            "compact_while_working", "first_run_done",
        ):
            if not isinstance(getattr(out, name), bool):
                setattr(out, name, getattr(d, name))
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
        try:
            return Settings(**{k: v for k, v in raw.items() if k in known}).validated()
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
