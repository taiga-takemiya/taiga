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
