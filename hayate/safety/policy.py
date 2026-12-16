"""Code-level safety rules, applied to every action regardless of what the model intends.

The model is also told to ask before consequential steps, but a model can be wrong or be
misled by text on the screen. These checks are the second line: they look at what is
actually about to happen (the control under the pointer, the window that has focus, the
key being pressed) and either allow it, require the user's approval, or block it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

from .. import strings as S
from ..desktop.base import ElementInfo, WindowInfo
from ..desktop.keys import KeyCombo

VerdictKind = Literal["allow", "confirm", "block"]


@dataclass(frozen=True)
class Verdict:
    kind: VerdictKind = "allow"
    title: str = ""
    detail: str = ""

    @property
    def allowed(self) -> bool:
        return self.kind == "allow"


ALLOW = Verdict()

# Controls whose activation is hard to undo. Matched against the accessible name of the
# control under the pointer (case-insensitive substring match).
_RISKY_WORDS = (
    # sending / publishing
    "送信", "投稿", "公開する", "ツイート", "ポストする", "申し込", "申込", "応募する",
    "send", "post", "publish", "tweet", "submit",
    # paying
    "購入", "注文", "支払", "決済", "買う", "レジに進む", "送金", "振込", "振り込",
    "buy", "purchase", "place order", "pay", "checkout", "subscribe", "transfer",
    # destroying
    "削除", "消去", "完全に", "空にする", "アンインストール", "フォーマット", "初期化", "リセット",
    "退会", "解約",
    "delete", "remove", "erase", "empty", "uninstall", "format", "reset", "discard",
    # granting
    "インストール", "許可する", "同意", "承認",
    "install", "allow", "agree", "accept", "authorize", "grant",
)

# Words that contain a risky word but are harmless navigation.
_SAFE_PHRASES = (
    "送信済み", "送信トレイ", "削除済み", "投稿一覧", "注文履歴", "購入履歴", "支払い方法を表示",
    "sent items", "sent mail", "deleted items", "posts", "order history", "postpone", "format painter",
    "allowed", "payment methods", "password",
)

_ACTIVATING_ROLES = {"button", "splitbutton", "hyperlink", "link", "menuitem", "listitem", "tabitem", "custom", "text", ""}
_NAVIGATION_ROLES = {"treeitem", "tabitem", "listitem"}

_TERMINAL_APPS = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "wt.exe", "conhost.exe", "openconsole.exe",
    "bash.exe", "wsl.exe", "mintty.exe", "alacritty.exe", "wezterm-gui.exe", "putty.exe",
    "xterm", "gnome-terminal-server", "konsole", "kitty", "alacritty",
}
_RUN_DIALOG_TITLES = ("ファイル名を指定して実行", "run")

_PROGRAM_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".msi", ".msp",
    ".scr", ".reg", ".hta", ".cpl", ".jar", ".py", ".pyw", ".sh", ".lnk", ".url", ".appref-ms", ".inf", ".dll",
}
_URI_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]{1,31}:")
_SAFE_URI_SCHEMES = {"http", "https", "mailto", "ms-settings", "ms-windows-store", "ms-photos", "ms-clock", "ms-calculator"}


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def is_terminal(window: WindowInfo | None) -> bool:
    if window is None:
        return False
    if window.app.lower() in _TERMINAL_APPS:
        return True
    title = _norm(window.title)
    return title in _RUN_DIALOG_TITLES


def risky_word_in(name: str) -> str | None:
    """The risky word found in a control name, or None."""
    low = _norm(name)
    if not low:
        return None
    if any(p in low for p in _SAFE_PHRASES):
        return None
    for word in _RISKY_WORDS:
        if word.isascii():
            # whole-word match so "post" does not fire on "postpone" or "poster"
            if re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", low):
                return word
        elif word in low:
            return word
    return None


class Policy:
    """Decides allow / confirm / block for concrete operations."""

    def __init__(self, blocked_windows: list[str] | None = None):
        self._blocked = [b.lower() for b in (blocked_windows or []) if b.strip()]

    # -- windows --------------------------------------------------------------
    def is_blocked_window(self, window: WindowInfo | None) -> bool:
        if window is None or not self._blocked:
            return False
        title = window.title.lower()
        app = window.app.lower()
        return any(b in title or b in app for b in self._blocked)

    def check_window(self, window: WindowInfo | None) -> Verdict:
        if self.is_blocked_window(window):
            assert window is not None
            return Verdict("block", S.BLOCK_WINDOW.format(window=window.title or window.app))
        return ALLOW

    # -- keyboard -------------------------------------------------------------
    def check_key(self, combo: KeyCombo, window: WindowInfo | None) -> Verdict:
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        mods = set(combo.modifiers)
        if combo.key == "l" and mods == {"win"}:
            return Verdict("block", S.BLOCK_LOCK)
        if combo.key == "delete" and {"ctrl", "alt"} <= mods:
            return Verdict("block", S.BLOCK_SAS)
        if combo.key == "delete" and "shift" in mods and "ctrl" not in mods:
            return Verdict("confirm", S.CONFIRM_PERMANENT_DELETE, S.CONFIRM_PERMANENT_DELETE_DETAIL)
        return ALLOW

    def check_type(self, text: str, window: WindowInfo | None, element: ElementInfo | None = None) -> Verdict:
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if element is not None and element.is_password:
            return Verdict("confirm", S.CONFIRM_PASSWORD_FIELD, S.CONFIRM_PASSWORD_FIELD_DETAIL)
        if is_terminal(window):
            assert window is not None
            return Verdict(
                "confirm",
                S.CONFIRM_TERMINAL,
                S.CONFIRM_TERMINAL_DETAIL.format(window=window.title or window.app, text=text),
            )
        return ALLOW

    # -- pointer --------------------------------------------------------------
    def check_click(self, element: ElementInfo | None, window: WindowInfo | None) -> Verdict:
        """``window`` is the window under the pointer (not necessarily the focused one)."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if element is None or not element.name:
            return ALLOW
        role = element.role.lower()
        if role not in _ACTIVATING_ROLES or role in _NAVIGATION_ROLES:
            return ALLOW
        if len(element.name) > 40:  # paragraphs and long links are content, not commands
            return ALLOW
        word = risky_word_in(element.name)
        if word is None:
            return ALLOW
        return Verdict("confirm", S.CONFIRM_RISKY_CLICK.format(name=element.name.strip()), S.CONFIRM_RISKY_CLICK_DETAIL)

    # -- shell ----------------------------------------------------------------
    def check_open(self, target: str) -> Verdict:
        t = target.strip()
        if not t:
            return Verdict("block", "開く対象が空です")
        m = _URI_RE.match(t)
        is_drive_path = len(t) >= 2 and t[1] == ":" and t[0].isalpha()
        if m and not is_drive_path:
            scheme = t.split(":", 1)[0].lower()
            if scheme in _SAFE_URI_SCHEMES:
                return ALLOW
            return Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=t))
        has_path = any(sep in t for sep in ("/", "\\")) or is_drive_path
        ext = os.path.splitext(t)[1].lower()
        if has_path and ext in _PROGRAM_EXTENSIONS:
            return Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=t))
        return ALLOW
