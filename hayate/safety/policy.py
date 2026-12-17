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
import itertools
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
    #: field (typed or pasted text, the keys that run it), and for one about sending a message
    #: from a box that could not be told (``_focus_unknown``). The model's batch card does not show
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
#: content, unless the part before the first 、 answers a question (「はい、削除します」「了解しました、…」
#: 「OK!、…」) or gives a command (「削除する、…」「保存しない、…」): ``_is_headline``.
_LINK_ROLES = frozenset({"hyperlink", "link"})
_HEADLINE = 10
_ANSWER_WORDS = frozenset({"はい", "いいえ", "ええ", "うん", "ok", "okay", "yes", "no", "了解", "同意", "承認"})
#: Marks that may end an answer (「はい！」「OK!」「はい。」).
_ANSWER_MARKS = "!！?？。.・…~～"
_ANSWER_HEAD = re.compile(
    r"(?:はい|いいえ|ええ|うん)[!！?？。.・…~～]"  # 「はい。削除します」
    r"|(?:了解|同意|承認)(?:です|します|しました|する|して|しない|しません|いたします|いたしました|致します|致しました)?"
    r"[!！?？。.・…~～]*$"  # 「了解しました」「同意する」, not 「同意書」「承認制度」
    r"|(?:okay|ok|yes|no)(?:$|[\s!！?？~～])"  # "OK!", "No problem", not "Nokia", "OKIPPA", "No.1"
)
#: A head that ends like a verb that does something (「削除する」「今すぐ購入する」「保存しない」).
_COMMAND_HEAD = re.compile(r"(?:する|します|しない|しません|して|しよう|しましょう|ください|下さい|ます|ません)$")
#: Roles of a control that types what is pressed (a letter pressed there is not an access key).
_TEXT_ROLES = frozenset({"edit", "document", "combobox"})
#: Roles of a control whose access key a bare letter presses when it has the focus (in a program, not a web page).
_BUTTON_ROLES = frozenset({"button", "splitbutton", "checkbox", "radiobutton"})
#: Roles of a menu entry or button that can be a "Paste" command.
_PASTE_ROLES = frozenset({"menuitem", "button", "splitbutton", "custom", ""})
_PASTE_WORDS = ("貼り付け", "貼付", "ペースト")
#: Tera Term's 「貼り付け<CR>」 / "Paste<CR>": it pastes and presses Enter (on the folded name).
_PASTE_CR = re.compile(r"<\s*c&?r\s*>")
#: Roles of the focused control while a menu is open (keys then choose its entries).
_MENU_ROLES = frozenset({"menuitem", "menu", "menubar"})
#: Menu entries that open the item the menu belongs to (compared by ``_entry_text`` without white space):
#: for a program item they start it, like a double click. 「プログラムから開く」 / "Open with…" only
#: show a list of programs and are not among them (the entries of that list are: ``_HARMLESS_ENTRY_WORDS``).
_OPEN_ENTRIES = frozenset({
    "開く", "open", "実行", "run", "powershellで実行", "runwithpowershell", "powershell7で実行", "runwithpowershell7",
    "結合", "merge", "コマンドプロンプトで開く", "openwithcommandprompt", "修復", "repair", "作成者モードで開く", "author",
    "別のユーザーとして実行", "runasdifferentuser",
})  # fmt: skip
#: Entries of the menu of a program item that do not start it (on ``_entry_text``): Japanese words found
#: anywhere in the entry (without white space), English entries and the words they start with. Any other
#: entry of that menu may start the program: the entries of 「プログラムから開く」 open it with the program
#: they name (「Python」, "Windows Based Script Host"), and programs add entries of their own.
_HARMLESS_ENTRY_WORDS = (
    "コピー", "切り取り", "貼り付け", "名前の変更", "プロパティ", "ショートカットの作成", "ショートカットを作成", "送る", "印刷",
    "編集", "以前のバージョン", "その他のオプション", "プログラムから開く", "別のプログラム", "既定のプログラム", "ファイルの場所を開く",
    "新しいウィンドウで開く", "新しいタブで開く", "ピン留め", "圧縮", "スキャン", "元に戻す", "やり直し", "選択", "お気に入り",
    "名前を変更", "オンラインで表示", "バージョン履歴", "このデバイス上に常に保持する", "空き領域を増やす",
)
_HARMLESS_ENTRY_EN = re.compile(
    r"(?:copy|cut|paste|rename|properties|print|edit|undo|redo|select all|invert selection|create shortcut|copy as path"
    r"|copy path|paste shortcut|show more options|open with|choose another app|choose default program|open file location"
    r"|open in new (?:window|tab)|restore previous versions|7-zip|crc sha|powerrename|view online|version history"
    r"|always keep on this device|free up space|(?:edit|scan|rename) with .+|(?:pin|compress|add) to .+|unpin from .+"
    r"|compress and e-?mail.*)"
)
#: The shortcut a menu shows after an entry's name when it is part of the name: 「開く Enter」, "Copy Ctrl+C".
_SHORTCUT_IN_NAME = re.compile(
    r"\s+(?:(?:(?:ctrl|alt|shift|win)\s*\+\s*)*(?:enter|del|delete|ins|insert|backspace|esc|f\d{1,2})"
    r"|(?:(?:ctrl|alt|shift|win)\s*\+\s*)+[0-9a-z])$"
)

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
    # the portable and versioned builds of KiTTY and MobaXterm (kitty_portable.exe, MobaXterm_Personal_24.2.exe)
    "kitty[-_]*.exe", "mobaxterm[-_]*.exe",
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
#: Terminals with a menu bar whose menus Alt and a letter open (編集(E), then 貼り付け(P)): program names and
#: window classes. The others hand Alt and a letter to the shell (Alt+F, Alt+B move by words).
_MENU_BAR_TERMINAL_APPS = frozenset({
    "powershell_ise.exe", "ttermpro.exe", "mobaxterm.exe", "xfce4-terminal", "mate-terminal", "konsole", "lxterminal",
    "qterminal",
})  # fmt: skip
_MENU_BAR_TERMINAL_CLASSES = frozenset({
    "vtwin32", "tmobaxtermform", "xfce4-terminal", "mate-terminal", "konsole", "lxterminal", "qterminal",
})  # fmt: skip
#: Terminals whose Ctrl+Shift+P opens a command palette with a "Paste" command (Windows Terminal, WezTerm).
_PALETTE_TERMINAL_APPS = frozenset({"windowsterminal.exe", "wt.exe", "wezterm.exe", "wezterm-gui.exe", "wezterm", "wezterm-gui"})
_PALETTE_TERMINAL_CLASSES = frozenset({"cascadia_hosting_window_class", "org.wezfurlong.wezterm", "wezterm"})
#: Tera Term: its own shortcuts Alt+V (貼り付け) and Alt+R (貼り付け<CR>: paste, then Enter) paste the clipboard.
_TERA_TERM_APPS = frozenset({"ttermpro.exe"})
_TERA_TERM_CLASSES = frozenset({"vtwin32"})
#: Konsole and Yakuake (built on it): Shift+Insert pastes the clipboard and Ctrl+Shift+Insert the selection,
#: the other way round from VTE and the xterm family.
_KDE_TERMINAL_APPS = frozenset({"konsole", "yakuake"})
_KDE_TERMINAL_CLASSES = frozenset({"konsole", "yakuake"})
#: Dialog boxes (also the file dialogs, whose list shows the shell's menu of a file): the system's class, and the one
#: PuTTY gives its 設定 box (a dialog with a class of its own, run by the same dialog manager).
_DIALOG_CLASSES = frozenset({"#32770", "puttyconfigbox"})
#: The window classes (folded) of WPF ("HwndWrapper[App.exe;;…]") and Windows Forms ("WindowsForms10.Window.8.app…")
#: programs: like a dialog box, they press the button whose access key a letter is when the focused control
#: does not take the letter itself (WPF's AccessKeyManager, the mnemonics of Windows Forms).
_WPF_CLASS = "hwndwrapper["
_FORMS_CLASS = "windowsforms10."
#: The focused controls that take a letter themselves, so that it presses no button: the system's lists, trees and
#: grids, in a dialog box and in Windows Forms, which uses them (they want the characters: DLGC_WANTCHARS, and search
#: their rows), and the DataGridView of Windows Forms (it wants them too, and opens the cell for the text), A1-2-1.
_LETTER_TAKING_ROLES = frozenset({"list", "listitem", "tree", "treeitem", "table", "datagrid", "dataitem"})
#: In WPF only a list does (its text search marks the letter handled): its tree has no text search, and the cell of a
#: grid that cannot be edited leaves the letter to the access keys.
_WPF_LETTER_TAKING_ROLES = frozenset({"list", "listitem"})
#: A grid and its cells (WPF's DataGridCell is a custom control), which take text typed into them in WPF and Windows
#: Forms too: the cell opens its box for the text (a key pressed alone there is still checked in WPF, A1-2-1).
_GRID_CELL_ROLES = frozenset({"table", "datagrid", "dataitem", "custom"})
#: MobaXterm (its installed and portable builds) shows forms of its own besides its terminal window (TMobaXtermForm): its
#: session settings, its configuration. They count as terminals by its name, since a tab of its terminal taken out into a
#: window of its own may have another class, and a session's "Execute command" field takes commands (A1-3); but Alt and a
#: letter presses their buttons, as in a dialog box, and keys on one of their buttons, lists or tabs go to that control
#: (POL-E1, ``_terminal_form``). Which it is, the class alone does not tell: the focus does (POL-R2).
_MOBAXTERM_APP_PATTERNS = ("mobaxterm.exe", "mobaxterm[-_]*.exe")
#: The focused controls of such a form that take its keys themselves, not a shell (``takes_commands``).
_FORM_CONTROL_ROLES = frozenset({
    "button", "splitbutton", "checkbox", "radiobutton", "list", "listitem", "tree", "treeitem", "tab", "tabitem",
    "slider", "spinner", "hyperlink", "table", "datagrid", "dataitem", "header", "headeritem",
})  # fmt: skip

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
#: Keys of VS Code's quick input list that only move the highlight: they leave what its box holds as it is.
_LIST_KEYS = frozenset({"up", "down", "pageup", "pagedown"})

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
# ".exe"): chat apps send with Enter and Ctrl+Enter (some with one more key: ``_MORE_SEND_KEYS``),
# mail apps with Ctrl+Enter and Alt+S (Enter is a line break in a mail). In a browser the service is
# told by the window title.
_CHAT_APPS = frozenset({
    "ms-teams", "teams", "msteams", "slack", "line", "discord", "discordptb", "discordcanary", "chatwork", "whatsapp",
    "whatsapp.root", "telegram", "signal", "skype", "zoom", "lineworks", "messenger", "webex", "ciscocollabhost",
    "element", "mattermost", "rocket.chat", "viber", "weixin", "wechat", "kakaotalk",
    "telegram-desktop", "signal-desktop", "teams-for-linux", "skypeforlinux", "element-desktop", "mattermost-desktop",
    "rocketchat-desktop",
})  # fmt: skip
_MAIL_APPS = frozenset({"outlook", "olk", "thunderbird", "hxoutlook", "b2", "thunderbird-bin", "thunderbird-daily"})
#: Chat services that send with one more key than Enter and Ctrl+Enter (its modifiers): Chatwork with Shift+Enter
#: (its default; Enter once 「Enterで送信」 is on), LINE with Alt+Enter (one of its settings).
_MORE_SEND_KEYS = {"chatwork": frozenset({"shift"}), "line": frozenset({"alt"})}
_BROWSER_APPS = frozenset({
    "chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "iexplore",
    "chromium", "chromium-browser", "google-chrome", "firefox-esr", "firefox-bin", "brave-browser", "vivaldi-bin",
    "microsoft-edge",
})  # fmt: skip
#: A browser's window title is the page's title, the site's name and the browser's, joined by these; the
#: service is told by a part that is its name, not by a word of a page's own title (「Slack 運用ルール」).
_TITLE_SEPARATORS = re.compile(r"\s+[-|—–·•]\s+")
#: Around a part: an unread count or a mark ("(2) Discord", "[3] Chatwork", "* general"), Edge's tab count
#: ("Slack と他 2 個のページ", "Slack and 3 more pages") and the words a service adds ("WhatsApp Web",
#: "Microsoft Teams (free)").
_TITLE_PART_START = re.compile(r"^(?:[*●•]\s*|\(\d+\+?\)\s*|\[\d+\+?\]\s*)+")
_TITLE_PART_END = re.compile(
    r"(?:\s*(?:と他\s*\d+\s*個のページ|and \d+ more pages?))?(?:\s+web|\s*\((?:free|無料|work or school|職場または学校)\))?$",
    re.IGNORECASE,
)
#: Services by the name a title part has (folded; "LINE" only in capitals: ``_service``).
_CHAT_SERVICES = {
    "slack": "slack", "teams": "teams", "microsoft teams": "teams", "discord": "discord", "chatwork": "chatwork",
    "whatsapp": "whatsapp", "messenger": "messenger", "google chat": "google chat", "telegram": "telegram",
    "line works": "lineworks", "line": "line",
}  # fmt: skip
_MAIL_SERVICES = frozenset({
    "gmail", "outlook", "yahoo mail", "yahoo! mail", "yahoo!mail", "yahooメール", "yahoo!メール", "yahoo メール", "yahoo! メール",
})  # fmt: skip
#: A text box with one of these in its name searches or navigates; Enter there sends no message.
_SEARCH_BOX_WORDS = ("検索", "探す", "フィルタ", "絞り込み", "絞込", "アドレス", "移動")
_SEARCH_BOX_NAME = re.compile(r"(?<![a-z])(?:search|find|filter|address|url|jump to)(?![a-z])")
#: A channel or a person named in the name of a message box ("Message #search-team", 「#検索改善 へのメッセージ」):
#: a word of that name says nothing about the box, so the search words are looked for outside it (on the folded
#: name; a channel's name has no white space).
_MENTION = re.compile(r"[#@][^\s#@]+")
#: A search phrase that ends the name right after the channel or person that starts it is no part of their name
#: (「#general内を検索」, 「@taroで検索」: R3-MINOR-D-OVERASK). Only there: after other words the whole mention is
#: a name, so "Message #ランチを探す" and 「#社内を検索 へのメッセージ」 stay message boxes (A1-1).
_MENTION_THEN_SEARCH = re.compile(r"^\s*[#@][^\s#@]+?(?=(?:内)?[をで](?:検索|絞り込み|絞込|フィルター?|探す)[\s.…]*$)")
#: The sign-in fields of a chat service's page (by their whole name, folded, without white space): Enter
#: there signs in, it sends no message.
_ACCOUNT_FIELDS = frozenset({
    "email", "e-mail", "emailaddress", "e-mailaddress", "youremail", "workemail", "emailorphonenumber", "emailorphone",
    "phone", "phonenumber", "username", "userid", "loginid", "メールアドレス", "メールアドレスまたは電話番号", "電話番号",
    "ユーザー名", "ユーザーid", "ログインid", "アカウント名",
})  # fmt: skip
_EMAIL_ADDRESS = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
#: A mail's body: its text is what is sent (in its other fields the send key sends the whole mail).
_MAIL_BODY_WORDS = ("本文", "メッセージ")
_MAIL_BODY_NAME = re.compile(r"(?<![a-z])(?:body|message)(?![a-z])")
#: Roles of a focus that is no control (a window, a pane, a custom element, a role UI Automation does not name):
#: the keys go to a control inside it that the accessibility layer does not reach. Chromium answers with a pane
#: that fills the window until it has built its accessibility tree, and the UIA client hands that pane on when
#: the tree does not come (``win_uia.is_placeholder``); programs that draw their own controls report their
#: window or a pane. A group is left out: Chromium makes every focusable <div> without a role one.
_NO_CONTROL_ROLES = frozenset({"", "pane", "window", "custom"})
#: Roles of what a click on an entry of a menu may hit instead of the entry: a piece of its label (a row of VS Code's
#: palette is split where the filter matched it: "Terminal: ", "Paste", " into Active Terminal"; win_uia hands a
#: named text up to its row only when the row has an item type), the text block of an entry drawn with XAML, an
#: icon, a container, or no control (``_NO_CONTROL_ROLES``). Such a part does not tell which entry it belongs to.
_ENTRY_PART_ROLES = frozenset({"text", "image", "group"}) | _NO_CONTROL_ROLES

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


def _is_file_dialog(window: WindowInfo | None) -> bool:
    """A dialog box: the file dialogs (開く, 名前を付けて保存) are, and their list shows the shell's menu of a file."""
    return window is not None and bool(_DIALOG_CLASSES & _classes(window))


def _form_class(window: WindowInfo | None) -> bool:
    """A window of MobaXterm (``_MOBAXTERM_APP_PATTERNS``) whose class is read, and is no terminal's and no dialog box's:
    one of its own forms, or a tab of its terminal taken out into a window of its own, which may have such a class too
    (``_terminal_form`` tells them apart). A class that cannot be read counts as its terminal's."""
    if window is None or not any(fnmatch.fnmatchcase(window.app.casefold(), p) for p in _MOBAXTERM_APP_PATTERNS):
        return False
    classes = _classes(window)
    return bool(classes) and not classes & _TERMINAL_CLASSES and not classes & _DIALOG_CLASSES


def _terminal_form(window: WindowInfo | None, element: ElementInfo | None) -> bool:
    """One of MobaXterm's own forms: a window of ``_form_class`` with the focus (``element``) on a control of a form, a
    button, a list or a tab (``_FORM_CONTROL_ROLES``), a text box or a password field. The terminal of a tab taken out
    into a window of its own reads as a pane, or cannot be read: it keeps the terminal's rules, its Alt and a letter
    going to the shell (POL-E1, POL-R2)."""
    if element is None or not _form_class(window):
        return False
    return element.is_password or element.role.casefold() in _FORM_CONTROL_ROLES | {"edit", "combobox"}


def _dialog_like(window: WindowInfo | None, element: ElementInfo | None) -> bool:
    """A window whose buttons take Alt and a letter, and a letter alone where the focused control does not take it,
    although its program may be a terminal's: a dialog box (Tera Term's, PuTTY's 設定), or one of MobaXterm's own forms
    (``_terminal_form``, with ``element`` its focused control: POL-E1, POL-R2). Alt and a letter there opens no menu bar
    and goes to no shell."""
    return _is_file_dialog(window) or _terminal_form(window, element)


def _menu_program(window: WindowInfo | None, target: ElementInfo | None) -> str | None:
    """What to call the item a menu was opened on (``paste_into``) when its menu can start it: a program
    item (``_program_item``) in a file view or in a file dialog's list. A text box is no item, whatever it
    holds (the address bar)."""
    if target is None or target.role.casefold() in _TEXT_ROLES:
        return None
    if not (_is_file_view(window) or _is_file_dialog(window)):
        return None
    return _program_item(target)


def _is_paste_name(element: ElementInfo) -> bool:
    """A name that says "Paste" (貼り付け(P), Paste, ペースト, 「ターミナル: アクティブなターミナルに貼り付け」)."""
    name = _ACCESS_KEY_IN_NAME.sub("", _fold(element.name)).replace("&", "")
    compact = "".join(name.split())
    return any(word in compact for word in _PASTE_WORDS) or re.search(r"(?<![a-z])paste(?![a-z])", name) is not None


def _is_paste_item(element: ElementInfo | None) -> bool:
    """A "Paste" entry of a menu (貼り付け(P), Paste, ペースト) or a Paste button."""
    return element is not None and element.role.casefold() in _PASTE_ROLES and _is_paste_name(element)


def _is_palette_paste_row(
    element: ElementInfo, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None,
) -> bool:
    """A row of a command palette that pastes: a list item named like Paste while a menu is open (``paste_into``).
    The palettes of Windows Terminal and VS Code list their commands as list items ("Paste", "Terminal: Paste
    into Active Terminal"), so a click on that row pastes into the menu's target as 「貼り付け」 does; a list
    item is no paste entry anywhere else (a file named "paste.txt")."""
    return paste_into is not None and element.role.casefold() == "listitem" and _is_paste_name(element)


def _pastes_and_enters(element: ElementInfo) -> bool:
    """Tera Term's 「貼り付け<CR>」 / "Paste<CR>": it pastes, then presses Enter."""
    return _PASTE_CR.search(_fold(element.name)) is not None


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


def _first_letter(element: ElementInfo) -> str:
    """The letter or digit an entry without an access key answers to in a menu: its first character."""
    text = _entry_text(element)
    first = text[:1]
    return first if first.isascii() and first.isalnum() else ""


def _entry_text(element: ElementInfo) -> str:
    """A menu entry's name as it is compared: folded, without the shortcut shown with it (after a tab or two
    spaces, or a key name at its end: 「開く Enter」, "Copy  Ctrl+C"), its access key ("(O)", "&") and the
    dots at its end."""
    name = re.split(r"\t|\s{2,}", element.name.strip(), maxsplit=1)[0]
    text = " ".join(_ACCESS_KEY_IN_NAME.sub("", _fold(name)).replace("&", "").split())
    return _SHORTCUT_IN_NAME.sub("", text).rstrip(".…").strip()  # a name of keys alone ("Ctrl+C") is kept


def _is_open_entry(element: ElementInfo) -> bool:
    """A menu entry that opens the item its menu belongs to: 開く(O), "Open", "&Open", "Open...",
    「開く Enter」 (``_OPEN_ENTRIES``), not 「プログラムから開く」 or "Open with…". Whatever its role: under
    the pointer the text inside an entry may stand for it (menus drawn with XAML)."""
    return "".join(_entry_text(element).split()) in _OPEN_ENTRIES


#: Windows 11's entry that closes its menu and opens the classic menu of the same item (compared as ``_is_open_entry``).
_MORE_OPTIONS_ENTRIES = frozenset({"その他のオプションを確認", "その他のオプションを表示", "showmoreoptions"})


def replaces_menu(element: ElementInfo | None) -> bool:
    """Whether a press on ``element`` closes the menu it is in and opens another one for the same item: Windows 11's
    「その他のオプションを確認」 ("Show more options"), whose classic menu shows a moment later (Explorer loads the
    shell's extensions first), so that a key sent at once waits for it and goes to it (EX-R1). Whatever its role: that
    menu's entries are read as text."""
    return element is not None and "".join(_entry_text(element).split()) in _MORE_OPTIONS_ENTRIES


def _is_harmless_entry(element: ElementInfo) -> bool:
    """An everyday entry of a program item's menu, which does not start it (``_HARMLESS_ENTRY_WORDS``)."""
    text = _entry_text(element)
    compact = "".join(text.split())
    return any(word in compact for word in _HARMLESS_ENTRY_WORDS) or _HARMLESS_ENTRY_EN.fullmatch(text) is not None


def _is_headline(name: str) -> bool:
    """A name with a 、 whose part before the first 、 neither answers a question nor gives a command:
    「日銀、追加利上げを確定」 is a headline; 「はい、削除します」「了解しました、送信します」「OK!、購入を確定する」
    「削除する、元に戻せません」 are not."""
    folded = _fold(name)  # the half-width ､ becomes 、
    if "、" not in folded:
        return False
    spaced = folded.split("、", 1)[0].strip()
    head = "".join(spaced.split())
    bare = head.rstrip(_ANSWER_MARKS)
    if bare in _ANSWER_WORDS or _ANSWER_HEAD.match(head) or _ANSWER_HEAD.match(spaced):
        return False
    return _COMMAND_HEAD.search(bare) is None


def _in_menu(element: ElementInfo | None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None) -> bool:
    """Whether keys now go to an open menu: the focus is on a menu entry, or the executor passes the
    menu's target (``paste_into``: it opened a menu and nothing else happened since) and the focus
    is not in a text field (for that case see ``_menu_may_still_be_open``)."""
    if element is not None:
        role = element.role.casefold()
        if role in _MENU_ROLES:
            return True
        if role in _TEXT_ROLES or element.is_password:
            return False
    return paste_into is not None


def _same_control(a: ElementInfo, b: ElementInfo) -> bool:
    return a.role.casefold() == b.role.casefold() and a.name == b.name and a.is_password == b.is_password


def _menu_may_still_be_open(
    window: WindowInfo | None, element: ElementInfo | None,
    paste_into: tuple[WindowInfo | None, ElementInfo | None] | None,
) -> bool:
    """The focus is reported in the text field a menu was opened on, while the executor passes that menu's
    target: the menu may still be open (UI Automation keeps reporting the console's text area while its
    window menu is open), so a key may choose one of its entries or be typed. True when ``paste_into`` names
    this window and this field, or this window and no control (the executor's target for the palette of
    Windows Terminal and WezTerm, whose box is part of the terminal window). Asked only for input into a
    terminal, a command box or a password field; VS Code's palette, whose box is none of them, is
    ``in_terminal_palette``."""
    if paste_into is None or window is None or element is None:
        return False
    target_window, target = paste_into
    if target_window is None or target_window.handle != window.handle:
        return False
    return target is None or _same_control(target, element)


def in_terminal_palette(
    window: WindowInfo | None, element: ElementInfo | None,
    paste_into: tuple[WindowInfo | None, ElementInfo | None] | None,
) -> bool:
    """Whether the quick input of VS Code (or an editor built on it: its command palette, Quick Open) opened
    from its integrated terminal has the keys: ``paste_into``, the menu's target, names this window and its
    integrated terminal, or no control that could be told (``_code_focus_unknown``: it may have been the
    terminal), and the focus is

    - the quick input's box: an editable text control other than a terminal. Ctrl+Shift+P, F1, Ctrl+P, Ctrl+E
      and Ctrl+Q (``opens_menu``) move the focus there, and the terminal stays the menu's target. Text typed
      there only filters the list, and the box takes no commands;
    - one of its rows (a list item): VS Code keeps the focus in the box and names the highlighted row as its
      active descendant, which UI Automation may report as the focus instead;
    - or no control that can be told.

    Enter there runs the highlighted entry, which may be "Terminal: Paste into Active Terminal"
    (``Policy._palette_enter_verdict``). The executor may use this to send text typed there to
    ``check_type`` rather than treat it as letters that choose menu entries."""
    if paste_into is None or window is None:
        return False
    target_window, target = paste_into
    if target_window is None or target_window.handle != window.handle:
        return False
    if not (_is_integrated_terminal(target_window, target) or _code_focus_unknown(target_window, target)):
        return False
    if _code_focus_unknown(window, element):
        return True
    assert element is not None
    role = element.role.casefold()
    if role == "listitem":
        return True
    return role in _TEXT_ROLES and not element.is_password and not _is_integrated_terminal(window, element)


def _code_focus_unknown(window: WindowInfo | None, element: ElementInfo | None) -> bool:
    """VS Code (or an editor built on it) has the keys and the control that gets them cannot be told
    (``_focus_unknown``): it may be the integrated terminal, where keys run commands (E: Enter with no
    focus reported ran 'echo hi' there with no question). Not on X11: that backend reports no focus at
    all, and every key in the editor would ask."""
    return window is not None and window.app.casefold() in _CODE_APPS and not _is_x11(window) and _focus_unknown(element)


def _may_take_commands(window: WindowInfo | None, element: ElementInfo | None) -> bool:
    """``takes_commands``, or ``_code_focus_unknown``: for the target of a menu, where 「貼り付け」 pastes.
    ``takes_commands(window, None)`` itself keeps meaning "whatever has the focus" (the executor asks so)."""
    return takes_commands(window, element) or _code_focus_unknown(window, element)


def _palette_in_window(target_window: WindowInfo | None, target: ElementInfo | None) -> bool:
    """Whether the menu opened for this target may be a command palette drawn in the target's own window, not a
    pop-up of its own: VS Code's quick input (the target is its integrated terminal, or a control that could not
    be told), the palette of Windows Terminal or WezTerm (the executor's target for it names no control)."""
    if _is_integrated_terminal(target_window, target) or _code_focus_unknown(target_window, target):
        return True
    return target is None and _program_in(target_window, _PALETTE_TERMINAL_APPS, _PALETTE_TERMINAL_CLASSES)


def _code_palette_key(combo: KeyCombo, window: WindowInfo | None) -> bool:
    """A key that opens VS Code's quick input from its integrated terminal (their commands are in
    ``terminal.integrated.commandsToSkipShell`` by default, so the shell does not get them): Ctrl+Shift+P
    and F1 (the command palette), Ctrl+P and Ctrl+E (Quick Open, where ">" turns it into the command
    palette) and, not on Linux where it quits, Ctrl+Q (quickOpenView, the same quick input)."""
    mods = set(combo.modifiers)
    key = combo.key
    if key == "f1":
        return not mods
    if key == "p" and mods == {"ctrl", "shift"}:
        return True
    if key in ("p", "e") and mods == {"ctrl"}:
        return True
    return key == "q" and mods == {"ctrl"} and not _is_x11(window)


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


def _program_in(window: WindowInfo | None, apps: frozenset[str], classes: frozenset[str]) -> bool:
    """``window`` belongs to one of these programs (lower case) or window classes."""
    if window is None:
        return False
    return window.app.casefold() in apps or bool(_classes(window) & classes)


def _is_tera_term(window: WindowInfo | None) -> bool:
    return _program_in(window, _TERA_TERM_APPS, _TERA_TERM_CLASSES)


def opens_menu(combo: KeyCombo, window: WindowInfo | None = None, element: ElementInfo | None = None) -> bool:
    """Whether this key may open a menu in ``window`` (``element``: its focused control), after which a
    key may choose 「貼り付け」 or 「開く」 there: the menu key and Shift+F10 (the context menu), Alt+Space
    (the window menu; Shift does not matter), Alt or F10 alone (the menu bar), Alt and a letter in a
    terminal with a menu bar (``_MENU_BAR_TERMINAL_APPS``: 編集(E); Tera Term's paste keys excepted; not in
    a dialog box of that program, nor in one of MobaXterm's own forms, which have no menu bar: there it presses a
    button, PE1-6, POL-E1),
    Ctrl+Shift+P in Windows Terminal and WezTerm (the command palette), and in the integrated terminal of
    VS Code, or in VS Code where the focus cannot be told (it may be that terminal), the keys that open its
    quick input (``_code_palette_key``: Ctrl+Shift+P, F1, Ctrl+P, Ctrl+E, Ctrl+Q). The executor remembers
    the menu's target after such a key (wiring note section 3) and ends a run of keys before it."""
    mods = set(combo.modifiers)
    key = combo.key
    if key == "menu":
        return True
    if key == "space":
        return "alt" in mods and mods <= {"alt", "shift"}
    if key == "f10":
        return mods <= {"shift"}
    if key == "alt":
        return not mods
    if key == "p" and mods == {"ctrl", "shift"} and _program_in(window, _PALETTE_TERMINAL_APPS, _PALETTE_TERMINAL_CLASSES):
        return True
    if _code_palette_key(combo, window) and (_is_integrated_terminal(window, element) or _code_focus_unknown(window, element)):
        return True
    if len(key) == 1 and key.isascii() and key.isalpha() and "alt" in mods and mods <= {"alt", "shift"}:
        return (
            _program_in(window, _MENU_BAR_TERMINAL_APPS, _MENU_BAR_TERMINAL_CLASSES)
            and not _dialog_like(window, element) and not is_paste_combo(combo, window)
        )
    return False


def _is_x11(window: WindowInfo | None) -> bool:
    """A window the X11 backend reports: its class is "instance\\0class", its program has no ".exe"."""
    if window is None:
        return False
    app = window.app.casefold()
    return "\0" in window.class_name or (bool(app) and not app.endswith(".exe"))


def _service(title: str) -> tuple[str, str] | None:
    """("chat" | "mail", the service) named by a part of a browser's window title (``_TITLE_SEPARATORS``),
    else None: "general - Acme - Slack - Google Chrome" is Slack, 「Slack 運用ルール - Google ドキュメント」 is
    none. "LINE" counts only in capitals, as the whole part (not 「LINEヤフー」)."""
    for part in _TITLE_SEPARATORS.split(unicodedata.normalize("NFKC", title).strip()):
        part = _TITLE_PART_START.sub("", part.strip())
        folded = _TITLE_PART_END.sub("", _fold(part)).strip()
        if folded == "line":
            if _TITLE_PART_END.sub("", part).strip() == "LINE":
                return ("chat", "line")
            continue
        if folded in _CHAT_SERVICES:
            return ("chat", _CHAT_SERVICES[folded])
        if folded in _MAIL_SERVICES:
            return ("mail", folded)
    return None


def _message_app(window: WindowInfo | None) -> tuple[str, str] | None:
    """("chat" | "mail", the program or service) when ``window`` belongs to an app (or a browser page of
    a service) that sends what is in its message box at a key press, else None."""
    if window is None:
        return None
    program = window.app.casefold().removesuffix(".exe")
    if program in _CHAT_APPS:
        return ("chat", program)
    if program in _MAIL_APPS:
        return ("mail", program)
    return _service(window.title) if program in _BROWSER_APPS else None


def _is_account_field(element: ElementInfo) -> bool:
    """A sign-in field of a chat service's page: an e-mail address, a user name or a phone number
    (``_ACCOUNT_FIELDS``), or a name that is an e-mail address ("name@work-email.com")."""
    folded = _fold(element.name).rstrip(" *:：")
    return _EMAIL_ADDRESS.match(folded) is not None or "".join(folded.split()) in _ACCOUNT_FIELDS


def _is_message_box(element: ElementInfo | None, kind: str = "chat") -> bool:
    """An editable text control that is not a search or address box, nor (in a chat app) a sign-in
    field (a password field never gets here: the password rules come first). The search words are looked
    for outside the channels and people the name mentions (``_MENTION``): "Message #search-team" and
    「#移動連絡 へのメッセージ」 are message boxes (D), "Search in #general" is a search box."""
    if element is None or element.role.casefold() not in _TEXT_ROLES:
        return False
    name = _fold(element.name)
    lead = _MENTION_THEN_SEARCH.match(name)
    name = " " + name[lead.end():] if lead is not None else _MENTION.sub(" ", name)
    compact = "".join(name.split())
    if any(word in compact for word in _SEARCH_BOX_WORDS) or _SEARCH_BOX_NAME.search(name) is not None:
        return False
    return kind != "chat" or not _is_account_field(element)


def _focus_unknown(element: ElementInfo | None) -> bool:
    """The control that gets the keys cannot be told: none is reported (UI Automation gives no focused element;
    the X11 backend reports none at all), or the focus is on no control (``_NO_CONTROL_ROLES``). A custom
    element or one of no role that is named like a command (a self-drawn 「削除」: ``risky_word_in``) is that
    control: Enter on it is asked about by its name (``_control_verdict``), not as sending a message."""
    if element is None:
        return True
    role = element.role.casefold()
    return role in _NO_CONTROL_ROLES and not (role in _CHECKED_ROLES and risky_word_in(element.name) is not None)


def _is_mail_body(element: ElementInfo | None) -> bool:
    """The body of a mail being written (a document, or a box named 本文 / "Message body")."""
    if element is None:
        return False
    name = _fold(element.name)
    compact = "".join(name.split())
    return (
        element.role.casefold() == "document" or any(word in compact for word in _MAIL_BODY_WORDS)
        or _MAIL_BODY_NAME.search(name) is not None
    )


def is_paste_combo(combo: KeyCombo, window: WindowInfo | None = None) -> bool:
    """Ctrl+V, Ctrl+Shift+V (terminals), Shift+Insert, and Ctrl+Shift+Insert (the terminals built
    on VTE, Konsole and PuTTY); in Tera Term (``window``) also Alt+V and Alt+R, its own keys for
    貼り付け and 貼り付け<CR> (paste, then Enter), but in its dialog boxes, where they press the
    button or move to the box whose access key they are (POL-E3). In an X11 terminal one of the two Insert keys pastes
    the selection, not the clipboard (``_paste_kind``); the executor reads the clipboard for the
    question when this is True."""
    mods = set(combo.modifiers)
    if mods == {"alt"} and combo.key in ("v", "r") and _is_tera_term(window) and not _is_file_dialog(window):
        return True
    if combo.key == "v":
        return mods in ({"ctrl"}, {"ctrl", "shift"})
    return combo.key == "insert" and mods in ({"shift"}, {"ctrl", "shift"})


def _paste_kind(combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None) -> str | None:
    """What a key pastes in ``window`` (``element``: its focused control): "clipboard", "clipboard+enter"
    (Tera Term's Alt+R), "selection" (the X11 primary selection, which is not known), or None. In an X11
    terminal Shift+Insert pastes the selection and Ctrl+Shift+Insert the clipboard (VTE, the xterm family),
    in Konsole and Yakuake the other way round."""
    if not is_paste_combo(combo, window):
        return None
    mods = set(combo.modifiers)
    if mods == {"alt"}:  # Tera Term
        return "clipboard+enter" if combo.key == "r" else "clipboard"
    if combo.key == "insert" and _is_x11(window) and (is_terminal(window) or _is_integrated_terminal(window, element)):
        selection_mods = {"ctrl", "shift"} if _program_in(window, _KDE_TERMINAL_APPS, _KDE_TERMINAL_CLASSES) else {"shift"}
        return "selection" if mods == selection_mods else "clipboard"
    return "clipboard"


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


def _key_for(ch: str) -> KeyCombo | None:
    """The key a typed character is entered with, for the rules of an open menu: a letter or digit,
    Space or Enter; None for other characters."""
    if ch in "\r\n":
        return _ENTER
    if ch == " ":
        return KeyCombo((), "space")
    letter = ch.casefold()
    return KeyCombo((), letter) if len(letter) == 1 and letter.isascii() and letter.isalnum() else None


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
    Task Manager). A dialog box of a terminal program (PuTTY's 設定, Tera Term's) is none: its
    keys go to its controls, and a letter presses its buttons (A1-5); what is typed into one of its
    text fields is a command still (``is_command_box``)."""
    if window is None:
        return False
    app = window.app.casefold()
    title = _norm(window.title)
    if title in _RUN_DIALOG_TITLES or (app == "taskmgr.exe" and title in _NEW_TASK_TITLES):
        return True
    if _is_file_dialog(window):
        return False
    if _is_terminal_program(window):
        return True
    return bool(_classes(window) & _TERMINAL_CLASSES)


def _is_terminal_program(window: WindowInfo) -> bool:
    """A window of a console or terminal emulator program, by its program name."""
    app = window.app.casefold()
    return app in _TERMINAL_APPS or any(fnmatch.fnmatchcase(app, pattern) for pattern in _TERMINAL_APP_PATTERNS)


def _is_integrated_terminal(window: WindowInfo | None, element: ElementInfo | None) -> bool:
    return (
        window is not None and element is not None and window.app.casefold() in _CODE_APPS
        and _INTEGRATED_TERMINAL.match(_fold(element.name)) is not None
    )


def is_command_box(window: WindowInfo | None, element: ElementInfo | None = None) -> bool:
    """Whether what is typed into ``element`` (the focused control of ``window``) runs as a
    command although the window is not a terminal: anything typed into the Start menu (its
    search runs programs and commands), the address bar of an Explorer window or a file dialog,
    the integrated terminal of Visual Studio Code and the editors built on it, and a text field of
    a terminal program's dialog box (A1-5-1: Tera Term's ブロードキャストコマンド sends it to the
    shell, ConEmu's "Create new console" starts it, PuTTY's リモートコマンド runs it on the server),
    PuTTY's 設定 box under any program name too (its forks: KiTTY, PuTTYtray)."""
    if window is None:
        return False
    if window.app.casefold() in _SEARCH_APPS:
        return True
    if element is None:
        return False
    if element.role.casefold() in _TEXT_ROLES and _is_file_dialog(window) and (
        _is_terminal_program(window) or "puttyconfigbox" in _classes(window)
    ):
        return True
    if element.role.casefold() in ("edit", "combobox") and (
        window.app.casefold() == "explorer.exe" or _classes(window) & _ADDRESS_BAR_WINDOWS
    ):
        if _ADDRESS_BAR.match(_fold(element.name)):
            return True
    return _is_integrated_terminal(window, element)


def takes_commands(window: WindowInfo | None, element: ElementInfo | None = None) -> bool:
    """A terminal window, or a command box (``is_command_box``) with the focus. In one of MobaXterm's own forms
    (``_terminal_form``) a focus on a button, a list or a tab of the form takes the keys itself (POL-E1)."""
    if is_terminal(window):
        return not (element is not None and element.role.casefold() in _FORM_CONTROL_ROLES and _terminal_form(window, element))
    return is_command_box(window, element)


def is_access_key_press(combo: KeyCombo, element: ElementInfo | None = None) -> bool:
    """Whether this key can press a control through its access key (the underlined letter of
    「保存しない(N)」): a letter or digit with Alt, or on its own (Shift at most) while the focus
    is not in a text field. Where it may really press one is ``access_keys_matter``."""
    key = combo.key
    if len(key) != 1 or not key.isascii() or not key.isalnum():
        return False
    mods = set(combo.modifiers)
    if not mods <= {"alt", "shift"}:
        return False
    return "alt" in mods or element is None or element.role.casefold() not in _TEXT_ROLES


def access_key_targets(
    combo: KeyCombo, controls: Sequence[ElementInfo], element: ElementInfo | None = None,
    paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
) -> list[ElementInfo]:
    """The controls of ``controls`` (``backend.access_key_controls()``) that the access key press ``combo``
    presses: the enabled ones whose access key is its letter or digit (``_access_key``). A letter alone presses
    no entry of a menu bar unless a menu is open (``_in_menu``; ``element`` and ``paste_into`` as for
    ``check_key``): a window's menu bar takes its access keys only with Alt, or once Alt or F10 opened it, and so
    do the menus of WPF and the menu strips of Windows Forms (A1-2-1)."""
    letter = combo.key.casefold()
    alone = "alt" not in combo.modifiers and not _in_menu(element, paste_into)
    return [
        control for control in controls
        if control.enabled and _access_key(control) == letter and not (alone and control.role.casefold() in _MENU_ROLES)
    ]


def access_keys_matter(
    combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None = None,
    paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None, *, typed: bool = False,
) -> bool:
    """Whether ``check_key`` needs the controls an access key can press for this key (the executor
    then passes ``backend.access_key_controls()``, a search that can take a while): an access key
    press (``is_access_key_press``) that may press one, that is a letter or digit while a menu is open
    (``_in_menu``: it chooses an entry), Alt and a letter or digit outside a terminal (there it goes to
    the shell, or opens a terminal's menu bar: ``opens_menu``) and in a dialog box of a terminal program
    (Tera Term's: its buttons take it) or one of MobaXterm's own forms (``_dialog_like``), and a letter or
    digit alone where a dialog's buttons take it
    (``_buttons_take_letters``; ``typed``: a letter of text typed into the focused control, A1-2-1). In VS
    Code's quick input opened from its terminal (``in_terminal_palette``) only Alt and a letter: a letter
    alone filters its list. ``paste_into``: as for ``check_key``."""
    if not is_access_key_press(combo, element):
        return False
    alt = "alt" in combo.modifiers
    if in_terminal_palette(window, element, paste_into):
        return alt
    if _in_menu(element, paste_into):
        return True
    if alt:
        return _dialog_like(window, element) or not (is_terminal(window) or _is_integrated_terminal(window, element))
    return _buttons_take_letters(window, element, typed=typed)


def _buttons_take_letters(window: WindowInfo | None, element: ElementInfo | None, *, typed: bool = False) -> bool:
    """Whether a letter pressed alone may press a button through its access key: in a dialog box (and in one
    of MobaXterm's own forms: ``_dialog_like``), in a window of WPF or Windows Forms (``_WPF_CLASS``,
    ``_FORMS_CLASS``: they take a letter the focused control
    does not use as an access key, from a tab, a grid's cell that cannot be edited, a slider or a focus that
    cannot be read too: A1-2), or with the focus on a button, check box or radio button of a program (a web
    page takes no access key without Alt). Not where the focused control takes the letter itself: a list, a
    tree or a grid of the system's, in a dialog box and in Windows Forms (``_LETTER_TAKING_ROLES``), a list in
    WPF (``_WPF_LETTER_TAKING_ROLES``), A1-2-1. ``typed``: a letter of text typed into the focused control,
    which Windows sends as the same character as the key: it is checked in the same places, but for a grid and
    its cells in WPF and Windows Forms (``_GRID_CELL_ROLES``), which take the text into the box a cell opens
    (A1-2-1). A letter typed into a text field never gets here (``is_access_key_press``), nor one typed into a
    password field (the password rule asks first). Elsewhere a letter alone presses no control but in an open
    menu, whether the controls it could press are known or not."""
    role = "" if element is None else element.role.casefold()
    if _dialog_like(window, element):
        return role not in _LETTER_TAKING_ROLES
    if window is not None:
        classes = _classes(window)
        if any(part.startswith(_WPF_CLASS) for part in classes):
            return role not in (_WPF_LETTER_TAKING_ROLES | _GRID_CELL_ROLES if typed else _WPF_LETTER_TAKING_ROLES)
        if any(part.startswith(_FORMS_CLASS) for part in classes):
            return role not in (_LETTER_TAKING_ROLES | _GRID_CELL_ROLES if typed else _LETTER_TAKING_ROLES)
    browser = window is not None and window.app.casefold().removesuffix(".exe") in _BROWSER_APPS
    return role in _BUTTON_ROLES and not browser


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
_NOTATION_MARKS = frozenset("【】〖〗⏎↵↲↩⮐⮑⤶⤷⤦" "⦗⦘〔〕〘〙⟦⟧〚〛⟬⟭❲❳" "⎆⌤⤵↳↰↱↴↪")
#: What the questions put where unknown text goes in (［クリップボードの内容］, ［選択中の文字列］): typed or
#: pasted text that reads the same between square brackets has its brackets shown as U+FFFD.
_PLACEHOLDER_WORDS = frozenset({S.CLIPBOARD_PLACEHOLDER[1:-1], S.SELECTION_PLACEHOLDER[1:-1]})
#: Characters that show nothing although they are no white space (Hangul fillers, the blank Braille pattern).
_BLANK_LETTERS = frozenset("ᅟᅠㅤﾠ⠀")


def _imitates_notation(ch: str) -> bool:
    return ch in _NOTATION_MARKS or any(c in _NOTATION_MARKS for c in unicodedata.normalize("NFKC", ch))


def _placeholder_brackets(text: str) -> set[int]:
    """The positions of the square brackets around text that reads like a placeholder of the questions
    (「［クリップボードの内容］」, "[ 選択中の文字列 ]", in half-width forms too)."""
    found: set[int] = set()
    for start, ch in enumerate(text):
        if unicodedata.normalize("NFKC", ch) != "[":
            continue
        for end in range(start + 1, min(len(text), start + 40)):
            if unicodedata.normalize("NFKC", text[end]) == "]":
                if "".join(unicodedata.normalize("NFKC", text[start + 1:end]).split()) in _PLACEHOLDER_WORDS:
                    found.update((start, end))
                break
    return found


def _blank_name(ch: str) -> str:
    """How a question names a blank at the start or end of a line, where it could not be seen ("" for
    other characters): "Space", 全角スペース (U+3000), 特殊な空白 (the other spaces and blank letters)."""
    if ch == " ":
        return "Space"
    if ch == "　":
        return S.BLANK_IDEOGRAPHIC_SPACE
    if unicodedata.category(ch) == "Zs" or ch in _BLANK_LETTERS:
        return S.BLANK_OTHER
    return ""


def _blank_run(run: str) -> str:
    """Blanks shown by name in the key notation: 【Space×2】【全角スペース】."""
    shown = []
    for name, group in itertools.groupby(run, key=_blank_name):
        count = len(list(group))
        shown.append(f"【{name}】" if count == 1 else f"【{name}×{count}】")
    return "".join(shown)


def _show_edge_spaces(text: str) -> tuple[str, bool, bool]:
    """``text`` (the lines of a question) with the blanks at the start and the end of each line shown by
    name (【Space】, 【全角スペース】, 【特殊な空白】): there they could not be seen (a lone Space that pages
    through ``more``). Also whether a space, and whether another blank, was shown so."""
    lines, spaces, others = [], False, False
    for line in text.split("\n"):
        end = "⏎" if line.endswith("⏎") else ""
        body = line[: len(line) - len(end)]
        lead = 0
        while lead < len(body) and _blank_name(body[lead]):
            lead += 1
        trail = len(body)
        while trail > lead and _blank_name(body[trail - 1]):
            trail -= 1
        edges = body[:lead] + body[trail:]
        if edges:
            spaces = spaces or " " in edges
            others = others or any(ch != " " for ch in edges)
            body = _blank_run(body[:lead]) + body[lead:trail] + _blank_run(body[trail:])
        lines.append(body + end)
    return "\n".join(lines), spaces, others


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
    marks: bool = False  # typed or pasted marks that look like the key notation or a placeholder, shown as U+FFFD
    blanks: bool = False  # blanks other than spaces at the edge of a line, shown by name (【全角スペース】)
    selection: bool = False  # Shift+Insert in an X11 terminal: the selection goes in
    menu_paste: bool = False  # a key that may choose 「貼り付け」 in an open menu

    @property
    def asks(self) -> bool:
        return bool(self.entered or self.runs or self.pasted or self.menu_paste)


def _render_input(
    steps: Sequence[str | KeyCombo], *, password: bool, commands: bool, clipboard: str | None,
    window: WindowInfo | None = None, element: ElementInfo | None = None, in_menu: bool = False,
) -> _Input:
    """What ``steps`` put in ``window`` (``element``: its focused control), as one question shows it.
    What a key pastes depends on the window (``_paste_kind``: the X11 selection, which is not known, or
    Tera Term's Alt+V and Alt+R). ``in_menu``: a menu is open at the start; a key that may choose one of
    its entries there or after a key that may open one (``opens_menu``) sets ``menu_paste`` (the menu
    is taken to stay open: a run that closes it is rare and costs one line too many)."""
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
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        brackets = _placeholder_brackets(text)
        for index, ch in enumerate(text):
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
                elif index in brackets or _imitates_notation(ch):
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
        menu = menu or opens_menu(combo, window, element)
        kind = _paste_kind(combo, window, element)
        if kind == "selection":
            out.pasted = out.selection = True
            put(S.SELECTION_PLACEHOLDER)
        elif kind is not None:
            out.pasted = True
            if clipboard is None:
                out.clipboard_unknown = True
                put(S.CLIPBOARD_PLACEHOLDER)
            else:
                put_text(clipboard, typed=False)
            if kind == "clipboard+enter":  # Tera Term's Alt+R: Enter after the paste
                out.runs = True
                put("⏎\n")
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
    out.text, spaces, out.blanks = _show_edge_spaces("".join(pieces).rstrip("\n"))
    out.keys = out.keys or spaces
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
        clipboard: str | None = None, controls: Sequence[ElementInfo] | None = (),
        paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None, typed: str = "",
    ) -> Verdict:
        """A key press in ``window`` (the window that gets the keys), with ``element`` the
        control that has the focus there (None if unknown), ``clipboard`` its text if known
        (shown when the key pastes), ``controls`` what an access key can press there
        (``backend.access_key_controls()``, passed when ``access_keys_matter``: a list is
        complete, ``[]`` = nothing to press; None = not known) and ``paste_into`` the target of
        the menu now being used (see ``check_click``).

        While a menu is open (the focus is on a menu entry, or ``paste_into`` is passed and the
        focus is not in a text field), Enter, Space and a letter choose one of its entries: they
        get the test of a click on that entry, before the terminal rules, so that 「貼り付け」 chosen
        with keys gets the question of Ctrl+V and 「開く」 on a program the question of a double
        click. A letter chooses the entry whose access key it is, else an entry whose name starts
        with it (Windows and the shell's menus do that; every such entry is tested). When the entry cannot
        be told (no ``controls``, or no access key reported for a Paste or Open entry) it is asked
        about as if it were that entry. When the focus is reported in the very text field the menu
        was opened on (``_menu_may_still_be_open``), a key into a terminal, a command box or a
        password field also shows what 「貼り付け」 would put in. Keys that open or walk a menu need no
        question by themselves.

        ``controls`` None (the backend could not tell what an access key presses): a key that may
        press one (Alt and a letter outside a terminal, a letter in an open menu or where a dialog's
        buttons take it) asks 「… キーを押します」, saying what could not be read. A letter alone
        elsewhere presses no control, whatever ``controls`` holds (``access_keys_matter``).

        In a terminal, a command box or a password field this is ``check_keyboard`` for the one
        key; the executor asks once for a whole run of keys with ``check_keyboard`` instead.
        In the message box of a chat or mail app the keys that send the message ask
        「メッセージを送信します」 with what is in the box; so do they in such an app when the focused
        control cannot be told (``element`` None, or no control: ``_focus_unknown``), the question
        saying that the box could not be read, and in a mail app wherever the focus is but in a text
        box that is no message box (a search box). Enter in VS Code's quick input opened from its
        integrated terminal runs the highlighted entry, which may paste into the terminal
        (``in_terminal_palette``, ``_palette_enter_verdict``); text keys there filter its list. In VS
        Code where the focus cannot be told it may be that terminal: Enter and the paste keys get the
        question of input there (``_code_focus_unknown``).

        ``typed``: what was put into ``element`` right before the key, where the control cannot be read
        (the executor passes the text of a ``type`` action for the Enter of its final line break, pasted
        line breaks included): the question shows it with the key, as what is sent or run."""
        return self._check_key(
            combo, window, element, clipboard=clipboard, controls=controls, paste_into=paste_into, typed=typed
        )

    def _check_key(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None, *, clipboard: str | None,
        controls: Sequence[ElementInfo] | None = (),
        paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None, typed: str = "",
        keys: Sequence[KeyCombo] = (),
    ) -> Verdict:
        """``check_key``; ``typed``: what ``check_keyboard`` typed into ``element`` before this key, ``keys``:
        the other keys it pressed there before it (what they changed is not known)."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        special = _special_key(combo)
        if special is not None:
            return special
        mods = set(combo.modifiers)
        if combo.key == "delete" and "shift" in mods and "ctrl" not in mods:
            return Verdict("confirm", S.CONFIRM_PERMANENT_DELETE, S.CONFIRM_PERMANENT_DELETE_DETAIL)
        if in_terminal_palette(window, element, paste_into):
            assert paste_into is not None
            if _is_text_key(combo):
                return ALLOW  # typed into its box (also with a row reported as the focus): it filters the list
            if combo.key == "enter" and "win" not in mods:  # VS Code's quick input accepts with Ctrl, Alt or Shift too
                verdict = self._palette_enter_verdict(window, element, paste_into, clipboard, typed=typed, keys=keys)
                return verdict or ALLOW
            # Other keys get the rules below, not those of a menu's letters: Alt and a letter goes to VS Code
        elif _in_menu(element, paste_into):
            verdict = self._menu_key_verdict(combo, window, element, controls, clipboard=clipboard, paste_into=paste_into)
            if verdict is not None:
                return verdict
        if (element is not None and element.is_password) or takes_commands(window, element):
            in_menu = _menu_may_still_be_open(window, element, paste_into)
            verdict = self._input_verdict([combo], window, element, clipboard, in_menu=in_menu)
            if not verdict.allowed:
                return verdict
        else:
            send = self._send_verdict(combo, window, element, typed)
            if send is not None:
                return send
            if _code_focus_unknown(window, element) and "win" not in mods and (
                _runs_line(combo, commands=True) or is_paste_combo(combo, window)
            ):  # E: the focus may be VS Code's integrated terminal, where this runs the line or pastes
                return self._input_verdict([typed, combo] if typed else [combo], window, element, clipboard)
            if combo.key in ("enter", "space"):
                return self.check_activate(element, window, key=combo.key, clipboard=clipboard, paste_into=paste_into)
        if not is_access_key_press(combo, element):
            return ALLOW
        if controls is None:
            return self._unknown_key_verdict(combo, window, element) or ALLOW
        if controls and ("alt" in mods or _buttons_take_letters(window, element)):  # as ``_unknown_key_verdict``
            return self._access_key_verdict(
                combo, window, element, controls, clipboard=clipboard, paste_into=paste_into
            )
        return ALLOW

    def check_keyboard(
        self, steps: Sequence[str | KeyCombo], window: WindowInfo | None, element: ElementInfo | None = None, *,
        clipboard: str | None = None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
    ) -> Verdict:
        """One question for a run of keyboard input into one window: ``steps`` are typed texts
        (str) and key presses (KeyCombo, repeats written out), in order; ``element`` is the
        focused control at the start, ``clipboard`` the clipboard text if known (None when
        unknown or protected), ``paste_into`` the target of a menu open at the start (see
        ``check_click``).

        Meant for a terminal, a command box or a password field (S4: one question per batch and
        window). The question shows everything the run puts in, in full: typed and pasted text,
        ⏎ where a line runs (Enter, Ctrl+M, Ctrl+J, Ctrl+O, a typed line break, Tera Term's Alt+R),
        other keys in 【 】 (【Ctrl+U】, 【↑×2】), blanks at the start or end of a line by name
        (【Space】, 【全角スペース】, 【特殊な空白】); typed or pasted marks that look like this notation
        (【, ⏎, ⦗ ...) or like a placeholder (［クリップボードの内容］) are shown as U+FFFD, so typed text
        can never pass for a key; in a password field typed characters are shown as ●. In an X11
        terminal one of Shift+Insert and Ctrl+Shift+Insert pastes the selection, shown as
        ［選択中の文字列］. When the run opens a menu (``opens_menu``: Alt+Space, Shift+F10, the menu
        key, Alt, F10, Alt and a letter in a terminal with a menu bar, a command palette) or starts
        in one, a later key may choose 「貼り付け」 there: the question then also shows what that would
        paste. A run of navigation keys alone is allowed. More than ``PREVIEW_LIMIT`` characters are
        refused (``FOR_MODEL_INPUT_TOO_LONG``) instead of being cut. Win+L and Ctrl+Alt+Delete are
        refused anywhere in the run. Elsewhere the first non-allow verdict of ``check_type`` and
        ``check_key`` for the steps is returned, a typed line break counting as Enter on
        ``element`` (there the focus moves, so the executor checks each action as it comes); a key
        that opens a menu makes the next keys choose its entries (the menu's target: ``element``)
        until one of them chooses one. VS Code's quick input stays open while its list is filtered
        (``in_terminal_palette``).
        """
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        for step in steps:
            special = _special_key(step) if isinstance(step, KeyCombo) else None
            if special is not None:
                return special
        if (element is not None and element.is_password) or takes_commands(window, element):
            in_menu = _in_menu(element, paste_into) or _menu_may_still_be_open(window, element, paste_into)
            return self._input_verdict(steps, window, element, clipboard, in_menu=in_menu)
        typed = ""  # what the steps typed so far (a message box sends it with what was in it)
        keys: list[KeyCombo] = []  # the other keys pressed so far
        menu = paste_into  # the target of the menu that is open, if one is
        for step in steps:
            chooses = menu is not None and not in_terminal_palette(window, element, menu) and _in_menu(element, menu)
            if isinstance(step, str):
                verdict = self._check_type(
                    step, window, element, before=typed, keys=tuple(keys), paste_into=menu, clipboard=clipboard
                )
                typed += step
                chooses = chooses and bool(step)
                if verdict.allowed and ("\n" in step or "\r" in step):
                    verdict = self._check_key(_ENTER, window, element, clipboard=clipboard)
            else:
                verdict = self._check_key(
                    step, window, element, clipboard=clipboard, paste_into=menu, typed=typed, keys=tuple(keys)
                )
                character = _typed_character(step)
                typed += character
                if not character:
                    keys.append(step)
                chooses = chooses and _chooses_entry(step)
            if not verdict.allowed:
                return verdict
            if isinstance(step, KeyCombo) and opens_menu(step, window, element):
                menu = (window, element)
            elif chooses:
                menu = None  # the entry is chosen: the menu has closed (or a submenu opened)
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

    def check_type(
        self, text: str, window: WindowInfo | None, element: ElementInfo | None = None, *,
        paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None, clipboard: str | None = None,
    ) -> Verdict:
        """Typing ``text`` (a final line break is Enter). In a terminal, a command box or a
        password field it is asked about with everything shown (``check_keyboard``). In the
        message box of a chat app a line break sends the message (「メッセージを送信します」), also
        where the focused control cannot be told (``_focus_unknown``). ``paste_into``: the target of
        the menu now open (see ``check_click``); there the first character chooses an entry, as the
        key it is typed with (``check_key``). In VS Code's quick input opened from its integrated
        terminal (``in_terminal_palette``) text filters the list and a line break runs the highlighted
        entry, as Enter does there (``clipboard``, its text if known, is shown when that may paste); in
        VS Code where the focus cannot be told a line break may run the line in that terminal
        (``_code_focus_unknown``)."""
        return self._check_type(text, window, element, paste_into=paste_into, clipboard=clipboard)

    def _check_type(
        self, text: str, window: WindowInfo | None, element: ElementInfo | None, *, before: str = "",
        keys: Sequence[KeyCombo] = (), paste_into: tuple[WindowInfo | None, ElementInfo | None] | None = None,
        clipboard: str | None = None,
    ) -> Verdict:
        """``check_type``; ``before``: what ``check_keyboard`` typed into ``element`` before ``text``, ``keys``:
        the other keys it pressed there before it."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if (element is not None and element.is_password) or takes_commands(window, element):
            in_menu = _in_menu(element, paste_into) or _menu_may_still_be_open(window, element, paste_into)
            return self._input_verdict([text], window, element, None, in_menu=in_menu)
        if in_terminal_palette(window, element, paste_into):
            assert paste_into is not None
            lines = text.replace("\r\n", "\n").replace("\r", "\n")
            if "\n" not in lines:
                return ALLOW  # it filters the list
            head, _, rest = lines.partition("\n")
            if rest:  # the entry runs, and the rest goes where the focus goes then: back to the terminal, likely
                target_window, target = paste_into
                return self._input_verdict([before + text], target_window, target, clipboard, in_menu=True)
            verdict = self._palette_enter_verdict(window, element, paste_into, clipboard, typed=before + head, keys=keys)
            return verdict or ALLOW
        if text and _in_menu(element, paste_into):
            first = _key_for(text[0])
            if first is not None:
                verdict = self._menu_key_verdict(first, window, element, (), clipboard=None, paste_into=paste_into)
                if verdict is not None:
                    return verdict
        if ("\n" in text or "\r" in text) and _code_focus_unknown(window, element):
            return self._input_verdict([before + text], window, element, None)  # E: it may be the terminal
        found = _message_app(window)
        box = None if _focus_unknown(element) else element  # a focus that cannot be told may be the message box
        if ("\n" in text or "\r" in text) and found is not None and found[0] == "chat" and (box is None or _is_message_box(box)):
            sent = (before + text).replace("\r\n", "\n").replace("\r", "\n")
            return self._message_verdict(window, box, sent[: sent.rindex("\n")].rstrip("\n"))  # up to the last line break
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
        was right-clicked, or that had the keyboard focus when the menu was opened with a key that
        opens one (``opens_menu``), and its window. It serves two rules. Choosing "Paste" in the
        menu pastes there, so that is asked about like Ctrl+V when it is a terminal, a command box
        or a password field (Tera Term's 「貼り付け<CR>」 also presses Enter; a command palette's row
        named Paste, a list item, counts: ``_is_palette_paste_row``; a click on a part of an entry,
        which does not tell which entry it is, asks too: ``_entry_part_verdict``). In the menu of a
        program item in a file view or in a file dialog's list, 「開く」 / "Open" (and the like: 「作成者
        モードで開く」, "Run with PowerShell 7") starts the program, so it is asked about like a double
        click on it; another entry of that menu that is not an everyday one (``_HARMLESS_ENTRY_WORDS``:
        コピー, 名前の変更, プロパティ ...) may start it too (the entries of 「プログラムから開く」 open it
        with the program they name) and asks 「「…」を選びます」. Without it, the window under the
        pointer is assumed for Paste, and Open asks nothing."""
        blocked = self.check_window(window)
        if not blocked.allowed:
            return blocked
        if button in ("right", "middle") and (is_terminal(window) or _is_integrated_terminal(window, element)):
            return self._click_paste_verdict(window, button, clipboard)
        if button == "right":
            return ALLOW  # a context menu; what is chosen in it is checked when it is pressed
        return self._press_verdict(element, window, clicks=clicks, clipboard=clipboard, paste_into=paste_into, click=True)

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
        click: bool = False,
    ) -> Verdict:
        """Pressing ``element`` in ``window`` (a click, Enter or Space, an access key).
        ``paste_into``: the target of the menu ``element`` belongs to (see ``check_click``), for
        its Paste entry and for the entries of a program item's menu; ``click``: a click, which may
        hit a part of an entry instead of the entry (``_entry_part_verdict``)."""
        if element is not None and (_is_paste_item(element) or _is_palette_paste_row(element, paste_into)):
            target_window, target = paste_into if paste_into is not None else (window, None)
            blocked = self.check_window(target_window)
            if not blocked.allowed:
                return blocked
            # A menu's target in VS Code whose control could not be told may be its terminal (_may_take_commands);
            # with no menu the window itself is meant, whatever has its focus.
            commands = _may_take_commands(target_window, target) if paste_into is not None else takes_commands(target_window, None)
            if (target is not None and target.is_password) or commands:
                steps = [_PASTE, _ENTER] if _pastes_and_enters(element) else [_PASTE]
                return self._input_verdict(steps, target_window, target, clipboard)
        if click and paste_into is not None:
            part = self._entry_part_verdict(element, window, paste_into, clipboard)
            if part is not None:
                return part
        if element is None:
            return ALLOW
        if paste_into is not None:
            target_window, target = paste_into
            program = _menu_program(target_window, target)
            if program is not None:  # the menu of a program item: an entry may start it
                assert target is not None
                blocked = self.check_window(target_window)
                if not blocked.allowed:
                    return blocked
                if _is_open_entry(element):  # 開く starts it, like a double click
                    return self._program_verdict(target, program)
                if (
                    element.role.casefold() in ("menuitem", "text") and _entry_text(element)
                    and not _is_harmless_entry(element) and risky_word_in(element.name) is None
                ):
                    return Verdict(
                        "confirm", S.CONFIRM_PROGRAM_MENU_ENTRY.format(name=_flat(element.name, middle=True)),
                        S.CONFIRM_PROGRAM_MENU_ENTRY_DETAIL.format(target=self._program_shown(target, program)),
                    )
        if (clicks >= 2 or enter) and _is_file_view(window):
            item = _program_item(element)
            if item is not None:
                return self._program_verdict(element, item)
        return self._control_verdict(element)

    def _menu_key_verdict(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None,
        controls: Sequence[ElementInfo] | None, *,
        clipboard: str | None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None,
    ) -> Verdict | None:
        """A key while a menu is open: Enter, Space and a letter choose an entry (the test of a
        click on it, ``paste_into or (window, None)`` being the menu's target); None for the
        keys that choose nothing (and for an entry that cannot be told and would do nothing
        special): the ordinary rules decide those. A letter chooses the entries whose access key
        it is, else those whose name starts with it."""
        target = paste_into or (window, None)
        if combo.key in ("enter", "space") and _chooses_entry(combo):
            if element is not None and element.role.casefold() == "menuitem":
                return self.check_activate(element, window, key=combo.key, clipboard=clipboard, paste_into=target)
            return self._unknown_entry_verdict(target, clipboard)
        if not _is_menu_letter(combo):
            return None
        if controls is None:  # what the menu holds could not be read
            return self._unknown_entry_verdict(target, clipboard) or self._unknown_key_verdict(
                combo, window, element, entry=True
            )
        entries = [c for c in controls if c.enabled and c.role.casefold() == "menuitem"]
        if not entries:
            return self._unknown_entry_verdict(target, clipboard)
        letter = combo.key.casefold()
        chosen = [entry for entry in entries if _access_key(entry) == letter]
        if not chosen:  # no access key is the letter: Windows (and the shell's menus) choose by the first letter
            chosen = [entry for entry in entries if _first_letter(entry) == letter]
        for entry in chosen:
            verdict = self._press_verdict(entry, window, clipboard=clipboard, paste_into=target)
            if not verdict.allowed:
                return verdict
        if not chosen and any(not _access_key(e) and (_is_paste_item(e) or _is_open_entry(e)) for e in entries):
            return self._unknown_entry_verdict(target, clipboard) or ALLOW  # that entry may be the one
        return ALLOW

    def _unknown_entry_verdict(
        self, target: tuple[WindowInfo | None, ElementInfo | None], clipboard: str | None, *,
        note: str = S.MENU_KEY_PASTE_NOTE,
    ) -> Verdict | None:
        """A key that chooses an entry of an open menu without knowing which: asked about as
        「貼り付け」 when the menu's target takes commands or is a password field (in Tera Term also as
        「貼り付け<CR>」), as 「開く」 when it is a program in a file view or a file dialog; else None.
        ``note`` says why the entry is not known (a click: ``MENU_CLICK_PASTE_NOTE``)."""
        target_window, item = target
        blocked = self.check_window(target_window)
        if not blocked.allowed:
            return blocked
        if (item is not None and item.is_password) or _may_take_commands(target_window, item):
            paste = self._input_verdict([_PASTE], target_window, item, clipboard)
            if paste.kind != "confirm":
                return paste
            notes = [note] + ([S.MENU_PASTE_CR_NOTE] if _is_tera_term(target_window) else [])
            return replace(paste, detail="\n".join([paste.detail, *notes]))
        program = _menu_program(target_window, item)
        if program is not None:
            assert item is not None
            opening = self._program_verdict(item, program)
            return replace(opening, detail=opening.detail + "\n" + S.MENU_KEY_OPEN_NOTE)
        return None

    def _entry_part_verdict(
        self, element: ElementInfo | None, window: WindowInfo | None,
        paste_into: tuple[WindowInfo | None, ElementInfo | None], clipboard: str | None,
    ) -> Verdict | None:
        """C: a click, while a menu is open, on what may be a part of one of its entries rather than an
        entry (``_ENTRY_PART_ROLES``: a piece of a row's label in VS Code's palette, the text of an entry
        drawn with XAML, an icon, no control that could be read): in a window with no title (a menu's own
        pop-up), where no window was told, or in the target's window when the menu may be a palette drawn
        there (``_palette_in_window``). When the menu's target takes commands or is a password field that
        entry may be 「貼り付け」: a part named like Paste gets the question of that entry, another the
        question of an entry that cannot be told (``MENU_CLICK_PASTE_NOTE``). None otherwise: a list item
        is a whole row and is told by its name, a click outside the menu closes it (a context menu's
        pop-up is a window of its own), and the menu of a program item has its own rules
        (``_press_verdict``)."""
        if element is not None and element.role.casefold() not in _ENTRY_PART_ROLES:
            return None
        target_window, target = paste_into
        if not ((target is not None and target.is_password) or _may_take_commands(target_window, target)):
            return None
        if window is not None and window.title.strip() and not (
            target_window is not None and window.handle == target_window.handle and _palette_in_window(target_window, target)
        ):
            return None
        if element is not None and _is_paste_name(element):
            blocked = self.check_window(target_window)
            if not blocked.allowed:
                return blocked
            steps = [_PASTE, _ENTER] if _pastes_and_enters(element) else [_PASTE]
            return self._input_verdict(steps, target_window, target, clipboard)
        return self._unknown_entry_verdict(paste_into, clipboard, note=S.MENU_CLICK_PASTE_NOTE)

    def _palette_enter_verdict(
        self, window: WindowInfo | None, element: ElementInfo | None,
        paste_into: tuple[WindowInfo | None, ElementInfo | None], clipboard: str | None, *,
        typed: str = "", keys: Sequence[KeyCombo] = (),
    ) -> Verdict | None:
        """Enter in VS Code's quick input opened from its integrated terminal (``in_terminal_palette``): it
        runs the highlighted entry. ``typed`` and ``keys``: what was typed and the other keys pressed there
        before it in the same check. By where the focus is:

        - a row: that row runs, as a click on it would (a row named Paste, "Terminal: Paste into Active
          Terminal", asks as 「貼り付け」: ``_is_palette_paste_row``; another row nothing). After typing or
          another key a different row may be highlighted: asked like a key that chooses an unknown entry
          of the terminal's menu;
        - the box: its text tells what the list holds. Only commands (">": the command palette) can
          paste; files (Quick Open), symbols and lines cannot (B: every Enter asked, also in the editor
          a command moved the focus to). Commands, or text that could not be read or that a key changed:
          asked like a key that chooses an unknown entry of the terminal's menu;
        - no control that can be told: the quick input may have closed, and Enter may run the terminal's
          line as well as choose a command: one question shows both, with what was typed.

        None: nothing to ask."""
        if _code_focus_unknown(window, element):
            steps: list[str | KeyCombo] = [typed, _ENTER] if typed else [_ENTER]
            return self._input_verdict(steps, window, element, clipboard, in_menu=True)
        assert element is not None
        if element.role.casefold() == "listitem":
            if typed or keys:
                return self._unknown_entry_verdict(paste_into, clipboard)
            verdict = self._press_verdict(element, window, enter=True, clipboard=clipboard, paste_into=paste_into)
            return None if verdict.allowed else verdict
        changed = any(key.key not in _LIST_KEYS or key.modifiers for key in keys)  # ↑↓ move the highlight only
        if element.value is not None and not changed:
            text = unicodedata.normalize("NFKC", element.value + typed)
            # A typed ">" counts wherever it is: the caret may have stood at the start of the box.
            if not text.lstrip().startswith(">") and ">" not in unicodedata.normalize("NFKC", typed):
                return None  # Quick Open: a file, a symbol, a line; nothing pastes
        return self._unknown_entry_verdict(paste_into, clipboard)

    def _unknown_key_verdict(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None, *, entry: bool = False,
    ) -> Verdict | None:
        """F5: a key that may press a control through its access key while the backend could not tell
        which controls it can press (``controls`` None): Alt and a letter (not in a terminal, where it
        goes to the shell), a letter where a dialog's buttons take it (``_buttons_take_letters``), a
        letter in an open menu (``entry``). A plain question naming the key and the window; None when
        the key presses no control."""
        if not entry:
            if "alt" in combo.modifiers:
                if (is_terminal(window) or _is_integrated_terminal(window, element)) and not _dialog_like(window, element):
                    return None  # the shell's own keys (Alt+F, Alt+B), or a terminal's menu bar (``opens_menu``)
            elif not _buttons_take_letters(window, element):
                return None
        key = combo.display()
        detail = S.CONFIRM_KEY_UNKNOWN_ENTRY_DETAIL if entry else S.CONFIRM_KEY_UNKNOWN_BUTTON_DETAIL
        return Verdict("confirm", S.CONFIRM_KEY_UNKNOWN.format(key=key), detail.format(window=_window_name(window), key=key))

    def _send_verdict(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None, typed: str,
    ) -> Verdict | None:
        """A key that sends the message in the message box of a chat app (Enter, Ctrl+Enter, and
        the app's own: ``_MORE_SEND_KEYS``) or a mail app (Ctrl+Enter, Alt+S, also with Shift: an
        access key ignores it); None for other keys and boxes. Where the control that gets the keys
        cannot be told (``_focus_unknown``) it may be the message box: the key is asked about too,
        the question saying that the box could not be read (V1-16: Enter sent a chat message with
        no question while UI Automation reported no focused element). A mail app sends the mail
        being written at its keys wherever the focus is in that window, on a toolbar button or an
        attachment too (F): asked there as well, saying that Ctrl+Enter may press that control
        instead when pressing it would ask. Not in a text box that is no message box (a search box,
        an address box), nor in a dialog box (its own buttons take Alt and a letter)."""
        found = _message_app(window)
        if found is None:
            return None
        kind, service = found
        mods = set(combo.modifiers)
        if combo.key == "enter":
            sends = (mods <= {"ctrl"} or mods == _MORE_SEND_KEYS.get(service)) if kind == "chat" else mods == {"ctrl"}
        else:
            sends = kind == "mail" and combo.key == "s" and mods in ({"alt"}, {"alt", "shift"})
        if not sends:
            return None
        box = None if _focus_unknown(element) else element
        if box is None or _is_message_box(box, kind):
            return self._message_verdict(window, box, typed, kind=kind)
        if kind != "mail" or box.role.casefold() in _TEXT_ROLES or _is_file_dialog(window):
            return None
        verdict = self._message_verdict(window, None, typed, kind=kind)  # a control, not the mail: nothing to show
        if combo.key == "enter" and self._control_verdict(box).kind == "confirm":
            note = S.SEND_KEY_PRESSES_NOTE.format(name=_flat(box.name, middle=True))
            verdict = replace(verdict, detail=f"{verdict.detail}\n{note}")
        return verdict

    def _message_verdict(
        self, window: WindowInfo | None, element: ElementInfo | None, typed: str, *, kind: str = "chat",
    ) -> Verdict:
        """「メッセージを送信します」 with what is sent: the box's text (if it could be read) and
        ``typed``, what is typed into it before it is sent. In a mail's other fields (its subject,
        its recipients) the whole mail is sent: the question says so instead of showing the field.
        ``element`` None: the control with the keys could not be told (``_focus_unknown``); the
        batch card cannot show what such a box holds, so it never answers the question
        (``batch_may_cover``; the executor's ``_card_shows_message`` refuses it as well). Nor does it
        answer for the whole mail sent from a field other than its body: the card shows only that
        field (R3-MAIL-CARD)."""
        name = _window_name(window)
        if kind == "mail" and not _is_mail_body(element):
            detail = S.CONFIRM_SEND_MAIL_DETAIL.format(window=name)
        else:
            value = element.value if element is not None else None
            known = value if value is not None and value.strip() else ""
            if not known and not typed:  # an empty box may still send an attachment: asked, saying so
                empty = S.CONFIRM_SEND_MESSAGE_UNREAD if value is None else S.CONFIRM_SEND_MESSAGE_EMPTY
                detail = empty.format(window=name)
            else:
                detail = S.CONFIRM_SEND_MESSAGE_DETAIL.format(window=name, text=_preview(known + typed))
                if value is None:  # something was typed (else the question above), the box could not be read
                    detail += "\n" + S.SEND_MESSAGE_MORE_NOTE
        coverable = element is not None and (kind != "mail" or _is_mail_body(element))
        return Verdict("confirm", S.CONFIRM_SEND_MESSAGE, detail, batch_may_cover=coverable)

    def _access_key_verdict(
        self, combo: KeyCombo, window: WindowInfo | None, element: ElementInfo | None,
        controls: Sequence[ElementInfo], *,
        clipboard: str | None, paste_into: tuple[WindowInfo | None, ElementInfo | None] | None,
    ) -> Verdict:
        """A letter or Alt+letter presses the control whose access key it is (``access_key_targets``: no
        entry of a menu bar for a letter alone): the same test as a click on that control."""
        for control in access_key_targets(combo, controls, element, paste_into):
            verdict = self._press_verdict(control, window, clipboard=clipboard, paste_into=paste_into)
            if not verdict.allowed:
                return verdict
        return ALLOW

    def _program_shown(self, element: ElementInfo, item: str) -> str:
        shown = _flat(item, 120, middle=True)
        if element.item_type.strip():
            shown = S.ITEM_WITH_TYPE.format(name=shown, type=_flat(element.item_type, 40))
        return shown

    def _program_verdict(self, element: ElementInfo, item: str) -> Verdict:
        shown = self._program_shown(element, item)
        return Verdict("confirm", S.CONFIRM_OPEN_PROGRAM, S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=shown))

    def _input_verdict(
        self, steps: Sequence[str | KeyCombo], window: WindowInfo | None, element: ElementInfo | None, clipboard: str | None,
        *, in_menu: bool = False,
    ) -> Verdict:
        """The question for input into a terminal, a command box or a password field. ``in_menu``: a
        menu may be open at the start (also when the focus is on a menu entry)."""
        password = element is not None and element.is_password
        commands = not password
        in_menu = in_menu or (element is not None and element.role.casefold() in _MENU_ROLES)
        run = _render_input(
            steps, password=password, commands=commands, clipboard=clipboard, window=window, element=element,
            in_menu=in_menu,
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
            if _is_tera_term(window):
                lines.append(S.MENU_PASTE_CR_NOTE)
            entered += menu.entered
            run.pasted = True
            run.pasted_breaks = run.pasted_breaks or menu.pasted_breaks
            run.keys = run.keys or menu.keys
            run.marks = run.marks or menu.marks
            run.blanks = run.blanks or menu.blanks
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
        if run.blanks:
            lines.append(S.INPUT_BLANKS_NOTE)
        if run.clipboard_unknown:
            lines.append(S.INPUT_CLIPBOARD_NOTE)
        if run.selection:
            lines.append(S.INPUT_SELECTION_NOTE)
        if run.masked:
            lines.append(S.INPUT_MASK_NOTE)
        if _code_focus_unknown(window, element):  # E: VS Code, where the keys may go to its terminal or elsewhere
            lines.append(S.INPUT_FOCUS_UNKNOWN_NOTE)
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
            if run.blanks:
                detail += "\n" + S.INPUT_BLANKS_NOTE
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
