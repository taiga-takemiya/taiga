"""Code-level safety rules, applied to every action regardless of what the model intends.

The model is also told to ask before consequential steps, but a model can be wrong or be
misled by text on the screen. These checks are the second line: they look at what is
actually about to happen (the control under the pointer or with the focus, the window that
gets the input, the key being pressed, the file being opened) and either allow it, require
the user's approval, or block it.

Everything here is pure: the caller (``hayate.agent.executor``) gathers the facts from the
backend and asks the user when a verdict says "confirm". A question must say what will
really happen, but every needless question teaches the user to click without reading, so
ordinary navigation is never asked about.
"""

from __future__ import annotations

import fnmatch
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote

from .. import strings as S
from ..desktop.base import ElementInfo, WindowInfo
from ..desktop.keys import KeyCombo, is_printable_key

VerdictKind = Literal["allow", "confirm", "block"]


@dataclass(frozen=True)
class Verdict:
    kind: VerdictKind = "allow"
    title: str = ""  # Japanese, for the user: the question, or why it is blocked
    detail: str = ""  # Japanese, for the user
    #: English text for the model in place of ``title``. Set on every block, and whenever the
    #: title would reveal something private (the name of a protected window): the model is told
    #: "a protected app", the panel keeps the name. Empty: the title may be shown to the model.
    for_model: str = ""

    @property
    def allowed(self) -> bool:
        return self.kind == "allow"


ALLOW = Verdict()

#: What the model is told when a protected window or app is in the way (never its title).
FOR_MODEL_PROTECTED = "a protected app"
#: For a point that a screenshot blanks out as protected (``ScreenObserver.protected_at``): a
#: click, scroll or drag there is refused even when no listed window there is protected (a
#: protected app's dialog or pop-up).
PROTECTED_POINT = Verdict("block", S.BLOCK_PROTECTED_POINT, for_model=FOR_MODEL_PROTECTED)
_FOR_MODEL_LOCK = "locking the screen (Win+L) is not allowed"
_FOR_MODEL_SAS = "Ctrl+Alt+Delete cannot be sent"
_FOR_MODEL_EMPTY = "the target is empty"
_FOR_MODEL_CHARACTERS = "the target contains control characters"
_FOR_MODEL_SESSION = "that command would sign the user out, end the session or shut the computer down"
_FOR_MODEL_CLIPBOARD = "the clipboard holds protected content (put there by a password manager or a protected app)"

# Controls whose activation is hard to undo. Matched against the accessible name of the control
# under the pointer or with the focus: Japanese words as substrings, English words as whole words
# (the space of a phrase also matches "-", "_" or nothing: "log out", "log-out", "logout").
_RISKY_WORDS = (
    # sending / publishing
    "送信", "投稿", "公開する", "ツイート", "ポストする", "申し込", "申込", "応募する",
    "send", "post", "publish", "tweet", "submit",
    # paying / ordering / booking
    "購入", "注文", "支払", "決済", "買う", "レジに進む", "送金", "振込", "振り込", "確定", "予約",
    "buy", "purchase", "place order", "place your order", "order now", "complete order", "pay", "checkout",
    "subscribe", "transfer", "confirm", "reserve", "book now",
    # destroying / discarding
    "削除", "消去", "完全に", "空にする", "アンインストール", "フォーマット", "初期化", "リセット", "退会", "解約",
    "破棄", "上書き", "置き換え", "保存しない", "すべてクリア", "履歴をクリア", "データをクリア",
    "delete", "remove", "erase", "empty", "uninstall", "format", "reset", "discard", "overwrite", "replace",
    "don't save", "do not save", "clear all", "clear data", "clear history",
    # sharing / unsubscribing / revoking
    "共有", "配信停止", "登録解除",
    "share", "unsubscribe", "revoke",
    # the session and the computer
    "シャットダウン", "再起動", "サインアウト", "ログアウト", "ログオフ",
    "shut down", "restart", "sign out", "log out", "log off",
    # granting / installing / elevating
    "インストール", "許可する", "同意", "承認", "管理者として実行",
    "install", "allow", "agree", "accept", "authorize", "grant", "run as administrator",
)
# Deliberately not risky (they open an editor or are everyday navigation): 返信, 転送, reply,
# forward, 実行, run, クリア alone, 確認, order alone.

# Harmless phrases that contain a risky word. They are cut out of the name and the rest is still
# tested, so "Empty Deleted Items" and "Reset password" are caught while "Deleted Items" is not.
_SAFE_PHRASES = (
    "送信済み", "送信トレイ", "削除済み", "投稿一覧", "注文履歴", "購入履歴", "支払い方法を表示",
    "予約一覧", "予約履歴", "予約状況", "共有フォルダ", "共有ドライブ", "共有アイテム", "上書き保存",
    "sent items", "sent mail", "deleted items", "posts", "order history", "postpone", "format painter",
    "allowed", "payment methods", "password", "shared with me", "shared drives",
)

# A check box is asked about only when ticking it gives consent.
_CONSENT_WORDS = ("同意", "agree", "accept", "許可")

#: Roles whose name says what a press does. List, tab and tree items are navigation.
_CHECKED_ROLES = frozenset({"button", "splitbutton", "hyperlink", "link", "menuitem", "custom", "text", "image", ""})
#: Names longer than this are paragraphs or long links (content, not commands) in these roles only.
_LONG_TEXT_ROLES = frozenset({"text", "hyperlink", "link"})
_LONG_TEXT = 40

# Windows whose keyboard input runs as commands. Program names (lower case) ...
_TERMINAL_APPS = frozenset({
    # Windows
    "cmd.exe", "powershell.exe", "pwsh.exe", "powershell_ise.exe", "windowsterminal.exe", "wt.exe", "conhost.exe",
    "openconsole.exe", "bash.exe", "sh.exe", "zsh.exe", "fish.exe", "wsl.exe", "arch.exe", "alpine.exe",
    "mintty.exe", "git-bash.exe", "alacritty.exe", "wezterm.exe", "wezterm-gui.exe", "putty.exe", "kitty.exe",
    "cmder.exe", "hyper.exe", "tabby.exe", "warp.exe", "mobaxterm.exe", "ttermpro.exe", "termius.exe", "ssh.exe",
    # X11
    "xterm", "uxterm", "gnome-terminal-server", "konsole", "kitty", "alacritty", "urxvt", "rxvt", "tilix",
    "xfce4-terminal", "mate-terminal", "lxterminal", "qterminal", "st", "terminology", "foot", "footclient",
    "wezterm", "wezterm-gui", "kgx", "ptyxis", "yakuake", "tilda", "sakura", "cool-retro-term", "deepin-terminal",
    "eterm", "termite", "contour", "hyper", "tabby", "warp", "warp-terminal",
})  # fmt: skip
_TERMINAL_APP_PATTERNS = (
    "conemu*.exe", "ubuntu*.exe", "debian*.exe", "kali*.exe", "opensuse*.exe", "sles*.exe", "fedora*.exe",
    "oraclelinux*.exe", "almalinux*.exe",
)
# ... and window classes (lower case; Windows class names and X11 WM_CLASS instance or class).
_TERMINAL_CLASSES = frozenset({
    # Windows: console host, Windows Terminal, mintty (Git Bash, MSYS2, Cygwin), PuTTY, KiTTY, ConEmu,
    # Tera Term, MobaXterm, WezTerm
    "consolewindowclass", "cascadia_hosting_window_class", "mintty", "putty", "kitty", "virtualconsoleclass",
    "vtwin32", "tmobaxtermform", "org.wezfurlong.wezterm",
    # X11
    "xterm", "uxterm", "gnome-terminal", "gnome-terminal-server", "konsole", "alacritty", "urxvt", "rxvt",
    "terminator", "tilix", "xfce4-terminal", "mate-terminal", "lxterminal", "qterminal", "st-256color",
    "terminology", "foot", "footclient", "kgx", "org.gnome.console", "ptyxis", "org.gnome.ptyxis", "guake",
    "yakuake", "tilda", "sakura", "cool-retro-term", "deepin-terminal", "eterm", "termite",
    "com.raggesilver.blackbox", "contour", "hyper", "tabby", "dev.warp.warp", "wezterm",
})  # fmt: skip
_RUN_DIALOG_TITLES = ("ファイル名を指定して実行", "run")
_NEW_TASK_TITLES = ("新しいタスクの作成", "create new task")  # Task Manager's twin of the Run dialog

# Explorer windows and the desktop (and the file managers of X11 desktops): opening an item there
# starts it when it is a program.
_FILE_VIEW_APPS = frozenset({"explorer.exe", "nautilus", "nemo", "caja", "thunar", "dolphin", "pcmanfm", "pcmanfm-qt", "spacefm", "xfdesktop"})
_FILE_VIEW_CLASSES = frozenset({"cabinetwclass", "explorewclass", "progman", "workerw", "nautilus", "org.gnome.nautilus", "nemo", "caja", "thunar", "dolphin", "pcmanfm", "xfdesktop"})

#: Files that start a program (or a shortcut or script that does) when they are opened.
_PROGRAM_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".msi", ".msp",
    ".scr", ".reg", ".hta", ".cpl", ".jar", ".py", ".pyw", ".sh", ".lnk", ".url", ".appref-ms", ".inf", ".dll",
    ".pif", ".msc", ".application", ".msix", ".msixbundle", ".appx", ".appxbundle", ".appinstaller", ".msu", ".chm",
    ".wsc", ".sct", ".xll", ".rdp", ".gadget", ".scf", ".settingcontent-ms", ".diagcab", ".desktop", ".appimage", ".run",
})  # fmt: skip
#: Files that `open` may open without a question: documents, pictures, media and archives.
_DOCUMENT_EXTENSIONS = frozenset({
    ".txt", ".md", ".csv", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".heic", ".mp3", ".wav", ".m4a", ".flac", ".mp4",
    ".mov", ".mkv", ".avi", ".zip", ".html", ".htm", ".json", ".xml", ".log",
})  # fmt: skip
#: Words of an item type (as Explorer names it) that say "this starts something"; compared
#: without spaces, case or width.
_PROGRAM_TYPE_WORDS = (
    "アプリケーション", "application", "ショートカット", "shortcut", "バッチ", "batch", "スクリプト", "script",
    "インストーラ", "installer", "セットアップ", "setup", "コマンド", "command", "実行可能", "executable",
    "登録エントリ", "registrationentries", "スクリーンセーバー", "screensaver", "コントロールパネル", "controlpanel",
    "パッケージ", "package", "リモートデスクトップ", "remotedesktop", "管理コンソール", "consoledocument",
    "コンパイル済みhtmlヘルプ", "compiledhtmlhelp", "python",
)
#: Commands that end the session or switch the computer off at once (blocked, with or without .exe).
_SESSION_COMMANDS = frozenset({"logoff", "tsdiscon", "shutdown", "slidetoshutdown", "reboot", "poweroff", "halt"})

_URI_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]{1,31}:")
_SAFE_URI_SCHEMES = {"http", "https", "mailto", "ms-settings", "ms-windows-store", "ms-photos", "ms-clock", "ms-calculator"}
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_TRAILING = re.compile(r"[\s.]+$")
_TRAILING_IN_PATH = re.compile(r"[\s./\\]+$")
_SEPARATORS = re.compile(r"[/\\]")

#: Longest clipboard or typed text shown in a question; longer text is cut and its length given.
PREVIEW_LIMIT = 300
_NAME_LIMIT = 60


# ------------------------------------------------------------------ helpers
def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _fold(text: str) -> str:
    """The form names are compared in: NFKC (full-width letters become ASCII), case-folded,
    invisible format characters dropped, curly apostrophes made straight, white space collapsed."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Cf")
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")
    return " ".join(t.casefold().split())


def _word_pattern(word: str) -> re.Pattern[str]:
    if not word.isascii():
        return re.compile(re.escape(word))
    parts = [re.escape(part).replace("'", "'?") for part in word.split(" ")]
    # whole-word match, so "post" does not fire on "postpone" or "poster"
    return re.compile(r"(?<![a-z])" + r"[\s_\-]?".join(parts) + r"(?![a-z])")


_RISKY_PATTERNS = tuple((word, _word_pattern(word)) for word in _RISKY_WORDS)
_CONSENT_PATTERNS = tuple((word, _word_pattern(word)) for word in _CONSENT_WORDS)
_SAFE_FOLDED = tuple(sorted({_fold(p) for p in _SAFE_PHRASES}, key=len, reverse=True))
_PROGRAM_TYPE_FOLDED = tuple(_fold(w).replace(" ", "") for w in _PROGRAM_TYPE_WORDS)


def _first_word(name: str, patterns: tuple[tuple[str, re.Pattern[str]], ...]) -> str | None:
    rest = _fold(name)
    for phrase in _SAFE_FOLDED:
        rest = rest.replace(phrase, " ")
    if not rest.strip():
        return None
    for word, pattern in patterns:
        if pattern.search(rest):
            return word
    return None


def _visible(text: str, *, keep_lines: bool = False) -> str:
    """Text that is safe to show in a question: control and text-direction characters become U+FFFD."""
    out = []
    for ch in text:
        if keep_lines and ch in "\n\t":
            out.append(ch)
        elif ch in _BIDI_CONTROLS or unicodedata.category(ch) == "Cc":
            out.append("\ufffd")
        else:
            out.append(ch)
    return "".join(out)


def _cut(text: str, limit: int, *, middle: bool = False) -> str:
    """``text`` cut to ``limit`` characters with "…" (in the middle when the end matters, as
    for a file name)."""
    if len(text) <= limit:
        return text
    if not middle:
        return text[: limit - 1] + "…"
    head = (limit - 1) // 2
    return text[:head] + "…" + text[len(text) - (limit - 1 - head):]


def _flat(text: str, limit: int = _NAME_LIMIT, *, middle: bool = False) -> str:
    """One line for a question: white space collapsed, controls shown as U+FFFD, cut to ``limit``."""
    return _cut(_visible(" ".join(text.split())), limit, middle=middle)


def _preview(text: str) -> str:
    """Clipboard or typed text for a question: line breaks kept, cut after ``PREVIEW_LIMIT``."""
    clean = _visible(text.replace("\r\n", "\n").replace("\r", "\n"), keep_lines=True)
    if len(clean) <= PREVIEW_LIMIT:
        return clean
    return clean[:PREVIEW_LIMIT] + S.TEXT_CUT.format(n=len(clean))


def _window_name(window: WindowInfo | None) -> str:
    return _flat(window.title or window.app) if window is not None else ""


def _classes(window: WindowInfo) -> set[str]:
    return {part.strip() for part in window.class_name.casefold().split("\0") if part.strip()}


def _bad_characters(text: str) -> bool:
    """Control, line-separator and text-direction characters: never part of a real target, and
    they could make the question show something other than what is opened."""
    return any(ch in _BIDI_CONTROLS or ch in "\u2028\u2029" or unicodedata.category(ch) == "Cc" for ch in text)


def _clean_path(text: str) -> str:
    """A target the way the shell reads it: quotes around it and inside it removed, trailing
    dots and spaces stripped (Windows drops them from a file name)."""
    t = text.strip()
    while len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        t = t[1:-1].strip()
    return _TRAILING.sub("", t.replace('"', ""))


def _fold_path(path: str) -> str:
    t = unicodedata.normalize("NFKC", path)
    return "".join(ch for ch in t if unicodedata.category(ch) != "Cf").casefold()


def _last_part(path: str) -> str:
    return _SEPARATORS.split(_TRAILING_IN_PATH.sub("", path))[-1]


def _extension(path: str) -> str:
    """The file name extension as Windows sees it ("" for none); a name that starts with a
    dot is all extension, as in Windows."""
    part = _last_part(path)
    dot = part.rfind(".")
    return part[dot:].casefold() if dot >= 0 else ""


def _has_stream(path: str) -> bool:
    """A colon anywhere but after a drive letter: an alternate data stream or a device."""
    drive = len(path) >= 2 and path[1] == ":" and path[0].isascii() and path[0].isalpha()
    return ":" in (path[2:] if drive else path)


def _two_separators(path: str) -> bool:
    return len(path) >= 2 and path[0] in "/\\" and path[1] in "/\\"


def _session_command(path: str) -> bool:
    return _last_part(path).casefold().removesuffix(".exe") in _SESSION_COMMANDS


def _is_program_name(text: str) -> bool:
    path = _clean_path(text)
    return bool(path) and (_extension(path) in _PROGRAM_EXTENSIONS or _extension(_fold_path(path)) in _PROGRAM_EXTENSIONS)


def _is_program_type(item_type: str) -> bool:
    folded = _fold(item_type).replace(" ", "")
    return bool(folded) and any(word in folded for word in _PROGRAM_TYPE_FOLDED)


def _program_item(element: ElementInfo) -> str | None:
    """What to call ``element`` in the question when opening it starts a program, else None.

    The name or value ends in a program extension, or the backend reports an item type that is
    a program, shortcut or script. When the type cannot be told nothing is asked: Explorer hides
    extensions by default, and asking for every document would teach the user to click "yes".
    """
    for text in (element.name, element.value or ""):
        if text.strip() and _is_program_name(text):
            return text
    if _is_program_type(element.item_type):
        return element.name or element.value or element.item_type
    return None


def _is_file_view(window: WindowInfo | None) -> bool:
    """An Explorer window, the desktop, or a file manager of an X11 desktop."""
    if window is None:
        return True  # the desktop is not a listed window on every backend
    return window.app.casefold() in _FILE_VIEW_APPS or bool(_classes(window) & _FILE_VIEW_CLASSES)


def is_paste_combo(combo: KeyCombo) -> bool:
    """Ctrl+V, Ctrl+Shift+V (terminals) and Shift+Insert."""
    mods = set(combo.modifiers)
    return (combo.key == "v" and mods in ({"ctrl"}, {"ctrl", "shift"})) or (combo.key == "insert" and mods == {"shift"})


def _is_text_key(combo: KeyCombo) -> bool:
    """A key that types a character (Shift at most)."""
    return set(combo.modifiers) <= {"shift"} and (is_printable_key(combo.key) or combo.key == "space")


def is_terminal(window: WindowInfo | None) -> bool:
    """Whether keys typed into this window run as commands: a console or terminal emulator,
    recognised by its window class or by its program name, or the Run dialog (and its twin in
    Task Manager)."""
    if window is None:
        return False
    app = window.app.casefold()
    if app in _TERMINAL_APPS or any(fnmatch.fnmatchcase(app, pattern) for pattern in _TERMINAL_APP_PATTERNS):
        return True
    if _classes(window) & _TERMINAL_CLASSES:
        return True
    title = _norm(window.title)
    return title in _RUN_DIALOG_TITLES or (app == "taskmgr.exe" and title in _NEW_TASK_TITLES)


def risky_word_in(name: str) -> str | None:
    """The risky word found in a control name, or None.

    Harmless phrases ("送信済み", "Deleted Items", "password") are cut out first and the rest
    is tested, so one of them can never switch the test off for the whole name.
    """
    return _first_word(name, _RISKY_PATTERNS)


class Policy:
    """Decides allow / confirm / block for concrete operations."""

    def __init__(self, blocked_windows: list[str] | None = None):
        terms = [b for b in (blocked_windows or []) if b.strip()]
        self._blocked = [b.lower() for b in terms]
        self._blocked_folded = [f for f in (_fold(b) for b in terms) if f]

    # -- windows --------------------------------------------------------------
    def matches_blocked(self, text: str) -> bool:
        """Whether ``text`` (a title, an app name, a target) contains a block-list entry;
        case and full-width/half-width forms do not matter."""
        if not text or not self._blocked:
            return False
        low, folded = text.lower(), _fold(text)
        return any(b in low for b in self._blocked) or any(b in folded for b in self._blocked_folded)

    def is_blocked_window(self, window: WindowInfo | None) -> bool:
        if window is None or not self._blocked:
            return False
        return self.matches_blocked(window.title) or self.matches_blocked(window.app)

    def check_window(self, window: WindowInfo | None) -> Verdict:
        if self.is_blocked_window(window):
            assert window is not None
            return Verdict("block", S.BLOCK_WINDOW.format(window=_window_name(window)), for_model=FOR_MODEL_PROTECTED)
        return ALLOW

    # -- keyboard -------------------------------------------------------------
    def check_key(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None = None, *, clipboard: str | None = None,
    ) -> Verdict:
        """A key press in ``window`` (the window that gets the keys), with ``element`` the
        control that has the focus there (None if unknown) and ``clipboard`` its text if known
        (shown when the key pastes)."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        mods = set(combo.modifiers)
        if combo.key == "l" and mods == {"win"}:
            return Verdict("block", S.BLOCK_LOCK, for_model=_FOR_MODEL_LOCK)
        if combo.key == "delete" and {"ctrl", "alt"} <= mods:
            return Verdict("block", S.BLOCK_SAS, for_model=_FOR_MODEL_SAS)
        if combo.key == "delete" and "shift" in mods and "ctrl" not in mods:
            return Verdict("confirm", S.CONFIRM_PERMANENT_DELETE, S.CONFIRM_PERMANENT_DELETE_DETAIL)
        password = element is not None and element.is_password
        if password or is_terminal(window):
            if is_paste_combo(combo):
                return self._paste_verdict(window, password, clipboard)
            if combo.key == "enter":
                if password:
                    return Verdict("confirm", S.CONFIRM_PASSWORD_ENTER, S.CONFIRM_PASSWORD_ENTER_DETAIL)
                return Verdict("confirm", S.CONFIRM_TERMINAL_ENTER, S.CONFIRM_TERMINAL_ENTER_DETAIL.format(window=_window_name(window)))
            if _is_text_key(combo):
                if password:
                    return Verdict("confirm", S.CONFIRM_PASSWORD_FIELD, S.CONFIRM_PASSWORD_FIELD_DETAIL)
                key = combo.display() if combo.modifiers or combo.key == "space" else combo.key
                return Verdict(
                    "confirm", S.CONFIRM_TERMINAL, S.CONFIRM_TERMINAL_KEY_DETAIL.format(window=_window_name(window), key=key)
                )
        if combo.key in ("enter", "space"):
            return self.check_activate(element, window, key=combo.key)
        return ALLOW

    def check_activate(self, element: ElementInfo | None, window: WindowInfo | None, *, key: str = "enter") -> Verdict:
        """Enter or Space on the focused control: the same test as a click on it. Enter on a
        program item in Explorer or on the desktop starts it, like a double click."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if element is None:
            return ALLOW
        if key == "enter" and _is_file_view(window):
            item = _program_item(element)
            if item is not None:
                return self._program_verdict(element, item)
        return self._control_verdict(element)

    def check_type(self, text: str, window: WindowInfo | None, element: ElementInfo | None = None) -> Verdict:
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if element is not None and element.is_password:
            return Verdict("confirm", S.CONFIRM_PASSWORD_FIELD, S.CONFIRM_PASSWORD_FIELD_DETAIL)
        if is_terminal(window):
            return Verdict(
                "confirm", S.CONFIRM_TERMINAL, S.CONFIRM_TERMINAL_DETAIL.format(window=_window_name(window), text=_preview(text))
            )
        return ALLOW

    # -- pointer --------------------------------------------------------------
    def check_click(
        self, element: ElementInfo | None, window: WindowInfo | None, *, button: str = "left", clicks: int = 1,
        clipboard: str | None = None,
    ) -> Verdict:
        """A press of ``button`` (``clicks`` times) on ``element`` in ``window``, the window under
        the pointer (not necessarily the focused one). A middle click counts as a left click; a
        right or middle click in a terminal pastes (``clipboard`` is shown if known)."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if button in ("right", "middle") and is_terminal(window):
            detail = S.CONFIRM_TERMINAL_CLICK_DETAIL.format(
                window=_window_name(window), button=S.STEP_TITLES["right_click" if button == "right" else "middle_click"]
            )
            if button == "right" and clipboard is not None:
                detail += "\n" + S.CONFIRM_CLIPBOARD_TEXT.format(text=_preview(clipboard))
            return Verdict("confirm", S.CONFIRM_TERMINAL_PASTE, detail)
        if button == "right":
            return ALLOW  # a context menu; what is chosen in it is checked when it is clicked
        if clicks >= 2 and element is not None and _is_file_view(window):
            item = _program_item(element)
            if item is not None:
                return self._program_verdict(element, item)
        return self._control_verdict(element)

    # -- shell ----------------------------------------------------------------
    def check_open(self, target: str) -> Verdict:
        """The `open` action: an application name, a file or folder, a URL or another URI."""
        t = target.strip()
        if not t:
            return Verdict("block", S.BLOCK_OPEN_EMPTY, for_model=_FOR_MODEL_EMPTY)
        if _bad_characters(t):
            return Verdict("block", S.BLOCK_OPEN_CHARACTERS, for_model=_FOR_MODEL_CHARACTERS)
        if self.matches_blocked(t):
            return Verdict("block", S.BLOCK_WINDOW.format(window=_flat(t)), for_model=FOR_MODEL_PROTECTED)
        path = _clean_path(t)
        if not path:
            return Verdict("block", S.BLOCK_OPEN_EMPTY, for_model=_FOR_MODEL_EMPTY)
        return self._open_verdict(path, t)

    # -- clipboard ------------------------------------------------------------
    def check_read_clipboard(self, text: str | None, *, private: bool = False, from_agent: bool = False) -> Verdict:
        """Handing clipboard text to the model. ``private``: the backend says the content is
        protected (``clipboard_is_private``); ``from_agent``: the agent copied or wrote it
        itself during this request."""
        if private:
            return Verdict("block", S.BLOCK_CLIPBOARD_PRIVATE, for_model=_FOR_MODEL_CLIPBOARD)
        if from_agent or not text:
            return ALLOW
        return Verdict("confirm", S.CONFIRM_READ_CLIPBOARD, S.CONFIRM_READ_CLIPBOARD_DETAIL.format(text=_preview(text)))

    # -- verdict builders -----------------------------------------------------
    def _control_verdict(self, element: ElementInfo | None) -> Verdict:
        """The name and role test for pressing (or activating) a control."""
        if element is None:
            return ALLOW
        flat = " ".join(element.name.split())
        if not flat:
            return ALLOW
        role = element.role.casefold()
        if role == "checkbox":
            if _first_word(element.name, _CONSENT_PATTERNS) is None:
                return ALLOW
            return Verdict(
                "confirm", S.CONFIRM_CONSENT_CHECK.format(name=_flat(flat, middle=True)), S.CONFIRM_CONSENT_CHECK_DETAIL
            )
        if role not in _CHECKED_ROLES:
            return ALLOW
        if role in _LONG_TEXT_ROLES and len(flat) > _LONG_TEXT:
            return ALLOW  # paragraphs and long links are content, not commands
        if risky_word_in(element.name) is None:
            return ALLOW
        return Verdict("confirm", S.CONFIRM_RISKY_CLICK.format(name=_flat(flat, middle=True)), S.CONFIRM_RISKY_CLICK_DETAIL)

    def _program_verdict(self, element: ElementInfo, item: str) -> Verdict:
        shown = _flat(item, 120, middle=True)
        if element.item_type.strip():
            shown = S.ITEM_WITH_TYPE.format(name=shown, type=_flat(element.item_type, 40))
        return Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=shown))

    def _paste_verdict(self, window: WindowInfo | None, password: bool, clipboard: str | None) -> Verdict:
        if password:
            if clipboard is None:
                return Verdict("confirm", S.CONFIRM_PASSWORD_PASTE, S.CONFIRM_PASSWORD_PASTE_DETAIL)
            return Verdict("confirm", S.CONFIRM_PASSWORD_PASTE, S.CONFIRM_PASSWORD_PASTE_TEXT.format(text=_preview(clipboard)))
        name = _window_name(window)
        if clipboard is None:
            return Verdict("confirm", S.CONFIRM_TERMINAL_PASTE, S.CONFIRM_TERMINAL_PASTE_DETAIL.format(window=name))
        detail = S.CONFIRM_TERMINAL_PASTE_TEXT.format(window=name, text=_preview(clipboard))
        if "\n" in clipboard or "\r" in clipboard:
            detail += "\n" + S.CONFIRM_PASTE_RUNS_NOTE
        return Verdict("confirm", S.CONFIRM_TERMINAL_PASTE, detail)

    def _open_verdict(self, path: str, shown: str) -> Verdict:
        """``path``: the cleaned target; ``shown``: the target as given, for the question (it holds
        no control characters: ``check_open`` refuses those), shown as it is, spaces included."""
        target = _cut(_visible(shown), PREVIEW_LIMIT, middle=True)
        program = Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=target))
        network = Verdict("confirm", S.CONFIRM_OPEN_NETWORK, S.CONFIRM_OPEN_NETWORK_DETAIL.format(target=target))
        some_file = Verdict("confirm", S.CONFIRM_OPEN_FILE, S.CONFIRM_OPEN_FILE_DETAIL.format(target=target))
        folded = _fold_path(path)
        drive = len(path) >= 2 and path[1] == ":" and path[0].isascii() and path[0].isalpha()
        if _URI_RE.match(path) and not drive:
            scheme = path.split(":", 1)[0].lower()
            if scheme in _SAFE_URI_SCHEMES:
                return ALLOW
            if scheme == "file":  # always asked: the shell decodes %-escapes, so the name is not what it seems
                local = unquote(path[5:]).replace("\\", "/")
                if local.startswith("//") and not local.startswith("///") and not local[2:].lower().startswith("localhost/"):
                    return network  # file://server/share: a network location
                return program if _is_program_name(local) or _is_program_name(_fold_path(local)) else some_file
            return program
        raw_ext, folded_ext = _extension(path), _extension(folded)
        document = raw_ext in _DOCUMENT_EXTENSIONS and folded_ext in _DOCUMENT_EXTENSIONS
        first = path.split()[0]  # "shutdown /s": no backend passes arguments today, but never let one try
        if _session_command(path) or _session_command(folded) or (
            not document and (_session_command(first) or _session_command(_fold_path(first)))
        ):
            return Verdict("block", S.BLOCK_SESSION_COMMAND.format(target=_flat(shown)), for_model=_FOR_MODEL_SESSION)
        if _two_separators(path):
            rest = path[2:]
            if rest[:2] in ("?\\", "?/"):
                inner = rest[2:]
                if len(inner) >= 2 and inner[1] == ":" and inner[0].isascii() and inner[0].isalpha():
                    return self._open_verdict(inner, shown)  # \\?\C:\... is a local path written the long way
                return network if inner[:4].casefold() in ("unc\\", "unc/") else some_file
            if rest[:2] in (".\\", "./"):
                return some_file  # the device namespace
            return network  # \\server\share, //server/share
        if _two_separators(folded):
            return network
        program_like = raw_ext in _PROGRAM_EXTENSIONS or folded_ext in _PROGRAM_EXTENSIONS
        if _has_stream(path) or _has_stream(folded):
            # "a.exe::$DATA" is a.exe itself: the extension before the stream name counts too
            named = {_extension(p.split(":", 1)[0]) for p in (_last_part(path), _last_part(folded))}
            return program if program_like or named & _PROGRAM_EXTENSIONS else some_file
        if not raw_ext and not folded_ext:
            return ALLOW  # an application name ("notepad") or a folder
        if document:
            return ALLOW
        if path[-1] in "/\\" and not program_like:
            return ALLOW  # written as a folder ("D:\backup.2024\")
        return program if program_like else some_file
