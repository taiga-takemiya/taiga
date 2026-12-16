"""Code-level safety rules, applied to every action regardless of what the model intends.

The model is also told to ask before consequential steps, but a model can be wrong or be
misled by text on the screen. These checks are the second line: they look at what is
actually about to happen (the control under the pointer or with the focus, the window that
gets the input, the key being pressed, the file being opened) and either allow it, require
the user's approval, or block it.

The checks decide from the facts they are given: the caller (``hayate.agent.executor``)
gathers them from the backend and asks the user when a verdict says "confirm". The one
exception is ``check_open``: unless the caller passes its own probes, it looks at the local
file system to tell an existing folder from a path that Windows would complete to a program.
A question must say what will really happen, but every needless question teaches the user
to click without reading, so ordinary navigation is never asked about.
"""

from __future__ import annotations

import fnmatch
import os
import re
import threading
import unicodedata
from dataclasses import dataclass, replace
from typing import Callable, Literal, Sequence
from urllib.parse import unquote

from .. import strings as S
from ..config import DEFAULT_BLOCKED_WINDOWS
from ..desktop.base import ElementInfo, WindowInfo
from ..desktop.keys import KeyCombo, is_printable_key

try:  # Windows: GetFullPathNameW, which resolves a path the way the shell will before it opens it
    from nt import _getfullpathname as _get_full_path_name
except ImportError:  # elsewhere the same rules are applied by ``_win32_path``
    _get_full_path_name = None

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
    #: False for a question that shows what will go into a terminal, a command box or a password
    #: field (typed or pasted text, the keys that run it). The model's batch card does not show
    #: that, so approving the card never answers such a question (the executor's
    #: ``covered_by_batch``), however the input is made: keys, a click or a menu.
    batch_may_cover: bool = True

    @property
    def allowed(self) -> bool:
        return self.kind == "allow"


ALLOW = Verdict()

#: Longest text that may go into a terminal, a command box or a password field in one question.
#: Such text is shown in full and never cut (what is not shown must not run); longer text is
#: refused. Clipboard text handed to the model is cut after this many characters instead.
PREVIEW_LIMIT = 300
_NAME_LIMIT = 60

#: What the model is told when a protected window or app is in the way (never its title).
FOR_MODEL_PROTECTED = "a protected app"
#: For a point that a screenshot blanks out as protected (``ScreenObserver.protected_at``): a
#: click, scroll or drag there is refused even when no listed window there is protected (a
#: protected app's dialog or pop-up).
PROTECTED_POINT = Verdict("block", S.BLOCK_PROTECTED_POINT, for_model=FOR_MODEL_PROTECTED)
#: The block for input that is too long to be shown in full: compare ``verdict.for_model`` with
#: it to tell this block from the others (``check_keyboard``).
FOR_MODEL_INPUT_TOO_LONG = (
    "text for a terminal, a command box or a password field is shown to the user in full before it is sent, "
    f"so at most {PREVIEW_LIMIT} characters can go in at once; send one command at a time"
)
_FOR_MODEL_LOCK = "locking the screen (Win+L) is not allowed"
_FOR_MODEL_SAS = "Ctrl+Alt+Delete cannot be sent"
_FOR_MODEL_EMPTY = "the target is empty"
_FOR_MODEL_CHARACTERS = "the target contains control characters"
_FOR_MODEL_SESSION = "that command would sign the user out, end the session or shut the computer down"
_FOR_MODEL_CLIPBOARD = "the clipboard holds protected content (put there by a password manager or a protected app)"

# Controls whose activation is hard to undo. Matched against the accessible name of the control
# under the pointer or with the focus: Japanese words as substrings of the name with its white
# space removed ("送　信" is 送信), English words as whole words (the space of a phrase also
# matches "-", "_" or nothing: "log out", "log-out", "logout").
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

# Harmless phrases that contain a risky word. A risky word found inside one of them is ignored;
# every other occurrence still counts, so "Empty Deleted Items", "Reset password" and
# 「注文履歴をクリア」 are caught while "Deleted Items" and 「注文履歴」 are not.
_SAFE_PHRASES = (
    "送信済み", "送信トレイ", "削除済み", "投稿一覧", "注文履歴", "購入履歴", "支払い方法", "予約一覧", "予約履歴",
    "予約状況", "予約確認", "予約の確認", "予約内容", "共有フォルダ", "共有ドライブ", "共有アイテム", "上書き保存",
    "sent items", "sent mail", "deleted items", "posts", "order history", "postpone", "format painter", "format cells",
    "format shape", "format as table", "send/receive", "allowed", "payment methods", "password", "shared with me",
    "shared drives", "toggle replace", "replace...", "cast, save, and share", "保存して共有",
    # the choice that keeps things as they are (保存しない / don't save stay risky: changes are lost)
    "置き換えず", "置き換えない", "上書きしない", "上書きせず", "再起動しない", "送信しない", "削除しない",
    "don't replace", "do not replace", "don't overwrite", "do not overwrite", "don't send", "do not send",
    "don't allow", "do not allow",
)

# A check box is asked about only when ticking it gives consent.
_CONSENT_WORDS = ("同意", "agree", "accept", "許可")

#: Roles whose name says what a press does. List, tab and tree items are navigation.
_CHECKED_ROLES = frozenset({"button", "splitbutton", "hyperlink", "link", "menuitem", "custom", "text", "image", ""})
#: Names longer than this are paragraphs or long links (content, not commands) in these roles only.
_LONG_TEXT_ROLES = frozenset({"text", "hyperlink", "link"})
_LONG_TEXT = 40
#: A link named like a news headline (at least this long, with a 、 in it: 「日銀、追加利上げを確定」) is
#: content, unless the part before the 、 answers a question (「はい、削除します」).
_LINK_ROLES = frozenset({"hyperlink", "link"})
_HEADLINE = 10
_ANSWER_WORDS = frozenset({"はい", "いいえ", "ok", "yes", "no", "了解", "同意", "承認"})
#: Roles of a control that types what is pressed (a letter pressed there is not an access key).
_TEXT_ROLES = frozenset({"edit", "document", "combobox"})
#: Roles of a menu entry or button that can be a "Paste" command.
_PASTE_ROLES = frozenset({"menuitem", "button", "splitbutton", "custom", ""})
_PASTE_WORDS = ("貼り付け", "貼付", "ペースト")
#: Roles of the focused control while a menu is open (keys then choose its entries).
_MENU_ROLES = frozenset({"menuitem", "menu", "menubar"})
#: Menu entries that open the item the menu belongs to (compared folded, without white space,
#: access key and trailing dots): for a program item they start it, like a double click.
#: 「プログラムから開く」 / "Open with…" only show a list of programs and are not among them.
_OPEN_ENTRIES = frozenset({
    "開く", "open", "実行", "run", "powershellで実行", "runwithpowershell", "結合", "merge",
    "コマンドプロンプトで開く", "openwithcommandprompt", "修復", "repair",
})  # fmt: skip

# Windows whose keyboard input runs as commands. Program names (lower case) ...
_TERMINAL_APPS = frozenset({
    # Windows
    "cmd.exe", "powershell.exe", "pwsh.exe", "powershell_ise.exe", "windowsterminal.exe", "wt.exe", "conhost.exe",
    "openconsole.exe", "bash.exe", "sh.exe", "zsh.exe", "fish.exe", "wsl.exe", "arch.exe", "alpine.exe",
    "mintty.exe", "git-bash.exe", "alacritty.exe", "wezterm.exe", "wezterm-gui.exe", "putty.exe", "kitty.exe",
    "cmder.exe", "hyper.exe", "tabby.exe", "warp.exe", "mobaxterm.exe", "ttermpro.exe", "termius.exe", "ssh.exe",
    "rlogin.exe", "poderosa.exe", "xshell.exe", "securecrt.exe",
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

# Boxes that run what is typed although their window is not a terminal: the Start menu's search,
# the address bar of Explorer and of the file dialogs, and the integrated terminal of VS Code
# (and the editors built on it), recognised by the name of the focused control.
_SEARCH_APPS = frozenset({"searchhost.exe", "searchapp.exe", "searchui.exe", "startmenuexperiencehost.exe"})
_ADDRESS_BAR_WINDOWS = frozenset({"cabinetwclass", "explorewclass", "#32770"})
_ADDRESS_BAR = re.compile(r"^(?:アドレス|address)(?:\s*(?:バー|bar))?(?:\s*:.*)?$")
_CODE_APPS = frozenset({
    "code.exe", "code - insiders.exe", "codium.exe", "vscodium.exe", "cursor.exe", "windsurf.exe",
    "code", "code-insiders", "codium", "code-oss", "cursor", "windsurf",
})  # fmt: skip
_INTEGRATED_TERMINAL = re.compile(r"^(?:terminal|ターミナル)\s*\d")

# Explorer windows and the desktop (and other file managers): opening an item there starts it
# when it is a program.
_FILE_VIEW_APPS = frozenset({
    "explorer.exe", "7zfm.exe", "winrar.exe", "dopus.exe",
    "nautilus", "nemo", "caja", "thunar", "dolphin", "pcmanfm", "pcmanfm-qt", "spacefm", "xfdesktop",
})  # fmt: skip
_FILE_VIEW_APP_PATTERNS = ("totalcmd*.exe",)
_FILE_VIEW_CLASSES = frozenset({
    "cabinetwclass", "explorewclass", "progman", "workerw", "ttotal_cmd", "winrarwindow", "dopus.lister",
    "nautilus", "org.gnome.nautilus", "nemo", "caja", "thunar", "dolphin", "pcmanfm", "xfdesktop",
})  # fmt: skip

# Apps whose message box sends what is in it at a key press (program names, lower case, without
# ".exe"): chat apps send with Enter and Ctrl+Enter, mail apps with Ctrl+Enter and Alt+S (Enter
# is a line break in a mail). In a browser the service is told by the window title.
_CHAT_APPS = frozenset({
    "ms-teams", "teams", "slack", "line", "discord", "chatwork", "whatsapp", "telegram", "signal", "skype", "zoom",
    "lineworks", "messenger", "webex",
    "telegram-desktop", "signal-desktop", "teams-for-linux", "skypeforlinux",
})  # fmt: skip
_MAIL_APPS = frozenset({"outlook", "olk", "thunderbird", "hxoutlook", "thunderbird-bin"})
_BROWSER_APPS = frozenset({
    "chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "iexplore",
    "chromium", "chromium-browser", "google-chrome", "firefox-esr", "firefox-bin", "brave-browser", "vivaldi-bin",
    "microsoft-edge",
})  # fmt: skip
#: Services named in a browser's window title (folded; "LINE" only in capitals, so that "online" is none).
_CHAT_TITLES = re.compile(
    r"(?<![a-z0-9])(?:slack|teams|discord|chatwork|whatsapp|messenger|google chat|telegram)(?![a-z0-9])"
)
_LINE_TITLE = re.compile(r"(?<![A-Za-z0-9])LINE(?![A-Za-z0-9])")
_MAIL_TITLES = re.compile(r"(?<![a-z0-9])(?:gmail|outlook|yahoo!? ?mail)(?![a-z0-9])|yahoo!?\s*メール")
#: A text box with one of these in its name searches or navigates; Enter there sends no message.
_SEARCH_BOX_WORDS = ("検索", "探す", "フィルタ", "絞り込み", "絞込", "アドレス", "移動")
_SEARCH_BOX_NAME = re.compile(r"(?<![a-z])(?:search|find|filter|address|url|jump to)(?![a-z])")

#: Files that start a program (or a shortcut or script that does) when they are opened.
_PROGRAM_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".msi", ".msp",
    ".scr", ".reg", ".hta", ".cpl", ".jar", ".py", ".pyw", ".sh", ".lnk", ".url", ".appref-ms", ".inf", ".dll",
    ".pif", ".msc", ".application", ".msix", ".msixbundle", ".appx", ".appxbundle", ".appinstaller", ".msu", ".chm",
    ".wsc", ".sct", ".xll", ".rdp", ".gadget", ".scf", ".settingcontent-ms", ".diagcab", ".desktop", ".appimage", ".run",
})  # fmt: skip
#: Files that `open` may open without a question: documents, pictures, media, mail and archives.
_DOCUMENT_EXTENSIONS = frozenset({
    ".txt", ".md", ".csv", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp", ".rtf",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".heic", ".mp3", ".wav", ".m4a", ".flac", ".mp4",
    ".mov", ".mkv", ".avi", ".zip", ".html", ".htm", ".json", ".xml", ".log",
    ".tif", ".tiff", ".ico", ".7z", ".msg", ".eml", ".ics", ".vcf", ".jtd",
})  # fmt: skip
#: The extensions Windows tries, in this order, when a path written without one does not exist
#: (PathResolve with PRF_TRYPROGRAMEXTENSIONS).
_SHELL_COMPLETIONS = (".pif", ".com", ".exe", ".bat", ".cmd", ".lnk")
#: Words of an item type (as Explorer names it) that say "this starts something"; compared
#: without spaces, case or width.
_PROGRAM_TYPE_WORDS = (
    "アプリケーション", "application", "ショートカット", "shortcut", "バッチ", "batch", "スクリプト", "script",
    "インストーラ", "installer", "セットアップ", "setup", "コマンド", "command", "実行可能", "executable",
    "登録エントリ", "registrationentries", "スクリーンセーバー", "screensaver", "コントロールパネル", "controlpanel",
    "パッケージ", "package", "リモートデスクトップ", "remotedesktop", "管理コンソール", "共通コンソール",
    "コンソールドキュメント", "consoledocument", "コンパイル済みhtmlヘルプ", "compiledhtmlhelp", "python",
    "アドイン", "add-in", "addin", "xll",
)
#: Document types whose name contains a program word ("script") without being one.
_HARMLESS_TYPE_WORDS = ("typescript", "postscript")
#: An item type that is a folder (and a zip file, which Explorer shows as a folder): opening it never runs it.
_FOLDER_TYPE = re.compile(r"(?:フォルダー|フォルダ|folder)$")
#: Commands that end the session or switch the computer off at once (blocked, with or without .exe).
_SESSION_COMMANDS = frozenset({"logoff", "tsdiscon", "shutdown", "slidetoshutdown", "reboot", "poweroff", "halt"})

_URI_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]{1,31}:")
_SAFE_URI_SCHEMES = {"http", "https", "mailto", "ms-settings", "ms-windows-store", "ms-clock", "ms-calculator"}
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_TRAILING = re.compile(r"[\s.]+$")
_TRAILING_IN_PATH = re.compile(r"[\s./\\]+$")
_SEPARATORS = re.compile(r"[/\\]")
_ACCESS_KEY_IN_NAME = re.compile(r"\(\s*&?([0-9a-z])\s*\)")  # 保存しない(N), 削除（D） (on the folded name)
_AMPERSAND_KEY = re.compile(r"&([0-9a-z])")  # &Delete
#: How long ``check_open`` waits for the file system (a mapped network drive can hang).
_PROBE_TIMEOUT = 2.0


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
#: Safe phrases, matched in the folded name ...
_SAFE_PATTERNS = tuple(_word_pattern(_fold(p)) for p in _SAFE_PHRASES)
#: ... and the Japanese ones also in the folded name without white space.
_SAFE_COMPACT_PATTERNS = tuple(re.compile(re.escape("".join(_fold(p).split()))) for p in _SAFE_PHRASES if not p.isascii())
_PROGRAM_TYPE_FOLDED = tuple(_fold(w).replace(" ", "") for w in _PROGRAM_TYPE_WORDS)
#: The block-list entries Hayate ships with. They are matched only at the start of a word, so
#: "Keeper" protects Keeper but not "bookkeeper_2024.xlsx"; entries the user adds match anywhere.
_BUILTIN_BLOCKED = frozenset(_fold(b) for b in DEFAULT_BLOCKED_WINDOWS)


def _spans(text: str, patterns: Sequence[re.Pattern[str]]) -> list[tuple[int, int]]:
    return [match.span() for pattern in patterns for match in pattern.finditer(text)]


def _first_word(name: str, patterns: tuple[tuple[str, re.Pattern[str]], ...]) -> str | None:
    """The first of ``patterns`` found in ``name`` outside every safe phrase, or None.

    English words are searched in the folded name, Japanese words in the folded name with its
    white space removed (a label written 「送　信」 is 送信). An occurrence is ignored only when
    it lies entirely inside an occurrence of a safe phrase, so a safe phrase never hides a risky
    word that merely overlaps it (「注文履歴をクリア」 still holds 履歴をクリア).
    """
    spaced = _fold(name)
    if not spaced:
        return None
    compact = "".join(spaced.split())
    safe_spaced = _spans(spaced, _SAFE_PATTERNS)
    safe_compact = _spans(compact, _SAFE_COMPACT_PATTERNS)
    for word, pattern in patterns:
        text, safe = (spaced, safe_spaced) if word.isascii() else (compact, safe_compact)
        for match in pattern.finditer(text):
            start, end = match.span()
            if not any(a <= start and end <= b for a, b in safe):
                return word
    return None


def _hidden(ch: str) -> bool:
    """Control, format (zero-width, text-direction, Unicode tag ...) and line-separator characters."""
    return unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp")


def _visible(text: str, *, keep_lines: bool = False) -> str:
    """Text that is safe to show in a question: control characters and invisible format
    characters (zero-width, text-direction, Unicode tags) become U+FFFD."""
    return "".join(ch if (keep_lines and ch in "\n\t") or not _hidden(ch) else "\ufffd" for ch in text)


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
    """Clipboard text handed to the model, for its question: line breaks kept, cut after
    ``PREVIEW_LIMIT`` (nothing runs here; text that goes into a terminal is never cut)."""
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


def _unquote(text: str) -> str:
    """A target the way the shell reads it: quotes around it and inside it removed."""
    t = text.strip()
    while len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        t = t[1:-1].strip()
    return t.replace('"', "")


def _clean_path(text: str) -> str:
    """``_unquote`` with the trailing dots and spaces stripped (Windows drops them from a file name)."""
    return _TRAILING.sub("", _unquote(text))


def _has_drive(path: str) -> bool:
    return len(path) >= 2 and path[1] == ":" and path[0].isascii() and path[0].isalpha()


def _fold_path(path: str) -> str:
    t = unicodedata.normalize("NFKC", path)
    return "".join(ch for ch in t if unicodedata.category(ch) != "Cf").casefold()


def _last_part(path: str) -> str:
    return _SEPARATORS.split(_TRAILING_IN_PATH.sub("", path))[-1]


def _extension(path: str) -> str:
    """The file name extension as Windows sees it ("" for none): from the last dot of the last
    part of the path, unless white space follows that dot ("2024.12.16 旅行" has none). A name
    that starts with a dot is all extension, as in Windows."""
    part = _last_part(path)
    dot = part.rfind(".")
    if dot < 0 or any(ch.isspace() for ch in part[dot:]):
        return ""
    return part[dot:].casefold()


def _program_before_space(path: str) -> bool:
    """A program name followed by white space and more ("setup.exe -silent"): Windows may start
    the program and hand it the rest."""
    return any(_extension(path[: m.start()]) in _PROGRAM_EXTENSIONS for m in re.finditer(r"\s", path))


def _has_stream(path: str) -> bool:
    """A colon anywhere but after a drive letter: an alternate data stream or a device."""
    return ":" in (path[2:] if _has_drive(path) else path)


def _two_separators(path: str) -> bool:
    return len(path) >= 2 and path[0] in "/\\" and path[1] in "/\\"


def _session_command(path: str) -> bool:
    return _last_part(path).casefold().removesuffix(".exe") in _SESSION_COMMANDS


def _is_program_name(text: str) -> bool:
    path = _clean_path(text)
    return bool(path) and (_extension(path) in _PROGRAM_EXTENSIONS or _extension(_fold_path(path)) in _PROGRAM_EXTENSIONS)


def _is_program_type(item_type: str) -> bool:
    folded = _fold(item_type).replace(" ", "")
    for harmless in _HARMLESS_TYPE_WORDS:
        folded = folded.replace(harmless, "")
    return bool(folded) and any(word in folded for word in _PROGRAM_TYPE_FOLDED)


def _program_item(element: ElementInfo) -> str | None:
    """What to call ``element`` in the question when opening it starts a program, else None.

    The name or value ends in a program extension, or the backend reports an item type that is
    a program, shortcut or script. When the type cannot be told nothing is asked: Explorer hides
    extensions by default, and asking for every document would teach the user to click "yes".
    A folder is never a program, whatever its name ("chart.js"); a text box counts only for a
    path in it (the address bar), not for a search term or a new name.
    """
    if _FOLDER_TYPE.search(_fold(element.item_type).replace(" ", "")):
        return None
    if element.role.casefold() in ("edit", "combobox"):
        value = element.value or ""
        return value if _SEPARATORS.search(value) and _is_program_name(value) else None
    for text in (element.name, element.value or ""):
        if text.strip() and _is_program_name(text):
            return text
    if _is_program_type(element.item_type):
        return element.name or element.value or element.item_type
    return None


def _is_file_view(window: WindowInfo | None) -> bool:
    """An Explorer window, the desktop, or another file manager."""
    if window is None:
        return True  # the desktop is not a listed window on every backend
    app = window.app.casefold()
    if app in _FILE_VIEW_APPS or any(fnmatch.fnmatchcase(app, pattern) for pattern in _FILE_VIEW_APP_PATTERNS):
        return True
    return bool(_classes(window) & _FILE_VIEW_CLASSES)


def _is_paste_item(element: ElementInfo | None) -> bool:
    """A "Paste" entry of a menu (貼り付け(P), Paste, ペースト) or a Paste button."""
    if element is None or element.role.casefold() not in _PASTE_ROLES:
        return False
    name = _ACCESS_KEY_IN_NAME.sub("", _fold(element.name)).replace("&", "")
    compact = "".join(name.split())
    return any(word in compact for word in _PASTE_WORDS) or re.search(r"(?<![a-z])paste(?![a-z])", name) is not None


def _access_key(element: ElementInfo) -> str:
    """The letter or digit that presses ``element``: its reported access key ("Alt+N"), else the
    "(N)" or "&N" in its name; "" if none."""
    reported = re.split(r"[\s+,]+", _fold(element.access_key).strip())[-1]
    if len(reported) == 1 and reported.isascii() and reported.isalnum():
        return reported
    name = _fold(element.name)
    for pattern in (_ACCESS_KEY_IN_NAME, _AMPERSAND_KEY):
        match = pattern.search(name)
        if match:
            return match.group(1)
    return ""


def _is_open_entry(element: ElementInfo) -> bool:
    """A menu entry that opens the item its menu belongs to: 開く(O), "Open", "&Open", "Open..."
    (``_OPEN_ENTRIES``), not 「プログラムから開く」 or "Open with…". Whatever its role: under the
    pointer the text inside an entry may stand for it (menus drawn with XAML)."""
    name = _ACCESS_KEY_IN_NAME.sub("", _fold(element.name)).replace("&", "")
    return "".join(name.split()).rstrip(".…") in _OPEN_ENTRIES


def _is_headline(name: str) -> bool:
    """A name with a 、 whose first part is no answer to a question: 「日銀、追加利上げを確定」 is a
    headline, 「はい、削除します」 is not."""
    folded = _fold(name)  # the half-width ､ becomes 、
    if "、" not in folded:
        return False
    head = "".join(folded.split("、", 1)[0].split())
    return head not in _ANSWER_WORDS


def _in_menu(element: ElementInfo | None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None) -> bool:
    """Whether keys now go to an open menu: the focus is on a menu entry, or the executor passes the
    menu's target (``paste_into``: it opened a menu and nothing else happened since) and the focus
    is not back in a text field."""
    if element is not None:
        role = element.role.casefold()
        if role in _MENU_ROLES:
            return True
        if role in _TEXT_ROLES or element.is_password:
            return False
    return paste_into is not None


def _is_menu_letter(combo: KeyCombo) -> bool:
    """A letter or digit, with Alt or Shift at most: in an open menu it chooses the entry whose
    access key it is."""
    key = combo.key
    return len(key) == 1 and key.isascii() and key.isalnum() and set(combo.modifiers) <= {"alt", "shift"}


def _chooses_entry(combo: KeyCombo) -> bool:
    """A key that chooses an entry of an open menu: Enter or Space (the highlighted entry) or a
    letter (the entry with that access key)."""
    if combo.key in ("enter", "space"):
        return not set(combo.modifiers) & {"alt", "win"}
    return _is_menu_letter(combo)


def _opens_menu(combo: KeyCombo) -> bool:
    """A key that may open a menu: Alt+Space (the window menu), Shift+F10 and the menu key (the
    context menu), Alt or F10 alone (the menu bar)."""
    mods = set(combo.modifiers)
    if combo.key == "menu":
        return True
    if combo.key == "space":
        return mods == {"alt"}
    if combo.key == "f10":
        return mods <= {"shift"}
    return combo.key == "alt" and not mods


def _is_x11(window: WindowInfo | None) -> bool:
    """A window the X11 backend reports: its class is "instance\\0class", its program has no ".exe"."""
    if window is None:
        return False
    app = window.app.casefold()
    return "\0" in window.class_name or (bool(app) and not app.endswith(".exe"))


def _message_app(window: WindowInfo | None) -> str | None:
    """"chat" or "mail" when ``window`` belongs to an app (or a browser page of a service) that sends
    what is in its message box at a key press, else None."""
    if window is None:
        return None
    program = window.app.casefold().removesuffix(".exe")
    if program in _CHAT_APPS:
        return "chat"
    if program in _MAIL_APPS:
        return "mail"
    if program not in _BROWSER_APPS:
        return None
    folded = _fold(window.title)
    if _CHAT_TITLES.search(folded) or _LINE_TITLE.search(unicodedata.normalize("NFKC", window.title)):
        return "chat"
    return "mail" if _MAIL_TITLES.search(folded) else None


def _is_message_box(element: ElementInfo | None) -> bool:
    """An editable text control that is not a search or address box (a password field never gets
    here: the password rules come first)."""
    if element is None or element.role.casefold() not in _TEXT_ROLES:
        return False
    name = _fold(element.name)
    compact = "".join(name.split())
    return not any(word in compact for word in _SEARCH_BOX_WORDS) and _SEARCH_BOX_NAME.search(name) is None


def is_paste_combo(combo: KeyCombo) -> bool:
    """Ctrl+V, Ctrl+Shift+V (terminals), Shift+Insert, and Ctrl+Shift+Insert (the terminals built
    on VTE and PuTTY). In an X11 terminal Shift+Insert pastes the selection, not the clipboard."""
    mods = set(combo.modifiers)
    if combo.key == "v":
        return mods in ({"ctrl"}, {"ctrl", "shift"})
    return combo.key == "insert" and mods in ({"shift"}, {"ctrl", "shift"})


_PASTE = KeyCombo(("ctrl",), "v")
_ENTER = KeyCombo((), "enter")


def _is_text_key(combo: KeyCombo) -> bool:
    """A key that types a character (Shift at most)."""
    return set(combo.modifiers) <= {"shift"} and (is_printable_key(combo.key) or combo.key == "space")


def _typed_character(combo: KeyCombo) -> str:
    """The character a key types into a text box; "" for other keys and for Shift with a digit
    or sign (the character depends on the keyboard layout)."""
    if not _is_text_key(combo):
        return ""
    if combo.key == "space":
        return " "
    if not combo.modifiers:
        return combo.key
    return combo.key.upper() if combo.key.isalpha() else ""


def _runs_line(combo: KeyCombo, *, commands: bool) -> bool:
    """Enter (any modifiers): runs the line or sends the form. Where typing runs commands also
    Ctrl+M and Ctrl+J (carriage return and line feed run the line like Enter) and Ctrl+O (bash:
    run the line and fetch the next one from the history)."""
    if combo.key == "enter":
        return True
    mods = set(combo.modifiers)
    return commands and combo.key in ("m", "j", "o") and "ctrl" in mods and "win" not in mods


def _special_key(combo: KeyCombo) -> Verdict | None:
    """The keys that are refused everywhere."""
    mods = set(combo.modifiers)
    if combo.key == "l" and mods == {"win"}:
        return Verdict("block", S.BLOCK_LOCK, for_model=_FOR_MODEL_LOCK)
    if combo.key == "delete" and {"ctrl", "alt"} <= mods:
        return Verdict("block", S.BLOCK_SAS, for_model=_FOR_MODEL_SAS)
    return None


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


def _is_integrated_terminal(window: WindowInfo | None, element: ElementInfo | None) -> bool:
    return (
        window is not None and element is not None and window.app.casefold() in _CODE_APPS
        and _INTEGRATED_TERMINAL.match(_fold(element.name)) is not None
    )


def is_command_box(window: WindowInfo | None, element: ElementInfo | None = None) -> bool:
    """Whether what is typed into ``element`` (the focused control of ``window``) runs as a
    command although the window is not a terminal: anything typed into the Start menu (its
    search runs programs and commands), the address bar of an Explorer window or a file dialog,
    and the integrated terminal of Visual Studio Code and the editors built on it."""
    if window is None:
        return False
    if window.app.casefold() in _SEARCH_APPS:
        return True
    if element is None:
        return False
    if element.role.casefold() in ("edit", "combobox") and (
        window.app.casefold() == "explorer.exe" or _classes(window) & _ADDRESS_BAR_WINDOWS
    ):
        if _ADDRESS_BAR.match(_fold(element.name)):
            return True
    return _is_integrated_terminal(window, element)


def takes_commands(window: WindowInfo | None, element: ElementInfo | None = None) -> bool:
    """A terminal window, or a command box (``is_command_box``) with the focus."""
    return is_terminal(window) or is_command_box(window, element)


def is_access_key_press(combo: KeyCombo, element: ElementInfo | None = None) -> bool:
    """Whether this key can press a control through its access key (the underlined letter of
    「保存しない(N)」): a letter or digit with Alt, or on its own (Shift at most) while the focus
    is not in a text field. For these the executor passes ``backend.access_key_controls()`` to
    ``check_key``."""
    key = combo.key
    if len(key) != 1 or not key.isascii() or not key.isalnum():
        return False
    mods = set(combo.modifiers)
    if not mods <= {"alt", "shift"}:
        return False
    return "alt" in mods or element is None or element.role.casefold() not in _TEXT_ROLES


def is_double_click(previous: tuple[float, int, int] | None, now: float, x: int, y: int, limits: tuple[float, int, int]) -> bool:
    """Whether a left press at (``x``, ``y``) at time ``now`` (seconds) makes a double click with
    the previous left press ``previous`` = (time, x, y): it comes within the double-click time
    and inside the double-click rectangle centred on the previous press. ``limits`` is
    ``DesktopBackend.double_click_limits()``. The executor then calls ``check_click`` with
    ``clicks=2``."""
    if previous is None:
        return False
    then, px, py = previous
    seconds, width, height = limits
    return 0 <= now - then <= seconds and abs(x - px) * 2 <= width and abs(y - py) * 2 <= height


def risky_word_in(name: str) -> str | None:
    """The risky word found in a control name, or None.

    A risky word inside a harmless phrase ("送信済み", "Deleted Items", "password") does not
    count, but every other occurrence does, so a harmless phrase can never switch the test off
    for the rest of the name.
    """
    return _first_word(name, _RISKY_PATTERNS)


# ------------------------------------------------------------- input rendering
#: What the questions use for keys (【Ctrl+U】) and for Enter (⏎), and marks that look like them:
#: typed or pasted text shows them as U+FFFD, so that text can never pass for a key.
_NOTATION_MARKS = frozenset("【】〖〗⏎↵↲↩⮐⮑⤶⤷⤦")


def _imitates_notation(ch: str) -> bool:
    return ch in _NOTATION_MARKS or any(c in _NOTATION_MARKS for c in unicodedata.normalize("NFKC", ch))


def _spaces(count: int) -> str:
    return "" if count == 0 else "【Space】" if count == 1 else f"【Space×{count}】"


def _show_edge_spaces(text: str) -> str:
    """``text`` (the lines of a question) with the spaces at the start and the end of each line
    shown as 【Space】: there they could not be seen (a lone Space that pages through ``more``)."""
    lines = []
    for line in text.split("\n"):
        end = "⏎" if line.endswith("⏎") else ""
        body = line[: len(line) - len(end)]
        core = body.strip(" ")
        if core != body:
            lead = len(body) - len(body.lstrip(" "))
            trail = len(body) - len(body.rstrip(" ")) if core else 0
            body = _spaces(lead) + core + _spaces(trail)
        lines.append(body + end)
    return "\n".join(lines)


@dataclass
class _Input:
    """What a run of keyboard input does, for one question."""

    text: str = ""  # as shown: typed and pasted text, ⏎ where a line runs, other keys in 【 】
    entered: int = 0  # characters that go in (typed, pasted)
    runs: bool = False  # a key or a typed line break that runs the line or sends the form
    pasted: bool = False
    pasted_breaks: bool = False  # pasted text holds a line break (a terminal runs it at once)
    keys: bool = False  # other keys, shown in 【 】
    clipboard_unknown: bool = False
    masked: bool = False  # characters typed into a password field, shown as ●
    marks: bool = False  # typed or pasted marks that look like the key notation, shown as U+FFFD
    selection: bool = False  # Shift+Insert in an X11 terminal: the selection goes in
    menu_paste: bool = False  # a key that may choose 「貼り付け」 in an open menu

    @property
    def asks(self) -> bool:
        return bool(self.entered or self.runs or self.pasted or self.menu_paste)


def _render_input(
    steps: Sequence[str | KeyCombo], *, password: bool, commands: bool, clipboard: str | None,
    selection_paste: bool = False, in_menu: bool = False,
) -> _Input:
    """What ``steps`` put in, as one question shows it. ``selection_paste``: Shift+Insert pastes the
    selection (X11 terminals), which is not known. ``in_menu``: a menu is open at the start; a key
    that may choose one of its entries there or after a key that may open one sets ``menu_paste``
    (the menu is taken to stay open: a run that closes it is rare and costs one line too many)."""
    out = _Input()
    pieces: list[str] = []
    pending: list = [None, 0]  # a key in 【 】 and how often it came in a row
    menu = in_menu

    def flush() -> None:
        label, count = pending
        if label is not None:
            pieces.append(f"【{label}】" if count == 1 else f"【{label}×{count}】")
        pending[0], pending[1] = None, 0

    def put(text: str) -> None:
        flush()
        pieces.append(text)

    def put_key(label: str) -> None:
        out.keys = True
        if pending[0] == label:
            pending[1] += 1
        else:
            flush()
            pending[0], pending[1] = label, 1

    def put_text(text: str, *, typed: bool) -> None:
        for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
            if ch == "\n":
                put("⏎\n")
                if typed:
                    out.runs = True
                else:
                    out.pasted_breaks = True
            elif ch == "\t":
                put_key("Tab")
            else:
                out.entered += 1
                if _hidden(ch):
                    put("\ufffd")
                elif typed and password:
                    out.masked = True
                    put("●")
                elif _imitates_notation(ch):
                    out.marks = True
                    put("\ufffd")
                else:
                    put(ch)

    for step in steps:
        if isinstance(step, str):
            out.menu_paste = out.menu_paste or (menu and bool(step))
            put_text(step, typed=True)
            continue
        combo = step
        out.menu_paste = out.menu_paste or (menu and _chooses_entry(combo))
        menu = menu or _opens_menu(combo)
        if selection_paste and combo.key == "insert" and set(combo.modifiers) == {"shift"}:
            out.pasted = out.selection = True
            put(S.SELECTION_PLACEHOLDER)
        elif is_paste_combo(combo):
            out.pasted = True
            if clipboard is None:
                out.clipboard_unknown = True
                put(S.CLIPBOARD_PLACEHOLDER)
            else:
                put_text(clipboard, typed=False)
        elif _runs_line(combo, commands=commands):
            out.runs = True
            if combo.key == "enter" and not combo.modifiers:
                put("⏎\n")
            else:
                out.keys = True
                put(f"【{combo.display()}】⏎\n")
        elif _is_text_key(combo):
            out.entered += 1
            if password:
                out.masked = True
                put("●")
            elif combo.key == "space":
                put(" ")
            elif not combo.modifiers:
                put(combo.key)
            elif combo.key.isalpha():
                put(combo.key.upper())
            else:
                put_key(combo.display())  # Shift with a digit or sign: the character depends on the layout
        else:
            put_key(combo.display())
    flush()
    text = "".join(pieces).rstrip("\n")
    out.text = _show_edge_spaces(text)
    out.keys = out.keys or out.text != text
    return out


class Policy:
    """Decides allow / confirm / block for concrete operations."""

    def __init__(self, blocked_windows: list[str] | None = None):
        terms = [b for b in (blocked_windows or []) if b.strip()]
        own = [b for b in terms if _fold(b) not in _BUILTIN_BLOCKED]
        self._any_blocked = bool(terms)
        self._blocked = [b.lower() for b in own]
        self._blocked_folded = [f for f in (_fold(b) for b in own) if f]
        builtin = sorted({_fold(b) for b in terms} & _BUILTIN_BLOCKED)
        self._blocked_words = [re.compile(r"(?<![0-9a-z])" + re.escape(entry)) for entry in builtin]

    # -- windows --------------------------------------------------------------
    def matches_blocked(self, text: str) -> bool:
        """Whether ``text`` (a title, an app name, a target) contains a block-list entry;
        case and full-width/half-width forms do not matter. An entry Hayate ships with
        (``DEFAULT_BLOCKED_WINDOWS``) must start a word ("Keeper" is not found in
        "bookkeeper"); an entry the user added is found anywhere."""
        if not text or not self._any_blocked:
            return False
        low, folded = text.lower(), _fold(text)
        return (
            any(b in low for b in self._blocked)
            or any(b in folded for b in self._blocked_folded)
            or any(pattern.search(folded) for pattern in self._blocked_words)
        )

    def is_blocked_window(self, window: WindowInfo | None) -> bool:
        if window is None or not self._any_blocked:
            return False
        return self.matches_blocked(window.title) or self.matches_blocked(window.app)

    def check_window(self, window: WindowInfo | None) -> Verdict:
        if self.is_blocked_window(window):
            assert window is not None
            return Verdict("block", S.BLOCK_WINDOW.format(window=_window_name(window)), for_model=FOR_MODEL_PROTECTED)
        return ALLOW

    # -- keyboard -------------------------------------------------------------
    def check_key(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None = None, *,
        clipboard: str | None = None, controls: Sequence[ElementInfo] = (),
        paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
    ) -> Verdict:
        """A key press in ``window`` (the window that gets the keys), with ``element`` the
        control that has the focus there (None if unknown), ``clipboard`` its text if known
        (shown when the key pastes), ``controls`` what an access key can press there
        (``backend.access_key_controls()``, passed when ``is_access_key_press``) and
        ``paste_into`` the target of the menu now being used (see ``check_click``).

        While a menu is open (the focus is on a menu entry, or ``paste_into`` is passed and the
        focus is not in a text field), Enter, Space and a letter choose one of its entries: they
        get the test of a click on that entry, before the terminal rules, so that 「貼り付け」 chosen
        with keys gets the question of Ctrl+V and 「開く」 on a program the question of a double
        click. When the entry cannot be told (no ``controls``, or no access key reported for a
        Paste or Open entry) it is asked about as if it were that entry. Keys that open or walk a
        menu need no question by themselves.

        In a terminal, a command box or a password field this is ``check_keyboard`` for the one
        key; the executor asks once for a whole run of keys with ``check_keyboard`` instead.
        In the message box of a chat or mail app the keys that send the message ask
        「メッセージを送信します」 with what is in the box."""
        return self._check_key(combo, window, element, clipboard=clipboard, controls=controls, paste_into=paste_into)

    def _check_key(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None, *, clipboard: str | None,
        controls: Sequence[ElementInfo] = (), paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
        typed: str = "",
    ) -> Verdict:
        """``check_key``; ``typed``: what ``check_keyboard`` typed into ``element`` before this key."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        special = _special_key(combo)
        if special is not None:
            return special
        mods = set(combo.modifiers)
        if combo.key == "delete" and "shift" in mods and "ctrl" not in mods:
            return Verdict("confirm", S.CONFIRM_PERMANENT_DELETE, S.CONFIRM_PERMANENT_DELETE_DETAIL)
        if _in_menu(element, paste_into):
            verdict = self._menu_key_verdict(combo, window, element, controls, clipboard=clipboard, paste_into=paste_into)
            if verdict is not None:
                return verdict
        if (element is not None and element.is_password) or takes_commands(window, element):
            verdict = self._input_verdict([combo], window, element, clipboard)
            if not verdict.allowed:
                return verdict
        else:
            send = self._send_verdict(combo, window, element, typed)
            if send is not None:
                return send
            if combo.key in ("enter", "space"):
                return self.check_activate(element, window, key=combo.key, clipboard=clipboard, paste_into=paste_into)
        if controls and is_access_key_press(combo, element):
            return self._access_key_verdict(combo, window, controls, clipboard=clipboard, paste_into=paste_into)
        return ALLOW

    def check_keyboard(
        self, steps: Sequence[str | KeyCombo], window: WindowInfo | None, element: ElementInfo | None = None, *,
        clipboard: str | None = None,
    ) -> Verdict:
        """One question for a run of keyboard input into one window: ``steps`` are typed texts
        (str) and key presses (KeyCombo, repeats written out), in order; ``element`` is the
        focused control at the start, ``clipboard`` the clipboard text if known (None when
        unknown or protected).

        Meant for a terminal, a command box or a password field (S4: one question per batch and
        window). The question shows everything the run puts in, in full: typed and pasted text,
        ⏎ where a line runs (Enter, Ctrl+M, Ctrl+J, Ctrl+O, a typed line break), other keys in
        【 】 (【Ctrl+U】, 【↑×2】), spaces at the start or end of a line as 【Space】; typed or
        pasted marks that look like this notation (【, ⏎ ...) are shown as U+FFFD, so typed text
        can never pass for a key; in a password field typed characters are shown as ●. In an X11
        terminal Shift+Insert pastes the selection, shown as ［選択中の文字列］. When the run opens a
        menu (Alt+Space, Shift+F10, the menu key, Alt, F10) or starts in one, a later key may
        choose 「貼り付け」 there: the question then also shows what that would paste. A run of
        navigation keys alone is allowed. More than ``PREVIEW_LIMIT`` characters are refused
        (``FOR_MODEL_INPUT_TOO_LONG``) instead of being cut. Win+L and Ctrl+Alt+Delete are
        refused anywhere in the run. Elsewhere the first non-allow verdict of ``check_type`` and
        ``check_key`` for the steps is returned, a typed line break counting as Enter on
        ``element`` (there the focus moves, so the executor checks each action as it comes).
        """
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        for step in steps:
            special = _special_key(step) if isinstance(step, KeyCombo) else None
            if special is not None:
                return special
        if (element is not None and element.is_password) or takes_commands(window, element):
            return self._input_verdict(steps, window, element, clipboard)
        typed = ""  # what the steps typed so far (a message box sends it with what was in it)
        for step in steps:
            if isinstance(step, str):
                verdict = self._check_type(step, window, element, before=typed)
                typed += step
                if verdict.allowed and ("\n" in step or "\r" in step):
                    verdict = self._check_key(_ENTER, window, element, clipboard=clipboard)
            else:
                verdict = self._check_key(step, window, element, clipboard=clipboard, typed=typed)
                typed += _typed_character(step)
            if not verdict.allowed:
                return verdict
        return ALLOW

    def check_activate(
        self, element: ElementInfo | None, window: WindowInfo | None, *, key: str = "enter",
        clipboard: str | None = None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
    ) -> Verdict:
        """Enter or Space on the focused control: the same test as a click on it. Enter on a
        program item in Explorer or on the desktop starts it, like a double click. ``paste_into``:
        the target of the menu the control belongs to (see ``check_click``)."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if element is None:
            return ALLOW
        return self._press_verdict(element, window, enter=key == "enter", clipboard=clipboard, paste_into=paste_into)

    def check_type(self, text: str, window: WindowInfo | None, element: ElementInfo | None = None) -> Verdict:
        """Typing ``text`` (a final line break is Enter). In a terminal, a command box or a
        password field it is asked about with everything shown (``check_keyboard``). In the
        message box of a chat app a line break sends the message (「メッセージを送信します」)."""
        return self._check_type(text, window, element)

    def _check_type(self, text: str, window: WindowInfo | None, element: ElementInfo | None, *, before: str = "") -> Verdict:
        """``check_type``; ``before``: what ``check_keyboard`` typed into ``element`` before ``text``."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if (element is not None and element.is_password) or takes_commands(window, element):
            return self._input_verdict([text], window, element, None)
        if ("\n" in text or "\r" in text) and _message_app(window) == "chat" and _is_message_box(element):
            sent = (before + text).replace("\r\n", "\n").replace("\r", "\n")
            return self._message_verdict(window, element, sent[: sent.rindex("\n")].rstrip("\n"))  # up to the last line break
        return ALLOW

    # -- pointer --------------------------------------------------------------
    def check_click(
        self, element: ElementInfo | None, window: WindowInfo | None, *, button: str = "left", clicks: int = 1,
        clipboard: str | None = None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
    ) -> Verdict:
        """A press of ``button`` (``clicks`` times) on ``element`` in ``window``, the window under
        the pointer (not necessarily the focused one). A middle click counts as a left click; a
        right or middle click in a terminal pastes (``clipboard`` is shown if known).

        ``paste_into``: the target of the menu now being used, (window, control): the control that
        was right-clicked, or that had the keyboard focus when the menu was opened with Shift+F10,
        the menu key or Alt+Space, and its window. It serves two rules. Choosing "Paste" in the
        menu pastes there, so that is asked about like Ctrl+V when it is a terminal, a command box
        or a password field. Choosing 「開く」 / "Open" in the menu of a program item in a file view
        starts the program, so that is asked about like a double click on it. Without it, the
        window under the pointer is assumed for Paste, and Open asks nothing."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if button in ("right", "middle") and (is_terminal(window) or _is_integrated_terminal(window, element)):
            return self._click_paste_verdict(window, button, clipboard)
        if button == "right":
            return ALLOW  # a context menu; what is chosen in it is checked when it is pressed
        return self._press_verdict(element, window, clicks=clicks, clipboard=clipboard, paste_into=paste_into)

    # -- shell ----------------------------------------------------------------
    def check_open(
        self, target: str, *, is_dir: Callable[[str], bool] | None = None, exists: Callable[[str], bool] | None = None,
    ) -> Verdict:
        """The `open` action: an application name, a file or folder, a URL or another URI.

        A path (a drive or a separator) is first resolved the way Windows resolves it before it
        opens it (GetFullPathNameW: "/" is "\\", "." and ".." are resolved, trailing dots and
        spaces of the last name and a separator after a file name are dropped, so
        'C:\\x\\setup\\.' is C:\\x\\setup), then looked at with ``is_dir`` and ``exists``. Those
        answer for a path as the backend will open it; by default the local file system is asked
        (``~`` expanded), for at most a couple of seconds. They are needed because Windows
        completes a path with .exe, .bat, .lnk and the like when nothing of that name exists, and
        runs what it finds. One rule set for every path: no answer in time → asked; a program of
        the same name next to it (the path or the part before a space, completed) → asked,
        naming that program, whether or not a folder exists; an existing folder → allowed; an
        existing file → by its extension (a program asks, a document is allowed, anything else
        asks); nothing there at all → allowed (nothing can run, and the backend refuses it). A
        document is allowed without a look at the disk. On other systems a path is also looked at
        as that system reads it ("/" the only separator)."""
        t = target.strip()
        if not t:
            return Verdict("block", S.BLOCK_OPEN_EMPTY, for_model=_FOR_MODEL_EMPTY)
        if _bad_characters(t):
            return Verdict("block", S.BLOCK_OPEN_CHARACTERS, for_model=_FOR_MODEL_CHARACTERS)
        if self.matches_blocked(t):
            return Verdict("block", S.BLOCK_WINDOW.format(window=_flat(t)), for_model=FOR_MODEL_PROTECTED)
        unquoted = _unquote(t)
        path = _TRAILING.sub("", unquoted)
        if not path:
            return Verdict("block", S.BLOCK_OPEN_EMPTY, for_model=_FOR_MODEL_EMPTY)
        return self._open_verdict(path, unquoted, t, is_dir or _local_is_dir, exists or _local_exists)

    # -- clipboard ------------------------------------------------------------
    def check_read_clipboard(self, text: str | None, *, private: bool = False, from_agent: bool = False) -> Verdict:
        """Handing clipboard text to the model. ``private``: the backend says the content is
        protected (``clipboard_is_private``); ``from_agent``: the text is known to be what the
        agent itself wrote or copied during this request (see the wiring note: a copy key
        counts only when the clipboard really changed after it)."""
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
        if role in _LINK_ROLES and len(flat) >= _HEADLINE and _is_headline(element.name):
            return ALLOW  # a headline (「日銀、追加利上げを確定」) is content too
        if risky_word_in(element.name) is None:
            return ALLOW
        return Verdict("confirm", S.CONFIRM_RISKY_CLICK.format(name=_flat(flat, middle=True)), S.CONFIRM_RISKY_CLICK_DETAIL)

    def _press_verdict(
        self, element: ElementInfo | None, window: WindowInfo | None, *, clicks: int = 1, enter: bool = False,
        clipboard: str | None = None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
    ) -> Verdict:
        """Pressing ``element`` in ``window`` (a click, Enter or Space, an access key).
        ``paste_into``: the target of the menu ``element`` belongs to (see ``check_click``), for
        its Paste and Open entries."""
        if element is None:
            return ALLOW
        if _is_paste_item(element):
            target_window, target = paste_into if paste_into is not None else (window, None)
            blocked = self.check_window(target_window)
            if not blocked.allowed:
                return blocked
            if (target is not None and target.is_password) or takes_commands(target_window, target):
                return self._input_verdict([_PASTE], target_window, target, clipboard)
        if paste_into is not None and paste_into[1] is not None and _is_open_entry(element):
            target_window, target = paste_into
            item = _program_item(target) if _is_file_view(target_window) else None
            if item is not None:  # 開く in the menu of a program starts it, like a double click
                blocked = self.check_window(target_window)
                return blocked if not blocked.allowed else self._program_verdict(target, item)
        if (clicks >= 2 or enter) and _is_file_view(window):
            item = _program_item(element)
            if item is not None:
                return self._program_verdict(element, item)
        return self._control_verdict(element)

    def _menu_key_verdict(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None, controls: Sequence[ElementInfo], *,
        clipboard: str | None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None,
    ) -> Verdict | None:
        """A key while a menu is open: Enter, Space and a letter choose an entry (the test of a
        click on it, ``paste_into or (window, None)`` being the menu's target); None for the
        keys that choose nothing (and for an entry that cannot be told and would do nothing
        special): the ordinary rules decide those."""
        target = paste_into or (window, None)
        if combo.key in ("enter", "space") and _chooses_entry(combo):
            if element is not None and element.role.casefold() == "menuitem":
                return self.check_activate(element, window, key=combo.key, clipboard=clipboard, paste_into=target)
            return self._unknown_entry_verdict(target, clipboard)
        if not _is_menu_letter(combo):
            return None
        entries = [c for c in controls if c.enabled and c.role.casefold() == "menuitem"]
        if not entries:
            return self._unknown_entry_verdict(target, clipboard)
        letter = combo.key.casefold()
        chosen = [entry for entry in entries if _access_key(entry) == letter]
        for entry in chosen:
            verdict = self._press_verdict(entry, window, clipboard=clipboard, paste_into=target)
            if not verdict.allowed:
                return verdict
        if not chosen and any(not _access_key(e) and (_is_paste_item(e) or _is_open_entry(e)) for e in entries):
            return self._unknown_entry_verdict(target, clipboard) or ALLOW  # that entry may be the one
        return ALLOW

    def _unknown_entry_verdict(
        self, target: tuple[WindowInfo | None, ElementInfo | None], clipboard: str | None,
    ) -> Verdict | None:
        """A key that chooses an entry of an open menu without knowing which: asked about as
        「貼り付け」 when the menu's target takes commands or is a password field, as 「開く」 when it
        is a program in a file view; else None."""
        target_window, item = target
        blocked = self.check_window(target_window)
        if not blocked.allowed:
            return blocked
        if (item is not None and item.is_password) or takes_commands(target_window, item):
            paste = self._input_verdict([_PASTE], target_window, item, clipboard)
            return replace(paste, detail=paste.detail + "\n" + S.MENU_KEY_PASTE_NOTE) if paste.kind == "confirm" else paste
        program = _program_item(item) if item is not None and _is_file_view(target_window) else None
        if program is not None:
            opening = self._program_verdict(item, program)
            return replace(opening, detail=opening.detail + "\n" + S.MENU_KEY_OPEN_NOTE)
        return None

    def _send_verdict(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None, typed: str,
    ) -> Verdict | None:
        """A key that sends the message in the message box of a chat app (Enter, Ctrl+Enter) or a
        mail app (Ctrl+Enter, Alt+S, also with Shift: an access key ignores it); None for other
        keys and boxes."""
        app = _message_app(window)
        if app is None or not _is_message_box(element):
            return None
        mods = set(combo.modifiers)
        if combo.key == "enter":
            sends = mods <= {"ctrl"} if app == "chat" else mods == {"ctrl"}
        else:
            sends = app == "mail" and combo.key == "s" and mods in ({"alt"}, {"alt", "shift"})
        return self._message_verdict(window, element, typed) if sends else None

    def _message_verdict(self, window: WindowInfo | None, element: ElementInfo | None, typed: str) -> Verdict:
        """「メッセージを送信します」 with what is sent: the box's text (if it could be read) and
        ``typed``, what is typed into it before it is sent."""
        name = _window_name(window)
        value = element.value if element is not None else None
        known = value if value is not None and value.strip() else ""
        if not known and not typed:
            return Verdict("confirm", S.CONFIRM_SEND_MESSAGE, S.CONFIRM_SEND_MESSAGE_UNREAD.format(window=name))
        detail = S.CONFIRM_SEND_MESSAGE_DETAIL.format(window=name, text=_preview(known + typed))
        if value is None:  # something was typed (else the question above), the box could not be read
            detail += "\n" + S.SEND_MESSAGE_MORE_NOTE
        return Verdict("confirm", S.CONFIRM_SEND_MESSAGE, detail)

    def _access_key_verdict(
        self, combo: KeyCombo, window: WindowInfo | None, controls: Sequence[ElementInfo], *,
        clipboard: str | None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None,
    ) -> Verdict:
        """A letter or Alt+letter presses the control whose access key it is: the same test as
        a click on that control."""
        letter = combo.key.casefold()
        for control in controls:
            if control.enabled and _access_key(control) == letter:
                verdict = self._press_verdict(control, window, clipboard=clipboard, paste_into=paste_into)
                if not verdict.allowed:
                    return verdict
        return ALLOW

    def _program_verdict(self, element: ElementInfo, item: str) -> Verdict:
        shown = _flat(item, 120, middle=True)
        if element.item_type.strip():
            shown = S.ITEM_WITH_TYPE.format(name=shown, type=_flat(element.item_type, 40))
        return Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=shown))

    def _input_verdict(
        self, steps: Sequence[str | KeyCombo], window: WindowInfo | None, element: ElementInfo | None, clipboard: str | None,
    ) -> Verdict:
        """The question for input into a terminal, a command box or a password field."""
        password = element is not None and element.is_password
        commands = not password
        selection = _is_x11(window) and (is_terminal(window) or _is_integrated_terminal(window, element))
        in_menu = element is not None and element.role.casefold() in _MENU_ROLES
        run = _render_input(
            steps, password=password, commands=commands, clipboard=clipboard, selection_paste=selection, in_menu=in_menu
        )
        if not run.asks:
            return ALLOW  # navigation keys only
        lines: list[str] = []
        entered = run.entered
        if run.runs and commands and not is_terminal(window) and element is not None and (element.value or "").strip():
            value = _visible(" ".join((element.value or "").split()))
            entered += len(value)
            lines.append(S.INPUT_BOX_CONTENT.format(value=value))  # Enter runs what is in the box
        if run.menu_paste:  # a key may choose 「貼り付け」 in an open menu: show what it would paste
            menu = _render_input([_PASTE], password=password, commands=commands, clipboard=clipboard)
            lines.append(S.MENU_RUN_PASTE.format(text=menu.text))
            entered += menu.entered
            run.pasted = True
            run.pasted_breaks = run.pasted_breaks or menu.pasted_breaks
            run.keys = run.keys or menu.keys
            run.marks = run.marks or menu.marks
            run.clipboard_unknown = run.clipboard_unknown or menu.clipboard_unknown
        if entered > PREVIEW_LIMIT:
            return Verdict(
                "block", S.BLOCK_INPUT_TOO_LONG.format(limit=PREVIEW_LIMIT, n=entered), for_model=FOR_MODEL_INPUT_TOO_LONG
            )
        name = _window_name(window)
        if password:
            title = S.CONFIRM_PASSWORD_ENTER if run.runs else S.CONFIRM_PASSWORD_PASTE if run.pasted else S.CONFIRM_PASSWORD_FIELD
            detail = S.CONFIRM_PASSWORD_INPUT_DETAIL.format(window=name, text=run.text)
        else:
            paste_title = S.CONFIRM_TERMINAL_PASTE if is_terminal(window) else S.CONFIRM_COMMAND_BOX_PASTE
            title = S.CONFIRM_TERMINAL_ENTER if run.runs else paste_title if run.pasted else S.CONFIRM_TERMINAL
            detail = S.CONFIRM_INPUT_DETAIL.format(window=name, text=run.text)
        if run.runs:
            lines.append(S.INPUT_SUBMIT_NOTE if password else S.INPUT_RUNS_NOTE)
        if run.pasted_breaks and commands:
            lines.append(S.CONFIRM_PASTE_RUNS_NOTE)
        if run.keys:
            lines.append(S.INPUT_KEYS_NOTE)
        if run.marks:
            lines.append(S.INPUT_MARKS_NOTE)
        if run.clipboard_unknown:
            lines.append(S.INPUT_CLIPBOARD_NOTE)
        if run.selection:
            lines.append(S.INPUT_SELECTION_NOTE)
        if run.masked:
            lines.append(S.INPUT_MASK_NOTE)
        if password:
            lines.append(S.INPUT_UNSURE_NOTE)
        return Verdict("confirm", title, "\n".join([detail, *lines]), batch_may_cover=False)

    def _click_paste_verdict(self, window: WindowInfo | None, button: str, clipboard: str | None) -> Verdict:
        """A right or middle click in a terminal: it pastes (a right click the clipboard, a
        middle click on X11 the selection, which is not known)."""
        detail = S.CONFIRM_TERMINAL_CLICK_DETAIL.format(
            window=_window_name(window), button=S.STEP_TITLES["right_click" if button == "right" else "middle_click"]
        )
        if button == "right" and clipboard is not None:
            run = _render_input([_PASTE], password=False, commands=True, clipboard=clipboard)
            if run.entered > PREVIEW_LIMIT:
                return Verdict(
                    "block", S.BLOCK_INPUT_TOO_LONG.format(limit=PREVIEW_LIMIT, n=run.entered), for_model=FOR_MODEL_INPUT_TOO_LONG
                )
            detail += "\n" + S.CONFIRM_CLIPBOARD_TEXT.format(text=run.text)
            if run.pasted_breaks:
                detail += "\n" + S.CONFIRM_PASTE_RUNS_NOTE
            if run.keys:
                detail += "\n" + S.INPUT_KEYS_NOTE
            if run.marks:
                detail += "\n" + S.INPUT_MARKS_NOTE
        return Verdict("confirm", S.CONFIRM_TERMINAL_PASTE, detail, batch_may_cover=False)

    def _open_verdict(
        self, path: str, unquoted: str, shown: str, is_dir: Callable[[str], bool], exists: Callable[[str], bool], *,
        literal: str | None = None,
    ) -> Verdict:
        r"""``path``: the target without quotes and trailing dots and spaces; ``unquoted``: without
        quotes only (what is resolved: "setup\ ." is not "setup"); ``shown``: the target as given,
        for the question (it holds no control characters: ``check_open`` refuses those), shown as
        it is, spaces included; ``literal``: the path of a target written "\\?\C:\...", which
        Windows takes as it is: it is looked at as well as the resolved path."""
        target = _cut(_visible(shown), PREVIEW_LIMIT, middle=True)
        program = Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=target))
        network = Verdict("confirm", S.CONFIRM_OPEN_NETWORK, S.CONFIRM_OPEN_NETWORK_DETAIL.format(target=target))
        some_file = Verdict("confirm", S.CONFIRM_OPEN_FILE, S.CONFIRM_OPEN_FILE_DETAIL.format(target=target))
        folded = _fold_path(path)
        drive = _has_drive(path)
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
                if _has_drive(inner):  # \\?\C:\... is a local path written the long way, taken as it is
                    inner_unquoted = unquoted[4:]
                    return self._open_verdict(
                        inner, inner_unquoted, shown, is_dir, exists, literal=_without_trailing_separators(inner_unquoted)
                    )
                return network if inner[:4].casefold() in ("unc\\", "unc/") else some_file
            if rest[:2] in (".\\", "./"):
                return some_file  # the device namespace
            return network  # \\server\share, //server/share
        if _two_separators(folded):
            return network
        program_like = (
            raw_ext in _PROGRAM_EXTENSIONS or folded_ext in _PROGRAM_EXTENSIONS
            or _program_before_space(path) or _program_before_space(folded)
        )
        if _has_stream(path) or _has_stream(folded):
            # "a.exe::$DATA" is a.exe itself: the extension before the stream name counts too
            named = {_extension(p.split(":", 1)[0]) for p in (_last_part(path), _last_part(folded))}
            return program if program_like or named & _PROGRAM_EXTENSIONS else some_file
        if not drive and not _SEPARATORS.search(path):  # a name, not a path ("~" alone too)
            if program_like:
                return program
            return ALLOW if document or (not raw_ext and not folded_ext) else some_file  # "notepad": an application
        forms = _open_paths(unquoted)
        if literal is not None and literal not in forms:
            forms.insert(0, literal)
        for form in forms:
            verdict = self._path_verdict(form, shown, target, is_dir, exists)
            if not verdict.allowed:
                return verdict
        return ALLOW

    def _path_verdict(
        self, path: str, shown: str, target: str, is_dir: Callable[[str], bool], exists: Callable[[str], bool],
    ) -> Verdict:
        """A path as it is resolved (``_open_paths``), looked at on the disk: the rule set of
        ``check_open``. ``target``: the target as the question shows it."""
        folded = _fold_path(path)
        if _session_command(path) or _session_command(folded):  # "shutdown.exe\x\.." is shutdown.exe
            return Verdict("block", S.BLOCK_SESSION_COMMAND.format(target=_flat(shown)), for_model=_FOR_MODEL_SESSION)
        raw_ext, folded_ext = _extension(path), _extension(folded)
        program_like = (
            raw_ext in _PROGRAM_EXTENSIONS or folded_ext in _PROGRAM_EXTENSIONS
            or _program_before_space(path) or _program_before_space(folded)
        )
        if not program_like and raw_ext in _DOCUMENT_EXTENSIONS and folded_ext in _DOCUMENT_EXTENSIONS:
            return ALLOW  # a document is opened by its program, never run: no look at the disk
        program = Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=target))
        some_file = Verdict("confirm", S.CONFIRM_OPEN_FILE, S.CONFIRM_OPEN_FILE_DETAIL.format(target=target))
        found = _probe(path, is_dir, exists, complete=not raw_ext and not folded_ext)
        if found is None:
            return program if program_like else some_file  # the disk did not answer in time
        kind, completed = found
        if completed is not None:  # Windows completes the name with .exe, .lnk ... and runs that
            detail = S.CONFIRM_OPEN_SAME_NAME_DETAIL.format(target=target, program=_cut(_visible(completed), PREVIEW_LIMIT, middle=True))
            return Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, detail)
        if kind != "file":
            return ALLOW  # an existing folder, whatever its name ("chart.js"), or nothing at all (nothing can run)
        return program if program_like else some_file


# ------------------------------------------------------------------ paths as Windows resolves them
def _win32_path(path: str) -> str:
    r"""``path`` resolved by the rules of GetFullPathNameW, without the current folder: "/" is "\",
    a run of separators is one, "." is dropped and ".." drops the name before it, a folder name
    loses one dot at its end ("C:\x.\setup" is "C:\x\setup"), and unless the path then ends in a
    separator the dots and spaces at its end are dropped ("C:\x\setup\ ." is "C:\x\setup\",
    "C:\x\setup\." is "C:\x\setup"). A relative path stays relative and keeps the ".." that climbs
    out of the current folder."""
    p = path.replace("/", "\\")
    if _has_drive(p):
        root = p[:3] if p[2:3] == "\\" else p[:2]
    else:
        root = "\\" if p.startswith("\\") else ""
    parts = p[len(root):].split("\\")
    names: list[str] = []
    for index, name in enumerate(parts):
        if name in ("", "."):
            continue
        if name == "..":
            if names and names[-1] != "..":
                names.pop()
            elif root == "" or root.endswith(":"):  # relative: it climbs out of the current folder
                names.append(name)
            continue
        if index < len(parts) - 1 and name.endswith("."):
            name = name[:-1]
        names.append(name)
    resolved = root + "\\".join(names)
    if parts[-1] == "" and names:
        return resolved + "\\"
    if names and names[-1] != "..":  # a ".." kept at the end is no name with dots ("..\x\.." is "..")
        resolved = resolved.rstrip(" .")
    return resolved or "."


def _without_trailing_separators(path: str) -> str:
    r"""``path`` without the separators at its end; a root keeps its own ("C:\", "\", "/")."""
    stripped = path.rstrip("\\/")
    if not stripped:
        return path[:1]
    if len(stripped) == 2 and _has_drive(stripped) and len(path) > 2:
        return path[:3]
    return stripped


def _posix_path(path: str) -> str:
    """``path`` read with "/" as the only separator: empty and "." names dropped ("a//b/./c/" is
    "a/b/c"); ".." is left to the system, which resolves it after symbolic links."""
    names = [name for name in path.split("/") if name not in ("", ".")]
    if path.startswith("/"):
        return "/" + "/".join(names)
    return "/".join(names) or "."


def _open_paths(path: str) -> list[str]:
    r"""The paths to look at for a path-like target (quotes removed), each without a separator at
    its end (Windows opens the file "C:\x\a.txt" for "C:\x\a.txt\"): on Windows the one
    GetFullPathNameW makes of it; elsewhere the one ``_win32_path`` makes of a path written the
    Windows way (a drive or a backslash), and the path as this system reads it ("/" only)."""
    if _get_full_path_name is not None:
        try:
            full = _get_full_path_name(path)
        except (OSError, ValueError):  # a name Windows refuses: resolved by its rules instead
            full = _win32_path(path)
        return [_without_trailing_separators(full)]
    forms = [_without_trailing_separators(_win32_path(path))] if _has_drive(path) or "\\" in path else []
    posix = _posix_path(path)
    return forms if posix in forms else [*forms, posix]


# ------------------------------------------------------------------ file system probes
def _local_is_dir(path: str) -> bool:
    try:
        return os.path.isdir(os.path.expanduser(path))
    except (OSError, ValueError):
        return False


def _local_exists(path: str) -> bool:
    try:
        return os.path.exists(os.path.expanduser(path))
    except (OSError, ValueError):
        return False


def _completed_program(path: str, exists: Callable[[str], bool], *, whole: bool) -> str | None:
    """A program that Windows would run for ``path``: the whole path (``whole``: it has no
    extension) or the part before a space (the shell may take the rest as arguments) completed
    with an extension (.exe, .lnk ...), or that part itself when it is named like a program
    ("D:\\tools\\setup.exe -silent"); None if there is none."""
    stem = _TRAILING_IN_PATH.sub("", path)
    heads = ([stem] if whole else []) + [stem[: m.start()] for m in re.finditer(r"\s", stem)]
    for head in heads:
        head = head.rstrip()
        if not head or head[-1] in "/\\":
            continue
        if _extension(head):
            if _is_program_name(head) and exists(head):
                return head
            continue
        for suffix in _SHELL_COMPLETIONS:
            if exists(head + suffix):
                return head + suffix
    return None


def _probe(
    path: str, is_dir: Callable[[str], bool], exists: Callable[[str], bool], *, complete: bool,
) -> tuple[str, str | None] | None:
    """("dir" | "file" | "missing", a program Windows would complete the path to or None), or
    None when the file system did not answer within ``_PROBE_TIMEOUT``."""
    outcome: list[tuple[str, str | None]] = []

    def run() -> None:
        try:
            completed = _completed_program(path, exists, whole=complete)
            kind = "dir" if is_dir(path) else "file" if exists(path) else "missing"
            outcome.append((kind, completed))
        except Exception:  # an unreadable path is treated like one that did not answer
            pass

    worker = threading.Thread(target=run, name="hayate-open-probe", daemon=True)
    worker.start()
    worker.join(_PROBE_TIMEOUT)
    return outcome[0] if outcome else None
