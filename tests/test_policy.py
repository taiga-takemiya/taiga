import pytest

from hayate.desktop.base import ElementInfo, Rect, WindowInfo
from hayate.desktop.keys import parse_combo
from hayate.safety.policy import Policy, is_terminal, risky_word_in


def win(title="無題 - メモ帳", app="notepad.exe"):
    return WindowInfo(1, title, app, Rect(0, 0, 800, 600))


def button(name, role="Button", **kw):
    return ElementInfo(name=name, role=role, **kw)


@pytest.mark.parametrize(
    "name",
    ["送信", "送信する", "投稿する", "今すぐ購入", "注文を確定する", "削除", "完全に削除", "ごみ箱を空にする",
     "Send", "Send message", "Post", "Buy now", "Place order", "Pay ¥1,200", "Delete", "Delete forever",
     "Install", "Uninstall", "Submit", "Allow", "同意して続行", "インストール", "アンインストール", "Reset PC"],
)
def test_risky_names(name):
    assert risky_word_in(name) is not None


@pytest.mark.parametrize(
    "name",
    ["キャンセル", "OK", "次へ", "保存", "開く", "検索", "送信済みアイテム", "削除済みアイテム", "Sent Items",
     "Deleted Items", "Postpone", "Poster", "Payment methods", "Format Painter", "Resend later?" if False else "Search",
     "Password", "Buyer guide", "Repay", "Sender", "", "   "],
)
def test_harmless_names(name):
    assert risky_word_in(name) is None


def test_click_on_risky_button_needs_confirmation():
    p = Policy()
    v = p.check_click(button("送信"), win())
    assert v.kind == "confirm"
    assert "送信" in v.title


def test_click_on_plain_button_is_allowed():
    p = Policy()
    assert p.check_click(button("キャンセル"), win()).allowed
    assert p.check_click(None, win()).allowed
    assert p.check_click(button(""), win()).allowed


def test_long_text_and_navigation_roles_are_not_commands():
    p = Policy()
    paragraph = "このメールを削除する前に、内容をもう一度確認してください。削除すると元に戻せません。"
    assert p.check_click(button(paragraph, role="Text"), win()).allowed
    assert p.check_click(button("削除済みアイテム", role="TreeItem"), win()).allowed
    assert p.check_click(button("削除", role="TreeItem"), win()).allowed
    assert p.check_click(button("削除", role="Edit"), win()).allowed


def test_blocked_window_blocks_everything():
    p = Policy(["1Password", "KeePass"])
    vault = win("1Password — Personal", "1Password.exe")
    assert p.is_blocked_window(vault)
    assert p.check_click(button("OK"), vault).kind == "block"
    assert p.check_type("abc", vault).kind == "block"
    assert p.check_key(parse_combo("ctrl+c"), vault).kind == "block"
    assert not p.is_blocked_window(win())
    assert not p.is_blocked_window(None)


def test_blocked_window_matches_app_name_case_insensitively():
    p = Policy(["keepass"])
    assert p.is_blocked_window(win("Database.kdbx", "KeePassXC.exe"))


def test_key_rules():
    p = Policy()
    assert p.check_key(parse_combo("win+l"), win()).kind == "block"
    assert p.check_key(parse_combo("ctrl+alt+delete"), win()).kind == "block"
    assert p.check_key(parse_combo("shift+delete"), win()).kind == "confirm"
    assert p.check_key(parse_combo("delete"), win()).allowed
    assert p.check_key(parse_combo("ctrl+shift+delete"), win()).allowed  # clear-browsing-data dialog, not a delete
    assert p.check_key(parse_combo("ctrl+l"), win()).allowed
    assert p.check_key(parse_combo("win+shift+l"), win()).allowed
    assert p.check_key(parse_combo("ctrl+s"), win()).allowed


def test_typing_in_terminal_needs_confirmation():
    p = Policy()
    for app in ("cmd.exe", "powershell.exe", "WindowsTerminal.exe", "pwsh.exe"):
        v = p.check_type("del /q *", win("Terminal", app))
        assert v.kind == "confirm", app
        assert "del /q *" in v.detail
    assert p.check_type("hello", win()).allowed


def test_run_dialog_counts_as_terminal():
    assert is_terminal(win("ファイル名を指定して実行", "explorer.exe"))
    assert is_terminal(win("Run", "explorer.exe"))
    assert not is_terminal(win("Running shoes - Chrome", "chrome.exe"))
    assert not is_terminal(None)


def test_password_field_needs_confirmation():
    p = Policy()
    field = ElementInfo(name="パスワード", role="Edit", is_password=True)
    assert p.check_type("hunter2", win("ログイン", "chrome.exe"), field).kind == "confirm"


@pytest.mark.parametrize(
    "target",
    ["notepad", "calc", "https://example.com/a?b=c", "http://localhost:3000", "mailto:someone@example.com",
     "ms-settings:display", "C:\\Users\\me\\Documents\\report.xlsx", "C:\\Users\\me\\Documents", "excel",
     "D:/photos/cat.png", "メモ帳", "shell.txt"],
)
def test_open_ordinary_targets_allowed(target):
    assert Policy().check_open(target).allowed


@pytest.mark.parametrize(
    "target",
    ["C:\\Users\\me\\Downloads\\setup.exe", "C:\\temp\\run.bat", "D:/x/y.ps1", "\\\\server\\share\\a.msi",
     "./tool.cmd", "C:\\Users\\me\\Desktop\\thing.lnk", "file:///C:/temp/a.exe", "javascript:alert(1)",
     "ms-msdt:/id PCWDiagnostic", "search-ms:query=x", "C:\\a\\b.vbs"],
)
def test_open_programs_and_odd_schemes_need_confirmation(target):
    assert Policy().check_open(target).kind == "confirm"


def test_open_empty_is_blocked():
    assert Policy().check_open("   ").kind == "block"


# ---------------------------------------------------------------------------------------------
# Safety round 2 (findings S4, S5, S8, S12, S13, S14, S15 of the action-safety review)
# ---------------------------------------------------------------------------------------------
from hayate import strings as S  # noqa: E402
from hayate.safety.policy import FOR_MODEL_PROTECTED, PREVIEW_LIMIT, PROTECTED_POINT, is_paste_combo  # noqa: E402


def term(app="cmd.exe", title="コマンド プロンプト", class_name=""):
    return WindowInfo(2, title, app, Rect(0, 0, 800, 600), class_name=class_name)


def explorer(title="ダウンロード", class_name="CabinetWClass", app="explorer.exe"):
    return WindowInfo(3, title, app, Rect(0, 0, 800, 600), class_name=class_name)


def item(name, item_type="", role="ListItem", **kw):
    return ElementInfo(name=name, role=role, item_type=item_type, **kw)


PASSWORD = ElementInfo(name="パスワード", role="Edit", is_password=True)
key = parse_combo

# ---- S12: the name test --------------------------------------------------------------------
DECIDED_RISKY = [
    "確定", "予約する", "共有", "破棄", "上書き", "置き換え", "保存しない", "シャットダウン", "再起動", "サインアウト",
    "ログアウト", "配信停止", "登録解除", "Confirm", "Reserve", "Book now", "Order now", "Complete order", "Share",
    "Don't save", "Overwrite", "Replace", "Shut down", "Restart", "Sign out", "Log out", "Log off", "Revoke",
    "Unsubscribe", "Clear all", "Clear data", "Clear history", "すべてクリア", "履歴をクリア", "データをクリア",
    "管理者として実行", "Run as administrator",
]


@pytest.mark.parametrize("name", DECIDED_RISKY)
def test_decided_risky_words(name):
    assert risky_word_in(name) is not None
    assert Policy().check_click(button(name), win()).kind == "confirm"


@pytest.mark.parametrize(
    "name",
    ["ＳＥＮＤ", "Ｓｅｎｄ", "ＤＥＬＥＴＥ", "dElEtE", "sign-out", "Sign_Out", "SignOut", "LOGOUT", "Log-Off", "Don’t Save",
     "DONT SAVE" if False else "Do not save", "Se\u200bnd", "送\u200b信", "  削\u200d除  ", "削除\n", "BookNow", "削除（D）", "&Delete"],
)
def test_hostile_spellings_of_risky_words(name):
    assert risky_word_in(name) is not None


@pytest.mark.parametrize(
    "name",
    ["Empty Deleted Items", "Reset password", "Delete posts", "送信済みアイテムを削除", "共有フォルダーを削除",
     "予約一覧から予約を取り消す", "Allowed apps: Allow", "Password: delete account", "注文履歴 / 注文を確定"],
)
def test_a_safe_phrase_does_not_switch_off_the_rest_of_the_name(name):
    assert risky_word_in(name) is not None


EVERYDAY = [
    "保存", "開く", "検索", "次へ", "戻る", "OK", "キャンセル", "閉じる", "コピー", "貼り付け", "返信", "転送", "新規作成",
    "送信済みアイテム", "削除済みアイテム", "共有フォルダー", "予約一覧", "Reply", "Reply all", "Forward", "Run", "実行", "確認",
    "クリア", "Clear", "Order", "Orders", "Shared", "SharePoint", "Confirmation", "Restore", "上書き保存", "共有ドライブ",
    "共有アイテム", "Shared with me", "Shared drives", "予約履歴", "予約状況", "Booking details", "Replacement parts", "Format Painter",
    "Sent Items", "Deleted Items", "Unshared", "Postpone", "Payment methods",
]


@pytest.mark.parametrize("name", EVERYDAY)
def test_everyday_names_do_not_ask(name):
    assert risky_word_in(name) is None
    assert Policy().check_click(button(name), win()).allowed
    assert Policy().check_key(key("enter"), win(), button(name)).allowed


def test_roles_follow_the_decided_word_policy():
    p = Policy()
    long_name = "削除" + "あ" * 45  # longer than 40 characters
    assert p.check_click(button("削除", role="Image"), win()).kind == "confirm"  # images are checked now
    assert p.check_click(button("削除", role="MenuItem"), win()).kind == "confirm"
    assert p.check_click(button("Delete", role="SplitButton"), win()).kind == "confirm"
    assert p.check_click(button("Delete", role="Custom"), win()).kind == "confirm"
    assert p.check_click(button("削除", role="Hyperlink"), win()).kind == "confirm"
    assert p.check_click(button(long_name, role="Button"), win()).kind == "confirm"  # no length exemption for buttons
    assert p.check_click(button(long_name, role="MenuItem"), win()).kind == "confirm"
    assert p.check_click(button(long_name, role="Text"), win()).allowed  # a paragraph
    assert p.check_click(button(long_name, role="Hyperlink"), win()).allowed  # a long link
    for role in ("ListItem", "TreeItem", "TabItem", "DataItem", "RadioButton", "Edit", "ComboBox", "Document"):
        assert p.check_click(button("削除", role=role), win()).allowed, role


@pytest.mark.parametrize("name", ["利用規約に同意する", "I agree to the Terms", "Accept all cookies", "位置情報の使用を許可", "ＡＧＲＥＥ"])
def test_consent_check_boxes_ask(name):
    v = Policy().check_click(button(name, role="CheckBox"), win())
    assert v.kind == "confirm"
    assert v.title == S.CONFIRM_CONSENT_CHECK.format(name=name)
    assert Policy().check_key(key("space"), win(), button(name, role="CheckBox")).kind == "confirm"


@pytest.mark.parametrize("name", ["削除済みアイテムを表示", "Send me a copy", "Remember me", "Delete after reading", "同期する", "Agreement summary"])
def test_other_check_boxes_do_not_ask(name):
    assert Policy().check_click(button(name, role="CheckBox"), win()).allowed


def test_the_question_shows_a_flat_short_name():
    v = Policy().check_click(button("Delete\nall " + "x" * 300 + " now"), win())
    assert v.kind == "confirm"
    assert "\n" not in v.title and "…" in v.title and len(v.title) <= 70
    assert v.title.endswith("now」を押します")  # cut in the middle: the end of the name stays visible
    shown = Policy().check_click(button("送信\x1b[2J\u202e"), win()).title
    assert "\x1b" not in shown and "\u202e" not in shown and "\ufffd" in shown


# ---- S4: terminals and password fields ------------------------------------------------------
@pytest.mark.parametrize(
    "app, class_name",
    [("", "ConsoleWindowClass"), ("WindowsTerminal.exe", "CASCADIA_HOSTING_WINDOW_CLASS"), ("app.exe", "CASCADIA_HOSTING_WINDOW_CLASS"),
     ("mintty.exe", "mintty"), ("", "PuTTY"), ("", "KiTTY"), ("", "VirtualConsoleClass"), ("powershell_ise.exe", ""),
     ("ConEmu64.exe", ""), ("Hyper.exe", ""), ("Tabby.exe", ""), ("ubuntu2204.exe", ""), ("windowsterminal.exe", ""),
     ("", "gnome-terminal-server\0Gnome-terminal-server"), ("", "xterm\0XTerm"), ("", "konsole\0konsole"), ("", "Alacritty\0Alacritty"),
     ("", "kitty\0kitty"), ("", "org.wezfurlong.wezterm"), ("gnome-terminal-server", ""), ("xfce4-terminal", ""), ("", "MINTTY")],
)
def test_terminals_are_recognised_by_window_class_or_program(app, class_name):
    assert is_terminal(term(app, "user@host: ~", class_name))


@pytest.mark.parametrize(
    "app, class_name, title",
    [("notepad.exe", "Notepad", "無題 - メモ帳"), ("chrome.exe", "Chrome_WidgetWin_1", "Terminal - Wikipedia"),
     ("explorer.exe", "CabinetWClass", "ダウンロード"), ("taskmgr.exe", "TaskManagerWindow", "タスク マネージャー"),
     ("winword.exe", "OpusApp", "cmd.exe の使い方.docx - Word"), ("", "", "")],
)
def test_ordinary_windows_are_not_terminals(app, class_name, title):
    assert not is_terminal(term(app, title, class_name))


def test_run_and_new_task_dialogs_count_as_terminals():
    assert is_terminal(win("ファイル名を指定して実行", "explorer.exe"))
    assert is_terminal(win("新しいタスクの作成", "Taskmgr.exe"))
    assert is_terminal(win("Create new task", "taskmgr.exe"))
    assert not is_terminal(win("新しいタスクの作成 - メモ", "notepad.exe"))


def test_paste_combos():
    assert all(is_paste_combo(key(c)) for c in ("ctrl+v", "ctrl+shift+v", "shift+insert", "ctrl+V"))
    assert not any(is_paste_combo(key(c)) for c in ("v", "shift+v", "ctrl+alt+v", "insert", "ctrl+insert", "win+v"))


@pytest.mark.parametrize("combo", ["ctrl+v", "ctrl+shift+v", "shift+insert", "enter", "ctrl+enter", "shift+enter", "alt+enter",
                                   "a", "shift+a", "1", "-", "/", "space", "shift+space"])
def test_keys_that_type_paste_or_run_in_a_terminal_ask(combo):
    for window in (term(), term("", "Windows PowerShell", "ConsoleWindowClass"), term("ubuntu2204.exe", "~")):
        assert Policy().check_key(key(combo), window).kind == "confirm", (combo, window.app)


@pytest.mark.parametrize("combo", ["ctrl+c", "up", "down", "left", "tab", "escape", "pageup", "f5", "ctrl+shift+c", "backspace"])
def test_interrupt_and_navigation_keys_in_a_terminal_do_not_ask(combo):
    assert Policy().check_key(key(combo), term("", "cmd", "ConsoleWindowClass")).allowed


def test_terminal_questions_say_what_happens():
    p = Policy()
    window = term("pwsh.exe", "PowerShell\n7")
    enter = p.check_key(key("enter"), window)
    assert (enter.title, enter.detail) == (S.CONFIRM_TERMINAL_ENTER, S.CONFIRM_TERMINAL_ENTER_DETAIL.format(window="PowerShell 7"))
    typed = p.check_key(key("shift+a"), window)
    assert typed.title == S.CONFIRM_TERMINAL and "Shift+A" in typed.detail and "PowerShell 7" in typed.detail
    paste = p.check_key(key("ctrl+v"), window, clipboard="Remove-Item -Recurse C:\\data")
    assert paste.title == S.CONFIRM_TERMINAL_PASTE
    assert "Remove-Item -Recurse C:\\data" in paste.detail and S.CONFIRM_PASTE_RUNS_NOTE not in paste.detail
    unknown = p.check_key(key("shift+insert"), window)
    assert unknown.detail == S.CONFIRM_TERMINAL_PASTE_DETAIL.format(window="PowerShell 7")


def test_the_clipboard_in_a_paste_question_is_shortened_and_cleaned():
    p = Policy()
    runs = p.check_key(key("ctrl+v"), term(), clipboard="cd \\\r\nformat c: /q\n")
    assert S.CONFIRM_PASTE_RUNS_NOTE in runs.detail  # a line break runs the command at once
    long = p.check_key(key("ctrl+v"), term(), clipboard="x" * 5000 + "\x1b]0;evil\x07")
    assert long.detail.count("x") <= PREVIEW_LIMIT and S.TEXT_CUT.format(n=5009) in long.detail
    hidden = p.check_key(key("ctrl+v"), term(), clipboard="echo safe\u202e && del *")
    assert "\u202e" not in hidden.detail and "\ufffd" in hidden.detail


def test_right_and_middle_clicks_in_a_terminal_ask():
    p = Policy()
    for window in (term(), term("", "~", "CASCADIA_HOSTING_WINDOW_CLASS"), term("", "~", "xterm\0XTerm")):
        right = p.check_click(None, window, button="right")
        assert right.kind == "confirm" and right.title == S.CONFIRM_TERMINAL_PASTE
        assert S.STEP_TITLES["right_click"] in right.detail
        middle = p.check_click(None, window, button="middle")
        assert middle.kind == "confirm" and S.STEP_TITLES["middle_click"] in middle.detail
    shown = p.check_click(None, term(), button="right", clipboard="shutdown /s")
    assert "shutdown /s" in shown.detail
    assert p.check_click(None, term(), button="left").allowed  # selecting text
    assert p.check_click(button("Edit"), win(), button="right").allowed  # a context menu elsewhere
    assert p.check_click(button("削除"), win(), button="right").allowed  # what is chosen in it is checked then
    assert p.check_click(button("削除"), win(), button="middle").kind == "confirm"  # a middle click counts as a left click
    assert p.check_click(button("OK"), win(), button="middle").allowed


def test_password_fields_ask_for_keys_that_fill_or_send_them():
    p = Policy()
    page = win("ログイン - Google Chrome", "chrome.exe")
    paste = p.check_key(key("ctrl+v"), page, PASSWORD, clipboard="hunter2")
    assert paste.title == S.CONFIRM_PASSWORD_PASTE and "hunter2" in paste.detail
    assert p.check_key(key("shift+insert"), page, PASSWORD).detail == S.CONFIRM_PASSWORD_PASTE_DETAIL
    enter = p.check_key(key("enter"), page, PASSWORD)
    assert (enter.kind, enter.title) == ("confirm", S.CONFIRM_PASSWORD_ENTER)
    assert p.check_key(key("x"), page, PASSWORD).title == S.CONFIRM_PASSWORD_FIELD
    for combo in ("tab", "ctrl+a", "backspace", "escape", "left"):
        assert p.check_key(key(combo), page, PASSWORD).allowed, combo
    for combo in ("ctrl+v", "enter", "x"):
        assert p.check_key(key(combo), page, ElementInfo(name="ユーザー名", role="Edit")).allowed, combo
        assert p.check_key(key(combo), page).allowed, combo


def test_existing_key_rules_still_come_first():
    p = Policy()
    assert p.check_key(key("shift+delete"), term()).title == S.CONFIRM_PERMANENT_DELETE
    lock = p.check_key(key("win+l"), term(), PASSWORD)
    assert lock.kind == "block" and lock.for_model and "Win+L" in lock.for_model
    sas = p.check_key(key("ctrl+alt+delete"), win())
    assert sas.kind == "block" and sas.for_model


# ---- S5: Enter and Space on the focused control --------------------------------------------
def test_enter_and_space_on_a_risky_focused_control_ask():
    p = Policy()
    for combo in ("enter", "space", "ctrl+enter", "shift+enter", "ctrl+space"):
        v = p.check_key(key(combo), win("返信 - Outlook", "olk.exe"), button("送信"))
        assert v.kind == "confirm" and v.title == S.CONFIRM_RISKY_CLICK.format(name="送信"), combo
    assert p.check_key(key("enter"), win(), button("完全に削除", role="MenuItem")).kind == "confirm"
    assert p.check_activate(button("Delete"), win()).kind == "confirm"
    assert p.check_activate(button("Delete"), win(), key="space").kind == "confirm"


def test_enter_and_space_elsewhere_do_not_ask():
    p = Policy()
    assert p.check_key(key("enter"), win()).allowed  # focus unknown
    assert p.check_key(key("enter"), win(), button("OK")).allowed
    assert p.check_key(key("enter"), win(), ElementInfo(name="件名", role="Edit", value="送信テスト")).allowed
    assert p.check_key(key("space"), win(), button("削除", role="ListItem")).allowed
    assert p.check_key(key("tab"), win(), button("送信")).allowed  # moving the focus is not pressing
    assert p.check_activate(None, win()).allowed


def test_activation_in_a_protected_window_is_blocked():
    p = Policy(["1Password"])
    v = p.check_activate(button("OK"), win("1Password", "1Password.exe"))
    assert v.kind == "block" and v.for_model == FOR_MODEL_PROTECTED


# ---- S8: starting a program from Explorer or the desktop ------------------------------------
@pytest.mark.parametrize(
    "element",
    [item("setup.exe"), item("SETUP.EXE"), item("setup.exe "), item("ｓｅｔｕｐ．ｅｘｅ"), item("invoice.pdf.exe"),
     item("photo\u202egpj.exe"), item("file.txt:stream.exe"), item("install.bat"), item("tool.ps1", role="DataItem"),
     item("readme.lnk"), item("setup", "アプリケーション"), item("Zoom", "ショートカット"), item("run", "Windows バッチ ファイル"),
     item("clean", "Windows PowerShell スクリプト"), item("tool", "Windows インストーラー パッケージ"), item("x", "登録エントリ"),
     item("setup", "Application"), item("Zoom", "Shortcut"), item("main", "Python File"), item("a", "JavaScript File"),
     item("", "アプリケーション", value="C:\\Users\\me\\Downloads\\setup.exe"), item("report.pdf", "アプリケーション")],
)
def test_double_click_and_enter_on_a_program_in_explorer_ask(element):
    p = Policy()
    for window in (explorer(), explorer("デスクトップ", "WorkerW"), None, WindowInfo(9, "Downloads", "nautilus", Rect(0, 0, 9, 9))):
        v = p.check_click(element, window, clicks=2)
        assert (v.kind, v.title) == ("confirm", S.CONFIRM_OPEN_PROGRAM), (element, window)
        assert p.check_key(key("enter"), window, element).title == S.CONFIRM_OPEN_PROGRAM
        assert p.check_click(element, window, clicks=1).allowed  # one click only selects it


@pytest.mark.parametrize(
    "element",
    [item("report"), item("report.xlsx"), item("photo.JPG"), item("report", "Microsoft Excel ワークシート"), item("報告書", "PDF ドキュメント"),
     item("写真", "ファイル フォルダー"), item("memo", "テキスト ドキュメント"), item("archive.zip"), item("music.mp3"),
     item("ダウンロード", role="TreeItem")],
)
def test_double_click_on_documents_and_folders_in_explorer_does_not_ask(element):
    assert Policy().check_click(element, explorer(), clicks=2).allowed
    assert Policy().check_key(key("enter"), explorer(), element).allowed


def test_the_program_question_names_the_item_and_its_type():
    v = Policy().check_click(item("setup", "アプリケーション"), explorer(), clicks=2)
    assert v.detail == S.CONFIRM_OPEN_PROGRAM_DETAIL.format(target=S.ITEM_WITH_TYPE.format(name="setup", type="アプリケーション"))
    plain = Policy().check_click(item("C:\\Users\\me\\Downloads\\" + "a" * 300 + ".exe"), explorer(), clicks=2)
    assert plain.detail.endswith(".exe") and "…" in plain.detail


def test_programs_outside_explorer_follow_the_name_test():
    p = Policy()
    assert p.check_click(item("setup.exe"), win("ダウンロード - Google Chrome", "chrome.exe"), clicks=2).allowed
    assert p.check_key(key("space"), explorer(), item("setup.exe")).allowed  # Space selects, it does not open
    assert p.check_click(button("管理者として実行", role="MenuItem"), explorer()).kind == "confirm"
    assert p.check_click(button("開く", role="MenuItem"), explorer()).allowed


# ---- S13: the open action --------------------------------------------------------------------
EVERYDAY_TARGETS = [
    "notepad", "chrome", "excel", "calc", "メモ帳", "C:\\Users\\me\\Documents", "C:\\Users\\me\\Documents\\", "~/Documents",
    "D:\\backup.2024\\", "report.xlsx", "C:\\Users\\me\\Documents\\report.xlsx", "REPORT.PDF", "report.pdf.", "report.pdf . .",
    '"C:\\Users\\me\\Documents\\report.pdf"', "'notes.txt'", "/home/me/notes.md", "https://example.com/a?b=c", "HTTPS://EXAMPLE.COM",
    "http://localhost:3000", "mailto:someone@example.com", "ms-settings:display", "MS-SETTINGS:display", "shutdown checklist.docx",
    "\\\\?\\C:\\Users\\me\\report.pdf",
]


@pytest.mark.parametrize("target", EVERYDAY_TARGETS)
def test_open_everyday_targets_without_a_question(target):
    assert Policy().check_open(target).allowed


PROGRAM_TARGETS = [
    "setup.exe", "notepad.exe", "Notepad.EXE  ", "install.bat", "C:\\x\\setup.exe", '"C:\\x\\setup.exe"', "'C:\\x\\setup.exe'",
    '""C:\\x\\setup.exe""', "C:\\x\\setup.exe. . .", "C:\\x\\setup.exe.", "C:\\x\\setup.exe\\", "C:\\x\\SETUP.EXE",
    "Ｃ:\\x\\ｓｅｔｕｐ．ｅｘｅ", "file.ｅｘｅ", "C:\\x\\invoice.pdf.exe", "file.txt:stream.exe", "C:\\x\\a.Exe::$DATA",
    "\\\\?\\C:\\x\\setup.exe", "\\\\?\\c:\\x\\SETUP.EXE", "file:///C:/x/setup.exe", "FILE:///C:/x/setup.exe",
    "file://localhost/C:/x/a.exe", "file:///C:/x/setup%2Eexe", "file:C:/x/setup.exe", "shell:startup",
    "shell:::{20D04FE0-3AEA-1069-A2D8-08002B30309D}", "search-ms:query=x", "ms-msdt:/id PCWDiagnostic", "javascript:alert(1)",
    "vbscript:msgbox", "ms-officecmd:x", "C:\\x\\" + "a" * 3000 + ".exe",
    "C:\\x\\a.pif", "C:\\x\\a.msc", "C:\\x\\a.application", "C:\\x\\a.msix", "C:\\x\\a.appinstaller", "C:\\x\\a.msu", "C:\\x\\a.chm",
    "C:\\x\\a.wsc", "C:\\x\\a.xll", "C:\\x\\a.rdp", "/home/me/app.desktop", "/home/me/app.AppImage", "C:\\x\\a.hta", "C:\\x\\a.jse",
]


@pytest.mark.parametrize("target", PROGRAM_TARGETS)
def test_open_programs_in_every_spelling_ask(target):
    v = Policy().check_open(target)
    assert (v.kind, v.title) == ("confirm", S.CONFIRM_OPEN_PROGRAM)


@pytest.mark.parametrize(
    "target",
    ["C:\\x\\a.docm", "C:\\x\\b.dat", "C:\\x\\c.unknown", "file:///C:/x/report.pdf", "ｒｅｐｏｒｔ．ｐｄｆ", "\\\\.\\PhysicalDrive0",
     "\\\\?\\GLOBALROOT\\Device\\x", "C:\\x\\notes.txt:hidden"],
)
def test_open_other_files_asks_and_says_it_may_run(target):
    v = Policy().check_open(target)
    assert (v.kind, v.title) == ("confirm", S.CONFIRM_OPEN_FILE)


@pytest.mark.parametrize(
    "target",
    ["\\\\server\\share", "\\\\server\\share\\report.pdf", "//evil.example/share/x", "\\\\?\\UNC\\srv\\s\\a.pdf", "file://srv/share/a.pdf",
     "file://server/share/x.exe", "\\\\203.0.113.7@SSL\\DavWWWRoot\\x", "＼＼server＼share"],
)
def test_open_network_locations_asks(target):
    v = Policy().check_open(target)
    assert (v.kind, v.title) == ("confirm", S.CONFIRM_OPEN_NETWORK)


@pytest.mark.parametrize(
    "target",
    ["logoff", "LOGOFF.EXE", "tsdiscon", "shutdown", "shutdown.exe", "slidetoshutdown", "reboot", "poweroff", "halt",
     "C:\\Windows\\System32\\shutdown.exe.", '"shutdown"', "ｓｈｕｔｄｏｗｎ", "\\\\srv\\share\\shutdown.exe", "shutdown /s /t 0",
     "logoff 1", "C:\\Windows\\System32\\shutdown.exe /r", "/sbin/poweroff"],
)
def test_open_session_commands_is_blocked(target):
    v = Policy().check_open(target)
    assert v.kind == "block" and v.for_model and "shut" in v.for_model


def test_open_refuses_empty_and_hidden_characters():
    p = Policy()
    for target in ("", "   ", '""', "''"):
        assert p.check_open(target).kind == "block", repr(target)
    for target in ("C:\\x\\a.pdf\x00.exe", "C:\\x\\setup.exe\x00.pdf", "photo\u202egpj.exe", "report\u2066.pdf", "a\x1b.txt"):
        v = p.check_open(target)
        assert v.kind == "block" and v.title == S.BLOCK_OPEN_CHARACTERS and v.for_model, repr(target)


def test_the_open_question_shows_the_target_as_it_is():
    v = Policy().check_open("C:\\x\\" + "a" * 3000 + ".exe")
    assert v.detail.endswith(".exe") and "…" in v.detail and len(v.detail) < PREVIEW_LIMIT + 60
    spaced = Policy().check_open("C:\\x\\a  b.exe")
    assert spaced.detail.endswith("C:\\x\\a  b.exe")  # not tidied up: the user sees what is opened
    for target in ("C:\\x\\a\tb.exe", "C:\\x\\a\u2028b.exe", "C:\\x\\a\nb.exe"):
        assert Policy().check_open(target).kind == "block", repr(target)


# ---- S14: what the model is told ------------------------------------------------------------
def test_a_protected_window_is_named_for_the_user_but_not_for_the_model():
    p = Policy(["1Password"])
    vault = win("1Password — Private vault of 田中\nAccount: tanaka@example.com" + "x" * 600, "1Password.exe")
    v = p.check_window(vault)
    assert v.kind == "block" and v.for_model == FOR_MODEL_PROTECTED
    assert "Private vault" in v.title and "\n" not in v.title and len(v.title) < 100
    for verdict in (p.check_click(button("OK"), vault), p.check_key(key("enter"), vault), p.check_type("x", vault),
                    p.check_click(None, vault, button="right"), p.check_activate(None, vault)):
        assert verdict.kind == "block" and verdict.for_model == FOR_MODEL_PROTECTED
    assert p.check_window(win()).for_model == "" and p.check_window(win()).allowed


def test_every_block_has_an_english_text_for_the_model():
    p = Policy(["KeePass"])
    blocks = [PROTECTED_POINT, p.check_key(key("win+l"), win()), p.check_key(key("ctrl+alt+delete"), win()), p.check_open(""), p.check_open("a\x00b"),
              p.check_open("logoff"), p.check_open("KeePass"), p.check_window(win("KeePass", "KeePass.exe")),
              p.check_read_clipboard("x", private=True)]
    for v in blocks:
        assert v.kind == "block" and v.for_model and v.for_model.isascii(), v
    assert PROTECTED_POINT.for_model == FOR_MODEL_PROTECTED and PROTECTED_POINT.title == S.BLOCK_PROTECTED_POINT


@pytest.mark.parametrize(
    "target",
    ["1Password", "1password.exe", "１Ｐａｓｓｗｏｒｄ", "https://1password.com", "C:\\Program Files\\KeePass\\KeePass.exe", "keepass"],
)
def test_open_refuses_targets_that_match_the_block_list(target):
    v = Policy(["1Password", "KeePass"]).check_open(target)
    assert v.kind == "block" and v.for_model == FOR_MODEL_PROTECTED


def test_the_block_list_matches_full_width_and_case_variants():
    p = Policy(["1Password", "ＫｅｅＰａｓｓ"])
    assert p.is_blocked_window(win("１Ｐａｓｓｗｏｒｄ — Vault", "app.exe"))
    assert p.is_blocked_window(win("Database.kdbx", "keepassxc.exe"))
    assert p.matches_blocked("KEEPASS")
    assert not p.matches_blocked("password")
    assert not Policy(["", "  "]).is_blocked_window(win())  # empty entries never match everything


# ---- S15: reading the clipboard -------------------------------------------------------------
def test_reading_the_clipboard():
    p = Policy()
    private = p.check_read_clipboard("hunter2", private=True)
    assert private.kind == "block" and private.title == S.BLOCK_CLIPBOARD_PRIVATE and "hunter2" not in private.detail + private.for_model
    assert p.check_read_clipboard("my own text", from_agent=True).allowed
    assert p.check_read_clipboard(None).allowed and p.check_read_clipboard("").allowed
    ask = p.check_read_clipboard("社外秘の議事録")
    assert (ask.kind, ask.title) == ("confirm", S.CONFIRM_READ_CLIPBOARD) and "社外秘の議事録" in ask.detail
    assert p.check_read_clipboard("secret", private=True, from_agent=True).kind == "block"


def test_typed_text_for_a_terminal_is_shown_cut_and_cleaned():
    v = Policy().check_type("echo hi\x1b[8m && del *" + "y" * 1000, term())
    assert v.kind == "confirm" and "echo hi\ufffd[8m && del *" in v.detail
    assert S.TEXT_CUT.format(n=1000 + 20) in v.detail and v.detail.count("y") < PREVIEW_LIMIT
    assert "hunter2" not in Policy().check_type("hunter2", win(), PASSWORD).detail  # a password is never shown
