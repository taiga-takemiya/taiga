import pytest

from hayate.desktop.keys import KeyCombo, KeyParseError, NAMED_KEYS, normalize_key, parse_combo, parse_keys


@pytest.mark.parametrize(
    "text,expected",
    [
        ("ctrl+s", KeyCombo(("ctrl",), "s")),
        ("Ctrl+Shift+S", KeyCombo(("ctrl", "shift"), "s")),
        ("shift+ctrl+s", KeyCombo(("ctrl", "shift"), "s")),  # canonical modifier order
        ("Return", KeyCombo((), "enter")),
        ("alt+F4", KeyCombo(("alt",), "f4")),
        ("super", KeyCombo((), "win")),
        ("cmd+r", KeyCombo(("win",), "r")),
        ("Page_Down", KeyCombo((), "pagedown")),
        ("ctrl++", KeyCombo(("ctrl",), "+")),
        ("ctrl+plus", KeyCombo(("ctrl",), "+")),
        ("ctrl+-", KeyCombo(("ctrl",), "-")),
        ("+", KeyCombo((), "+")),
        ("BackSpace", KeyCombo((), "backspace")),
        ("ctrl+alt+Delete", KeyCombo(("ctrl", "alt"), "delete")),
        ("半角/全角", KeyCombo((), "hankaku_zenkaku")),
        ("ctrl+shift", KeyCombo(("ctrl",), "shift")),
        ("Escape", KeyCombo((), "esc")),
        ("alt+Tab", KeyCombo(("alt",), "tab")),
    ],
)
def test_parse_combo(text, expected):
    assert parse_combo(text) == expected


@pytest.mark.parametrize("bad", ["", "ctrl+", "+s", "ctrl+banana", "あ", "s+ctrl+x", "ctrl+ +s"])
def test_parse_combo_rejects(bad):
    with pytest.raises(KeyParseError):
        parse_combo(bad)


def test_parse_sequence():
    assert parse_keys("ctrl+a ctrl+c") == [KeyCombo(("ctrl",), "a"), KeyCombo(("ctrl",), "c")]
    assert parse_keys("Tab Tab Return") == [KeyCombo((), "tab"), KeyCombo((), "tab"), KeyCombo((), "enter")]


def test_named_keys_normalize_to_themselves():
    for k in NAMED_KEYS:
        assert normalize_key(k) == k


def test_display():
    assert parse_combo("ctrl+shift+s").display() == "Ctrl+Shift+S"
    assert parse_combo("win").display() == "Win"
    assert parse_combo("alt+f4").display() == "Alt+F4"
