"""Windows backend: everything that can be checked without Windows.

Part one tests the pure helpers of ``hayate.desktop.win32`` and ``win_uia``. Part two drives
the real ``WindowsBackend`` against ``FakeWindows``, an in-memory stand-in for the Win32
functions it calls. The fake checks every call against ``win32.PROTOTYPES`` with ctypes' own
argument conversion, so a wrong argument count or type fails here as it would on Windows.
It encodes how Windows is *believed* to behave; the proof is ``test_windows_backend.py``.
"""

from __future__ import annotations

import ast
import base64
import ctypes
import json
import logging
import os
import re
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, Iterator

import pytest

from hayate.desktop import win32, win_uia, windows
from hayate.desktop.base import BackendError, DesktopBackend, ElementInfo, Rect, UserKeyHeld
from hayate.desktop.keys import NAMED_KEYS
from hayate.desktop.windows import WindowsBackend

POINTER_64 = ctypes.sizeof(ctypes.c_void_p) == 8


# ============================================================================ part one
# ------------------------------------------------------------------------- structures
@pytest.mark.parametrize(
    "name, size_64, size_32",
    [
        ("POINT", 8, 8),
        ("RECT", 16, 16),
        ("MOUSEINPUT", 32, 24),
        ("KEYBDINPUT", 24, 16),
        ("HARDWAREINPUT", 8, 8),
        ("INPUT", 40, 28),
        ("MONITORINFOEXW", 104, 104),
        ("GUITHREADINFO", 72, 48),
        ("SHELLEXECUTEINFOW", 112, 60),
        ("TOKEN_ELEVATION", 4, 4),
    ],
)
def test_structure_sizes_match_windows(name, size_64, size_32):
    assert ctypes.sizeof(getattr(win32, name)) == (size_64 if POINTER_64 else size_32)


@pytest.mark.parametrize(
    "name, field, offset_64, offset_32",
    [
        ("INPUT", "type", 0, 0),
        ("INPUT", "mi", 8, 4),
        ("INPUT", "ki", 8, 4),
        ("MOUSEINPUT", "mouseData", 8, 8),
        ("MOUSEINPUT", "dwFlags", 12, 12),
        ("MOUSEINPUT", "dwExtraInfo", 24, 20),
        ("KEYBDINPUT", "wScan", 2, 2),
        ("KEYBDINPUT", "dwFlags", 4, 4),
        ("KEYBDINPUT", "dwExtraInfo", 16, 12),
        ("MONITORINFOEXW", "rcMonitor", 4, 4),
        ("MONITORINFOEXW", "dwFlags", 36, 36),
        ("MONITORINFOEXW", "szDevice", 40, 40),
        ("GUITHREADINFO", "hwndActive", 8, 8),
        ("GUITHREADINFO", "hwndFocus", 16, 12),
        ("GUITHREADINFO", "rcCaret", 56, 32),
        ("SHELLEXECUTEINFOW", "hwnd", 8, 8),
        ("SHELLEXECUTEINFOW", "lpFile", 24, 16),
        ("SHELLEXECUTEINFOW", "nShow", 48, 28),
        ("SHELLEXECUTEINFOW", "hInstApp", 56, 32),
        ("SHELLEXECUTEINFOW", "dwHotKey", 88, 48),
        ("SHELLEXECUTEINFOW", "hProcess", 104, 56),
    ],
)
def test_structure_field_offsets_match_windows(name, field, offset_64, offset_32):
    assert getattr(getattr(win32, name), field).offset == (offset_64 if POINTER_64 else offset_32)


def test_input_builders_fill_the_right_union_member_and_tag_the_event():
    mouse = win32.mouse_input(win32.MOUSEEVENTF_WHEEL, dx=3, dy=4, data=0xFFFFFF88)
    assert (mouse.type, mouse.mi.dx, mouse.mi.dy, mouse.mi.mouseData) == (win32.INPUT_MOUSE, 3, 4, 0xFFFFFF88)
    assert (mouse.mi.dwFlags, mouse.mi.time, mouse.mi.dwExtraInfo) == (0x0800, 0, win32.HAYATE_INPUT_TAG)
    key = win32.key_input(0x41, 0x1E, win32.KEYEVENTF_KEYUP)
    assert (key.type, key.ki.wVk, key.ki.wScan, key.ki.dwFlags) == (win32.INPUT_KEYBOARD, 0x41, 0x1E, 0x0002)
    assert (key.ki.time, key.ki.dwExtraInfo) == (0, win32.HAYATE_INPUT_TAG)


def test_pointer_value_masks_negative_handles_to_pointer_width():
    assert win32.pointer_value(-4) == (0xFFFFFFFFFFFFFFFC if POINTER_64 else 0xFFFFFFFC)
    assert win32.pointer_value(5) == 5


# ------------------------------------------------------------------------------- keys
VIRTUAL_KEYS = {  # typed in a second time from Microsoft's virtual-key table, on purpose
    "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28, "left": 0x25,
    "right": 0x27, "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "printscreen": 0x2C, "capslock": 0x14,
    "numlock": 0x90, "scrolllock": 0x91, "pause": 0x13, "menu": 0x5D, "volumeup": 0xAF, "volumedown": 0xAE,
    "volumemute": 0xAD, "medianext": 0xB0, "mediaprev": 0xB1, "mediaplaypause": 0xB3, "hankaku_zenkaku": 0x19,
    "henkan": 0x1C, "muhenkan": 0x1D, "kana": 0x15,
    **{f"f{number}": 0x6F + number for number in range(1, 25)},
}  # fmt: skip

EXTENDED_KEYS = {
    "delete", "insert", "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
    "win", "menu", "printscreen", "numlock",
    "volumeup", "volumedown", "volumemute", "medianext", "mediaprev", "mediaplaypause",
}  # fmt: skip


def test_key_table_covers_exactly_the_named_keys():
    assert set(win32.KEY_TABLE) == set(NAMED_KEYS)


def test_key_table_virtual_keys():
    assert {name: vk for name, (vk, _extended) in win32.KEY_TABLE.items()} == VIRTUAL_KEYS
    assert VIRTUAL_KEYS["f1"] == 0x70 and VIRTUAL_KEYS["f24"] == 0x87


def test_key_table_flags_the_extended_keys():
    assert {name for name, (_vk, extended) in win32.KEY_TABLE.items() if extended} == EXTENDED_KEYS


def test_fixed_key_letters_digits_and_layout_dependent_characters():
    assert win32.fixed_key("a") == (0x41, False)
    assert win32.fixed_key("Z") == (0x5A, False)
    assert win32.fixed_key("0") == (0x30, False)
    assert win32.fixed_key("9") == (0x39, False)
    assert win32.fixed_key("left") == (0x25, True)
    for layout_dependent in ("?", "/", "-", "@", "é", "あ", "", "nosuchkey"):
        assert win32.fixed_key(layout_dependent) is None


def test_every_named_key_and_printable_character_resolves_or_asks_the_layout():
    for name in NAMED_KEYS:
        vk, _extended = win32.fixed_key(name)
        assert 0 < vk < 0xFF
    for code in range(0x21, 0x7F):
        fixed = win32.fixed_key(chr(code))
        assert (fixed is not None) == chr(code).isalnum()


def test_scan_overrides_and_modifier_keys():
    assert win32.SCAN_OVERRIDES == {0x2C: 0x37, 0x13: 0x45}
    assert win32.MODIFIER_VKS == {"ctrl": (0x11,), "shift": (0x10,), "alt": (0x12,), "win": (0x5B, 0x5C)}


def test_split_vk_scan():
    assert win32.split_vk_scan(-1) is None
    assert win32.split_vk_scan(0x00BF) == (0xBF, 0)
    assert win32.split_vk_scan(0x01BF) == (0xBF, 1)
    assert win32.split_vk_scan(0x0651) == (0x51, 6)


# ------------------------------------------------------------------------------ mouse
@pytest.mark.parametrize("extent", [1024, 1280, 1920, 2560, 3840, 5760, 7680])
@pytest.mark.parametrize("origin", [0, -1920, -3840, 1280])
def test_normalize_absolute_lands_on_every_pixel(extent, origin):
    for x in range(origin, origin + extent):
        value = win32.normalize_absolute(x, origin, extent)
        assert 0 <= value <= 65535
        assert origin + value * extent // 65536 == x  # Windows' mapping back to pixels


def test_normalize_absolute_clamps_and_rejects_empty_screens():
    assert win32.normalize_absolute(-500, 0, 1920) == win32.normalize_absolute(0, 0, 1920)
    assert win32.normalize_absolute(99999, 0, 1920) == win32.normalize_absolute(1919, 0, 1920)
    assert win32.normalize_absolute(-5000, -1920, 5760) == win32.normalize_absolute(-1920, -1920, 5760)
    with pytest.raises(ValueError):
        win32.normalize_absolute(0, 0, 0)


def test_scroll_events_encode_signed_wheel_amounts():
    assert win32.scroll_events(0, 1) == [(win32.MOUSEEVENTF_WHEEL, 0xFFFFFF88)]  # down = -120
    assert win32.scroll_events(0, -1) == [(win32.MOUSEEVENTF_WHEEL, 120)]
    assert win32.scroll_events(1, 0) == [(win32.MOUSEEVENTF_HWHEEL, 120)]
    assert win32.scroll_events(-2, 0) == [(win32.MOUSEEVENTF_HWHEEL, 0xFFFFFF10)]  # left = -240
    assert win32.scroll_events(1, 3) == [(win32.MOUSEEVENTF_WHEEL, 0xFFFFFE98), (win32.MOUSEEVENTF_HWHEEL, 120)]
    assert win32.scroll_events(0, 0) == []
    assert (win32.MOUSEEVENTF_WHEEL, win32.MOUSEEVENTF_HWHEEL, win32.WHEEL_DELTA) == (0x0800, 0x1000, 120)


def test_button_flags_follow_the_swap_setting():
    assert win32.button_flags("left", False) == (0x0002, 0x0004)
    assert win32.button_flags("right", False) == (0x0008, 0x0010)
    assert win32.button_flags("middle", False) == (0x0020, 0x0040)
    assert win32.button_flags("left", True) == win32.button_flags("right", False)
    assert win32.button_flags("right", True) == win32.button_flags("left", False)
    assert win32.button_flags("middle", True) == win32.button_flags("middle", False)
    with pytest.raises(BackendError):
        win32.button_flags("side", False)


# ------------------------------------------------------------------------------- text
def test_text_to_events_ascii_and_japanese():
    assert win32.text_to_events("Hi") == [("unicode", 0x48), ("unicode", 0x69)]
    assert win32.text_to_events("日本語") == [("unicode", 0x65E5), ("unicode", 0x672C), ("unicode", 0x8A9E)]


def test_text_to_events_splits_astral_characters_into_surrogates():
    assert win32.text_to_events("😀") == [("unicode", 0xD83D), ("unicode", 0xDE00)]
    assert win32.text_to_events("a𠮷b") == [("unicode", 0x61), ("unicode", 0xD842), ("unicode", 0xDFB7), ("unicode", 0x62)]


def test_text_to_events_newlines_and_tabs_are_keys():
    enter, tab = ("vk", 0x0D), ("vk", 0x09)
    assert win32.text_to_events("a\nb") == [("unicode", 0x61), enter, ("unicode", 0x62)]
    assert win32.text_to_events("a\r\nb") == [("unicode", 0x61), enter, ("unicode", 0x62)]
    assert win32.text_to_events("a\rb") == [("unicode", 0x61), ("unicode", 0x62)]
    assert win32.text_to_events("\n\n") == [enter, enter]
    assert win32.text_to_events("\r\n\r\n") == [enter, enter]
    assert win32.text_to_events("x\ty") == [("unicode", 0x78), tab, ("unicode", 0x79)]


def test_text_to_events_drops_control_characters_but_keeps_format_characters():
    assert win32.text_to_events("a\x16\x03\x00\x1b\x7fb") == [("unicode", 0x61), ("unicode", 0x62)]
    assert win32.text_to_events("\u200d") == [("unicode", 0x200D)]  # zero-width joiner of emoji sequences
    assert win32.text_to_events("") == []


def test_batch_text_events_respects_the_limit_and_starts_a_chunk_for_a_pair_after_other_steps():
    events = win32.text_to_events("ab😀cd😀")
    batches = list(win32.batch_text_events(events, 3))
    assert [len(batch) for batch in batches] == [2, 3, 1, 2]
    assert [event for batch in batches for event in batch] == events
    assert not any(win32.starts_pair(batch[-1]) for batch in batches)  # no chunk ends with half a character
    assert [len(batch) for batch in win32.batch_text_events(events, 100)] == [2, 4, 2]
    assert [len(batch) for batch in win32.batch_text_events(win32.text_to_events("a\n😀\tb"), 100)] == [2, 4]  # Enter counts
    pairs = win32.text_to_events("😀👍𠮷")
    assert list(win32.batch_text_events(pairs, 100)) == [pairs]  # a pair may follow a pair
    assert [len(batch) for batch in win32.batch_text_events(pairs, 5)] == [4, 2]  # the limit never separates one
    assert list(win32.batch_text_events([], 100)) == []
    assert [len(batch) for batch in win32.batch_text_events(win32.text_to_events("😀😀"), 1)] == [1, 1, 1, 1]


def test_starts_pair_tells_the_first_half_of_a_character_outside_the_bmp():
    high, low = win32.text_to_events("😀")
    assert win32.starts_pair(high) and not win32.starts_pair(low)
    assert not win32.starts_pair(("unicode", 0x3042)) and not win32.starts_pair(("vk", win32.VK_RETURN))


def test_utf16_until_nul():
    assert win32.utf16_until_nul("\\\\.\\DISPLAY1\0\0\0".encode("utf-16-le")) == "\\\\.\\DISPLAY1"
    assert win32.utf16_until_nul("日本語😀\0garbage".encode("utf-16-le")) == "日本語😀"
    assert win32.utf16_until_nul("no terminator".encode("utf-16-le")) == "no terminator"
    assert win32.utf16_until_nul("odd".encode("utf-16-le") + b"\x41") == "odd"
    assert win32.utf16_until_nul(b"\x3d\xd8" + "x".encode("utf-16-le")) == "\ufffdx"  # lone surrogate
    assert win32.utf16_until_nul(b"") == ""


# ---------------------------------------------------------------------------- windows
def test_is_app_window_filter():
    def listed(**changes: Any) -> bool:
        window = {"visible": True, "owned": False, "ex_style": 0, "cloaked": False, "class_name": "Notepad"}
        return win32.is_app_window(**{**window, **changes})

    assert listed()
    assert not listed(visible=False)
    assert not listed(owned=True)
    assert not listed(cloaked=True)
    assert not listed(ex_style=win32.WS_EX_TOOLWINDOW)
    assert listed(ex_style=win32.WS_EX_TOOLWINDOW | win32.WS_EX_APPWINDOW)
    assert listed(ex_style=win32.WS_EX_APPWINDOW)
    assert listed(ex_style=-0x80000000 | win32.WS_EX_APPWINDOW)  # GetWindowLongW returns a signed LONG
    for shell_class in ("Windows.UI.Core.CoreWindow", "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        assert not listed(class_name=shell_class)
    assert listed(class_name="ApplicationFrameWindow")


def test_a_layered_window_is_translucent_unless_it_is_fully_opaque_without_a_colour_key():
    alpha, key = win32.LWA_ALPHA, win32.LWA_COLORKEY
    assert win32.layered_window_translucent((255, alpha)) is False
    assert win32.layered_window_translucent((254, alpha)) is True
    assert win32.layered_window_translucent((0, alpha)) is True
    assert win32.layered_window_translucent((255, alpha | key)) is True  # the key colour shows what is behind
    assert win32.layered_window_translucent((255, key)) is True
    assert win32.layered_window_translucent((255, 0)) is True  # no alpha reported: not known to be opaque
    assert win32.layered_window_translucent(None) is True  # UpdateLayeredWindow: alpha per pixel


# ---------------------------------------------------------------------------- opening
@pytest.mark.parametrize("target, kind", [
    ("https://example.com/a b", "uri"), ("mailto:someone@example.com", "uri"), ("ms-settings:display", "uri"),
    ("shell:AppsFolder\\Calc!App", "uri"), ("file:///C:/x/setup", "uri"), ("ab:c", "uri"),
    ("C:\\x\\setup", "path"), ("c:/x", "path"), ("C:", "path"), ("C:setup", "path"), ("D:\\", "path"),
    ("x\\setup", "path"), ("docs/a.txt", "path"), ("\\\\server\\share", "path"), ("//host/share", "path"),
    ("~", "path"), ("~\\Downloads", "path"), ("~user", "path"), ("\\setup", "path"), ("notepad C:\\secret.txt", "path"),
    ("cmd /c del x", "path"), ("1:x", "name"),
    ("notepad", "name"), ("電卓", "name"), ("report.docx", "name"), ("setup.", "name"), ("Paint.NET", "name"),
    ("notepad secret.txt", "name"), ("a", "name"),
    ("s" + "x" * 31 + ":thing", "uri"), ("s" + "x" * 32 + ":thing", "name"),  # schemes as long as the safety policy reads
])  # fmt: skip
def test_target_kind_tells_paths_from_names_and_uris(target, kind):
    assert win32.target_kind(target) == kind


@pytest.mark.parametrize("target, unquoted", [
    ('"C:\\My Documents\\a.docx"', "C:\\My Documents\\a.docx"), ("'C:\\x'", "C:\\x"), (' " notepad " ', "notepad"),
    ("\"'C:\\x'\"", "C:\\x"), ('""C:\\x""', "C:\\x"), ('"', '"'), ('""', ""), ("'it's'", "it's"),
    ('C:\\x\\"setup"', 'C:\\x\\"setup"'), ('"C:\\a" "C:\\b"', 'C:\\a" "C:\\b'), ("\"C:\\x'", "\"C:\\x'"), ("  C:\\x  ", "C:\\x"),
])  # fmt: skip
def test_quotes_around_a_target_are_dropped_as_the_policy_drops_them(target, unquoted):
    assert win32.unquote_target(target) == unquoted


@pytest.mark.parametrize("path, extension", [
    ("C:\\x\\report.docx", True), ("C:\\x\\archive.tar.gz", True), ("C:\\x\\.profile", True), ("C:\\x\\a.b c.txt", True),
    ("C:\\x\\setup", False), ("C:\\x\\2024.12.16 旅行", False), ("C:\\x.y\\setup", False), ("C:\\x.y/setup", False),
    ("C:\\x\\a. b", False), ("C:\\x\\a.\tb", False), ("C:\\x\\setup\\", False), ("setup", False), ("", False),
])  # fmt: skip
def test_has_extension_reads_the_last_part_as_the_shell_does(path, extension):
    assert win32.has_extension(path) is extension


START_MENU = [
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Word.lnk",
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Excel.lnk",
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Accessories\Wordpad.lnk",
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Google Chrome.lnk",
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Visual Studio Code\Visual Studio Code.lnk",
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Visual Studio 2022.lnk",
    r"C:\Users\someone\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Word.lnk",
    r"C:\Users\someone\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\秀丸エディタ.lnk",
    r"C:\Users\someone\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\LINE.lnk",
]


def _shortcuts(query: str) -> list[str]:
    return [path for _name, path in win32.match_apps(query, win32.shortcut_entries(START_MENU))]


def test_shortcut_entries_use_the_file_stem_as_name():
    assert win32.shortcut_entries(START_MENU[:1]) == [("Word", START_MENU[0])]
    assert win32.shortcut_entries(["C:/Start Menu/Programs/Paint.NET.lnk"]) == [("Paint.NET", "C:/Start Menu/Programs/Paint.NET.lnk")]


def test_match_apps_prefers_an_exact_name_ignoring_case():
    assert _shortcuts("word") == [START_MENU[0]]  # not Wordpad, and the first of the two Word shortcuts
    assert _shortcuts("EXCEL") == [START_MENU[1]]
    assert _shortcuts("  Line ") == [START_MENU[8]]


def test_match_apps_then_takes_a_unique_prefix_or_substring():
    assert _shortcuts("wordp") == [START_MENU[2]]
    assert _shortcuts("chrome") == [START_MENU[3]]
    assert _shortcuts("秀丸") == [START_MENU[7]]
    assert _shortcuts("エディタ") == [START_MENU[7]]


def test_match_apps_reports_every_candidate_when_ambiguous():
    assert _shortcuts("visual studio") == [START_MENU[4], START_MENU[5]]
    assert _shortcuts("o") == [START_MENU[i] for i in (0, 2, 3, 4, 5)]  # no prefix match: all that contain it
    assert _shortcuts("nothing like this") == []
    assert _shortcuts("") == [] and _shortcuts("   ") == []


def test_match_apps_exact_only():
    entries = win32.shortcut_entries(START_MENU)
    assert win32.match_apps("WORD", entries, exact=True) == [("Word", START_MENU[0])]
    assert win32.match_apps("wordp", entries, exact=True) == []
    assert win32.match_apps("chrome", entries, exact=True) == []


def test_match_apps_ignores_character_width():
    entries = [("メモ帳", "notepad"), ("電卓", "calc"), ("Ｅｘｃｅｌ", "excel"), ("ﾒﾓ", "memo")]
    assert win32.match_apps("メモ帳", entries) == [("メモ帳", "notepad")]
    assert win32.match_apps("excel", entries) == [("Ｅｘｃｅｌ", "excel")]
    assert win32.match_apps("Ｅｘｃｅｌ", entries) == [("Ｅｘｃｅｌ", "excel")]
    assert win32.match_apps("メモ", entries) == [("ﾒﾓ", "memo")]  # exact once half-width kana are folded
    assert win32.match_apps("電", entries) == [("電卓", "calc")]


def _start_apps_output(listed: Any) -> bytes:
    return base64.b64encode(json.dumps(listed, ensure_ascii=False).encode("utf-8")) + b"\r\n"


def test_parse_start_apps():
    listed = [
        {"Name": "メモ帳", "AppID": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
        {"Name": "電卓", "AppID": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"},
        {"Name": "", "AppID": "x"},
        {"Name": "no id"},
        "junk",
    ]
    expected = [
        ("メモ帳", "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"),
        ("電卓", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
    ]
    assert win32.parse_start_apps(_start_apps_output(listed)) == expected
    assert win32.parse_start_apps(_start_apps_output(listed[0])) == expected[:1]  # one app: no list
    assert win32.parse_start_apps(_start_apps_output({"value": listed, "Count": 5})) == expected
    wrapped = _start_apps_output(listed)
    assert win32.parse_start_apps(wrapped[:40] + b"\r\n" + wrapped[40:]) == expected  # wrapped lines


@pytest.mark.parametrize("output", [b"", b"\r\n", b"Get-StartApps : not recognized", b"bm90IGpzb24=", b"/w==", b"NDI="])
def test_parse_start_apps_tolerates_garbage(output):
    assert win32.parse_start_apps(output) == []


def test_start_apps_command_is_plain_ascii_without_quotes():
    assert win32.START_APPS_COMMAND.isascii() and '"' not in win32.START_APPS_COMMAND
    assert "Get-StartApps | ConvertTo-Json -Compress" in win32.START_APPS_COMMAND


def test_shell_error_messages_and_not_found_class():
    assert win32.NOT_FOUND_ERRORS == {2, 3, 123, 161}
    assert win32.shell_error_message("x.zzz", 1155) == "No program is associated with 'x.zzz'."
    assert win32.shell_error_message("C:\\secret", 5) == "Windows denied access to 'C:\\\\secret'."
    assert win32.shell_error_message("setup.exe", 1223) == "Opening 'setup.exe' was cancelled."
    assert win32.shell_error_message("thing", 31) == "Windows could not open 'thing' (error 31)."


# --------------------------------------------------------------------------------- UIA
def test_control_type_roles():
    expected = {
        50000: "Button", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit", 50005: "Hyperlink", 50007: "ListItem",
        50011: "MenuItem", 50019: "TabItem", 50020: "Text", 50024: "TreeItem", 50025: "Custom", 50030: "Document",
        50031: "SplitButton", 50032: "Window", 50033: "Pane",
    }  # fmt: skip
    for control_type, role in expected.items():
        assert win_uia.role_for_control_type(control_type) == role
    assert sorted(win_uia.CONTROL_TYPE_ROLES) == list(range(50000, 50041))
    assert len(set(win_uia.CONTROL_TYPE_ROLES.values())) == 41
    for unknown in (0, 49999, 50041, 60000, -1):
        assert win_uia.role_for_control_type(unknown) == ""


def test_roles_are_the_ones_the_safety_policy_compares_against():
    roles = {role.lower() for role in win_uia.CONTROL_TYPE_ROLES.values()}
    assert {"button", "splitbutton", "hyperlink", "menuitem", "listitem", "tabitem", "treeitem", "custom", "text"} <= roles


def test_wants_parent_only_for_unnamed_passive_elements():
    assert win_uia.wants_parent("Image", "") and win_uia.wants_parent("", "") and win_uia.wants_parent("Text", "")
    assert not win_uia.wants_parent("Text", "OK")
    assert not win_uia.wants_parent("Button", "")
    assert win_uia.ACTIONABLE_ROLES.isdisjoint(win_uia.PASSIVE_ROLES)
    assert (win_uia.ACTIONABLE_ROLES | win_uia.PASSIVE_ROLES) - {""} <= set(win_uia.CONTROL_TYPE_ROLES.values())


@pytest.mark.parametrize(
    "class_name, chromium",
    [
        ("Chrome_RenderWidgetHostHWND", True),  # web content: Chrome, Edge, Electron, WebView2
        ("Chrome_WidgetWin_1", True),  # their frames
        ("Chrome_WidgetWin_0", True),
        ("MozillaWindowClass", False),
        ("Notepad", False),
        ("Chrome_Widget", False),
        ("", False),
    ],
)
def test_chromium_windows_are_recognised_by_their_class(class_name, chromium):
    assert win_uia.is_chromium_window(class_name) is chromium


def test_the_placeholder_roles_never_include_a_control_worth_checking():
    assert win_uia.PLACEHOLDER_ROLES == {"Pane", "Document"}  # not Group: Chromium exposes every <div> as one
    assert win_uia.PLACEHOLDER_ROLES.isdisjoint(win_uia.ACTIONABLE_ROLES)
    assert win_uia.PLACEHOLDER_ROLES <= set(win_uia.CONTROL_TYPE_ROLES.values())
    assert win_uia.PLACEHOLDER_PANE_NAMES == {"", "Chrome Legacy Window"}
    assert 2.5 <= win_uia.TREE_WAIT_S <= 3.0  # Edge took 1.8 s once on a test machine; a fruitless wait costs this much


@pytest.mark.parametrize(
    "rect, fills",
    [
        (Rect(100, 50, 800, 600), True),  # the whole window: the browser's own pane
        (Rect(100, 130, 800, 520), True),  # below a toolbar
        (Rect(-50, 0, 1000, 1000), True),  # larger than the window: only the part inside counts
        (Rect(100, 50, 800, 300), True),  # exactly half
        (Rect(100, 50, 800, 299), False),
        (Rect(500, 300, 20, 20), False),  # an icon
        (Rect(2000, 50, 800, 600), False),  # beside the window
        (None, True),  # no size: not something the user sees under the pointer
    ],
)
def test_an_element_fills_the_window_when_it_covers_at_least_half_of_it(rect, fills):
    assert win_uia.fills_window(rect, Rect(100, 50, 800, 600)) is fills
    assert win_uia.fills_window(Rect(0, 0, 10, 10), Rect(0, 0, 0, 0)) is False  # a window that has gone


def test_a_placeholder_is_an_empty_pane_or_document_that_fills_the_window():
    window, whole, icon = Rect(0, 0, 900, 600), Rect(0, 0, 900, 600), Rect(10, 10, 20, 20)
    asked: list[bool] = []

    def children(present: bool) -> Callable[[], bool]:
        return lambda: asked.append(present) or present

    def placeholder(role: str, name: str = "", rect: Rect | None = whole, present: bool = False) -> bool:
        return win_uia.is_placeholder(ElementInfo(name, role, rect), window, children(present))

    assert win_uia.is_placeholder(None, window, children(False)) and not asked  # no answer at all
    assert placeholder("Pane") and placeholder("Pane", present=True) and not asked  # seen on the test machines
    assert placeholder("Pane", "Chrome Legacy Window", present=True)
    assert placeholder("Document") and placeholder("Pane", "サイドバー") and asked == [False, False]
    assert not placeholder("Document", present=True) and not placeholder("Pane", "サイドバー", present=True)
    asked.clear()
    for role in ("Group", "Custom", "Window", "", "Button", "Text"):  # a <div> over the whole page, say
        assert not placeholder(role) and not placeholder(role, "名前")
    for role in ("Pane", "Document", "Group"):  # an icon or a small frame
        assert not placeholder(role, rect=icon) and not placeholder(role, "Chrome Legacy Window", rect=icon)
    assert not asked  # the size decided: no round trip to the browser
    assert placeholder("Pane", rect=None) and placeholder("Document", rect=None)


# ------------------------------------------------------------------- off-Windows guard
@pytest.mark.skipif(sys.platform == "win32", reason="checks the behaviour off Windows")
def test_backend_refuses_to_start_off_windows_without_touching_win32():
    with pytest.raises(BackendError, match="only runs on Windows"):
        WindowsBackend()
    with pytest.raises(BackendError, match="only runs on Windows"):
        win32.user32()
    assert win32.ensure_dpi_awareness() == "unaware"
    assert win_uia.create_client() is None


# ------------------------------------------------------------------------- prototypes
MODULES = {name: Path(module.__file__) for name, module in (("win32", win32), ("windows", windows), ("win_uia", win_uia))}


def _library_of(node: ast.expr) -> str | None:
    """The DLL an expression evaluates to: ``self._user32``, ``win32.user32()``, ``user32()`` or a local alias."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
        name = node.attr.lstrip("_")
    elif isinstance(node, ast.Call) and not node.args:
        function = node.func
        name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
    elif isinstance(node, ast.Name):
        name = node.id
    else:
        return None
    return name if name in win32.PROTOTYPES else None


def _functions_called_in_source() -> set[tuple[str, str]]:
    called = set()
    for path in MODULES.values():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute):
                library = _library_of(node.value)
                if library is not None:
                    called.add((library, node.attr))
    return called


def test_every_win32_function_in_the_source_has_a_prototype_and_none_is_unused():
    declared = {(library, function) for library, functions in win32.PROTOTYPES.items() for function in functions}
    assert _functions_called_in_source() == declared


def test_prototypes_use_fixed_width_ctypes_types():
    simple = (ctypes._SimpleCData, ctypes.Structure, ctypes._Pointer, ctypes._CFuncPtr)
    for functions in win32.PROTOTYPES.values():
        for restype, argtypes in functions.values():
            assert restype is None or issubclass(restype, simple)
            assert isinstance(argtypes, tuple) and all(issubclass(argtype, simple) for argtype in argtypes)
    assert set(win32.PROTOTYPES) == {"user32", "kernel32", "advapi32", "shell32", "shcore", "dwmapi", "imm32", "ole32"}


# ============================================================================ part two
E_ACCESSDENIED = 0x80070005
RPC_E_CHANGED_MODE = 0x80010106
VK_OEM_2 = 0xBF  # the "/?" key of the US layout
BUTTON_DOWN_FLAGS = 0x0002 | 0x0008 | 0x0020  # left, right and middle button down
MODIFIER_KEYS = frozenset({0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5})  # Shift, Ctrl, Alt, Win


def _plain(argtype: Any, value: Any) -> Any:
    """What the C function would receive, for the simple cases the fake compares."""
    if isinstance(value, ctypes._SimpleCData):
        value = value.value
    if argtype is ctypes.c_void_p and value is None:
        return 0
    return value


def _returned(restype: Any, value: Any) -> Any:
    """What ctypes would hand back: None for a NULL pointer, wrapped integers otherwise."""
    if restype is None:
        return None
    if restype is ctypes.c_void_p:
        return int(value or 0) or None
    return restype(value).value


class FakeLibrary:
    """One DLL of ``FakeWindows``; calls are validated against ``win32.PROTOTYPES``."""

    def __init__(self, name: str, owner: "FakeWindows") -> None:
        self._name = name
        self._owner = owner

    def __getattr__(self, function: str) -> Callable[..., Any]:
        if function.startswith("_") or function in self._owner.missing:
            raise AttributeError(function)  # like a DLL that does not export it
        restype, argtypes = win32.PROTOTYPES[self._name][function]
        implementation = getattr(self._owner, function)

        def call(*args: Any) -> Any:
            assert len(args) == len(argtypes), f"{function} takes {len(argtypes)} arguments, got {len(args)}"
            for argtype, value in zip(argtypes, args):
                argtype.from_param(value)  # raises exactly when ctypes would on Windows
            self._owner.calls.append(function)
            return _returned(restype, implementation(*(_plain(t, v) for t, v in zip(argtypes, args))))

        return call


class FakeClock:
    """Virtual time: sleeping advances it instantly and fires what was scheduled."""

    def __init__(self) -> None:
        self.now = 5000.0
        self._timers: list[tuple[float, Callable[[], None]]] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        end = self.now + seconds
        while any(when <= end for when, _action in self._timers):
            timer = min(self._timers, key=lambda entry: entry[0])
            self._timers.remove(timer)
            self.now = max(self.now, timer[0])  # the action sees the time it was due at
            timer[1]()
        self.now = end

    def after(self, delay: float, action: Callable[[], None]) -> None:
        self._timers.append((self.now + delay, action))


@dataclass
class FakeWindow:
    handle: int
    title: str = ""
    class_name: str = "AppWindow"
    pid: int = 4000
    thread: int = 40
    rect: tuple[int, int, int, int] = (100, 100, 900, 700)  # left, top, right, bottom
    visible: bool = True
    owner: int = 0
    parent: int = 0
    ex_style: int = 0
    cloaked: bool = False
    minimized: bool = False
    maximized: bool = False
    hung: bool = False
    dwm_bounds: bool = True
    layered: tuple[int, int, int] | None = None  # colour key, alpha, flags of SetLayeredWindowAttributes; None: never set


@dataclass
class FakeProcess:
    path: str
    elevated: bool = False
    deny_open: bool = False
    deny_token: bool = False


@dataclass
class FakeMonitor:
    rect: tuple[int, int, int, int]
    primary: bool = False
    dpi: int = 96
    name: str = "\\\\.\\DISPLAY1"


@dataclass
class FakeIme:
    """A Japanese IME, behaving as the Microsoft IME did in the checks on the Windows machines.

    While a composition is unfinished, typed text and key presses go into it and a click on
    the control below goes to its suggestion window. Switching the IME off ends the
    composition and keeps what was typed; the suggestion window is gone a moment later
    (how soon is a guess here: there, a click 0.1 s afterwards reached the control below).
    """

    open: bool = True
    hung: bool = False
    busy_until: float = 0.0  # its program does not come back to its messages before then
    composing: str = ""  # typed by the user and not confirmed yet
    popup_until: float = 0.0  # the suggestion window stays on screen until then
    taken: list[tuple] = field(default_factory=list)  # input that went to the IME, not to the application


class FakeWindows:
    """In-memory Windows with just enough behaviour for the backend's control flow."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.missing: set[str] = set()  # functions this "Windows version" does not export
        self.calls: list[str] = []
        self.timeline: list[tuple] = []  # injected events and the calls whose order matters
        self.batches: list[int] = []  # number of events per SendInput call
        self._errors = threading.local()
        self._next_handle = 0x5000
        self.handles: dict[int, tuple[str, int]] = {}
        self.build = 22631
        # screen and pointer
        self.virtual = (0, 0, 1920, 1080)  # x, y, width, height
        self.monitors = {0x10001: FakeMonitor((0, 0, 1920, 1080), primary=True)}
        self.cursor = (640, 360)
        self.cursor_error = 0  # extra pixels an absolute move lands off by
        self.swap_buttons = False
        self.double_click = (500, 4, 4)  # GetDoubleClickTime, SM_CXDOUBLECLK, SM_CYDOUBLECLK
        self.secure_desktop = False  # lock screen / UAC prompt has the input
        self.desktop_name = "Default"
        self.dpi = "unaware"  # the process's awareness
        self.dpi_frozen = False
        self.thread_dpi: dict[int, str] = {}  # awareness a thread set for itself, by thread id
        self.thread_dpi_refused: set[str] = set()  # awareness SetThreadDpiAwarenessContext refuses ("per_monitor_v2" before 1703)
        #: A thread that is not per-monitor aware sees coordinates divided by this (one monitor
        #: scaled to 150 %: 1.5); 1.0 leaves every thread with physical pixels.
        self.unaware_scale = 1.0
        # keyboard
        self.user_down: set[int] = set()
        self.injected_down: set[int] = set()
        self.typed: list[int] = []
        self.layout = 0x04090409
        self.layout_keys = {"/": 0x00BF, "?": 0x01BF, "-": 0x00BD, "!": 0x0131, "{": 0x06DB}
        self.scan_codes = {0x10: 0x2A, 0x11: 0x1D, 0x12: 0x38, 0x0D: 0x1C, 0x09: 0x0F, 0x41: 0x1E, 0x25: 0x4B, VK_OEM_2: 0x35}
        self.input_limit: int | None = None  # SendInput accepts at most this many events
        self.queue_delay = 0.0  # a Qt application: it takes in a surrogate pair at once, any other key this much later
        self.busy_until = 0.0  # the application reads no messages before then
        self.pings: list[int] = []  # windows that answered WM_NULL
        self.imes: dict[int, FakeIme] = {}
        self.ime_of_window: dict[int, int] = {}
        self.focus = 0
        # windows and processes
        self.own_pid = os.getpid()
        self.own_thread = 77
        self.processes = {self.own_pid: FakeProcess(r"C:\Python\python.exe")}
        self.windows: dict[int, FakeWindow] = {}
        self.z_order: list[int] = []
        self.foreground = 0
        self.foreground_rule = "allow"  # "allow", "alt", "attach" or "deny"
        self.null_foreground_polls = 0  # GetForegroundWindow answers NULL this many times first
        self.alt_pressed = False
        self.attached: set[int] = set()
        # clipboard
        self.heap: dict[int, Any] = {}
        self.locks: dict[int, int] = {}
        self.clipboard: dict[int, int] = {}
        self.clipboard_open = False
        self.clipboard_busy = 0  # OpenClipboard fails this many times first
        self.formats: dict[str, int] = {}
        self.refused_formats: set[int] = set()
        self.clipboard_owner = 0  # the window that emptied the clipboard last; NULL for OpenClipboard(NULL)
        self.after_close: Callable[[], None] | None = None  # another program that writes right after us
        self.clipboard_sequence = 7  # GetClipboardSequenceNumber; 0 for a process without clipboard access
        # shell
        self.shell_results: dict[str, int] = {}
        self.opened: list[str] = []
        self.shell_gate: threading.Event | None = None
        self.apartments: dict[int, int] = {}
        # file system: what exists, by full path in any case -> attributes
        self.cwd = "C:\\Users\\me"
        self.files: dict[str, int] = {}
        self.full_paths: list[str] = []  # what GetFullPathNameW answered
        self.attribute_gate: threading.Event | None = None  # a network share that does not answer
        self.pidls: dict[int, str] = {}  # live item ID lists -> the path each names
        self.item_results: dict[str, int] = {}  # error codes of ShellExecuteEx for an item ID list, by path
        self.opened_items: list[str] = []  # what was opened by item ID list

    def libraries(self) -> dict[str, FakeLibrary]:
        return {name: FakeLibrary(name, self) for name in win32.PROTOTYPES}

    # ---------------------------------------------------------------------- helpers
    def get_last_error(self) -> int:
        return getattr(self._errors, "code", 0)

    def _fail(self, code: int) -> int:
        self._errors.code = code
        return 0

    def _handle(self, kind: str, value: int = 0) -> int:
        self._next_handle += 4
        self.handles[self._next_handle] = (kind, value)
        return self._next_handle

    def add_window(self, handle: int, title: str = "", **attributes: Any) -> FakeWindow:
        window = FakeWindow(handle, title, **attributes)
        self.windows[handle] = window
        if not window.parent:
            self.z_order.append(handle)
        self.processes.setdefault(window.pid, FakeProcess(rf"C:\Apps\app{window.pid}.exe"))
        return window

    def activate(self, handle: int) -> None:
        self.foreground = handle
        root = self.GetAncestor(handle, win32.GA_ROOTOWNER)
        self.z_order.remove(root)
        self.z_order.insert(0, root)

    def typed_text(self) -> str:
        return struct.pack(f"<{len(self.typed)}H", *self.typed).decode("utf-16-le")

    def _focused_ime(self) -> FakeIme | None:
        return self.imes.get(self.ime_of_window.get(self.focus, 0))

    def _type(self, unit: int) -> None:
        """A character, Enter or Tab reaches the application once it reads its messages."""
        delay = max(self.busy_until - self.clock.now, 0.0)
        if not 0xD800 <= unit <= 0xDFFF:
            delay += self.queue_delay
        if delay:
            self.clock.after(delay, lambda: self.typed.append(unit))
        else:
            self.typed.append(unit)

    def _end_composition(self, ime: FakeIme) -> None:
        """The IME confirms what the user typed; its suggestion window lingers a little longer."""
        self.typed.extend(struct.unpack(f"<{len(ime.composing)}H", ime.composing.encode("utf-16-le")))
        ime.composing = ""
        ime.popup_until = self.clock.now + 0.03

    def keys(self) -> list[tuple]:
        return [event for event in self.timeline if event[0] in ("key", "char")]

    def mouse(self) -> list[tuple]:
        return [event for event in self.timeline if event[0] == "mouse"]

    def put_text(self, text: str, owner: int = 0) -> None:
        """Another program copied ``text``."""
        self.put_formats({win32.CF_UNICODETEXT: text.encode("utf-16-le") + b"\0\0"}, owner)

    def put_formats(self, items: dict[int, bytes], owner: int = 0) -> None:
        """Another program copied this, format by format, in this order; ``owner`` is its window."""
        for block in self.clipboard.values():
            del self.heap[block]
        self.clipboard = {}
        self._clipboard_changed()
        for number, data in items.items():
            block = self.GlobalAlloc(win32.GMEM_MOVEABLE, len(data))
            ctypes.memmove(ctypes.addressof(self.heap[block]), data, len(data))
            self.clipboard[number] = block
        self.clipboard_owner = owner

    def clipboard_bytes(self, clipboard_format: int) -> bytes:
        return bytes(self.heap[self.clipboard[clipboard_format]])

    def _clipboard_changed(self) -> None:
        if self.clipboard_sequence:
            self.clipboard_sequence += 1

    def add_file(self, path: str, *, folder: bool = False) -> None:
        """Something exists at the full path ``path`` (the folders on the way to it too)."""
        parts = path.split("\\")
        for end in range(2, len(parts)):
            self.files["\\".join(parts[:end]).casefold()] = win32.FILE_ATTRIBUTE_DIRECTORY
        self.files[path.casefold()] = win32.FILE_ATTRIBUTE_DIRECTORY if folder else 0x20  # FILE_ATTRIBUTE_ARCHIVE

    def _full_path(self, path: str) -> str:
        """What GetFullPathNameW makes of ``path``, for the kinds of path the tests use."""
        text = path.replace("/", "\\")
        if text.startswith("\\\\?\\"):
            return text  # taken as it is
        if text.startswith("\\\\"):
            server_share, _, rest = text[2:].partition("\\")
            share, _, rest = rest.partition("\\")
            root, parts = "\\\\" + server_share + "\\" + share, rest.split("\\")
        elif re.match(r"[A-Za-z]:\\", text):
            root, parts = text[:2], text[3:].split("\\")
        elif re.match(r"[A-Za-z]:", text):  # relative to the current folder of that drive: the working directory here
            root, parts = text[:2], self.cwd[3:].split("\\") + text[2:].split("\\")
        elif text.startswith("\\"):
            root, parts = self.cwd[:2], text[1:].split("\\")
        else:
            root, parts = self.cwd[:2], self.cwd[3:].split("\\") + text.split("\\")
        kept: list[str] = []
        for part in parts:
            if part in ("", "."):
                continue
            if part == "..":
                if kept:
                    kept.pop()
                continue
            kept.append(part)
        if not text.endswith("\\") and kept:
            kept[-1] = kept[-1].rstrip(". ")  # trailing dots and spaces go, unless a separator follows
            if not kept[-1]:
                kept.pop()
        full = root + "\\" + "\\".join(kept)
        return full + "\\" if text.endswith("\\") and kept else full

    def assert_clean(self) -> None:
        assert not self.handles, f"leaked handles: {self.handles}"
        assert not self.clipboard_open, "the clipboard was left open"
        assert not any(self.locks.values()), "a memory block was left locked"
        assert set(self.heap) == set(self.clipboard.values()), "leaked or lost clipboard memory"
        assert not self.attached, "threads were left attached"
        assert not self.injected_down, f"keys were left down: {self.injected_down}"

    # ----------------------------------------------------------------- user32: input
    def SendInput(self, count: int, events: Any, size: int) -> int:
        assert size == ctypes.sizeof(win32.INPUT) and count == len(events) and count > 0
        if self.secure_desktop:
            return self._fail(win32.ERROR_ACCESS_DENIED)
        accepted = count if self.input_limit is None else min(count, self.input_limit)
        self.batches.append(accepted)
        for index in range(accepted):
            self._inject(events[index])
        return accepted

    def _inject(self, event: win32.INPUT) -> None:
        ime = self._focused_ime()
        composing = ime is not None and bool(ime.composing)
        if event.type == win32.INPUT_MOUSE:
            mouse = event.mi
            assert mouse.dwExtraInfo == win32.HAYATE_INPUT_TAG and mouse.time == 0
            if mouse.dwFlags & BUTTON_DOWN_FLAGS and ime is not None and (composing or self.clock.now < ime.popup_until):
                ime.taken.append(("mouse", mouse.dwFlags))
            if mouse.dwFlags & win32.MOUSEEVENTF_ABSOLUTE:
                assert mouse.dwFlags == win32.MOUSEEVENTF_MOVE | win32.MOUSEEVENTF_ABSOLUTE | win32.MOUSEEVENTF_VIRTUALDESK
                left, top, width, height = self.virtual
                self.cursor = (left + mouse.dx * width // 65536 + self.cursor_error, top + mouse.dy * height // 65536)
            elif mouse.dwFlags & win32.MOUSEEVENTF_MOVE:
                self.cursor = (self.cursor[0] + mouse.dx, self.cursor[1] + mouse.dy)
            self.timeline.append(("mouse", mouse.dwFlags, mouse.dx, mouse.dy, mouse.mouseData))
            return
        assert event.type == win32.INPUT_KEYBOARD
        key = event.ki
        assert key.dwExtraInfo == win32.HAYATE_INPUT_TAG and key.time == 0
        direction = "up" if key.dwFlags & win32.KEYEVENTF_KEYUP else "down"
        if key.dwFlags & win32.KEYEVENTF_UNICODE:
            assert key.wVk == 0 and not key.dwFlags & win32.KEYEVENTF_EXTENDEDKEY
            if direction == "down" and composing:
                ime.composing += chr(key.wScan)
                ime.taken.append(("char", key.wScan))
            elif direction == "down":
                self._type(key.wScan)
            self.timeline.append(("char", key.wScan, direction))
            return
        assert key.wVk != 0
        if direction == "down":
            self.injected_down.add(key.wVk)
            self.alt_pressed = self.alt_pressed or key.wVk == win32.VK_MENU
            if composing and key.wVk not in MODIFIER_KEYS:
                ime.taken.append(("key", key.wVk))
            elif key.wVk in (win32.VK_RETURN, win32.VK_TAB):
                self._type({win32.VK_RETURN: 0x0A, win32.VK_TAB: 0x09}[key.wVk])
        else:
            self.injected_down.discard(key.wVk)
        self.timeline.append(("key", key.wVk, direction, key.wScan, bool(key.dwFlags & win32.KEYEVENTF_EXTENDEDKEY)))

    def GetCursorPos(self, point: Any) -> int:
        if self.secure_desktop:
            return self._fail(win32.ERROR_ACCESS_DENIED)
        point._obj.x, point._obj.y = (self._logical(value) for value in self.cursor)
        return 1

    def SetCursorPos(self, x: int, y: int) -> int:
        self.cursor = (self._physical(x), self._physical(y))
        self.timeline.append(("SetCursorPos", *self.cursor))
        return 1

    def GetSystemMetrics(self, index: int) -> int:
        left, top, width, height = (self._logical(value) for value in self.virtual)
        _time, box_width, box_height = self.double_click
        return {76: left, 77: top, 78: width, 79: height, 23: int(self.swap_buttons), 36: box_width, 37: box_height}[index]

    def GetDoubleClickTime(self) -> int:
        return self.double_click[0]

    def GetAsyncKeyState(self, vk: int) -> int:
        return 0x8000 if vk in self.user_down or vk in self.injected_down else 0

    def MapVirtualKeyExW(self, code: int, map_type: int, layout: int) -> int:
        assert map_type == win32.MAPVK_VK_TO_VSC and layout == self.layout
        return self.scan_codes.get(code, 0x100 | (code & 0x3F))  # the backend must keep only the low byte

    def VkKeyScanExW(self, char: int, layout: int) -> int:
        assert layout == self.layout
        return self.layout_keys.get(chr(char), -1)

    def GetKeyboardLayout(self, thread: int) -> int:
        return self.layout if thread in (0, self.own_thread) or self.layout_known(thread) else 0

    def layout_known(self, thread: int) -> bool:
        return any(window.thread == thread and window.class_name != "ConsoleWindowClass" for window in self.windows.values())

    def GetGUIThreadInfo(self, thread: int, info: Any) -> int:
        assert thread == 0 and info._obj.cbSize == ctypes.sizeof(win32.GUITHREADINFO)
        if not self.foreground:
            return 0
        info._obj.hwndFocus = self.focus or None
        return 1

    def SendMessageTimeoutW(self, window: int, message: int, wparam: int, lparam: int, flags: int, timeout: int, result: Any) -> int:
        assert flags == win32.SMTO_ABORTIFHUNG and timeout > 0
        if message == win32.WM_NULL:
            assert (wparam, lparam) == (0, 0)
            if self.windows[window].hung:
                return 0
            busy = max(self.busy_until - self.clock.now, 0.0)
            self.clock.sleep(min(busy, timeout / 1000))  # the answer comes when the application reads messages
            if busy > timeout / 1000:
                return 0
            self.pings.append(window)
            return 1
        assert message == win32.WM_IME_CONTROL and timeout in (100, *windows._IME_RESTORE_TIMEOUTS_MS)
        ime = self.imes.get(window)
        if ime is None:  # its application is gone
            return self._fail(win32.ERROR_INVALID_WINDOW_HANDLE)
        if ime.hung:
            return self._fail(1460)  # ERROR_TIMEOUT, at once: Windows considers the program hung
        assert wparam == win32.IMC_GETOPENSTATUS or (wparam == win32.IMC_SETOPENSTATUS and lparam in (0, 1))
        busy = max(ime.busy_until - self.clock.now, 0.0)
        self.clock.sleep(min(busy, timeout / 1000))
        if busy > timeout / 1000:
            # A message that was sent is not taken back: its program handles it once it comes
            # back to its messages, when nobody waits for the answer any more.
            self.clock.after(busy - timeout / 1000, lambda: self._ime_message(ime, window, wparam, lparam))
            return self._fail(1460)  # ERROR_TIMEOUT
        result._obj.value = self._ime_message(ime, window, wparam, lparam)
        return 1

    def _ime_message(self, ime: FakeIme, window: int, wparam: int, lparam: int) -> int:
        if wparam == win32.IMC_GETOPENSTATUS:
            return int(ime.open)
        ime.open = bool(lparam)
        self.timeline.append(("ime", "on" if lparam else "off", window))
        if not ime.open and ime.composing:
            self.clock.after(0.02, lambda: self._end_composition(ime))
        return 0

    # --------------------------------------------------------------- user32: windows
    def EnumWindows(self, callback: Any, data: int) -> int:
        for handle in list(self.z_order):
            if not callback(handle, data):
                break
        return 1

    def GetForegroundWindow(self) -> int:
        if self.null_foreground_polls > 0:
            self.null_foreground_polls -= 1
            return 0
        return 0 if self.secure_desktop else self.foreground

    def SetForegroundWindow(self, window: int) -> int:
        self.timeline.append(("SetForegroundWindow", window))
        allowed = {
            "allow": True,
            "alt": self.alt_pressed,
            "attach": bool(self.attached),
            "deny": False,
        }[self.foreground_rule]
        if allowed:
            self.clock.after(0.05, lambda: self.activate(window))  # activation is not instantaneous
        return int(allowed)

    def BringWindowToTop(self, window: int) -> int:
        self.timeline.append(("BringWindowToTop", window))
        return 1

    def AttachThreadInput(self, attach: int, attach_to: int, on: int) -> int:
        assert attach == self.own_thread and attach_to not in (0, self.own_thread)
        if on:
            assert attach_to not in self.attached
            self.attached.add(attach_to)
        else:
            self.attached.remove(attach_to)
        self.timeline.append(("AttachThreadInput", attach_to, bool(on)))
        return 1

    def ShowWindowAsync(self, window: int, command: int) -> int:
        assert command == win32.SW_RESTORE
        self.clock.after(0.1, lambda: setattr(self.windows[window], "minimized", False))
        return 1

    def WindowFromPoint(self, point: win32.POINT) -> int:
        for handle in self.z_order:
            window = self.windows[handle]
            left, top, right, bottom = window.rect
            if window.visible and not window.minimized and left <= point.x < right and top <= point.y < bottom:
                return handle
        return 0

    def GetWindowThreadProcessId(self, window: int, pid: Any) -> int:
        found = self.windows.get(window)
        if found is None:
            return 0
        if pid is not None:
            pid._obj.value = found.pid
        return found.thread

    def GetAncestor(self, window: int, kind: int) -> int:
        assert kind == win32.GA_ROOTOWNER
        found = self.windows[window]
        while found.owner or found.parent:
            found = self.windows[found.owner or found.parent]
        return found.handle

    def GetWindow(self, window: int, command: int) -> int:
        assert command == win32.GW_OWNER
        return self.windows[window].owner

    def FindWindowExW(self, parent: int, after: int, class_name: str, title: Any) -> int:
        assert title is None
        if parent:
            assert after == 0
            candidates = [window.handle for window in self.windows.values() if window.parent == parent]
        else:  # the top-level windows, front-most first
            candidates = list(self.z_order)
            if after:
                candidates = candidates[candidates.index(after) + 1:]
        return next((handle for handle in candidates if self.windows[handle].class_name == class_name), 0)

    def IsWindow(self, window: int) -> int:
        return int(window in self.windows)

    def IsWindowVisible(self, window: int) -> int:
        return int(self.windows[window].visible)

    def IsIconic(self, window: int) -> int:
        return int(self.windows[window].minimized)

    def IsZoomed(self, window: int) -> int:
        return int(self.windows[window].maximized)

    def GetWindowLongW(self, window: int, index: int) -> int:
        assert index == win32.GWL_EXSTYLE
        return self.windows[window].ex_style

    def GetLayeredWindowAttributes(self, window: int, key: Any, alpha: Any, flags: Any) -> int:
        found = self.windows[window]
        if not found.ex_style & win32.WS_EX_LAYERED or found.layered is None:
            return self._fail(87)  # not layered, or drawn with UpdateLayeredWindow: ERROR_INVALID_PARAMETER
        for pointer, value in zip((key, alpha, flags), found.layered):
            if pointer is not None:
                pointer._obj.value = value
        return 1

    def GetClassNameW(self, window: int, buffer: Any, size: int) -> int:
        assert size == len(buffer)
        buffer.value = self.windows[window].class_name[: size - 1]
        return len(buffer.value)

    def InternalGetWindowText(self, window: int, buffer: Any, size: int) -> int:
        assert size == len(buffer)
        buffer.value = self.windows[window].title[: size - 1]
        return len(buffer.value)

    def GetWindowRect(self, window: int, rect: Any) -> int:
        left, top, right, bottom = self.windows[window].rect
        rect._obj.left, rect._obj.top = self._logical(left - 7), self._logical(top)  # includes the invisible resize border
        rect._obj.right, rect._obj.bottom = self._logical(right + 7), self._logical(bottom + 7)
        return 1

    # ------------------------------------------------------ user32: monitors and DPI
    def EnumDisplayMonitors(self, dc: int, clip: Any, callback: Any, data: int) -> int:
        assert dc == 0 and clip is None and data == 0
        for handle in self.monitors:
            assert callback(handle, None, None, data) == 1
        return 1

    def GetMonitorInfoW(self, monitor: int, info: Any) -> int:
        target = info._obj
        assert target.cbSize == ctypes.sizeof(win32.MONITORINFOEXW)
        found = self.monitors[monitor]
        target.rcMonitor = win32.RECT(*(self._logical(value) for value in found.rect))
        target.rcWork = win32.RECT(*(self._logical(value) for value in found.rect))
        target.dwFlags = win32.MONITORINFOF_PRIMARY if found.primary else 0
        for index, unit in enumerate(struct.unpack(f"<{len(found.name)}H", found.name.encode("utf-16-le"))):
            target.szDevice[index] = unit
        return 1

    _CONTEXTS = {"unaware": 0x6010, "system": 0x9011, "per_monitor": 0x12, "per_monitor_v2": 0x22}
    _PSEUDO_CONTEXTS = {-1: "unaware", -2: "system", -3: "per_monitor", -4: "per_monitor_v2"}  # DPI_AWARENESS_CONTEXT_*

    def awareness(self) -> str:
        """The awareness of the calling thread: its own if it set one, else the process's."""
        return self.thread_dpi.get(threading.get_ident(), self.dpi)

    def _context_awareness(self, context: int) -> str | None:
        """The awareness a context names, a pseudo handle such as (HANDLE)-4 or one GetThreadDpiAwarenessContext gave."""
        pseudo = {win32.pointer_value(value): name for value, name in self._PSEUDO_CONTEXTS.items()}
        real = {value: name for name, value in self._CONTEXTS.items()}
        return pseudo.get(context) or real.get(context)

    def _logical(self, value: int) -> int:
        """A physical coordinate as the calling thread gets it: scaled down unless it is per-monitor aware."""
        if self.unaware_scale == 1.0 or self.awareness() in win32.PER_MONITOR_AWARENESS:
            return value
        return round(value / self.unaware_scale)

    def _physical(self, value: int) -> int:
        if self.unaware_scale == 1.0 or self.awareness() in win32.PER_MONITOR_AWARENESS:
            return value
        return round(value * self.unaware_scale)

    def SetProcessDpiAwarenessContext(self, context: int) -> int:
        assert context == win32.pointer_value(-4)
        if self.dpi_frozen:
            return self._fail(win32.ERROR_ACCESS_DENIED)
        self.dpi, self.dpi_frozen = "per_monitor_v2", True
        return 1

    def SetThreadDpiAwarenessContext(self, context: int) -> int:
        wanted = self._context_awareness(context)
        if wanted is None or wanted in self.thread_dpi_refused:
            return self._fail(87)  # NULL: ERROR_INVALID_PARAMETER, as for a context this Windows does not know
        previous = self._CONTEXTS[self.awareness()]
        self.thread_dpi[threading.get_ident()] = wanted
        self.timeline.append(("SetThreadDpiAwarenessContext", wanted))
        return previous

    def GetThreadDpiAwarenessContext(self) -> int:
        return self._CONTEXTS[self.awareness()]

    def AreDpiAwarenessContextsEqual(self, first: int, second: int) -> int:
        named = self._context_awareness(first), self._context_awareness(second)
        assert None not in named, "not a DPI awareness context"
        return int(named[0] == named[1])

    def GetAwarenessFromDpiAwarenessContext(self, context: int) -> int:
        return {0x6010: 0, 0x9011: 1, 0x12: 2, 0x22: 2}[context]

    def SetProcessDPIAware(self) -> int:
        if self.dpi_frozen:
            return 0
        self.dpi, self.dpi_frozen = "system", True
        return 1

    def IsProcessDPIAware(self) -> int:
        return int(self.dpi != "unaware")

    # ------------------------------------------------------------- user32: clipboard
    def OpenClipboard(self, owner: int) -> int:
        assert owner == 0
        if self.clipboard_busy > 0:
            self.clipboard_busy -= 1
            return self._fail(win32.ERROR_ACCESS_DENIED)
        assert not self.clipboard_open
        self.clipboard_open = True
        return 1

    def CloseClipboard(self) -> int:
        assert self.clipboard_open
        self.clipboard_open = False
        if self.after_close is not None:
            self.after_close()
        return 1

    def EmptyClipboard(self) -> int:
        assert self.clipboard_open
        for block in self.clipboard.values():
            del self.heap[block]
        self.clipboard = {}
        self.clipboard_owner = 0  # opened without a window
        self._clipboard_changed()
        return 1

    def GetClipboardOwner(self) -> int:
        return self.clipboard_owner

    def GetClipboardSequenceNumber(self) -> int:
        return self.clipboard_sequence

    def IsClipboardFormatAvailable(self, clipboard_format: int) -> int:
        return int(clipboard_format in self.clipboard)

    def EnumClipboardFormats(self, clipboard_format: int) -> int:
        assert self.clipboard_open
        listed = list(self.clipboard)  # in the order they were put there
        if clipboard_format == 0:
            return listed[0] if listed else self._fail(0)
        following = listed.index(clipboard_format) + 1
        return listed[following] if following < len(listed) else self._fail(0)  # the end: ERROR_SUCCESS

    def GetClipboardFormatNameW(self, clipboard_format: int, buffer: Any, size: int) -> int:
        assert size == len(buffer)
        names = {number: name for name, number in self.formats.items()}
        if clipboard_format not in names:
            return self._fail(87)  # a standard format has no name: ERROR_INVALID_PARAMETER
        buffer.value = names[clipboard_format][: size - 1]
        return len(buffer.value)

    def GetClipboardData(self, clipboard_format: int) -> int:
        assert self.clipboard_open
        return self.clipboard.get(clipboard_format, 0)

    def SetClipboardData(self, clipboard_format: int, memory: int) -> int:
        assert self.clipboard_open and memory in self.heap and not self.locks.get(memory)
        if clipboard_format in self.refused_formats:
            return 0
        self.clipboard[clipboard_format] = memory
        return memory

    def RegisterClipboardFormatW(self, name: str) -> int:
        return self.formats.setdefault(name, 0xC000 + len(self.formats))

    # --------------------------------------------------------- user32: input desktop
    def OpenInputDesktop(self, flags: int, inherit: int, access: int) -> int:
        assert (flags, inherit, access) == (0, 0, win32.DESKTOP_READOBJECTS)
        if self.secure_desktop:
            return self._fail(win32.ERROR_ACCESS_DENIED)
        return self._handle("desktop")

    def CloseDesktop(self, desktop: int) -> int:
        assert self.handles.pop(desktop)[0] == "desktop"
        return 1

    def GetUserObjectInformationW(self, handle: int, index: int, buffer: Any, size: int, needed: Any) -> int:
        assert self.handles[handle][0] == "desktop" and index == win32.UOI_NAME and size == ctypes.sizeof(buffer)
        buffer.value = self.desktop_name
        needed._obj.value = (len(self.desktop_name) + 1) * 2
        return 1

    # --------------------------------------------------------------------- kernel32
    def GetCurrentThreadId(self) -> int:
        return self.own_thread

    def GetCurrentProcess(self) -> int:
        return win32.pointer_value(-1)

    def OpenProcess(self, access: int, inherit: int, pid: int) -> int:
        assert access == win32.PROCESS_QUERY_LIMITED_INFORMATION and not inherit
        process = self.processes.get(pid)
        if process is None:
            return self._fail(87)  # ERROR_INVALID_PARAMETER: no such process
        if process.deny_open:
            return self._fail(win32.ERROR_ACCESS_DENIED)
        return self._handle("process", pid)

    def CloseHandle(self, handle: int) -> int:
        assert self.handles.pop(handle)[0] in ("process", "token")
        return 1

    def QueryFullProcessImageNameW(self, process: int, flags: int, buffer: Any, size: Any) -> int:
        kind, pid = self.handles[process]
        assert kind == "process" and flags == 0 and size._obj.value == len(buffer)
        buffer.value = self.processes[pid].path
        size._obj.value = len(buffer.value)
        return 1

    def GlobalAlloc(self, flags: int, size: int) -> int:
        assert flags == win32.GMEM_MOVEABLE and size > 0
        self._next_handle += 4
        self.heap[self._next_handle] = ctypes.create_string_buffer(size)
        return self._next_handle

    def GlobalLock(self, memory: int) -> int:
        self.locks[memory] = self.locks.get(memory, 0) + 1
        return ctypes.addressof(self.heap[memory])

    def GlobalUnlock(self, memory: int) -> int:
        assert self.locks[memory] > 0
        self.locks[memory] -= 1
        return 0

    def GlobalFree(self, memory: int) -> int:
        assert memory not in self.clipboard.values(), "freed memory the clipboard owns"
        del self.heap[memory]
        return 0

    def GlobalSize(self, memory: int) -> int:
        return ctypes.sizeof(self.heap[memory])

    def GetFullPathNameW(self, path: str, size: int, buffer: Any, file_part: int) -> int:
        assert size == len(buffer) and file_part == 0
        full = self._full_path(path)
        if len(full) >= size:
            return len(full) + 1  # the size it needs
        buffer.value = full
        self.full_paths.append(full)
        return len(full)

    def GetFileAttributesW(self, path: str) -> int:
        assert path in self.full_paths, "asked about a path that was not normalised first"
        self.timeline.append(("GetFileAttributesW", path))
        if self.attribute_gate is not None:
            self.attribute_gate.wait(10)
        separator = path.endswith("\\") and not path.endswith(":\\")
        found = self.files.get(path.rstrip("\\").casefold() if separator else path.casefold())
        if found is None or (separator and not found & win32.FILE_ATTRIBUTE_DIRECTORY):
            self._errors.code = win32.ERROR_FILE_NOT_FOUND if found is None else win32.ERROR_INVALID_NAME
            return win32.INVALID_FILE_ATTRIBUTES
        return found

    # --------------------------------------------------------------------- advapi32
    def OpenProcessToken(self, process: int, access: int, token: Any) -> int:
        assert access == win32.TOKEN_QUERY
        pid = self.own_pid if process == win32.pointer_value(-1) else self.handles[process][1]
        if self.processes[pid].deny_token:
            return self._fail(win32.ERROR_ACCESS_DENIED)
        token._obj.value = self._handle("token", pid)
        return 1

    def GetTokenInformation(self, token: int, kind: int, buffer: Any, size: int, needed: Any) -> int:
        assert self.handles[token][0] == "token" and kind == 20 and size == 4
        buffer._obj.TokenIsElevated = int(self.processes[self.handles[token][1]].elevated)
        needed._obj.value = 4
        return 1

    # ------------------------------------------------------------ the smaller DLLs
    def ShellExecuteExW(self, info: Any) -> int:
        request = info._obj
        assert request.cbSize == ctypes.sizeof(win32.SHELLEXECUTEINFOW)
        by_item = bool(request.fMask & win32.SEE_MASK_IDLIST)
        assert request.fMask == win32.SEE_MASK_NOASYNC | win32.SEE_MASK_FLAG_NO_UI | (win32.SEE_MASK_IDLIST if by_item else 0)
        assert (request.lpVerb, request.lpParameters, request.lpDirectory, request.hwnd) == (None, None, None, None)
        assert request.nShow == win32.SW_SHOWNORMAL
        single_threaded = win32.COINIT_APARTMENTTHREADED | win32.COINIT_DISABLE_OLE1DDE
        assert self.apartments.get(threading.get_ident()) == single_threaded, "ShellExecuteEx outside an STA"
        if by_item:
            assert request.lpFile is None and request.lpIDList in self.pidls, "not a live item ID list"
            path = self.pidls[request.lpIDList]
            self.timeline.append(("ShellExecuteExW", "item", path))
            code = self.item_results.get(path, 0)
            if code:
                return self._fail(code)
            self.opened_items.append(path)
            return 1
        assert request.lpIDList is None
        self.timeline.append(("ShellExecuteExW", request.lpFile))
        if self.shell_gate is not None:
            self.shell_gate.wait(10)
        code = self.shell_results.get(request.lpFile, win32.ERROR_FILE_NOT_FOUND)
        if code:
            return self._fail(code)
        self.opened.append(request.lpFile)
        return 1

    def ILCreateFromPathW(self, path: str) -> int:
        separator = path.endswith("\\") and not path.endswith(":\\")
        if self.files.get(path.rstrip("\\").casefold() if separator else path.casefold()) is None:
            return 0  # SHParseDisplayName found nothing there
        pidl = self._handle("pidl")
        self.pidls[pidl] = path
        return pidl

    def ILFree(self, pidl: int) -> None:
        assert self.handles.pop(pidl)[0] == "pidl"
        del self.pidls[pidl]

    def CoInitializeEx(self, reserved: int, flags: int) -> int:
        assert reserved == 0
        current = self.apartments.get(threading.get_ident())
        if current is None:
            self.apartments[threading.get_ident()] = flags
            return 0
        if (current ^ flags) & win32.COINIT_APARTMENTTHREADED:
            return RPC_E_CHANGED_MODE
        return 1  # S_FALSE: already initialised in this mode

    def CoUninitialize(self) -> None:
        del self.apartments[threading.get_ident()]

    def SetProcessDpiAwareness(self, value: int) -> int:
        assert value == win32.PROCESS_PER_MONITOR_DPI_AWARE
        if self.dpi_frozen:
            return E_ACCESSDENIED
        self.dpi, self.dpi_frozen = "per_monitor", True
        return 0

    def GetProcessDpiAwareness(self, process: int, value: Any) -> int:
        assert process == 0
        value._obj.value = {"unaware": 0, "system": 1, "per_monitor": 2, "per_monitor_v2": 2}[self.dpi]
        return 0

    def GetDpiForMonitor(self, monitor: int, kind: int, dpi_x: Any, dpi_y: Any) -> int:
        assert kind == win32.MDT_EFFECTIVE_DPI
        dpi_x._obj.value = dpi_y._obj.value = self.monitors[monitor].dpi
        return 0

    def DwmGetWindowAttribute(self, window: int, attribute: int, buffer: Any, size: int) -> int:
        target = buffer._obj
        assert size == ctypes.sizeof(target)
        found = self.windows[window]
        if attribute == win32.DWMWA_CLOAKED:
            assert isinstance(target, win32.DWORD)
            target.value = 2 if found.cloaked else 0
            return 0
        assert attribute == win32.DWMWA_EXTENDED_FRAME_BOUNDS and isinstance(target, win32.RECT)
        if not found.dwm_bounds:
            return E_ACCESSDENIED
        target.left, target.top, target.right, target.bottom = found.rect
        return 0

    def ImmGetDefaultIMEWnd(self, window: int) -> int:
        return self.ime_of_window.get(window, 0)


@contextmanager
def _as_windows() -> Iterator[None]:
    """``sys.platform`` reads "win32" inside: only the two places that gate on it need this."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        yield


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeWindows]:
    fake = FakeWindows()
    monkeypatch.setattr(win32, "_libraries", fake.libraries())
    monkeypatch.setattr(ctypes, "get_last_error", fake.get_last_error, raising=False)
    monkeypatch.setattr(sys, "getwindowsversion", lambda: SimpleNamespace(build=fake.build), raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(windows, "time", fake.clock)
    monkeypatch.setattr(win_uia, "time", fake.clock)
    yield fake
    fake.assert_clean()


def _backend(fake: FakeWindows) -> WindowsBackend:
    with _as_windows():
        return WindowsBackend()


@pytest.fixture
def backend(fake: FakeWindows) -> WindowsBackend:
    """A backend whose foreground window is a plain application (pid 4000, thread 40)."""
    fake.add_window(0x100, "Editor")
    fake.foreground = 0x100
    backend = _backend(fake)
    fake.timeline.clear()
    fake.calls.clear()
    return backend


def test_the_fake_implements_every_prototype():
    fake = FakeWindows()
    for library, functions in win32.PROTOTYPES.items():
        for function in functions:
            assert callable(getattr(fake.libraries()[library], function)), f"{library}.{function}"


def test_the_fake_rejects_calls_that_ctypes_would_reject(fake):
    user32 = win32.user32()
    with pytest.raises(AssertionError):
        user32.GetCursorPos()  # missing argument
    with pytest.raises((TypeError, ctypes.ArgumentError)):
        user32.GetCursorPos(ctypes.byref(win32.RECT()))  # pointer to the wrong structure
    with pytest.raises((TypeError, ctypes.ArgumentError)):
        user32.GetSystemMetrics("76")
    with pytest.raises(KeyError):
        user32.GetWindowTextW  # no prototype: must not be callable at all
    assert user32.GetForegroundWindow() is None  # NULL handles come back as None, as with ctypes


# ------------------------------------------------------------------- start-up and DPI
def test_constructor_makes_the_process_per_monitor_v2_aware(fake):
    backend = _backend(fake)
    assert backend.dpi_awareness == "per_monitor_v2"
    assert backend.name == "windows"
    assert fake.calls.count("SetProcessDpiAwarenessContext") == 1
    second = _backend(fake)  # already aware: asks, does not set again
    assert second.dpi_awareness == "per_monitor_v2"
    assert fake.calls.count("SetProcessDpiAwarenessContext") == 1


def test_dpi_awareness_reports_what_an_earlier_setting_left(fake):
    fake.dpi, fake.dpi_frozen = "system", True  # e.g. set by a manifest
    with _as_windows():
        assert win32.ensure_dpi_awareness() == "system"


def test_dpi_awareness_falls_back_on_older_windows(fake):
    fake.missing |= {"SetProcessDpiAwarenessContext"}
    with _as_windows():
        assert win32.ensure_dpi_awareness() == "per_monitor"  # through shcore
    assert "SetProcessDPIAware" not in fake.calls

    older = FakeWindows()
    older.missing |= {
        "SetProcessDpiAwarenessContext", "GetThreadDpiAwarenessContext", "AreDpiAwarenessContextsEqual",
        "GetAwarenessFromDpiAwarenessContext", "SetProcessDpiAwareness", "GetProcessDpiAwareness",
    }  # fmt: skip
    with pytest.MonkeyPatch.context() as patch, _as_windows():
        patch.setattr(win32, "_libraries", older.libraries())
        assert win32.ensure_dpi_awareness() == "system"  # SetProcessDPIAware is all there is
    assert older.calls.count("SetProcessDPIAware") == 1


def test_dpi_awareness_never_raises(fake):
    fake.missing |= set(win32.PROTOTYPES["user32"]) | set(win32.PROTOTYPES["shcore"])
    with _as_windows():
        assert win32.ensure_dpi_awareness() == "unaware"
        assert win32.raise_thread_dpi_awareness() == "unaware"
        assert win32.thread_dpi_context() is None


def _watchdog_poll(fake: FakeWindows, backend: WindowsBackend) -> tuple[tuple[int, int], tuple[int, int], str]:
    """On a thread of its own, as the takeover watchdog: (the pointer as that thread reads it
    itself, what ``poll_user_input`` reports there, the thread's awareness afterwards)."""
    seen: list[tuple[tuple[int, int], tuple[int, int], str]] = []

    def watch() -> None:
        own = win32.POINT()
        win32.user32().GetCursorPos(ctypes.byref(own))
        seen.append(((own.x, own.y), backend.poll_user_input().cursor, fake.awareness()))

    thread = threading.Thread(target=watch)
    thread.start()
    thread.join(5)
    assert seen, "poll_user_input did not return"
    return seen[0]


@pytest.mark.parametrize("forced", ["unaware", "system"])
def test_a_process_forced_below_per_monitor_awareness_gets_a_per_monitor_thread(fake, caplog, forced):
    """A compatibility setting (高 DPI 設定の変更 → 「システム」) fixes the process's mode before Qt can set it."""
    fake.dpi, fake.dpi_frozen = forced, True
    fake.unaware_scale = 1.5  # the monitor is at 150 %: a thread that is not per-monitor aware sees 1280 x 720
    fake.add_window(0x100, "Editor")
    fake.foreground = 0x100
    fake.cursor = (1500, 900)
    with caplog.at_level(logging.WARNING, logger="hayate.desktop.windows"):
        backend = _backend(fake)
    assert (backend.process_dpi_awareness, backend.dpi_awareness) == (forced, "per_monitor_v2")
    assert fake.dpi == forced and fake.awareness() == "per_monitor_v2"  # this thread's own, the process stays as it is
    assert [record.levelname for record in caplog.records] == ["WARNING"] and f"DPI {forced}" in caplog.text
    # The backend's thread works in physical pixels ...
    assert backend.monitors()[0].rect == backend.virtual_rect() == Rect(0, 0, 1920, 1080)
    assert backend.cursor_pos() == (1500, 900)
    backend.move(1800, 1000)
    assert fake.cursor == (1800, 1000) and "SetCursorPos" not in fake.calls
    # ... and so does the watchdog's poll, whose thread gets its own awareness back afterwards
    assert _watchdog_poll(fake, backend) == ((1200, 667), (1800, 1000), forced)


def test_a_thread_is_made_per_monitor_v1_aware_where_windows_knows_no_v2(fake):
    fake.dpi, fake.dpi_frozen = "system", True
    fake.thread_dpi_refused.add("per_monitor_v2")  # Windows 10 1607
    backend = _backend(fake)
    assert (backend.process_dpi_awareness, backend.dpi_awareness) == ("system", "per_monitor")
    assert [event for event in fake.timeline if event[0] == "SetThreadDpiAwarenessContext"] == [
        ("SetThreadDpiAwarenessContext", "per_monitor")
    ]


@pytest.mark.parametrize("windows_version", ["before 10 1607", "refuses"])
def test_the_backend_refuses_to_start_where_no_thread_can_be_made_per_monitor_aware(fake, caplog, windows_version):
    fake.dpi, fake.dpi_frozen = "unaware", True
    if windows_version == "refuses":
        fake.thread_dpi_refused |= {"per_monitor_v2", "per_monitor"}
    else:  # no awareness contexts at all: the process's awareness is all there is
        fake.missing |= {
            "SetProcessDpiAwarenessContext", "SetThreadDpiAwarenessContext", "GetThreadDpiAwarenessContext",
            "AreDpiAwarenessContextsEqual", "GetAwarenessFromDpiAwarenessContext",
        }  # fmt: skip
    with caplog.at_level(logging.ERROR, logger="hayate.desktop.windows"), pytest.raises(BackendError, match=r"DPI awareness: unaware.*compatibility setting"):
        _backend(fake)
    assert "could not be made per-monitor aware" in caplog.text
    assert fake.timeline == [] and fake.awareness() == "unaware"


def test_a_per_monitor_aware_process_changes_no_thread(fake):
    fake.add_window(0x100, "Editor")
    backend = _backend(fake)
    assert backend.process_dpi_awareness == backend.dpi_awareness == "per_monitor_v2"
    fake.cursor = (700, 400)
    assert _watchdog_poll(fake, backend) == ((700, 400), (700, 400), "per_monitor_v2")
    assert "SetThreadDpiAwarenessContext" not in fake.calls


def test_a_second_backend_on_a_corrected_thread_keeps_the_watchdog_in_step(fake):
    """The thread is per-monitor aware already when the next backend starts on it; the process is not."""
    fake.dpi, fake.dpi_frozen = "unaware", True
    fake.unaware_scale = 1.5
    _backend(fake).close()
    second = _backend(fake)
    assert second.dpi_awareness == "per_monitor_v2"
    fake.cursor = (1800, 1000)
    assert _watchdog_poll(fake, second) == ((1200, 667), (1800, 1000), "unaware")


def _ui_reading(fake: FakeWindows, window: int) -> tuple[tuple[int, int, int, int], tuple[int, int], str]:
    """What the calling thread reads: a window's rectangle without DWM (GetWindowRect), the
    pointer, and its own awareness."""
    rect, point = win32.RECT(), win32.POINT()
    win32.user32().GetWindowRect(window, ctypes.byref(rect))
    win32.user32().GetCursorPos(ctypes.byref(point))
    return (rect.left, rect.top, rect.right, rect.bottom), (point.x, point.y), fake.awareness()


@pytest.mark.parametrize("forced", ["unaware", "system"])
def test_physical_pixels_lets_the_ui_thread_read_what_the_backend_reads(fake, forced):
    """The backend's thread corrected its awareness, the UI thread kept the process's: a window it
    measures before it is shown (no DWM bounds yet: GetWindowRect) is scaled there, and only
    inside physical_pixels() in the backend's terms, as the capture of that rectangle needs."""
    fake.dpi, fake.dpi_frozen = forced, True
    fake.unaware_scale = 1.5
    fake.add_window(0x300, "probe", pid=fake.own_pid, rect=(1507, 900, 1555, 924), visible=False, dwm_bounds=False)
    fake.cursor = (1800, 1000)
    seen: list[tuple] = []

    def ui_thread() -> None:
        seen.append(_ui_reading(fake, 0x300))
        with win32.physical_pixels():
            seen.append(_ui_reading(fake, 0x300))
        seen.append(_ui_reading(fake, 0x300))

    with _as_windows():
        backend = _backend(fake)
        thread = threading.Thread(target=ui_thread)
        thread.start()
        thread.join(5)
    assert seen == [
        ((1000, 600, 1041, 621), (1200, 667), forced),
        ((1500, 900, 1562, 931), (1800, 1000), "per_monitor_v2"),  # what the backend's thread reads
        ((1000, 600, 1041, 621), (1200, 667), forced),
    ]
    assert backend.cursor_pos() == (1800, 1000)


@pytest.mark.parametrize("aware", ["process", "thread"])
def test_physical_pixels_changes_nothing_on_a_thread_that_reads_physical_pixels_already(fake, aware):
    """Qt's case (the process is per-monitor aware, and so is every thread), and the backend's own
    thread, made per-monitor aware in a process that is not."""
    if aware == "thread":
        fake.dpi, fake.dpi_frozen = "unaware", True
        fake.unaware_scale = 1.5
    fake.add_window(0x300, "probe", rect=(100, 100, 200, 200))
    _backend(fake)
    fake.timeline.clear()
    with _as_windows(), win32.physical_pixels():
        assert _ui_reading(fake, 0x300) == ((93, 100, 207, 207), (640, 360), "per_monitor_v2")
    assert fake.timeline == []


def test_physical_pixels_falls_back_on_version_1_and_restores_after_an_error(fake):
    fake.dpi, fake.dpi_frozen = "system", True
    fake.thread_dpi_refused.add("per_monitor_v2")  # Windows 10 1607
    with _as_windows(), pytest.raises(RuntimeError), win32.physical_pixels():
        assert fake.awareness() == "per_monitor"
        raise RuntimeError
    assert fake.awareness() == "system"
    assert [event[1] for event in fake.timeline if event[0] == "SetThreadDpiAwarenessContext"] == ["per_monitor", "system"]


@pytest.mark.parametrize("system", ["before Windows 10 1607", "refuses", "fails", "not Windows"])
def test_physical_pixels_leaves_a_thread_that_cannot_change_as_it_is(fake, system):
    fake.dpi, fake.dpi_frozen = "unaware", True
    if system == "refuses":
        fake.thread_dpi_refused |= {"per_monitor_v2", "per_monitor"}
    elif system == "fails":
        fake.missing |= set(win32.PROTOTYPES["user32"]) | set(win32.PROTOTYPES["shcore"])
    elif system == "before Windows 10 1607":
        fake.missing |= {"SetThreadDpiAwarenessContext", "GetThreadDpiAwarenessContext", "AreDpiAwarenessContextsEqual"}
    entered = False
    with pytest.MonkeyPatch.context() as patch:
        # (Set either way: the Windows test jobs really run on "win32", TEST-2.)
        patch.setattr(sys, "platform", "linux" if system == "not Windows" else "win32")
        with win32.physical_pixels():
            entered = True
    assert entered and fake.awareness() == "unaware" and fake.timeline == []
    if system == "not Windows":
        assert fake.calls == []


def test_is_elevated_reports_the_token_the_process_started_with(fake):
    assert _backend(fake).is_elevated() is False
    fake.processes[fake.own_pid].elevated = True  # 「管理者として実行」
    elevated = _backend(fake)
    calls = len(fake.calls)
    assert elevated.is_elevated() is True
    seen: list[bool] = []
    thread = threading.Thread(target=lambda: seen.append(elevated.is_elevated()))  # any thread may ask
    thread.start()
    thread.join(5)
    assert seen == [True] and len(fake.calls) == calls  # answered from what the constructor found
    assert DesktopBackend.is_elevated(elevated) is False  # the default of backends that cannot tell
    fake.processes[fake.own_pid].deny_token = True  # Windows does not describe the token
    assert _backend(fake).is_elevated() is False


@pytest.mark.parametrize("build, supported", [(19040, False), (19041, True), (22631, True)])
def test_capture_exclusion_depends_on_the_windows_build(fake, build, supported):
    fake.build = build
    assert _backend(fake).supports_capture_exclusion is supported


# ----------------------------------------------------------------------------- screen
def test_monitors_primary_first_then_left_to_right_with_scale_and_name(fake):
    fake.monitors = {
        0x20: FakeMonitor((1920, 0, 4480, 1440), dpi=144, name="\\\\.\\DISPLAY2"),
        0x21: FakeMonitor((-1280, 56, 0, 1080), dpi=120, name="\\\\.\\DISPLAY3"),
        0x22: FakeMonitor((0, 0, 1920, 1080), primary=True, name="\\\\.\\DISPLAY1"),
    }
    monitors = _backend(fake).monitors()
    assert [(m.index, m.rect, m.primary, m.scale, m.name) for m in monitors] == [
        (0, Rect(0, 0, 1920, 1080), True, 1.0, "\\\\.\\DISPLAY1"),
        (1, Rect(-1280, 56, 1280, 1024), False, 1.25, "\\\\.\\DISPLAY3"),
        (2, Rect(1920, 0, 2560, 1440), False, 1.5, "\\\\.\\DISPLAY2"),
    ]


def test_monitors_are_cached_for_a_second(fake, backend):
    first = backend.monitors()
    first.append("callers may change their copy")
    fake.clock.sleep(0.9)
    assert len(backend.monitors()) == 1
    assert fake.calls.count("EnumDisplayMonitors") == 1
    fake.clock.sleep(0.2)
    fake.monitors[0x30] = FakeMonitor((1920, 0, 3840, 1080), name="\\\\.\\DISPLAY2")
    assert len(backend.monitors()) == 2
    assert fake.calls.count("EnumDisplayMonitors") == 2
    assert backend.virtual_rect() == Rect(0, 0, 3840, 1080)


def test_monitors_keep_the_last_answer_when_enumeration_fails(fake, backend):
    assert len(backend.monitors()) == 1
    fake.monitors = {}
    fake.clock.sleep(5)
    assert len(backend.monitors()) == 1
    fresh = _backend(fake)
    with pytest.raises(BackendError, match="No monitor"):
        fresh.monitors()


def test_monitor_scale_defaults_to_one_without_shcore(fake, backend):
    fake.missing.add("GetDpiForMonitor")
    assert backend.monitors()[0].scale == 1.0


class FakeGrabber:
    """mss stand-in: BGRX pixels whose colour encodes the grabbed position."""

    created = 0
    failures = 0  # the next grabs raise

    def __init__(self) -> None:
        type(self).created += 1
        self.closed = False

    def grab(self, region: dict[str, int]) -> Any:
        if type(self).failures:
            type(self).failures -= 1
            raise RuntimeError("BitBlt failed")
        blue, green, red = region["left"] % 256, region["top"] % 256, 200
        return SimpleNamespace(bgra=bytes([blue, green, red, 0]) * (region["width"] * region["height"]))

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def grabber(monkeypatch: pytest.MonkeyPatch) -> type[FakeGrabber]:
    FakeGrabber.created = FakeGrabber.failures = 0
    module = ModuleType("mss")
    module.MSS = FakeGrabber  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mss", module)
    return FakeGrabber


def test_capture_returns_rgb_of_exactly_the_requested_size(backend, grabber):
    image = backend.capture(Rect(10, 20, 31, 17))
    assert (image.mode, image.size) == ("RGB", (31, 17))
    assert image.getpixel((0, 0)) == (200, 20, 10) and image.getpixel((30, 16)) == (200, 20, 10)
    backend.capture(Rect(-1920, 0, 5, 5))
    assert grabber.created == 1  # the grabber is kept


def test_capture_recreates_the_grabber_once_then_gives_up(backend, grabber):
    backend.capture(Rect(0, 0, 4, 4))
    first = backend._mss
    grabber.failures = 1
    assert backend.capture(Rect(0, 0, 4, 4)).size == (4, 4)
    assert first.closed and grabber.created == 2
    grabber.failures = 2
    with pytest.raises(BackendError, match="could not be captured"):
        backend.capture(Rect(0, 0, 4, 4))
    assert backend.capture(Rect(0, 0, 4, 4)).size == (4, 4)  # and recovers afterwards


def test_capture_supports_the_old_mss_factory_and_rejects_empty_areas(backend, monkeypatch):
    module = ModuleType("mss")
    module.mss = FakeGrabber  # type: ignore[attr-defined]  # mss < 10.2 has no MSS class
    monkeypatch.setitem(sys.modules, "mss", module)
    assert backend.capture(Rect(0, 0, 2, 2)).size == (2, 2)
    for empty in (Rect(0, 0, 0, 5), Rect(0, 0, 5, -1)):
        with pytest.raises(BackendError, match="empty"):
            backend.capture(empty)


def test_cursor_pos_and_poll_user_input(fake, backend):
    fake.cursor = (-300, 45)
    assert backend.cursor_pos() == (-300, 45)
    snapshot = backend.poll_user_input()
    assert (snapshot.cursor, snapshot.escape_down) == ((-300, 45), False)
    fake.user_down.add(win32.VK_ESCAPE)
    fake.cursor = (5, 6)
    snapshot = backend.poll_user_input()
    assert (snapshot.cursor, snapshot.escape_down) == ((5, 6), True)


def test_poll_user_input_never_fails_and_repeats_the_last_state(fake, backend):
    fake.cursor = (11, 12)
    backend.poll_user_input()
    fake.secure_desktop = True
    assert backend.poll_user_input().cursor == (11, 12)
    with pytest.raises(BackendError, match="locked"):
        backend.cursor_pos()
    fake.secure_desktop = False
    fake.missing.add("GetAsyncKeyState")  # anything going wrong inside must not escape
    assert backend.poll_user_input().cursor == (11, 12)


def test_poll_user_input_works_from_a_second_thread(fake, backend):
    results: list[Any] = []
    thread = threading.Thread(target=lambda: results.append(backend.poll_user_input()))
    thread.start()
    thread.join(5)
    assert results and results[0].cursor == fake.cursor


# ------------------------------------------------------------------------------ mouse
ABSOLUTE_MOVE = win32.MOUSEEVENTF_MOVE | win32.MOUSEEVENTF_ABSOLUTE | win32.MOUSEEVENTF_VIRTUALDESK


def test_move_sends_one_absolute_event_over_the_virtual_desktop(fake, backend):
    fake.virtual = (-1920, -200, 5760, 1640)
    backend.move(-1000, 700)
    assert fake.cursor == (-1000, 700)
    assert fake.mouse() == [("mouse", ABSOLUTE_MOVE, 10468, 35965, 0)]
    assert fake.batches == [1] and "SetCursorPos" not in fake.calls


def test_move_reaches_every_pixel_of_a_row(fake, backend):
    for x in range(0, 1920, 7):
        backend.move(x, 1079)
        assert backend.cursor_pos() == (x, 1079)
    assert "SetCursorPos" not in fake.calls


def test_move_corrects_a_position_that_absolute_coordinates_missed(fake, backend):
    fake.cursor_error = 1
    backend.move(500, 400)
    assert fake.cursor == (500, 400)
    assert fake.timeline[1:] == [("SetCursorPos", 500, 400), ("mouse", win32.MOUSEEVENTF_MOVE, 0, 0, 0)]


def test_move_clamps_to_the_virtual_desktop(fake, backend):
    backend.move(-50, 99999)
    assert fake.cursor == (0, 1079)
    assert "SetCursorPos" not in fake.calls  # the clamped position is the target, not a miss


def test_mouse_buttons_press_and_release_at_the_pointer(fake, backend):
    backend.mouse_down()
    backend.mouse_up()
    backend.mouse_down("right")
    backend.mouse_up("right")
    backend.mouse_down("middle")
    backend.mouse_up("middle")
    assert [event[1] for event in fake.mouse()] == [0x0002, 0x0004, 0x0008, 0x0010, 0x0020, 0x0040]
    assert all(event[2:] == (0, 0, 0) for event in fake.mouse())
    with pytest.raises(BackendError, match="Unknown mouse button"):
        backend.mouse_down("side")


def test_mouse_buttons_are_swapped_for_left_handed_settings(fake, backend):
    fake.swap_buttons = True
    backend.mouse_down("left")
    backend.mouse_up("left")
    backend.mouse_down("right")
    backend.mouse_up("right")
    assert [event[1] for event in fake.mouse()] == [0x0008, 0x0010, 0x0002, 0x0004]


def test_scroll_sends_wheel_events(fake, backend):
    backend.scroll(0, 1)
    backend.scroll(0, -1)
    backend.scroll(1, 0)
    backend.scroll(-1, 0)
    backend.scroll(0, 0)
    assert [event[1:] for event in fake.mouse()] == [
        (0x0800, 0, 0, 0xFFFFFF88),
        (0x0800, 0, 0, 120),
        (0x1000, 0, 0, 120),
        (0x1000, 0, 0, 0xFFFFFF88),
    ]


def test_click_on_an_elevated_window_is_refused_before_anything_is_sent(fake, backend):
    fake.add_window(0x200, "Task Manager", pid=5000, rect=(1000, 0, 1900, 600))
    fake.z_order.insert(0, fake.z_order.pop())
    fake.processes[5000] = FakeProcess(r"C:\Windows\System32\Taskmgr.exe", elevated=True)
    fake.cursor = (1500, 300)
    with pytest.raises(BackendError, match="running as administrator"):
        backend.mouse_down()
    assert fake.mouse() == []
    backend.mouse_up()  # releasing is always allowed
    fake.cursor = (200, 200)  # over the normal window
    backend.mouse_down()
    backend.mouse_up()
    assert len(fake.mouse()) == 3


def test_click_on_the_lock_screen_is_refused(fake, backend):
    fake.secure_desktop = True
    with pytest.raises(BackendError, match="locked or showing a Windows security prompt"):
        backend.mouse_down()
    fake.secure_desktop = False
    fake.cursor = (5, 5)  # bare desktop: no window to refuse
    backend.mouse_down()
    backend.mouse_up()


def test_a_click_waits_until_the_user_lets_go_of_a_modifier_and_is_then_refused(fake, backend):
    """Pressed with the user's Ctrl+Alt down, the click would be a Ctrl+Alt+click; pressed once they
    are up, it would go where the user's shortcut may have changed what is there."""
    fake.user_down |= {win32.VK_CONTROL, win32.VK_MENU}
    fake.clock.after(0.4, lambda: fake.user_down.clear())
    started = fake.clock.now
    with pytest.raises(BackendError, match="user was holding a modifier key, so nothing was clicked"):
        backend.mouse_down()
    assert 0.4 <= fake.clock.now - started < 0.5  # refused once the keys are up: the next look shows what the user did
    assert fake.mouse() == []
    started = fake.clock.now
    backend.mouse_down()  # the next try goes ahead at once
    backend.mouse_up()
    assert fake.clock.now == started
    assert [event[1] for event in fake.mouse()] == [win32.MOUSEEVENTF_LEFTDOWN, win32.MOUSEEVENTF_LEFTUP]


def test_a_modifier_the_user_lets_go_of_at_once_still_refuses_a_click(fake, backend):
    """A key down at the first look may have been held for long: the Alt of an Alt+Tab that ends just
    after it brings another window under the point. (Our hot keys' Ctrl+Alt, let go a moment after
    their Space, hold the agent's input in the app until they are up.)"""
    fake.user_down |= {win32.VK_CONTROL, win32.VK_MENU}
    fake.clock.after(0.015, lambda: fake.user_down.discard(win32.VK_MENU))
    fake.clock.after(0.025, lambda: fake.user_down.clear())
    started = fake.clock.now
    with pytest.raises(UserKeyHeld, match="user was holding a modifier key, so nothing was clicked"):
        backend.mouse_down()
    assert 0.025 <= fake.clock.now - started < 0.05  # refused as soon as the keys are up
    assert fake.mouse() == []
    fake.add_window(0x200, "Bank", pid=4100, thread=41, rect=(100, 100, 1600, 700))
    fake.z_order.remove(0x200)
    fake.z_order.append(0x200)  # behind the editor
    backend.move(300, 300)
    fake.user_down.add(win32.VK_MENU)  # held for a second already

    def alt_tab_ends() -> None:
        fake.user_down.discard(win32.VK_MENU)
        fake.activate(0x200)

    fake.clock.after(0.015, alt_tab_ends)
    with pytest.raises(UserKeyHeld, match="so nothing was clicked"):
        backend.mouse_down()
    assert [event[1] for event in fake.mouse()] == [ABSOLUTE_MOVE]


def _user_takes_the_mouse(fake: FakeWindows) -> None:
    """Into another window: the watchdog stops the run, which the backend does not see."""
    fake.clock.after(0.3, lambda: setattr(fake, "cursor", (1200, 400)))


def _user_switches_windows(fake: FakeWindows) -> None:
    """Alt+Tab: the window that was behind comes to the front as Alt comes up, under the point and
    with the keyboard."""
    fake.clock.after(0.5, lambda: fake.activate(0x200))


def _user_presses_esc(fake: FakeWindows) -> None:
    """Which stops the run."""
    fake.clock.after(0.2, lambda: fake.user_down.add(win32.VK_ESCAPE))
    fake.clock.after(0.3, lambda: fake.user_down.discard(win32.VK_ESCAPE))


@pytest.mark.parametrize("meanwhile", [_user_takes_the_mouse, _user_switches_windows, _user_presses_esc])
@pytest.mark.parametrize(
    "act, done",
    [
        (lambda backend: backend.mouse_down(), "clicked"),
        (lambda backend: backend.scroll(0, 3), "scrolled"),
        (lambda backend: backend.key_down("enter"), "typed"),
        (lambda backend: backend.type_text("yes\n"), "typed"),
    ],
)
def test_nothing_goes_out_after_a_modifier_the_user_held_whatever_they_did_meanwhile(fake, backend, meanwhile, act, done):
    """The caller checked the window at (300, 300), the editor, and the window with the keyboard
    before the call; while the user holds Alt, the screen and the run can change under it."""
    fake.add_window(0x200, "Bank", pid=4100, thread=41, rect=(100, 100, 1600, 700))
    fake.z_order.remove(0x200)
    fake.z_order.append(0x200)  # behind the editor
    backend.move(300, 300)
    fake.timeline.clear()
    fake.user_down.add(win32.VK_MENU)
    meanwhile(fake)
    fake.clock.after(0.5, lambda: fake.user_down.discard(win32.VK_MENU))
    with pytest.raises(BackendError, match=f"user was holding a modifier key, so nothing was {done}"):
        act(backend)
    assert fake.timeline == []


def test_the_esc_that_cancels_a_drag_goes_out_once_the_user_lets_go_of_a_modifier(fake, backend):
    """The user takes the mouse in the middle of the agent's drag, Shift down: the run stops, and
    the executor presses Esc before it lets go of the button, or the release would drop what is
    dragged where the pointer happens to be."""
    backend.mouse_down()
    fake.user_down.add(win32.VK_SHIFT)
    fake.clock.after(0.3, lambda: fake.user_down.clear())
    started = fake.clock.now
    backend.key_down("esc")  # not with Shift: it waits, and then goes out all the same
    backend.key_up("esc")
    backend.mouse_up()
    assert 0.3 <= fake.clock.now - started < 0.4
    assert [event[:3] if event[0] == "key" else event[:2] for event in fake.timeline] == [
        ("mouse", win32.MOUSEEVENTF_LEFTDOWN), ("key", win32.VK_ESCAPE, "down"), ("key", win32.VK_ESCAPE, "up"),
        ("mouse", win32.MOUSEEVENTF_LEFTUP),
    ]  # fmt: skip
    fake.user_down.add(win32.VK_SHIFT)  # with no button down, Esc is input like any other
    fake.clock.after(0.3, lambda: fake.user_down.clear())
    with pytest.raises(UserKeyHeld, match="user was holding a modifier key, so nothing was typed"):
        backend.key_down("esc")
    assert len(fake.timeline) == 4


@pytest.mark.parametrize("hold", [3.0, 31.0])
def test_the_esc_that_cancels_a_drag_waits_for_a_long_hold_of_the_user(fake, backend, hold):
    """The user talks with the summon key held (a voice input lasts up to 30 s) when the agent's drag
    is cancelled: let go of without the Esc, the button would drop what is dragged."""
    backend.mouse_down()
    fake.user_down |= {win32.VK_CONTROL, win32.VK_MENU}
    fake.clock.after(hold, lambda: fake.user_down.clear())
    started = fake.clock.now
    backend.key_down("esc")
    backend.key_up("esc")
    backend.mouse_up()
    assert hold <= fake.clock.now - started < hold + 0.1  # never with Ctrl down: Ctrl+Esc opens Start
    assert [event[:3] if event[0] == "key" else event[:2] for event in fake.timeline] == [
        ("mouse", win32.MOUSEEVENTF_LEFTDOWN), ("key", win32.VK_ESCAPE, "down"), ("key", win32.VK_ESCAPE, "up"),
        ("mouse", win32.MOUSEEVENTF_LEFTUP),
    ]  # fmt: skip


def test_the_esc_that_cancels_a_drag_gives_up_on_a_key_that_stays_down(fake, backend):
    """Refused after _CANCEL_WAIT_S, with nothing sent: the caller then lets go of the button."""
    backend.mouse_down()
    fake.user_down.add(win32.VK_CONTROL)
    started = fake.clock.now
    with pytest.raises(UserKeyHeld, match="user is holding a modifier key; nothing was typed"):
        backend.key_down("esc")
    assert windows._CANCEL_WAIT_S <= fake.clock.now - started < windows._CANCEL_WAIT_S + 0.1
    backend.mouse_up()
    assert [event[:2] for event in fake.timeline] == [("mouse", win32.MOUSEEVENTF_LEFTDOWN), ("mouse", win32.MOUSEEVENTF_LEFTUP)]
    fake.user_down.clear()


def test_a_modifier_the_agent_has_just_let_go_of_only_delays_the_next_input(fake, backend):
    """Windows updates the key state once every low-level keyboard hook has seen the release: a slow
    hook keeps the agent's own Ctrl, or the Shift of a shifted character, down for a while."""
    backend.key_down("ctrl")
    backend.key_up("ctrl")
    fake.user_down.add(win32.VK_CONTROL)  # what Windows still reports
    fake.clock.after(0.2, lambda: fake.user_down.clear())
    started = fake.clock.now
    backend.mouse_down()
    backend.mouse_up()
    assert 0.2 <= fake.clock.now - started < 0.3
    backend.key_down("?")  # typed as Shift+/ on this layout
    backend.key_up("?")
    fake.user_down.add(win32.VK_SHIFT)
    fake.clock.after(0.3, lambda: fake.user_down.clear())
    backend.type_text("x")
    assert fake.typed_text() == "x"
    backend.key_down("ctrl")
    backend.key_up("ctrl")
    fake.user_down |= {win32.VK_CONTROL, win32.VK_MENU}  # an Alt beside it is the user's
    fake.clock.after(0.2, lambda: fake.user_down.clear())
    with pytest.raises(BackendError, match="user was holding a modifier key, so nothing was scrolled"):
        backend.scroll(0, 1)
    fake.clock.sleep(0.5)  # long after the agent let go of it, a Ctrl that is down is the user's
    fake.user_down.add(win32.VK_CONTROL)
    fake.clock.after(0.2, lambda: fake.user_down.clear())
    with pytest.raises(BackendError, match="user was holding a modifier key, so nothing was clicked"):
        backend.mouse_down()
    assert [event[1] for event in fake.mouse()] == [win32.MOUSEEVENTF_LEFTDOWN, win32.MOUSEEVENTF_LEFTUP]


@pytest.mark.parametrize("held", [win32.VK_CONTROL, win32.VK_SHIFT, win32.VK_MENU, win32.VK_LWIN, win32.VK_RWIN])
def test_a_click_gives_up_while_the_user_keeps_a_modifier_down(fake, backend, held):
    fake.user_down.add(held)
    started = fake.clock.now
    with pytest.raises(UserKeyHeld, match="user is holding a modifier key; nothing was clicked"):
        backend.mouse_down("right")
    assert 1.5 <= fake.clock.now - started < 1.6
    assert fake.mouse() == []
    started = fake.clock.now
    backend.move(300, 300)  # moves and releases never wait: a release must always happen
    backend.mouse_up("right")
    assert fake.clock.now == started
    assert [event[1] for event in fake.mouse()] == [ABSOLUTE_MOVE, win32.MOUSEEVENTF_RIGHTUP]


def test_a_scroll_waits_until_the_user_lets_go_of_a_modifier_and_is_then_refused(fake, backend):
    """With Ctrl down the wheel zooms, with Shift it scrolls sideways."""
    fake.user_down.add(win32.VK_CONTROL)
    fake.clock.after(0.3, lambda: fake.user_down.clear())
    started = fake.clock.now
    with pytest.raises(BackendError, match="user was holding a modifier key, so nothing was scrolled"):
        backend.scroll(0, 1)
    assert 0.3 <= fake.clock.now - started < 0.4
    fake.user_down.add(win32.VK_CONTROL)
    fake.clock.after(0.025, lambda: fake.user_down.clear())  # up at once: refused all the same
    with pytest.raises(UserKeyHeld, match="so nothing was scrolled"):
        backend.scroll(0, 2)
    fake.user_down.add(win32.VK_SHIFT)
    with pytest.raises(UserKeyHeld, match="user is holding a modifier key; nothing was scrolled"):
        backend.scroll(0, 1)
    assert fake.mouse() == []
    fake.user_down.clear()
    backend.scroll(0, 2)
    assert [event[1:] for event in fake.mouse()] == [(win32.MOUSEEVENTF_WHEEL, 0, 0, (-2 * 120) & 0xFFFFFFFF)]


def test_clicks_and_scrolls_with_modifiers_the_agent_holds_do_not_wait(fake, backend):
    started = fake.clock.now
    backend.key_down("ctrl")
    backend.key_down("shift")
    backend.mouse_down()
    backend.mouse_up()
    backend.scroll(0, 1)
    backend.key_up("shift")
    backend.key_up("ctrl")
    assert fake.clock.now == started
    assert [event[1] for event in fake.mouse()] == [win32.MOUSEEVENTF_LEFTDOWN, win32.MOUSEEVENTF_LEFTUP, win32.MOUSEEVENTF_WHEEL]


def test_the_modifiers_are_looked_at_after_the_ime_is_switched_off(fake, backend, ime):
    """Switching an IME off takes a moment: a modifier the user presses meanwhile must still hold the click back."""
    fake.clock.after(0.05, lambda: fake.user_down.add(win32.VK_CONTROL))  # while the IME settles (0.2 s)
    fake.clock.after(0.6, lambda: fake.user_down.clear())
    started = fake.clock.now
    with pytest.raises(BackendError, match="user was holding a modifier key, so nothing was clicked"):
        backend.mouse_down()
    assert fake.clock.now - started >= 0.6
    assert [event[:2] for event in fake.timeline] == [("ime", "off")]
    backend.restore_input()


# --------------------------------------------------------------------------- keyboard
def test_named_keys_carry_scan_code_and_extended_flag(fake, backend):
    backend.key_down("enter")
    backend.key_up("enter")
    backend.key_down("left")
    backend.key_up("left")
    assert fake.keys() == [
        ("key", 0x0D, "down", 0x1C, False),
        ("key", 0x0D, "up", 0x1C, False),
        ("key", 0x25, "down", 0x4B, True),
        ("key", 0x25, "up", 0x4B, True),
    ]
    assert fake.batches == [1, 1, 1, 1]


def test_scan_codes_are_overridden_for_printscreen_and_pause_and_masked_otherwise(fake, backend):
    for key in ("printscreen", "pause", "f5"):
        backend.key_down(key)
        backend.key_up(key)
    downs = [event for event in fake.keys() if event[2] == "down"]
    assert downs == [
        ("key", 0x2C, "down", 0x37, True),
        ("key", 0x13, "down", 0x45, False),
        ("key", 0x74, "down", 0x34, False),  # the fake answers 0x134: only the low byte is a scan code
    ]


def test_every_named_key_can_be_pressed_and_released(fake, backend):
    for key in sorted(NAMED_KEYS):
        backend.key_down(key)
        backend.key_up(key)
    assert [event[1] for event in fake.keys() if event[2] == "down"] == [VIRTUAL_KEYS[key] for key in sorted(NAMED_KEYS)]
    assert {event[1] for event in fake.keys() if event[4]} == {VIRTUAL_KEYS[key] for key in EXTENDED_KEYS}


def test_letters_and_digits_use_fixed_virtual_keys(fake, backend):
    backend.key_down("ctrl")
    backend.key_down("a")
    backend.key_up("a")
    backend.key_up("ctrl")
    assert [event[1:3] for event in fake.keys()] == [(0x11, "down"), (0x41, "down"), (0x41, "up"), (0x11, "up")]
    assert "VkKeyScanExW" not in fake.calls


def test_shifted_punctuation_is_wrapped_in_shift(fake, backend):
    backend.key_down("?")
    assert [event[1:3] for event in fake.keys()] == [(0x10, "down"), (VK_OEM_2, "down")]
    assert fake.batches == [2]  # one uninterrupted SendInput call
    backend.key_up("?")
    assert [event[1:3] for event in fake.keys()][2:] == [(VK_OEM_2, "up"), (0x10, "up")]
    assert fake.keys()[1] == ("key", VK_OEM_2, "down", 0x35, False)


def test_unshifted_punctuation_and_shift_held_by_the_agent(fake, backend):
    backend.key_down("/")
    backend.key_up("/")
    assert [event[1:3] for event in fake.keys()] == [(VK_OEM_2, "down"), (VK_OEM_2, "up")]
    fake.timeline.clear()
    backend.key_down("shift")
    backend.key_down("?")  # Shift is already down: no second Shift
    backend.key_up("?")
    backend.key_up("shift")
    assert [event[1:3] for event in fake.keys()] == [(0x10, "down"), (VK_OEM_2, "down"), (VK_OEM_2, "up"), (0x10, "up")]


def test_characters_the_layout_cannot_type_are_sent_as_unicode(fake, backend):
    backend.key_down("~")  # not on the layout
    backend.key_up("~")
    backend.key_down("{")  # needs AltGr on the layout
    backend.key_up("{")
    assert fake.keys() == [("char", 0x7E, "down"), ("char", 0x7E, "up"), ("char", 0x7B, "down"), ("char", 0x7B, "up")]


def test_unknown_keys_are_rejected_without_input(fake, backend):
    for key in ("nosuchkey", "", "あ", "ab", " "):
        with pytest.raises(BackendError, match="Unknown key"):
            backend.key_down(key)
    assert fake.keys() == []


def test_a_second_key_down_is_an_auto_repeat_and_key_up_of_an_idle_key_does_nothing(fake, backend):
    backend.key_up("a")
    backend.key_down("?")
    backend.key_down("?")
    backend.key_up("?")
    backend.key_up("?")
    assert [event[1:3] for event in fake.keys()] == [
        (0x10, "down"), (VK_OEM_2, "down"), (VK_OEM_2, "down"), (VK_OEM_2, "up"), (0x10, "up"),
    ]  # fmt: skip


def test_keys_follow_the_layout_of_the_foreground_thread(fake, backend):
    fake.add_window(0x300, "cmd", class_name="ConsoleWindowClass", thread=55)
    fake.foreground = 0x300  # a console reports no layout: fall back to our own
    backend.key_down("/")
    backend.key_up("/")
    assert fake.calls.count("GetKeyboardLayout") >= 2


def test_typing_waits_until_the_user_lets_go_of_a_modifier_and_is_then_refused(fake, backend):
    """With Ctrl down the keys would be shortcuts; once it is up, the window that gets them may be
    another one (the user's Alt+Tab or Ctrl+Tab)."""
    fake.user_down.add(win32.VK_CONTROL)
    fake.clock.after(0.5, lambda: fake.user_down.clear())
    started = fake.clock.now
    with pytest.raises(BackendError, match="user was holding a modifier key, so nothing was typed"):
        backend.key_down("a")
    assert 0.5 <= fake.clock.now - started < 0.6
    fake.user_down.add(win32.VK_SHIFT)
    fake.clock.after(0.2, lambda: fake.user_down.clear())
    with pytest.raises(BackendError, match="user was holding a modifier key, so nothing was typed"):
        backend.type_text("abc")
    assert fake.keys() == []
    fake.user_down.add(win32.VK_CONTROL)
    fake.clock.after(0.025, lambda: fake.user_down.clear())  # up at once: refused all the same
    with pytest.raises(UserKeyHeld, match="so nothing was typed"):
        backend.key_down("a")
    assert fake.keys() == []
    backend.key_down("a")
    backend.key_up("a")
    assert [event[1:3] for event in fake.keys()] == [(0x41, "down"), (0x41, "up")]


@pytest.mark.parametrize("held", [win32.VK_CONTROL, win32.VK_SHIFT, win32.VK_MENU, win32.VK_LWIN, win32.VK_RWIN])
def test_typing_gives_up_while_the_user_keeps_a_modifier_down(fake, backend, held):
    fake.user_down.add(held)
    started = fake.clock.now
    with pytest.raises(BackendError, match="user is holding a modifier key"):
        backend.type_text("abc")
    assert 1.5 <= fake.clock.now - started < 1.6
    with pytest.raises(BackendError, match="user is holding a modifier key"):
        backend.key_down("a")
    assert fake.keys() == []


def test_modifiers_held_by_the_agent_are_not_mistaken_for_the_user(fake, backend):
    started = fake.clock.now
    for modifier in ("ctrl", "shift", "alt", "win"):
        backend.key_down(modifier)
    backend.key_down("s")
    backend.key_up("s")
    backend.key_down("?")  # wraps nothing: Shift is ours
    backend.key_up("?")
    for modifier in ("win", "alt", "shift", "ctrl"):
        backend.key_up(modifier)
    assert fake.clock.now == started
    assert len(fake.keys()) == 12


def test_key_up_never_waits_for_the_user(fake, backend):
    backend.key_down("ctrl")
    fake.user_down.add(win32.VK_MENU)
    started = fake.clock.now
    backend.key_up("ctrl")
    assert fake.clock.now == started and not fake.injected_down


def test_keys_for_an_elevated_window_are_refused(fake, backend):
    fake.add_window(0x200, "Registry Editor", pid=5000)
    fake.processes[5000] = FakeProcess(r"C:\Windows\regedit.exe", elevated=True)
    fake.foreground = 0x200
    for attempt in (lambda: backend.key_down("a"), lambda: backend.type_text("abc")):
        with pytest.raises(BackendError, match="running as administrator"):
            attempt()
    assert fake.keys() == []
    fake.foreground = 0x100
    backend.type_text("ok")
    assert fake.typed_text() == "ok"


def test_elevation_is_looked_up_once_per_process_for_a_while(fake, backend):
    for _ in range(5):
        backend.type_text("x")
    assert fake.calls.count("OpenProcess") == 1
    fake.clock.sleep(11)
    backend.type_text("x")
    assert fake.calls.count("OpenProcess") == 2


def test_processes_that_refuse_inspection_count_as_out_of_reach(fake, backend):
    fake.processes[4000] = FakeProcess(r"C:\other-user.exe", deny_open=True)
    with pytest.raises(BackendError, match="running as administrator"):
        backend.type_text("x")
    fake.clock.sleep(11)
    fake.processes[4000] = FakeProcess(r"C:\app.exe", deny_token=True)
    with pytest.raises(BackendError, match="running as administrator"):
        backend.type_text("x")
    fake.clock.sleep(11)
    del fake.processes[4000]  # the process exited meanwhile: nothing to refuse
    backend.type_text("x")
    assert fake.typed_text() == "x"


def test_an_elevated_assistant_and_its_own_windows_are_never_refused(fake):
    fake.processes[fake.own_pid].elevated = True
    fake.add_window(0x200, "Registry Editor", pid=5000)
    fake.processes[5000] = FakeProcess(r"C:\Windows\regedit.exe", elevated=True)
    fake.foreground = 0x200
    elevated = _backend(fake)
    elevated.type_text("a")
    assert fake.calls.count("OpenProcess") == 0

    fake.processes[fake.own_pid].elevated = False
    fake.add_window(0x400, "Hayate", pid=fake.own_pid)
    fake.foreground = 0x400
    normal = _backend(fake)
    normal.type_text("b")
    assert fake.typed_text() == "ab" and fake.calls.count("OpenProcess") == 0


def test_keys_on_the_lock_screen_are_refused(fake, backend):
    fake.secure_desktop = True
    started = fake.clock.now
    with pytest.raises(BackendError, match="locked or showing a Windows security prompt"):
        backend.key_down("a")
    with pytest.raises(BackendError, match="locked or showing a Windows security prompt"):
        backend.type_text("a")
    assert 0.6 <= fake.clock.now - started < 0.8  # waited briefly both times before believing it
    assert fake.keys() == []


def test_a_momentary_lack_of_a_foreground_window_is_not_a_lock_screen(fake, backend):
    fake.null_foreground_polls = 3  # windows are switching
    backend.type_text("a")
    fake.foreground = 0  # nothing has the focus at all, on the normal desktop
    backend.type_text("b")
    assert fake.typed_text() == "ab"


def test_blocked_input_is_reported(fake, backend):
    fake.input_limit = 0
    with pytest.raises(BackendError) as error:
        backend.type_text("abc")
    assert str(error.value) == "Input was blocked by Windows (the target may run as administrator)."
    with pytest.raises(BackendError, match="Input was blocked"):
        backend.mouse_up()
    with pytest.raises(BackendError, match="Input was blocked"):
        backend.move(1, 1)


def test_a_partly_inserted_key_press_releases_what_went_through(fake, backend):
    fake.input_limit = 1  # Shift goes through, the key does not
    with pytest.raises(BackendError, match="Input was blocked"):
        backend.key_down("?")
    assert not fake.injected_down
    fake.input_limit = None
    backend.key_up("?")  # nothing is held any more
    assert [event[1:3] for event in fake.keys()] == [(0x10, "down"), (VK_OEM_2, "up"), (0x10, "up")]


# -------------------------------------------------------------------------------- IME
@pytest.fixture
def ime(fake: FakeWindows, backend: WindowsBackend) -> FakeIme:
    """The focused control (0x101 inside the editor) has a Japanese IME, switched on."""
    fake.add_window(0x101, "", parent=0x100, class_name="Edit")
    fake.focus = 0x101
    fake.imes[0x900] = FakeIme(open=True)
    fake.ime_of_window[0x101] = 0x900
    return fake.imes[0x900]


def ime_switches(fake: FakeWindows) -> list[tuple]:
    return [event[1:] for event in fake.timeline if event[0] == "ime"]


def test_prepare_input_switches_an_open_ime_off_until_restore_input(fake, backend, ime):
    started = fake.clock.now
    backend.prepare_input()
    assert not ime.open and fake.timeline == [("ime", "off", 0x900)]
    backend.key_down("a")
    backend.key_up("a")
    backend.prepare_input()  # before the next action: nothing is left to do
    backend.type_text("b")
    backend.mouse_down()
    backend.mouse_up()
    assert ime_switches(fake) == [("off", 0x900)] and not ime.open
    assert fake.clock.now - started == pytest.approx(0.2)  # the wait for the IME is paid once, not at every step
    backend.restore_input()
    assert ime.open and ime_switches(fake) == [("off", 0x900), ("on", 0x900)]
    backend.restore_input()  # nothing is remembered any more
    assert len(ime_switches(fake)) == 2


def test_an_unfinished_composition_is_ended_before_the_keys(fake, backend, ime):
    ime.composing = "か"
    backend.prepare_input()
    backend.type_text("abc")
    backend.key_down("ctrl")
    backend.key_down("a")
    backend.key_up("a")
    backend.key_up("ctrl")
    backend.key_down("enter")
    backend.key_up("enter")
    assert fake.typed_text() == "かabc\n" and not ime.taken  # what the user typed is kept; the IME took nothing


def test_a_printable_key_switches_the_ime_off_by_itself(fake, backend, ime):
    for key in ("a", "space", "?"):
        ime.open = True  # switched on again, as some applications do whenever a control gets the focus
        backend.key_down(key)
        assert not ime.open
        backend.key_up(key)
    assert fake.timeline[0] == ("ime", "off", 0x900) and ime_switches(fake) == [("off", 0x900)] * 3
    backend.restore_input()
    assert ime.open and ime_switches(fake)[3:] == [("on", 0x900)]  # remembered once, not per key


def test_keys_that_start_no_composition_leave_the_ime_alone(fake, backend, ime):
    backend.key_down("ctrl")
    backend.key_down("a")
    backend.key_up("a")
    backend.key_up("ctrl")
    for key in ("enter", "left", "f7", "hankaku_zenkaku"):
        backend.key_down(key)
        backend.key_up(key)
    backend.type_text("x")  # characters sent as such pass an idle IME untouched
    assert ime.open and not ime_switches(fake)


def test_a_click_first_ends_what_the_user_was_composing(fake, backend, ime):
    ime.composing = "か"  # with its suggestion window over the control that is about to be clicked
    backend.mouse_down()
    backend.mouse_up()
    assert fake.typed_text() == "か" and ime.composing == ""  # confirmed, not lost
    assert not ime.taken  # the click reached the window
    assert [event[:2] for event in fake.timeline] == [
        ("ime", "off"), ("mouse", win32.MOUSEEVENTF_LEFTDOWN), ("mouse", win32.MOUSEEVENTF_LEFTUP),
    ]  # fmt: skip
    backend.restore_input()
    assert ime.open


def test_a_click_leaves_the_ime_of_the_assistants_own_windows_alone(fake, backend, ime):
    fake.windows[0x100].pid = fake.windows[0x101].pid = fake.own_pid  # the user typed the request there
    backend.mouse_down()
    backend.mouse_up()
    assert ime.open and not ime_switches(fake)
    backend.key_down("a")  # the assistant never types there, but whoever does gets the key that was pressed
    backend.key_up("a")
    assert not ime.open


def test_a_closed_or_silent_ime_changes_nothing(fake, backend, ime):
    started = fake.clock.now
    ime.open = False
    backend.prepare_input()
    backend.mouse_down()
    backend.mouse_up()
    backend.key_down("a")
    backend.key_up("a")
    ime.open, ime.hung = True, True  # switched on, but its window does not answer
    backend.prepare_input()
    backend.mouse_down("right")
    backend.mouse_up("right")
    ime.hung = False
    backend.restore_input()
    assert not ime_switches(fake) and ime.open and fake.clock.now == started  # nothing switched, nothing waited for
    assert len(fake.keys()) == 2 and len(fake.mouse()) == 4


def test_ime_trouble_never_blocks_the_input(fake, backend, ime):
    fake.missing |= {"ImmGetDefaultIMEWnd"}
    backend.prepare_input()
    backend.key_down("a")
    backend.key_up("a")
    fake.missing |= {"GetGUIThreadInfo"}
    backend.prepare_input()
    backend.key_down("b")
    backend.key_up("b")
    backend.mouse_down()
    backend.mouse_up()
    backend.restore_input()
    assert [event[1:3] for event in fake.keys()] == [(0x41, "down"), (0x41, "up"), (0x42, "down"), (0x42, "up")]
    assert len(fake.mouse()) == 2 and ime.open


def test_every_ime_that_was_switched_off_is_switched_on_again(fake, backend, ime):
    backend.prepare_input()
    fake.add_window(0x300, "Chat", thread=41)
    fake.imes[0x901] = FakeIme(open=True, composing="も")
    fake.ime_of_window[0x300] = 0x901
    fake.foreground = fake.focus = 0x300  # a click moved the focus to another program
    backend.prepare_input()
    backend.type_text("b")
    assert fake.typed_text() == "もb" and not fake.imes[0x901].taken
    fake.add_window(0x400, "Mail", thread=42)
    fake.imes[0x902] = FakeIme(open=True)
    fake.ime_of_window[0x400] = 0x902
    fake.foreground = fake.focus = 0x400
    backend.prepare_input()
    del fake.imes[0x901]  # the chat program was closed in the meantime
    backend.restore_input()
    assert ime.open and fake.imes[0x902].open
    assert ime_switches(fake) == [("off", 0x900), ("off", 0x901), ("off", 0x902), ("on", 0x900), ("on", 0x902)]


def test_switching_the_ime_on_again_waits_for_a_program_that_answers_late(fake, backend, ime):
    backend.prepare_input()
    started = fake.clock.now
    ime.busy_until = started + 0.3  # its program is still busy with the typed text when the request ends
    backend.restore_input()
    assert ime.open and ime_switches(fake)[-1] == ("on", 0x900)  # on when the request is reported as over
    assert fake.clock.now - started == pytest.approx(0.3)  # waited for, not slept through


def test_switching_the_ime_on_again_gives_up_on_a_program_that_stays_busy(fake, backend, ime):
    backend.prepare_input()
    started = fake.clock.now
    ime.busy_until = started + 30
    backend.restore_input()
    assert fake.clock.now - started == pytest.approx(sum(windows._IME_RESTORE_TIMEOUTS_MS) / 1000)  # a bounded wait
    assert not ime.open
    fake.clock.sleep(30)
    assert ime.open  # the program handles the messages once it is back
    backend.restore_input()  # nothing is remembered any more
    assert fake.clock.now - started == pytest.approx(30 + sum(windows._IME_RESTORE_TIMEOUTS_MS) / 1000)


def test_closing_the_backend_hands_the_ime_back(fake, backend, ime):
    backend.prepare_input()
    backend.close()
    assert ime.open
    backend.close()
    assert ime_switches(fake) == [("off", 0x900), ("on", 0x900)]


def test_the_ime_is_switched_on_again_after_input_that_failed(fake, backend, ime):
    backend.prepare_input()
    fake.input_limit = 0  # Windows blocks the input: a window of an administrator's program got the focus, say
    with pytest.raises(BackendError):
        backend.type_text("abc")
    with pytest.raises(BackendError):
        backend.key_down("a")
    backend.restore_input()  # the request ends with the error
    assert ime.open and ime_switches(fake) == [("off", 0x900), ("on", 0x900)]


def test_the_ime_is_switched_on_again_when_a_request_is_stopped_halfway(fake, backend, ime):
    backend.key_down("shift")
    backend.key_down("a")
    assert not ime.open  # switched off for the key; the user pressed Esc right then
    for key in ("a", "shift"):  # what the executor does at the end of every request, however it ends
        backend.key_up(key)
    backend.restore_input()
    assert ime.open and not fake.injected_down and fake.typed_text() == ""


# ------------------------------------------------------------------------------- text
def test_type_text_sends_unicode_key_pairs(fake, backend):
    started = fake.clock.now
    backend.type_text("Aあ")
    assert fake.keys() == [("char", 0x41, "down"), ("char", 0x41, "up"), ("char", 0x3042, "down"), ("char", 0x3042, "up")]
    assert fake.batches == [4] and fake.clock.now == started  # ordinary text goes out at once


@pytest.mark.parametrize(
    "text, typed",
    [
        ("Hello, world!", "Hello, world!"),
        ("日本語のテキスト、全角　スペース", "日本語のテキスト、全角　スペース"),
        ("emoji 😀 and 𠮷野家 👨‍👩‍👧", "emoji 😀 and 𠮷野家 👨‍👩‍👧"),
        ("line one\nline two\r\nline three\rstill three\ttab", "line one\nline two\nline threestill three\ttab"),
        ("ctrl\x16chars\x00are\x1bdropped", "ctrlcharsaredropped"),
    ],
)
def test_type_text_types_exactly_the_text(fake, backend, text, typed):
    backend.type_text(text)
    assert fake.typed_text() == typed
    assert not fake.injected_down


def test_type_text_enter_and_tab_are_real_keys(fake, backend):
    backend.type_text("a\n\tb")
    assert fake.keys()[2:6] == [
        ("key", 0x0D, "down", 0x1C, False),
        ("key", 0x0D, "up", 0x1C, False),
        ("key", 0x09, "down", 0x0F, False),
        ("key", 0x09, "up", 0x0F, False),
    ]


def test_type_text_sends_at_most_200_events_per_call_and_keeps_surrogate_pairs_together(fake, backend):
    text = "a" * 150 + "😀" * 120 + "\n" * 3 + "𠮷b"
    backend.type_text(text)
    assert fake.typed_text() == text
    assert fake.batches == [200, 100, 200, 200, 86, 6]  # full calls, and a new one for a pair that follows other keys
    position = 0
    for size in fake.batches:
        position += size
        last = fake.keys()[position - 1]
        assert not (last[0] == "char" and 0xD800 <= last[1] <= 0xDBFF)


def test_a_character_outside_the_bmp_does_not_overtake_the_keys_before_it(fake, backend):
    fake.queue_delay = 0.004  # seen on Windows with a Qt text field: "😀👍 𠮷野家" arrived as "😀👍𠮷 野家"
    started = fake.clock.now
    backend.type_text("😀👍 𠮷野家\n𩸽")
    fake.clock.sleep(0.01)
    assert fake.typed_text() == "😀👍 𠮷野家\n𩸽"
    assert fake.batches == [10, 10, 4]
    # before each call that starts with a pair: two rounds of a message to the program and a pause,
    # since it answers (a program that stalled during the first pause gets a second one)
    assert fake.clock.now - started == pytest.approx(3 * 2 * 0.05 + 0.01)


def test_a_character_outside_the_bmp_waits_until_a_busy_program_reads_the_keys_before_it(fake, backend):
    fake.add_window(0x101, "", parent=0x100, class_name="Edit")
    fake.focus = 0x101
    fake.queue_delay = 0.004
    fake.busy_until = fake.clock.now + 0.15  # still painting, say: a pause of 50 ms alone would not do
    backend.type_text("ab 😀c👍")
    fake.clock.sleep(0.01)
    assert fake.typed_text() == "ab 😀c👍"
    assert fake.pings == [0x101] * 4  # asked the control with the focus twice, before each pair that follows other keys


def test_a_character_outside_the_bmp_waits_for_a_program_that_is_slow_for_longer_than_one_probe(fake, backend):
    """Taking in the previous character can keep a Qt program busy for a while (loading the
    emoji font the first time); a probe of 200 ms alone then gave up, and on a test machine
    "家族👨‍👩‍👧 旗🇯🇵" arrived as "家族👨‍👩‍👧🇯🇵 旗"."""
    fake.add_window(0x101, "", parent=0x100, class_name="Edit")
    fake.focus = 0x101
    fake.queue_delay = 0.004
    fake.busy_until = fake.clock.now + 0.45
    started = fake.clock.now
    backend.type_text("ab 😀")
    fake.clock.sleep(0.01)
    assert fake.typed_text() == "ab 😀"
    assert fake.pings == [0x101, 0x101]
    assert fake.clock.now - started < 0.65  # 0.45 busy, then two short pauses


def test_a_program_that_stays_busy_delays_a_character_outside_the_bmp_only_briefly(fake, backend):
    fake.busy_until = fake.clock.now + 30
    started = fake.clock.now
    backend.type_text("a😀")
    assert fake.clock.now - started == pytest.approx(1.0 + 0.05)  # it gets a second to come back to its messages
    fake.windows[0x100].hung = True  # Windows considers it hung: no waiting for an answer at all
    started = fake.clock.now
    backend.type_text("b😀")
    assert fake.clock.now - started == pytest.approx(0.05)
    fake.clock.sleep(30)
    assert sorted(fake.typed_text()) == sorted("a😀b😀")  # in which order is up to that program; nothing is lost
    assert fake.pings == []


def test_type_text_with_nothing_to_type_does_nothing(fake, backend):
    fake.user_down.add(win32.VK_CONTROL)  # would otherwise make it wait
    backend.type_text("")
    backend.type_text("\r\x00")
    assert fake.calls == []


# -------------------------------------------------------------------------- clipboard
def test_clipboard_round_trip(fake, backend):
    for text in ("plain", "日本語のテキスト 😀\r\n二行目", "", "tab\tand\0hidden"):
        backend.set_clipboard_text(text)
        assert backend.get_clipboard_text() == text.split("\0")[0]
    assert fake.clipboard_bytes(win32.CF_UNICODETEXT) == "tab\tand\0hidden".encode("utf-16-le") + b"\0\0"


def test_clipboard_text_set_by_the_assistant_is_kept_out_of_history_and_cloud(fake, backend):
    backend.set_clipboard_text("secret-ish")
    formats = {name: fake.clipboard_bytes(number) for name, number in fake.formats.items()}
    token = formats.pop("HayateClipboardContent")  # tells the backend's own content from anybody else's
    assert formats == {
        "ExcludeClipboardContentFromMonitorProcessing": b"\0\0\0\0",
        "CanIncludeInClipboardHistory": b"\0\0\0\0",
        "CanUploadToCloudClipboard": b"\0\0\0\0",
    }
    assert len(fake.clipboard) == 5 and len(token) == 16
    backend.set_clipboard_text("secret-ish")
    assert fake.clipboard_bytes(fake.formats["HayateClipboardContent"]) != token  # a fresh one every time


def test_clipboard_reads_text_of_other_programs_and_none_when_there_is_no_text(fake, backend):
    assert backend.get_clipboard_text() is None
    fake.put_text("copied elsewhere ✓")
    assert backend.get_clipboard_text() == "copied elsewhere ✓"
    fake.clipboard = {0xC123: fake.clipboard.pop(win32.CF_UNICODETEXT)}  # an image, say
    assert backend.get_clipboard_text() is None


def test_clipboard_waits_for_another_program_then_gives_up(fake, backend):
    fake.clipboard_busy = 4
    started = fake.clock.now
    backend.set_clipboard_text("x")
    assert 0.11 < fake.clock.now - started < 0.13 and backend.get_clipboard_text() == "x"
    fake.clipboard_busy = 1000
    started = fake.clock.now
    for attempt in (backend.get_clipboard_text, lambda: backend.set_clipboard_text("y")):
        with pytest.raises(BackendError) as error:
            attempt()
        assert str(error.value) == "The clipboard is in use by another program."
    assert 0.6 <= fake.clock.now - started < 0.7
    fake.clipboard_busy = 0
    assert backend.get_clipboard_text() == "x"


def test_clipboard_is_closed_and_memory_freed_when_windows_refuses_the_data(fake, backend):
    fake.refused_formats.add(win32.CF_UNICODETEXT)
    with pytest.raises(BackendError, match="could not be changed"):
        backend.set_clipboard_text("x")
    assert not fake.clipboard_open and not fake.heap
    fake.refused_formats = {0xC000, 0xC001, 0xC002, 0xC003}  # the privacy markers and the token are best effort
    backend.set_clipboard_text("x")
    assert backend.get_clipboard_text() == "x" and len(fake.heap) == 1
    assert backend.clipboard_is_private() is False  # unmarked: nothing to tell it from anybody's text


def _privacy_markers(fake: FakeWindows) -> dict[str, bytes]:
    return {name: fake.clipboard_bytes(fake.formats[name]) for name in windows._CLIPBOARD_PRIVACY_FORMATS if fake.formats.get(name) in fake.clipboard}


def test_a_saved_clipboard_comes_back_with_pictures_but_without_handles_or_links_to_the_copying_program(fake, backend):
    png, html, ole = (fake.RegisterClipboardFormatW(name) for name in ("PNG", "HTML Format", "Ole Private Data"))
    picture = bytes(range(256)) * 40
    fake.put_formats({
        win32.CF_DIB: picture, png: b"\x89PNG\r\n\x1a\n...", html: b"Version:0.9\r\n<b>x</b>",
        win32.CF_UNICODETEXT: "絵と文\0".encode("utf-16-le"),
        win32.CF_BITMAP: b"\0" * 8,  # a GDI handle: Windows makes it from the DIB again
        ole: b"\1\2\3\4", 0x0250: b"private",  # OLE's link to the program that copied; a private handle
    })  # fmt: skip
    saved = backend.save_clipboard()
    assert [number for number, _data in saved.items] == [win32.CF_DIB, png, html, win32.CF_UNICODETEXT]
    assert repr(saved) == f"SavedClipboard(4 formats, {len(picture) + 11 + 21 + 8} bytes)"  # never the contents
    backend.set_clipboard_text("the assistant's text")
    backend.restore_clipboard(saved)
    assert [fake.clipboard_bytes(number) for number in (win32.CF_DIB, png, html)] == [picture, b"\x89PNG\r\n\x1a\n...", b"Version:0.9\r\n<b>x</b>"]
    assert backend.get_clipboard_text() == "絵と文"
    assert _privacy_markers(fake) == dict.fromkeys(windows._CLIPBOARD_PRIVACY_FORMATS, b"\0\0\0\0")  # already in the history once
    assert len(fake.clipboard) == 4 + 3 + 1  # and the backend's token


def test_the_users_own_privacy_markers_are_replaced_not_doubled(fake, backend):
    allowed = fake.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
    fake.put_formats({win32.CF_UNICODETEXT: "x\0".encode("utf-16-le"), allowed: b"\1\0\0\0"})
    saved = backend.save_clipboard()
    backend.restore_clipboard(saved)
    assert _privacy_markers(fake)["CanIncludeInClipboardHistory"] == b"\0\0\0\0" and len(fake.clipboard) == 1 + 3 + 1


def test_a_clipboard_with_nothing_to_keep_saves_as_none_and_none_restores_nothing(fake, backend):
    assert backend.save_clipboard() is None
    fake.put_formats({win32.CF_BITMAP: b"\0" * 8})
    assert backend.save_clipboard() is None
    calls = len(fake.calls)
    backend.restore_clipboard(None)
    assert len(fake.calls) == calls and win32.CF_BITMAP in fake.clipboard


def test_a_saved_clipboard_leaves_out_what_would_take_too_much_memory(fake, backend, monkeypatch):
    monkeypatch.setattr(windows, "_CLIPBOARD_KEEP_BYTES", 100)
    png = fake.RegisterClipboardFormatW("PNG")
    fake.put_formats({win32.CF_DIB: b"d" * 90, png: b"p" * 30, win32.CF_UNICODETEXT: "ok\0".encode("utf-16-le")})
    assert [number for number, _data in backend.save_clipboard().items] == [win32.CF_DIB, win32.CF_UNICODETEXT]


def test_restoring_puts_back_what_windows_accepts_and_reports_a_clipboard_that_takes_nothing(fake, backend):
    fake.put_formats({win32.CF_DIB: b"dib", win32.CF_UNICODETEXT: "t\0".encode("utf-16-le")})
    saved = backend.save_clipboard()
    fake.refused_formats = {win32.CF_DIB}
    backend.restore_clipboard(saved)
    assert backend.get_clipboard_text() == "t" and win32.CF_DIB not in fake.clipboard
    fake.refused_formats = {win32.CF_DIB, win32.CF_UNICODETEXT}
    with pytest.raises(BackendError, match="could not be changed"):
        backend.restore_clipboard(saved)
    assert not fake.clipboard_open and not fake.clipboard


PASSWORD = "hunter2\0".encode("utf-16-le")


@pytest.fixture
def keepass(fake: FakeWindows) -> FakeWindow:
    """The hidden window a password manager copies with."""
    fake.processes[7000] = FakeProcess(r"C:\Program Files\KeePass Password Safe 2\KeePass.exe")
    return fake.add_window(0x700, "", pid=7000, class_name="WindowsForms10.Window.0.app.0.1", visible=False)


def _is_keepass(window) -> bool:
    return window.app == "KeePass.exe"


def test_the_assistants_own_text_is_not_private_although_it_carries_the_privacy_markers(fake, backend):
    backend.set_clipboard_text("from the assistant")
    assert _privacy_markers(fake) and fake.clipboard_owner == 0
    assert backend.clipboard_is_private() is False
    assert backend.clipboard_is_private(lambda window: True) is False
    assert not fake.clipboard_open and not any(fake.locks.values())


def test_a_copy_of_the_assistants_earlier_text_put_back_by_another_program_is_not_taken_for_its_own(fake, backend):
    backend.set_clipboard_text("from the assistant")
    earlier = {number: fake.clipboard_bytes(number) for number in fake.clipboard}  # a clipboard manager keeps it all
    backend.set_clipboard_text("from the assistant, later")
    fake.put_formats(earlier, owner=0)
    assert backend.get_clipboard_text() == "from the assistant"
    assert backend.clipboard_is_private() is True  # an old token: judged by its markers, which say private


@pytest.mark.parametrize(
    "marker, data, private",
    [
        ("ExcludeClipboardContentFromMonitorProcessing", b"\0", True),  # whatever it holds
        ("ExcludeClipboardContentFromMonitorProcessing", b"\1\0\0\0", True),
        ("CanIncludeInClipboardHistory", b"\0\0\0\0", True),
        ("CanIncludeInClipboardHistory", b"\0\0", True),  # cannot be read: counts as "not to be recorded"
        ("CanIncludeInClipboardHistory", b"\1\0\0\0", False),
        ("CanUploadToCloudClipboard", b"\0\0\0\0", False),  # only kept from the cloud
    ],
)
def test_content_a_password_manager_marks_as_not_to_be_recorded_is_private(fake, backend, marker, data, private):
    fake.put_formats({win32.CF_UNICODETEXT: PASSWORD, fake.RegisterClipboardFormatW(marker): data})
    assert backend.clipboard_is_private() is private
    assert not fake.clipboard_open and not any(fake.locks.values())


def test_content_from_another_program_after_the_assistants_own_is_examined_again(fake, backend, keepass):
    backend.set_clipboard_text("from the assistant")
    fake.put_formats({win32.CF_UNICODETEXT: PASSWORD, fake.RegisterClipboardFormatW("CanIncludeInClipboardHistory"): b"\0\0\0\0"})
    assert backend.clipboard_is_private() is True
    backend.set_clipboard_text("from the assistant")
    fake.put_text("copied from KeePass", owner=keepass.handle)
    assert backend.clipboard_is_private() is False


def test_content_whose_owner_window_the_caller_protects_is_private(fake, backend, keepass):
    fake.put_text("copied from KeePass", owner=keepass.handle)
    seen = []
    assert backend.clipboard_is_private(lambda window: seen.append(window) or _is_keepass(window)) is True
    assert [(w.handle, w.app, w.pid, w.class_name, w.foreground) for w in seen] == [
        (0x700, "KeePass.exe", 7000, "WindowsForms10.Window.0.app.0.1", False)
    ]
    assert backend.clipboard_is_private() is False  # the backend knows no block list of its own
    assert backend.clipboard_is_private(lambda window: False) is False
    fake.put_text("copied with OpenClipboard(NULL)")
    assert backend.clipboard_is_private(lambda window: True) is False  # no owner to ask about


def test_restored_content_is_exactly_as_private_as_it_was_when_saved(fake, backend, keepass):
    exclude = fake.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
    fake.put_formats({win32.CF_UNICODETEXT: PASSWORD, exclude: b"\0"})
    marked = backend.save_clipboard()
    fake.put_text("copied from KeePass", owner=keepass.handle)
    owned = backend.save_clipboard()
    fake.put_text("an ordinary copy", owner=0x9999)
    ordinary = backend.save_clipboard()
    assert (marked.private, marked.owner, owned.private, owned.owner.app, ordinary.private, ordinary.owner) == (
        True, None, False, "KeePass.exe", False, None,  # 0x9999 is no window (any more)
    )  # fmt: skip
    backend.set_clipboard_text("written by the assistant earlier")
    own = backend.save_clipboard()
    assert (own.private, own.owner) == (False, None)  # its markers do not make it private
    for saved, private, protected in ((marked, True, True), (owned, False, True), (ordinary, False, False), (own, False, False)):
        backend.set_clipboard_text("the assistant's text")
        backend.restore_clipboard(saved)
        assert _privacy_markers(fake)  # the restored copy carries the markers in every case
        assert backend.clipboard_is_private() is private
        assert backend.clipboard_is_private(_is_keepass) is protected


def _paste_and_put_back(backend: WindowsBackend, *texts: str) -> None:
    """What hayate/agent/executor.py does around Ctrl+V (``_paste``, ``_return_clipboard``), the keys left out:
    its texts replace the user's one after the other, then the user's text goes back with set_clipboard_text."""
    before = backend.get_clipboard_text()
    for text in texts:
        backend.set_clipboard_text(text)
    if before is not None and backend.get_clipboard_text() == texts[-1]:
        backend.set_clipboard_text(before)


@pytest.mark.parametrize(
    "texts", [("a long text\nsecond line",), ("first paste\n", "second paste\n"), tuple(f"paragraph {i}\n" for i in range(40))]
)
def test_text_put_back_after_a_paste_is_exactly_as_private_as_it_was(fake, backend, keepass, texts):
    exclude = fake.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
    fake.put_formats({win32.CF_UNICODETEXT: PASSWORD, exclude: b"\0"})
    _paste_and_put_back(backend, *texts)
    assert (backend.get_clipboard_text(), backend.clipboard_is_private()) == ("hunter2", True)
    fake.put_text("copied from KeePass", owner=keepass.handle)
    _paste_and_put_back(backend, *texts)
    assert backend.get_clipboard_text() == "copied from KeePass"
    assert (backend.clipboard_is_private(), backend.clipboard_is_private(_is_keepass)) == (False, True)
    fake.put_text("an ordinary copy")
    _paste_and_put_back(backend, *texts)
    assert (backend.clipboard_is_private(), backend.clipboard_is_private(lambda window: True)) == (False, False)


def test_text_put_back_stays_as_private_through_more_pastes_and_a_restore(fake, backend, keepass):
    fake.put_text("copied from KeePass", owner=keepass.handle)
    for _round in range(3):
        _paste_and_put_back(backend, "pasted\n")
        assert backend.clipboard_is_private(_is_keepass) is True
    saved = backend.save_clipboard()
    backend.set_clipboard_text("something else")
    backend.restore_clipboard(saved)
    _paste_and_put_back(backend, "pasted\n")
    assert (backend.get_clipboard_text(), backend.clipboard_is_private(_is_keepass)) == ("copied from KeePass", True)


def test_a_later_copy_of_the_same_text_decides_how_private_it_is(fake, backend, keepass):
    fake.put_text("same words", owner=keepass.handle)
    _paste_and_put_back(backend, "pasted\n")
    assert backend.clipboard_is_private(_is_keepass) is True
    fake.put_text("same words")  # copied again, by a program that leaves no owner
    _paste_and_put_back(backend, "pasted\n")
    assert backend.clipboard_is_private(_is_keepass) is False


def test_the_assistants_own_text_written_again_is_still_its_own_and_only_hashes_are_kept(fake, backend, keepass):
    backend.set_clipboard_text("from the assistant")
    _paste_and_put_back(backend, "pasted\n")
    assert backend.get_clipboard_text() == "from the assistant"
    assert backend.clipboard_is_private(lambda window: True) is False
    fake.put_formats({win32.CF_UNICODETEXT: PASSWORD, fake.RegisterClipboardFormatW("CanIncludeInClipboardHistory"): b"\0\0\0\0"})
    _paste_and_put_back(backend, "pasted\n")
    assert len(backend._replaced) == 1 and all(len(digest) == 16 for digest in backend._replaced)
    assert "hunter2" not in repr(vars(backend))  # a keyed hash, never the text
    for i in range(30):  # the user's copies of a long session: the oldest are forgotten
        fake.put_text(f"copy {i}", owner=keepass.handle)
        _paste_and_put_back(backend, "pasted\n")
    assert len(backend._replaced) == windows._REPLACED_KEEP


def test_a_clipboard_that_cannot_be_examined_counts_as_private(fake, backend):
    fake.put_text("copied elsewhere")
    fake.clipboard_busy = 1000
    assert backend.clipboard_is_private() is True
    fake.clipboard_busy = 0
    assert backend.clipboard_is_private() is False

    def broken(window):
        raise RuntimeError("a bug in the caller")

    fake.put_text("copied elsewhere", owner=0x700)
    fake.add_window(0x700, "", pid=7000, visible=False)
    assert backend.clipboard_is_private(broken) is True


def test_a_change_by_another_program_right_after_the_assistants_is_not_taken_for_its_own(fake, backend, keepass):
    def keepass_copies() -> None:
        fake.after_close = None
        fake.put_text("copied from KeePass", owner=keepass.handle)

    fake.after_close = keepass_copies
    backend.set_clipboard_text("from the assistant")
    assert backend.get_clipboard_text() == "copied from KeePass"
    assert backend.clipboard_is_private(_is_keepass) is True


# ---------------------------------------------------------------------------- windows
@pytest.fixture
def desktop(fake: FakeWindows) -> WindowsBackend:
    """A realistic window list, front to back."""
    tool, app = win32.WS_EX_TOOLWINDOW, win32.WS_EX_APPWINDOW
    fake.processes.update({
        6001: FakeProcess(r"C:\Windows\System32\notepad.exe"),
        6002: FakeProcess(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        6003: FakeProcess(r"C:\Windows\System32\ApplicationFrameHost.exe"),
        6004: FakeProcess(r"C:\Program Files\WindowsApps\Microsoft.WindowsCalculator\CalculatorApp.exe"),
        6005: FakeProcess(r"C:\Windows\explorer.exe"),
    })  # fmt: skip
    fake.add_window(0x10, "Save As", pid=6001, thread=61, owner=0x11, rect=(300, 200, 700, 500))
    fake.add_window(0x11, "無題 - メモ帳", pid=6001, thread=61, class_name="Notepad", rect=(100, 100, 900, 700))
    fake.add_window(0x12, "Docs - Google Chrome", pid=6002, thread=62, maximized=True, rect=(0, 0, 1920, 1040))
    fake.add_window(0x13, "電卓", pid=6003, thread=63, class_name="ApplicationFrameWindow", rect=(1200, 100, 1600, 700))
    fake.add_window(0x14, "電卓", pid=6004, thread=64, class_name="Windows.UI.Core.CoreWindow", parent=0x13)
    fake.add_window(0x15, "Minimised", pid=6002, thread=62, minimized=True, rect=(-32000, -32000, -31840, -31972))
    fake.add_window(0x16, "Hidden", visible=False)
    fake.add_window(0x17, "Tooltip", ex_style=tool)
    fake.add_window(0x18, "Floating panel", ex_style=tool | app, rect=(10, 10, 210, 110))
    fake.add_window(0x19, "Settings", pid=6003, class_name="ApplicationFrameWindow", cloaked=True)
    fake.add_window(0x1A, "", rect=(0, 0, 50, 50))
    fake.add_window(0x1B, "Zero size", rect=(40, 40, 40, 90))
    fake.add_window(0x1C, "", pid=6005, class_name="Shell_TrayWnd", rect=(0, 1040, 1920, 1080))
    fake.add_window(0x1D, "Program Manager", pid=6005, class_name="Progman", rect=(0, 0, 1920, 1080))
    fake.add_window(0x1E, "Suspended app", pid=6003, class_name="Windows.UI.Core.CoreWindow")
    fake.foreground = 0x10
    return _backend(fake)


def test_list_windows_keeps_application_windows_in_z_order(fake, desktop):
    windows_ = desktop.list_windows()
    assert [(w.handle, w.title) for w in windows_] == [
        (0x11, "無題 - メモ帳"),
        (0x12, "Docs - Google Chrome"),
        (0x13, "電卓"),
        (0x15, "Minimised"),
        (0x18, "Floating panel"),
    ]
    notepad, chrome, calculator, minimised, panel = windows_
    assert (notepad.app, notepad.pid, notepad.rect) == ("notepad.exe", 6001, Rect(100, 100, 800, 600))
    assert (chrome.app, chrome.maximized, chrome.minimized) == ("chrome.exe", True, False)
    assert (minimised.minimized, minimised.rect) == (True, Rect(-32000, -32000, 160, 28))
    assert panel.app == "app4000.exe"


def test_list_windows_marks_the_owner_of_the_foreground_dialog(fake, desktop):
    assert [w.handle for w in desktop.list_windows() if w.foreground] == [0x11]  # "Save As" belongs to Notepad
    fake.foreground = 0x12
    assert [w.handle for w in desktop.list_windows() if w.foreground] == [0x12]
    fake.foreground = 0
    assert not any(w.foreground for w in desktop.list_windows())


def test_list_windows_reports_the_real_process_of_a_store_app(fake, desktop):
    calculator = desktop.list_windows()[2]
    assert (calculator.app, calculator.pid) == ("CalculatorApp.exe", 6004)
    del fake.windows[0x14]  # the application is suspended: only the frame is left
    fake.clock.sleep(11)
    calculator = desktop.list_windows()[2]
    assert (calculator.app, calculator.pid) == ("ApplicationFrameHost.exe", 6003)


def test_list_windows_looks_up_each_process_name_once_for_a_while(fake, desktop):
    desktop.list_windows()
    lookups = fake.calls.count("QueryFullProcessImageNameW")
    assert lookups == 4  # notepad, chrome (two windows), calculator, the panel's process
    desktop.list_windows()
    assert fake.calls.count("QueryFullProcessImageNameW") == lookups


def test_window_bounds_fall_back_to_get_window_rect_and_unknown_processes_have_no_name(fake, desktop):
    fake.windows[0x11].dwm_bounds = False
    fake.processes[6001].deny_open = True
    notepad = desktop.list_windows()[0]
    assert notepad.rect == Rect(93, 100, 814, 607)  # GetWindowRect includes the invisible border
    assert notepad.app == ""


def test_foreground_window_describes_the_dialog_itself(fake, desktop):
    front = desktop.foreground_window()
    assert (front.handle, front.title, front.app, front.foreground) == (0x10, "Save As", "notepad.exe", True)
    assert front.rect == Rect(300, 200, 400, 300)
    fake.foreground = 0x13
    assert desktop.foreground_window().app == "CalculatorApp.exe"
    fake.foreground = 0
    assert desktop.foreground_window() is None


def test_windows_carry_their_class_name(fake, desktop):
    assert [w.class_name for w in desktop.list_windows()] == ["Notepad", "AppWindow", "ApplicationFrameWindow", "AppWindow", "AppWindow"]
    assert desktop.foreground_window().class_name == "AppWindow"
    fake.foreground = 0x1D  # a click on the desktop
    assert (desktop.foreground_window().class_name, desktop.foreground_window().app) == ("Progman", "explorer.exe")


def test_all_windows_adds_dialogs_tool_windows_untitled_and_shell_windows_in_the_same_order(fake, desktop):
    everything = desktop.all_windows()
    assert [(w.handle, w.title) for w in everything] == [
        (0x10, "Save As"),  # owned by Notepad
        (0x11, "無題 - メモ帳"),
        (0x12, "Docs - Google Chrome"),
        (0x13, "電卓"),
        (0x15, "Minimised"),
        (0x17, "Tooltip"),  # a tool window
        (0x18, "Floating panel"),
        (0x1A, ""),
        (0x1C, ""),  # the taskbar
        (0x1D, "Program Manager"),
        (0x1E, "Suspended app"),  # on the screen after all: not cloaked
    ]  # hidden, cloaked and empty windows are left out
    listed = desktop.list_windows()
    assert [w for w in everything if w.handle in {kept.handle for kept in listed}] == listed  # described alike
    dialog, taskbar = everything[0], everything[8]
    assert (dialog.app, dialog.pid, dialog.foreground, dialog.rect) == ("notepad.exe", 6001, True, Rect(300, 200, 400, 300))
    assert (taskbar.app, taskbar.class_name, taskbar.foreground) == ("explorer.exe", "Shell_TrayWnd", False)


def test_long_titles_and_class_names_are_cut_not_overflowed(fake, desktop):
    fake.windows[0x12].title = "長" * 2000
    fake.windows[0x12].class_name = "C" * 255
    assert desktop.list_windows()[1].title == "長" * 511


def test_layered_windows_are_translucent_unless_set_fully_opaque(fake, desktop):
    layered = win32.WS_EX_LAYERED
    fake.windows[0x11].ex_style = layered  # drawn with UpdateLayeredWindow: GetLayeredWindowAttributes fails
    fake.windows[0x12].ex_style, fake.windows[0x12].layered = layered, (0, 255, win32.LWA_ALPHA)  # layered, but opaque
    fake.windows[0x13].ex_style, fake.windows[0x13].layered = layered, (0, 200, win32.LWA_ALPHA)
    fake.windows[0x18].ex_style |= layered
    fake.windows[0x18].layered = (0xFF00FF, 255, win32.LWA_ALPHA | win32.LWA_COLORKEY)  # a colour shows through
    fake.windows[0x10].layered = (0, 100, win32.LWA_ALPHA)  # left over, but the window is not layered (any more)
    assert [(w.handle, w.translucent) for w in desktop.list_windows()] == [
        (0x11, True), (0x12, False), (0x13, True), (0x15, False), (0x18, True),
    ]  # fmt: skip
    assert {w.handle for w in desktop.all_windows() if w.translucent} == {0x11, 0x13, 0x18}
    assert desktop.foreground_window().translucent is False
    fake.foreground = 0x13
    assert desktop.foreground_window().translucent is True


def test_windows_terminal_is_translucent_whatever_its_opacity_but_other_windows_without_a_redirection_bitmap_are_not(fake, desktop):
    """Windows Terminal is not layered; its opacity setting works through DirectComposition."""
    no_bitmap = 0x00200000  # WS_EX_NOREDIRECTIONBITMAP
    fake.add_window(0x20, "Windows PowerShell", pid=6006, class_name="CASCADIA_HOSTING_WINDOW_CLASS", ex_style=no_bitmap)
    fake.z_order.insert(2, fake.z_order.pop())  # right behind Notepad and its dialog
    fake.windows[0x12].class_name = "Chrome_WidgetWin_1"  # Chromium on Windows 11 22H2 and later
    fake.windows[0x12].ex_style |= no_bitmap
    fake.windows[0x13].ex_style |= no_bitmap  # a UWP frame
    assert [(w.handle, w.translucent) for w in desktop.list_windows()] == [
        (0x11, False), (0x20, True), (0x12, False), (0x13, False), (0x15, False), (0x18, False),
    ]  # fmt: skip
    assert {w.handle for w in desktop.all_windows() if w.translucent} == {0x20}
    fake.activate(0x20)
    assert desktop.foreground_window().translucent is True


def test_clipboard_sequence_follows_windows_and_means_none_without_clipboard_access(fake, backend):
    first = backend.clipboard_sequence()
    assert first == 7
    fake.put_text("copied by somebody else")
    assert backend.clipboard_sequence() not in (None, first)
    backend.set_clipboard_text("the assistant's own text")  # also a change
    assert backend.clipboard_sequence() > first + 1
    fake.clipboard_sequence = 0  # e.g. a service in another window station
    assert backend.clipboard_sequence() is None


def test_double_click_limits_come_from_windows(fake, backend):
    assert backend.double_click_limits() == (0.5, 4, 4)
    fake.double_click = (900, 6, 8)  # a slower setting on a scaled primary monitor
    assert backend.double_click_limits() == (0.9, 6, 8)
    fake.double_click = (500, 0, 0)  # GetSystemMetrics failed
    assert backend.double_click_limits() == (0.5, 4, 4)
    fake.double_click = (0, 6, 8)  # GetDoubleClickTime told nothing: its default holds
    assert backend.double_click_limits() == (0.5, 6, 8)


# ------------------------------------------------------------------------------ focus
def _foreground_calls(fake: FakeWindows) -> list[tuple]:
    return [event for event in fake.timeline if event[0] in ("SetForegroundWindow", "BringWindowToTop", "AttachThreadInput")]


def test_focus_window_succeeds_when_windows_allows_it(fake, desktop):
    assert desktop.focus_window(0x12) is True
    assert fake.foreground == 0x12 and fake.z_order[0] == 0x12
    assert _foreground_calls(fake) == [("SetForegroundWindow", 0x12)]
    assert fake.keys() == []


def test_focus_window_accepts_a_dialog_of_the_window_as_success(fake, desktop):
    fake.foreground = 0x12
    fake.clock.sleep(0.1)
    fake.SetForegroundWindow = lambda window: bool(fake.clock.after(0.05, lambda: fake.activate(0x10))) or 1
    assert desktop.focus_window(0x11) is True  # Windows activates Notepad's modal dialog instead
    assert fake.foreground == 0x10


def test_focus_window_restores_a_minimised_window_first(fake, desktop):
    assert desktop.focus_window(0x15) is True
    assert not fake.windows[0x15].minimized and fake.foreground == 0x15
    assert fake.calls.index("ShowWindowAsync") < fake.calls.index("SetForegroundWindow")


def test_focus_window_taps_alt_when_refused(fake, desktop):
    fake.foreground_rule = "alt"
    assert desktop.focus_window(0x12) is True
    assert [event[1:3] for event in fake.keys()] == [(0x12, "down"), (0xE8, "down"), (0xE8, "up"), (0x12, "up")]
    assert fake.batches == [4]  # one uninterrupted SendInput call
    assert _foreground_calls(fake) == [("SetForegroundWindow", 0x12)] * 2
    assert not fake.injected_down


def test_the_alt_tapped_to_bring_a_window_forward_is_not_taken_for_the_users(fake, desktop):
    """A slow keyboard hook can show that ALT down for a while after it (_OWN_RELEASE_LAG_S): the text
    typed once the window is in front is only delayed, as after the agent's own key_up."""
    fake.foreground_rule = "alt"
    inject = fake._inject

    def lagging(event: win32.INPUT) -> None:
        inject(event)
        if event.type == win32.INPUT_KEYBOARD and event.ki.wVk == win32.VK_MENU and event.ki.dwFlags & win32.KEYEVENTF_KEYUP:
            fake.user_down.add(win32.VK_MENU)  # what Windows still reports
            fake.clock.after(0.45, lambda: fake.user_down.discard(win32.VK_MENU))

    fake._inject = lagging
    tapped = fake.clock.now
    assert desktop.focus_window(0x12) is True
    desktop.type_text("x")
    assert fake.typed_text() == "x"
    assert fake.clock.now - tapped >= 0.45  # waited for it


def test_focus_window_never_leaves_alt_down(fake, desktop):
    fake.foreground_rule = "deny"
    fake.input_limit = 1  # only the first event of the ALT tap goes through
    assert desktop.focus_window(0x12) is False
    assert [event[1:3] for event in fake.keys()] == [(0x12, "down"), (0xE8, "up"), (0x12, "up")]
    assert not fake.injected_down


def test_focus_window_attaches_input_queues_as_a_last_resort(fake, desktop):
    fake.foreground_rule = "attach"
    assert desktop.focus_window(0x12) is True
    assert _foreground_calls(fake)[2:] == [
        ("AttachThreadInput", 61, True),
        ("AttachThreadInput", 62, True),
        ("BringWindowToTop", 0x12),
        ("SetForegroundWindow", 0x12),
        ("AttachThreadInput", 61, False),
        ("AttachThreadInput", 62, False),
    ] or _foreground_calls(fake)[2:] == [
        ("AttachThreadInput", 62, True),
        ("AttachThreadInput", 61, True),
        ("BringWindowToTop", 0x12),
        ("SetForegroundWindow", 0x12),
        ("AttachThreadInput", 62, False),
        ("AttachThreadInput", 61, False),
    ]


def test_focus_window_detaches_even_if_activation_blows_up(fake, desktop):
    fake.foreground_rule = "attach"
    fake.missing.add("BringWindowToTop")
    with pytest.raises(AttributeError):
        desktop.focus_window(0x12)
    assert not fake.attached


def test_focus_window_reports_failure_honestly(fake, desktop):
    fake.foreground_rule = "deny"
    started = fake.clock.now
    assert desktop.focus_window(0x12) is False
    assert fake.foreground == 0x10 and fake.clock.now - started < 2.5
    assert len([call for call in _foreground_calls(fake) if call[0] == "SetForegroundWindow"]) == 3


def test_focus_window_does_not_attach_to_a_hung_window(fake, desktop):
    fake.foreground_rule = "deny"
    fake.windows[0x12].hung = True
    assert desktop.focus_window(0x12) is False
    assert "AttachThreadInput" not in fake.calls


def test_focus_window_rejects_handles_that_are_not_windows(fake, desktop):
    assert desktop.focus_window(0) is False
    assert desktop.focus_window(0xDEAD) is False
    assert "SetForegroundWindow" not in fake.calls


def test_focus_window_never_attaches_a_thread_to_itself(fake, desktop):
    fake.foreground_rule = "attach"
    fake.windows[0x12].thread = fake.own_thread  # a window of this very thread
    fake.windows[0x15].thread = 99
    fake.foreground = 0x12
    desktop.focus_window(0x15)
    assert [event for event in fake.timeline if event[0] == "AttachThreadInput"] == [
        ("AttachThreadInput", 99, True),
        ("AttachThreadInput", 99, False),
    ]


# ---------------------------------------------------------------------------- opening
@pytest.fixture
def start_menu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], str]:
    """Creates shortcut files under a temporary all-users / per-user Start menu."""
    roots = {"ProgramData": tmp_path / "ProgramData", "AppData": tmp_path / "Roaming"}
    for variable, root in roots.items():
        monkeypatch.setenv(variable, str(root))

    def add(variable: str, relative: str) -> str:
        path = roots[variable] / "Microsoft" / "Windows" / "Start Menu" / "Programs" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        return str(path)

    return add


@pytest.fixture
def powershell(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replaces the PowerShell call that lists the Start-menu applications."""
    state = SimpleNamespace(apps=[], calls=[], error=None, exit_code=0)

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess:
        state.calls.append((command, options))
        if state.error is not None:
            raise state.error
        return subprocess.CompletedProcess(command, state.exit_code, _start_apps_output(state.apps), b"")

    monkeypatch.setattr(subprocess, "run", run)
    return state


def test_open_target_hands_names_and_uris_to_the_shell_unchanged(fake, backend, start_menu, powershell):
    targets = ["notepad", "https://example.com/a b?q=1&r=2", "ms-settings:display", "report 1.docx", "shell:AppsFolder\\Calc!App"]
    for target in targets:
        fake.shell_results[target] = 0
        backend.open_target(target)
    assert fake.opened == targets
    assert powershell.calls == [] and "GetFileAttributesW" not in fake.calls  # no file system look-up for these
    assert not fake.apartments  # the helper threads left their apartments again


def test_open_target_opens_an_existing_file_by_its_full_path(fake, backend, start_menu, powershell):
    report = r"C:\Users\me\My Documents\report 1.docx"
    fake.add_file(report)
    fake.shell_results[report] = 0
    for target in (report, "C:/Users/me/My Documents/report 1.docx", r"My Documents\report 1.docx", report + ". ", r"..\me\My Documents\report 1.docx"):
        backend.open_target(target)
    assert fake.opened == [report] * 5 and fake.opened_items == []
    assert powershell.calls == []


def test_open_target_opens_an_existing_folder_by_its_item_id_list_never_as_a_program_of_its_name(fake, backend, start_menu, powershell):
    """BYP-01: for the name C:\\x\\setup the shell would run C:\\x\\setup.exe, which lies next to the folder."""
    fake.add_file(r"C:\x\setup", folder=True)
    fake.add_file(r"C:\x\setup.exe")
    fake.shell_results.update({r"C:\x\setup": 0, r"C:\x\setup.exe": 0})  # what the shell would do with the names
    targets = [r"C:\x\setup", r"C:\x\setup" + "\\", "C:/x/setup", r"C:\x\setup\.", r"C:\x\setup .", r"C:\X\SETUP"]
    for target in targets:
        backend.open_target(target)
    assert [item.rstrip("\\").casefold() for item in fake.opened_items] == [r"c:\x\setup"] * len(targets)
    fake.add_file(r"C:\x\v1.2", folder=True)  # what looks like an extension to the shell does not make it a file
    backend.open_target(r"C:\x\v1.2")
    assert fake.opened_items[-1] == r"C:\x\v1.2"
    assert fake.opened == [] and powershell.calls == []
    assert not fake.pidls  # every item ID list was freed again


def test_open_target_opens_a_file_without_an_extension_by_its_item_id_list(fake, backend, start_menu, powershell):
    """The shell would complete C:\\x\\setup with .exe too, also when a file of that very name exists."""
    for path in (r"C:\x\setup", r"C:\x\setup.exe", r"C:\x\2024.12.16 旅行", r"C:\x\notes.txt", r"C:\x\.profile"):
        fake.add_file(path)
        fake.shell_results[path] = 0
    for target in (r"C:\x\setup", r"C:\x\2024.12.16 旅行", r"C:\x\notes.txt", r"C:\x\.profile"):
        backend.open_target(target)
    assert fake.opened_items == [r"C:\x\setup", r"C:\x\2024.12.16 旅行"]
    assert fake.opened == [r"C:\x\notes.txt", r"C:\x\.profile"]  # an extension: the shell takes the name as it is
    # Written with a dot or a blank at the end, the target looks as if it had an extension;
    # the full path Windows makes of it decides, and that one has none
    for target in (r"C:\x\setup.", r"C:\x\setup ", r"C:\x\setup. ."):
        backend.open_target(target)
    assert fake.opened_items[2:] == [r"C:\x\setup"] * 3
    assert fake.opened == [r"C:\x\notes.txt", r"C:\x\.profile"]


@pytest.mark.parametrize("target", [
    r"C:\x\setup" + "\\", r"C:\x\setup", r"C:\x\setup\.", r"C:\x\setup\ .", "C:/x/setup/", r"C:\x\setup ", r"C:\x\setup.",
    r"x\setup", "~\\setup", r"\\server\share\setup", "//server/share/setup", r"C:\x\setup.exe" + "\\", "notepad C:\\secret.txt",
])  # fmt: skip
def test_open_target_refuses_a_path_where_nothing_exists_without_asking_the_shell(fake, backend, start_menu, powershell, target):
    """V3-02: only C:\\x\\setup.exe and .bat exist; the shell would run one of them for most of these."""
    fake.add_file(r"C:\x\setup.exe")
    fake.add_file(r"C:\x\setup.bat")
    shortcut = start_menu("ProgramData", "setup.lnk")  # an application of that name, too
    fake.shell_results.update({target: 0, target.strip(): 0, shortcut: 0, r"C:\x\setup.exe": 0})
    with pytest.raises(BackendError) as error:
        backend.open_target(target)
    assert str(error.value) == f"Nothing exists at {target.strip()!r}."
    assert "ShellExecuteExW" not in fake.calls and "ILCreateFromPathW" not in fake.calls
    assert powershell.calls == [] and fake.opened == [] and fake.opened_items == []


def test_open_target_does_not_expand_a_tilde(fake, backend, powershell):
    fake.add_file(r"C:\Users\me\Documents", folder=True)
    with pytest.raises(BackendError, match="Nothing exists at"):
        backend.open_target("~\\Documents")
    fake.add_file(r"C:\Users\me\~\Documents", folder=True)  # a folder that is really called "~"
    backend.open_target("~\\Documents")
    assert fake.opened_items == [r"C:\Users\me\~\Documents"]


def test_open_target_explains_why_an_existing_item_did_not_open(fake, backend, monkeypatch):
    fake.add_file(r"C:\x\setup")
    fake.add_file(r"C:\x\data.xyz")
    fake.item_results[r"C:\x\setup"] = 1155
    fake.shell_results[r"C:\x\data.xyz"] = 5
    with pytest.raises(BackendError) as error:
        backend.open_target(r"C:\x\setup")
    assert str(error.value) == r"No program is associated with 'C:\\x\\setup'."
    with pytest.raises(BackendError, match=r"Windows denied access to 'C:\\\\x\\\\data.xyz'"):
        backend.open_target(r"C:\x\data.xyz")
    fake.item_results[r"C:\x\setup"] = 2  # gone between the look and the opening
    with pytest.raises(BackendError, match="Nothing exists at"):
        backend.open_target(r"C:\x\setup")
    monkeypatch.setattr(fake, "ILCreateFromPathW", lambda path: 0)  # the shell cannot name it any more
    fake.add_file(r"C:\x\setup.exe")
    fake.shell_results[r"C:\x\setup"] = 0  # by its name the shell would run setup.exe
    with pytest.raises(BackendError, match="Nothing exists at"):
        backend.open_target(r"C:\x\setup")
    assert fake.opened == [] and fake.opened_items == []
    assert ("ShellExecuteExW", r"C:\x\setup") not in fake.timeline  # never handed over by its name instead


def test_open_target_gives_up_on_a_path_the_file_system_does_not_answer_for(fake, backend, monkeypatch):
    monkeypatch.setattr(windows, "_PATH_TIMEOUT_S", 0.05)
    fake.add_file(r"\\server\share\report.docx")
    fake.attribute_gate = threading.Event()  # an unreachable network share
    try:
        with pytest.raises(BackendError, match="did not tell in time whether anything exists at"):
            backend.open_target(r"\\server\share\report.docx")
    finally:
        fake.attribute_gate.set()
    for thread in threading.enumerate():
        if thread.name == "hayate-path":
            thread.join(5)
    assert "ShellExecuteExW" not in fake.calls


def test_open_target_refuses_a_path_longer_than_windows_can_name(fake, backend, powershell):
    with pytest.raises(BackendError, match="Nothing exists at"):
        backend.open_target("C:\\" + "x" * 40000)
    assert "GetFileAttributesW" not in fake.calls and fake.opened == fake.opened_items == []


def test_open_target_never_splits_a_command_line(fake, backend, start_menu, powershell):
    fake.shell_results["notepad"] = 0
    fake.add_file(r"C:\secret.txt")
    with pytest.raises(BackendError, match="Could not find anything named"):
        backend.open_target("notepad secret.txt")  # a name: one lpFile, exactly as given
    with pytest.raises(BackendError, match="Nothing exists at"):
        backend.open_target("notepad C:\\secret.txt")  # holds a separator: a path, and none exists
    with pytest.raises(BackendError, match="has quotes inside it"):
        backend.open_target('cmd /c "del x"')
    assert fake.opened == [] and fake.opened_items == []
    assert [event[1] for event in fake.timeline if event[0] == "ShellExecuteExW"] == ["notepad secret.txt"]


def test_open_target_reads_quotes_around_the_target_as_the_policy_does(fake, backend, start_menu, powershell):
    """The policy judges '"C:\\...\\report 1.docx"' without its quotes (and the shell itself drops
    a pair of them), so the quoted target opens what was judged; quotes left inside are refused."""
    report = r"C:\Users\me\My Documents\report 1.docx"
    fake.add_file(report)
    fake.add_file(r"C:\x\setup", folder=True)
    fake.add_file(r"C:\x\setup.exe")
    link = 'https://example.com/search?q="a b"'
    fake.shell_results.update({report: 0, r"C:\x\setup": 0, r"C:\x\setup.exe": 0, "notepad": 0, link: 0})
    for target in (f'"{report}"', f"'{report}'", f' " {report} " ', f"\"'{report}'\""):
        backend.open_target(target)
    backend.open_target(r'"C:\x\setup"')  # the folder by its item ID list, never setup.exe next to it
    backend.open_target('"notepad"')
    backend.open_target(f'"{link}"')  # a link keeps the quotes inside it
    assert fake.opened == [report] * 4 + ["notepad", link]
    assert fake.opened_items == [r"C:\x\setup"]
    shell_calls = len([event for event in fake.timeline if event[0] == "ShellExecuteExW"])
    for inside in (r'C:\x\"setup"', r'"C:\x\setup" "C:\y"', 'note"pad', '""notepad', '"ms-settings":display'):
        with pytest.raises(BackendError) as error:
            backend.open_target(inside)
        assert "has quotes inside it" in str(error.value), inside
    with pytest.raises(BackendError, match="the target is empty"):
        backend.open_target('" "')
    assert len([event for event in fake.timeline if event[0] == "ShellExecuteExW"]) == shell_calls
    assert powershell.calls == []


def test_open_target_refuses_a_nul_character_before_windows_reads_the_target(fake, backend, start_menu, powershell):
    """Windows would read the text only up to the NUL, so "C:\\x\\setup\\0.txt" would name C:\\x\\setup."""
    fake.add_file(r"C:\x\setup", folder=True)
    fake.add_file(r"C:\x\setup.exe")
    fake.shell_results.update({"notepad": 0, r"C:\x\setup": 0, "https://example.com/": 0})
    for target in ("notepad\0.txt", r"C:\x\setup" + "\0.txt", "https://example.com/\0"):
        with pytest.raises(BackendError, match="contains a NUL character"):
            backend.open_target(target)
    assert not {"GetFullPathNameW", "GetFileAttributesW", "ILCreateFromPathW", "ShellExecuteExW"} & set(fake.calls)
    assert powershell.calls == [] and fake.opened == fake.opened_items == []


def test_open_target_finds_a_start_menu_shortcut_by_name(fake, backend, start_menu, powershell):
    word = start_menu("ProgramData", "Word.lnk")
    start_menu("ProgramData", "Accessories/Wordpad.lnk")
    start_menu("ProgramData", "Readme.txt")
    chrome = start_menu("AppData", "Google Chrome.lnk")
    fake.shell_results.update({word: 0, chrome: 0})
    backend.open_target("word")
    assert fake.opened == [word] and powershell.calls == []  # an exact name needs no PowerShell
    backend.open_target("chrome")
    assert fake.opened == [word, chrome]


def test_open_target_prefers_an_exactly_named_store_app_to_a_similar_shortcut(fake, backend, start_menu, powershell):
    start_menu("ProgramData", "Accessories/Wordpad.lnk")
    powershell.apps = [{"Name": "Word", "AppID": "Microsoft.Office.Word!App"}]
    fake.shell_results["shell:AppsFolder\\Microsoft.Office.Word!App"] = 0
    backend.open_target("word")
    assert fake.opened == ["shell:AppsFolder\\Microsoft.Office.Word!App"]


def test_open_target_explains_a_matched_application_that_does_not_start(fake, backend, start_menu, powershell):
    broken = start_menu("ProgramData", "Broken.lnk")
    denied = start_menu("ProgramData", "Denied.lnk")
    fake.shell_results.update({broken: 2, denied: 5})
    with pytest.raises(BackendError, match="Could not find anything named 'broken'"):
        backend.open_target("broken")
    with pytest.raises(BackendError, match="Windows denied access to 'Denied'"):
        backend.open_target("denied")


def test_open_target_finds_store_apps_by_their_japanese_names(fake, backend, start_menu, powershell, caplog):
    powershell.apps = [
        {"Name": "メモ帳", "AppID": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"},
        {"Name": "電卓", "AppID": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"},
        {"Name": "設定", "AppID": "windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel"},
    ]
    for app in powershell.apps:
        fake.shell_results["shell:AppsFolder\\" + app["AppID"]] = 0
    for name in ("メモ帳", "電卓", "設定"):
        backend.open_target(name)
    assert fake.opened == ["shell:AppsFolder\\" + app["AppID"] for app in powershell.apps]
    assert len(powershell.calls) == 1  # listed once, then remembered
    assert not caplog.records


def test_open_target_runs_powershell_hidden_without_a_shell(fake, backend, start_menu, powershell):
    with pytest.raises(BackendError):
        backend.open_target("whatever")
    command, options = powershell.calls[0]
    assert command[0].lower().endswith(r"system32\windowspowershell\v1.0\powershell.exe".replace("\\", os.sep))
    assert command[1:] == ["-NoProfile", "-NonInteractive", "-Command", win32.START_APPS_COMMAND]
    assert options == {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "timeout": 15.0,
        "creationflags": 0x08000000,
        "check": False,
    }


def test_open_target_reports_nothing_found(fake, backend, start_menu, powershell):
    with pytest.raises(BackendError) as error:
        backend.open_target("存在しないアプリ")
    assert str(error.value) == "Could not find anything named '存在しないアプリ' to open."


def test_open_target_lists_the_candidates_when_the_name_is_ambiguous(fake, backend, start_menu, powershell):
    start_menu("ProgramData", "Visual Studio Code.lnk")
    start_menu("ProgramData", "Visual Studio 2022.lnk")
    with pytest.raises(BackendError) as error:
        backend.open_target("visual studio")
    assert "Several applications match 'visual studio'" in str(error.value)
    assert "Visual Studio Code" in str(error.value) and "Visual Studio 2022" in str(error.value)
    assert fake.opened == []


def test_open_target_tolerates_a_failing_powershell_and_retries_later(fake, backend, start_menu, powershell, caplog):
    powershell.error = subprocess.TimeoutExpired("powershell", 15)
    with pytest.raises(BackendError, match="Could not find anything"):
        backend.open_target("電卓")
    with pytest.raises(BackendError, match="Could not find anything"):
        backend.open_target("電卓")
    assert len(powershell.calls) == 1  # not asked again right away
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "The Start-menu applications could not be listed: TimeoutExpired")
    ]
    powershell.error = None
    powershell.apps = [{"Name": "電卓", "AppID": "Calc!App"}]
    fake.shell_results["shell:AppsFolder\\Calc!App"] = 0
    fake.clock.sleep(31)
    backend.open_target("電卓")
    assert fake.opened == ["shell:AppsFolder\\Calc!App"]


def test_the_log_says_why_no_application_was_listed_but_not_what_was_asked_for(fake, backend, start_menu, powershell, caplog):
    powershell.exit_code = 1
    with pytest.raises(BackendError, match="Could not find anything"):
        backend.open_target("秘密の家計簿")
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "PowerShell listed no Start-menu applications (exit code 1)")
    ]


def test_open_target_notices_applications_installed_later(fake, backend, start_menu, powershell):
    powershell.apps = [{"Name": "電卓", "AppID": "Calc!App"}]
    with pytest.raises(BackendError):
        backend.open_target("新しいアプリ")
    powershell.apps.append({"Name": "新しいアプリ", "AppID": "New!App"})
    fake.shell_results["shell:AppsFolder\\New!App"] = 0
    with pytest.raises(BackendError):
        backend.open_target("新しいアプリ")  # the list is still fresh
    fake.clock.sleep(301)
    backend.open_target("新しいアプリ")
    assert fake.opened == ["shell:AppsFolder\\New!App"] and len(powershell.calls) == 2


def test_a_failed_refresh_keeps_the_applications_known_so_far(fake, backend, start_menu, powershell):
    powershell.apps = [{"Name": "電卓", "AppID": "Calc!App"}]
    fake.shell_results["shell:AppsFolder\\Calc!App"] = 0
    backend.open_target("電卓")
    fake.clock.sleep(301)
    powershell.error = subprocess.TimeoutExpired("powershell", 15)
    backend.open_target("電卓")
    assert fake.opened == ["shell:AppsFolder\\Calc!App"] * 2 and len(powershell.calls) == 2


@pytest.mark.parametrize(
    "code, message",
    [
        (1155, "No program is associated with 'data.xyz'."),
        (5, "Windows denied access to 'data.xyz'."),
        (1223, "Opening 'data.xyz' was cancelled."),
        (1156, "Windows could not open 'data.xyz' (error 1156)."),
    ],
)
def test_open_target_explains_other_shell_errors_without_guessing_an_application(fake, backend, start_menu, powershell, code, message):
    fake.shell_results["data.xyz"] = code
    with pytest.raises(BackendError) as error:
        backend.open_target("  data.xyz  ")
    assert str(error.value) == message
    assert powershell.calls == []


def test_open_target_rejects_an_empty_target(fake, backend):
    for empty in ("", "   "):
        with pytest.raises(BackendError, match="empty"):
            backend.open_target(empty)
    assert "ShellExecuteExW" not in fake.calls


def test_open_target_gives_up_on_a_shell_call_that_does_not_return(fake, backend, monkeypatch):
    monkeypatch.setattr(windows, "_SHELL_TIMEOUT_S", 0.05)
    fake.shell_gate = threading.Event()  # e.g. a UAC prompt waiting for the user
    fake.shell_results["setup.exe"] = 0
    try:
        with pytest.raises(BackendError, match="security prompt may be waiting"):
            backend.open_target("setup.exe")
    finally:
        fake.shell_gate.set()
    for thread in threading.enumerate():
        if thread.name == "hayate-shell":
            thread.join(5)
    assert not fake.apartments


# ----------------------------------------------------------------------- accessibility
class FakeElement:
    def __init__(self, role: int, name: str | None = "", **properties: Any) -> None:
        self.CurrentControlType = role
        self.CurrentName = name
        self.CurrentIsEnabled = properties.get("enabled", 1)
        self.CurrentIsPassword = properties.get("password", 0)
        self.CurrentBoundingRectangle = SimpleNamespace(
            **dict(zip(("left", "top", "right", "bottom"), properties.get("box", (10, 20, 110, 50))))
        )
        self.value = properties.get("value")
        self.item_type: Any = properties.get("item_type", "")  # an exception: reading it fails
        self.automation_id: Any = properties.get("automation_id", "")  # likewise
        self.access_key: Any = properties.get("access_key", "")  # likewise, from the cache
        self.parent: FakeElement | None = properties.get("parent")
        self.first_child: FakeElement | None = properties.get("child")
        self.next_sibling: FakeElement | None = properties.get("next")
        self.value_reads = 0

    @property
    def CurrentItemType(self) -> Any:
        if isinstance(self.item_type, Exception):
            raise self.item_type
        return self.item_type

    @property
    def CurrentAutomationId(self) -> Any:
        if isinstance(self.automation_id, Exception):
            raise self.automation_id
        return self.automation_id

    def GetCurrentPropertyValue(self, property_id: int) -> Any:
        assert property_id == 30045
        self.value_reads += 1
        return self.value


def tree(root: FakeElement, *children: FakeElement) -> FakeElement:
    """``root`` with ``children`` below it, in this order."""
    root.first_child = children[0] if children else None
    for child, following in zip(children, children[1:] + (None,)):
        child.parent, child.next_sibling = root, following
    return root


def descendants(root: FakeElement) -> Iterator[FakeElement]:
    child = root.first_child
    while child is not None:
        yield child
        yield from descendants(child)
        child = child.next_sibling


#: The properties a cache request can ask for here: UIA property id -> (what it reads of a
#: FakeElement, the name of the property that gives the cached value).
CACHEABLE = {
    30001: ("CurrentBoundingRectangle", "CachedBoundingRectangle"),
    30003: ("CurrentControlType", "CachedControlType"),
    30005: ("CurrentName", "CachedName"),
    30007: ("access_key", "CachedAccessKey"),
    30010: ("CurrentIsEnabled", "CachedIsEnabled"),
}
CACHED_NAMES = {cached: property_id for property_id, (_attribute, cached) in CACHEABLE.items()}


class FakeCacheRequest:
    def __init__(self) -> None:
        self.properties: list[int] = []
        self.AutomationElementMode = 1  # AutomationElementMode_Full

    def AddProperty(self, property_id: int) -> None:
        assert property_id in CACHEABLE, property_id
        self.properties.append(property_id)


class FakeCondition:
    def __init__(self, kind: str, *parts: Any) -> None:
        self.kind, self.parts = kind, parts

    def matches(self, element: FakeElement) -> bool:
        if self.kind == "or":
            return any(part.matches(element) for part in self.parts)
        if self.kind == "and":
            return all(part.matches(element) for part in self.parts)
        property_id, value = self.parts
        actual = getattr(element, CACHEABLE[property_id][0])
        return bool(actual) is value if isinstance(value, bool) else actual == value

    def control_types(self) -> set[int]:
        if self.kind == "property":
            return {self.parts[1]} if self.parts[0] == 30003 else set()
        return set().union(*(part.control_types() for part in self.parts))


class FakeCached:
    """An element as a ...BuildCache call returns it: the properties the request asked for, read at
    that moment, and a live reference to the program only if the request did not turn it off."""

    def __init__(self, element: FakeElement, request: FakeCacheRequest, automation: "FakeAutomation") -> None:
        self.element = element
        self._cached = {property_id: getattr(element, CACHEABLE[property_id][0]) for property_id in request.properties}
        self._live = request.AutomationElementMode != 0
        self._automation = automation

    def __getattr__(self, name: str) -> Any:
        if name in CACHED_NAMES:
            if CACHED_NAMES[name] not in self._cached:
                raise OSError(f"{name} is not in the cache")  # UIA_E_PROPERTYNOTCACHED
            value = self._cached[CACHED_NAMES[name]]
            if isinstance(value, Exception):
                raise value
            return value
        if not self._live:
            raise OSError(f"{name}: the element has no live reference")  # UIA_E_NOTSUPPORTED
        return getattr(self.element, name)

    def FindAllBuildCache(self, scope: int, condition: FakeCondition, request: FakeCacheRequest) -> Any:
        if not self._live:
            raise OSError("the element has no live reference")
        return self._automation.find_all(self.element, scope, condition, request)


class FakeElementArray:
    def __init__(self, elements: list[FakeCached], automation: "FakeAutomation") -> None:
        self._elements = elements
        self._automation = automation
        self.Length = len(elements)

    def GetElement(self, index: int) -> FakeCached:
        gate = self._automation.element_gate
        if gate is not None and index >= gate[0]:
            gate[1].wait(10)  # real time: the caller stops waiting meanwhile
        return self._elements[index]


class FakeAutomation:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.at_point: dict[tuple[int, int], Any] = {}
        self.focused: Any = None
        self.delay = 0.0
        self.delays: list[float] = []  # for the next answers, before ``delay`` applies again
        self.answers: list[Any] = []  # the next answers (elements or exceptions), before the usual ones
        self.calls = 0
        self.child_queries = 0
        self.sibling_queries = 0
        # Chromium: the first request starts building the accessibility tree, which exists
        # ``build_time`` later; until then every answer is ``placeholder``.
        self.build_time: float | None = None
        self.built_at: float | None = None
        self.placeholder: Any = FakeElement(50030, "", box=(1000, 80, 1900, 600))  # an empty document
        # the search for access keys
        self.by_handle: dict[int, Any] = {}  # window -> its element (or an exception)
        self.from_handle: list[int] = []
        self.focus_queries = 0
        self.parent_queries = 0
        self.searches: list[SimpleNamespace] = []
        self.search_result: Any = None  # an exception, or "null" for no array at all, instead of the matches
        self.find_gate: threading.Event | None = None  # the search waits for it, in real time
        self.element_gate: tuple[int, threading.Event] | None = None  # reading the element at this index and later waits
        self.ControlViewWalker = SimpleNamespace(
            GetParentElement=lambda element: element.parent,
            GetFirstChildElement=self._first_child,
            GetNextSiblingElement=self._next_sibling,
            GetParentElementBuildCache=self._parent_cached,
        )

    def _first_child(self, element: FakeElement) -> Any:
        self.child_queries += 1
        return element.first_child

    def _next_sibling(self, element: FakeElement) -> Any:
        self.sibling_queries += 1
        if isinstance(element.next_sibling, Exception):
            raise element.next_sibling
        return element.next_sibling

    def _answer(self, found: Any) -> Any:
        self.calls += 1
        self.clock.sleep(self.delays.pop(0) if self.delays else self.delay)
        if self.answers:
            found = self.answers.pop(0)
        elif self.build_time is not None:
            if self.built_at is None:
                self.built_at = self.clock.now + self.build_time
            if self.clock.now < self.built_at:
                found = self.placeholder
        if isinstance(found, Exception):
            raise found
        return found

    def ElementFromPoint(self, point: Any) -> Any:
        return self._answer(self.at_point.get((point.x, point.y)))

    def GetFocusedElement(self) -> Any:
        return self._answer(self.focused)

    # ------------------------------------------------------------ the search for access keys
    def CreateCacheRequest(self) -> FakeCacheRequest:
        return FakeCacheRequest()

    def CreatePropertyCondition(self, property_id: int, value: Any) -> FakeCondition:
        # comtypes makes a VARIANT of the Python value: an int is VT_I4 and matches no VT_BOOL property
        expected = {30003: int, 30010: bool}[property_id]
        assert type(value) is expected, (property_id, value)
        return FakeCondition("property", property_id, value)

    def CreateOrCondition(self, first: FakeCondition, second: FakeCondition) -> FakeCondition:
        return FakeCondition("or", first, second)

    def CreateAndCondition(self, first: FakeCondition, second: FakeCondition) -> FakeCondition:
        return FakeCondition("and", first, second)

    def ElementFromHandle(self, window: int) -> Any:
        self.from_handle.append(window)
        found = self.by_handle.get(window)
        if isinstance(found, Exception):
            raise found
        return FakeCached(found, FakeCacheRequest(), self) if found is not None else None

    def GetFocusedElementBuildCache(self, request: FakeCacheRequest) -> Any:
        self.focus_queries += 1
        if isinstance(self.focused, Exception):
            raise self.focused
        return FakeCached(self.focused, request, self) if self.focused is not None else None

    def _parent_cached(self, element: FakeCached, request: FakeCacheRequest) -> Any:
        self.parent_queries += 1
        parent = element.element.parent
        if isinstance(parent, Exception):
            raise parent
        return FakeCached(parent, request, self) if parent is not None else None

    def find_all(self, root: FakeElement, scope: int, condition: FakeCondition, request: FakeCacheRequest) -> Any:
        assert scope == 4  # TreeScope_Descendants
        self.searches.append(SimpleNamespace(root=root, condition=condition, properties=list(request.properties), mode=request.AutomationElementMode))
        if self.find_gate is not None:
            self.find_gate.wait(10)  # real time: the caller stops waiting meanwhile
        if isinstance(self.search_result, Exception):
            raise self.search_result
        if self.search_result == "null":
            return None
        return FakeElementArray([FakeCached(element, request, self) for element in descendants(root) if condition.matches(element)], self)


COMTYPES_CLIENT = '''
import sys

import comtypes

coinit_flags_at_import = getattr(sys, "coinit_flags", "unset")
created = []


class _Core:
    CUIAutomation8 = "CUIAutomation8"
    IUIAutomation2 = "IUIAutomation2"
    IUIAutomation = "IUIAutomation"


def GetModule(name):
    assert name == "UIAutomationCore.dll"
    return _Core


def CreateObject(what, interface=None):
    created.append((what, interface))
    if what == "CUIAutomation8" and getattr(comtypes.automation, "legacy_only", False):
        raise OSError("class not registered")
    return comtypes.automation
'''


@pytest.fixture
def uia(fake: FakeWindows, backend: WindowsBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAutomation]:
    """A comtypes stand-in that the backend really imports, so the import-time COM set-up is observable."""
    (tmp_path / "comtypes").mkdir()
    (tmp_path / "comtypes" / "client.py").write_text(COMTYPES_CLIENT, encoding="utf-8")
    package = ModuleType("comtypes")
    package.__path__ = [str(tmp_path / "comtypes")]  # type: ignore[attr-defined]
    package.automation = FakeAutomation(fake.clock)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "comtypes", package)
    monkeypatch.delitem(sys.modules, "comtypes.client", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    yield package.automation
    sys.modules.pop("comtypes.client", None)
    fake.apartments.clear()  # COM stays initialised on the worker thread by design


def test_element_at_reports_the_control_under_the_point(fake, backend, uia):
    uia.at_point[(150, 150)] = FakeElement(50000, "保存", box=(140, 140, 220, 170))
    element = backend.element_at(150, 150)
    assert (element.name, element.role, element.rect) == ("保存", "Button", Rect(140, 140, 80, 30))
    assert (element.value, element.enabled, element.is_password) == (None, True, False)
    assert backend.element_at(151, 151) is None  # nothing there


def test_uia_is_set_up_in_the_multithreaded_apartment_without_leaking_the_flag(fake, backend, uia):
    assert not hasattr(sys, "coinit_flags")
    backend.element_at(1, 1)
    import comtypes.client

    assert comtypes.client.coinit_flags_at_import == win32.COINIT_MULTITHREADED
    assert not hasattr(sys, "coinit_flags")
    assert fake.apartments[threading.get_ident()] == win32.COINIT_MULTITHREADED
    assert comtypes.client.created == [("CUIAutomation8", "IUIAutomation2")]
    assert (uia.ConnectionTimeout, uia.TransactionTimeout) == (1000, 1500)


def test_uia_restores_a_coinit_flag_that_somebody_else_set(fake, backend, uia, monkeypatch):
    monkeypatch.setattr(sys, "coinit_flags", 2, raising=False)
    backend.element_at(1, 1)
    assert sys.coinit_flags == 2


def test_uia_falls_back_to_the_first_automation_class(fake, backend, uia):
    uia.legacy_only = True
    uia.at_point[(1, 1)] = FakeElement(50004, "Name")
    assert backend.element_at(1, 1).role == "Edit"
    import comtypes.client

    assert comtypes.client.created[-1] == ("{ff48dba4-60ef-4201-aa87-54103eef594e}", "IUIAutomation")
    assert not hasattr(uia, "ConnectionTimeout")


def test_uia_is_unavailable_on_a_single_threaded_apartment_thread(fake, backend, uia):
    fake.apartments[threading.get_ident()] = win32.COINIT_APARTMENTTHREADED  # e.g. a GUI thread
    uia.at_point[(1, 1)] = FakeElement(50000, "OK")
    uia.by_handle[0x100] = save_dialog()
    assert backend.element_at(1, 1) is None
    assert backend.focused_element() is None
    assert backend.access_key_controls() is None  # not known, unlike a search that found no control
    assert fake.calls.count("CoInitializeEx") == 1  # not tried again on every click
    assert "comtypes.client" not in sys.modules


def test_uia_is_unavailable_without_comtypes(fake, backend, monkeypatch):
    monkeypatch.setitem(sys.modules, "comtypes", None)  # importing it raises ImportError
    with _as_windows():
        assert backend.element_at(1, 1) is None
        assert backend.focused_element() is None
        assert backend.access_key_controls() is None
    fake.apartments.clear()


def test_element_value_is_read_for_edits_but_never_for_passwords(fake, backend, uia):
    edit = FakeElement(50004, "Search", value="x" * 500)
    password = FakeElement(50004, "Password", password=1, value="hunter2")
    combo = FakeElement(50003, "Country", value="日本")
    button = FakeElement(50000, "OK", value="ignored")
    uia.at_point.update({(1, 1): edit, (2, 2): password, (3, 3): combo, (4, 4): button})
    assert backend.element_at(1, 1).value == "x" * 200
    found = backend.element_at(2, 2)
    assert (found.value, found.is_password, password.value_reads) == (None, True, 0)
    assert backend.element_at(3, 3).value == "日本"
    assert (backend.element_at(4, 4).value, button.value_reads) == (None, 0)


def test_element_details(fake, backend, uia):
    uia.at_point[(1, 1)] = FakeElement(50011, None, enabled=0, box=(5, 5, 5, 40))
    element = backend.element_at(1, 1)
    assert (element.name, element.role, element.enabled, element.rect) == ("", "MenuItem", False, None)
    uia.at_point[(2, 2)] = FakeElement(59999, "n" * 300)
    element = backend.element_at(2, 2)
    assert (element.name, element.role) == ("n" * 200, "")


def test_an_unnamed_passive_element_is_replaced_by_its_actionable_parent(fake, backend, uia):
    button = FakeElement(50000, "送信")
    uia.at_point[(1, 1)] = FakeElement(50006, "", parent=button)  # the icon inside the button
    assert (backend.element_at(1, 1).name, backend.element_at(1, 1).role) == ("送信", "Button")
    window = FakeElement(50032, "Delete everything - App")
    uia.at_point[(2, 2)] = FakeElement(50033, "", parent=window)  # blank area: not the whole window
    assert (backend.element_at(2, 2).name, backend.element_at(2, 2).role) == ("", "Pane")
    uia.at_point[(3, 3)] = FakeElement(50020, "label", parent=button)  # has a name of its own
    assert backend.element_at(3, 3).role == "Text"
    uia.at_point[(4, 4)] = FakeElement(50006, "", parent=None)
    assert backend.element_at(4, 4).role == "Image"


def test_the_item_type_is_reported_trimmed_and_cut_and_never_costs_the_answer(fake, backend, uia):
    uia.at_point[(1, 1)] = FakeElement(50007, "setup", item_type="Windows バッチ ファイル")
    assert backend.element_at(1, 1).item_type == "Windows バッチ ファイル"
    uia.at_point[(1, 1)] = FakeElement(50000, "OK", item_type="  " + "型" * 300)
    assert backend.element_at(1, 1).item_type == "型" * 200
    for unknown in (None, 7, OSError("property not supported")):
        uia.at_point[(1, 1)] = FakeElement(50000, "OK", item_type=unknown)
        found = backend.element_at(1, 1)
        assert (found.name, found.role, found.item_type) == ("OK", "Button", "")


def test_a_point_on_a_part_of_an_explorer_entry_stands_for_the_entry(fake, backend, uia):
    entry = FakeElement(50007, "setup", item_type="Windows バッチ ファイル", box=(100, 200, 600, 222))
    uia.at_point[(150, 210)] = FakeElement(50004, "名前", value="setup", parent=entry)  # the name column
    uia.at_point[(400, 210)] = FakeElement(50004, "種類", value="Windows バッチ ファイル", parent=entry)
    uia.at_point[(105, 210)] = FakeElement(50006, "", parent=entry)  # the icon
    for point in ((150, 210), (400, 210), (105, 210)):
        found = backend.element_at(*point)
        assert (found.name, found.role, found.item_type, found.rect) == ("setup", "ListItem", "Windows バッチ ファイル", Rect(100, 200, 500, 22))
    uia.focused = FakeElement(50004, "名前", value="setup", parent=entry)
    assert backend.focused_element().role == "Edit"  # keys go to the field itself


def test_controls_in_a_list_entry_and_parts_of_entries_without_a_type_are_reported_as_they_are(fake, backend, uia):
    typed = FakeElement(50007, "report", item_type="PDF ドキュメント")
    uia.at_point[(1, 1)] = FakeElement(50000, "削除", parent=typed)  # a button in the row keeps its own check
    assert (backend.element_at(1, 1).name, backend.element_at(1, 1).role) == ("削除", "Button")
    uia.at_point[(2, 2)] = FakeElement(50020, "削除する", parent=FakeElement(50007, "item"))  # a web page's list
    assert (backend.element_at(2, 2).name, backend.element_at(2, 2).role) == ("削除する", "Text")
    uia.at_point[(3, 3)] = FakeElement(50020, "label", parent=FakeElement(50033, "panel", item_type="pane"))
    assert backend.element_at(3, 3).role == "Text"  # only list entries count
    uia.at_point[(4, 4)] = FakeElement(50020, "a part with a type of its own", item_type="PDF ドキュメント", parent=typed)
    assert (backend.element_at(4, 4).name, backend.element_at(4, 4).role) == ("report", "ListItem")
    uia.at_point[(5, 5)] = FakeElement(50020, "a typed label outside any entry", item_type="note")
    assert (backend.element_at(5, 5).role, backend.element_at(5, 5).item_type) == ("Text", "note")


def explorer_row(name: str = "tool", columns: list[tuple[Any, str, Any]] | None = None) -> tuple[FakeElement, list[FakeElement]]:
    """An entry of Explorer's details view as the test machines showed it: no item type of its own,
    and a child per column (automation id, column name, text) with the text as its value."""
    if columns is None:
        columns = [
            ("System.ItemNameDisplay", "Name", name),
            ("System.DateModified", "Date modified", "‎12/‎16/‎2026 5:25 AM"),
            ("System.ItemTypeText", "Type", "Windows バッチ ファイル"),
            ("System.Size", "Size", "1 KB"),
        ]
    entry = FakeElement(50007, name, box=(304, 223, 902, 245))
    cells = [
        FakeElement(50004, column, value=text, automation_id=automation_id, parent=entry, box=(304 + 150 * i, 223, 454 + 150 * i, 245))
        for i, (automation_id, column, text) in enumerate(columns)
    ]
    entry.first_child = cells[0] if cells else None
    for cell, following in zip(cells, cells[1:]):
        cell.next_sibling = following
    return entry, cells


def test_an_explorer_entry_that_names_no_type_gets_the_one_its_type_column_shows(fake, backend, uia):
    entry, (name, modified, kind, size) = explorer_row()
    uia.at_point[(310, 230)] = entry  # the icon, as the test machines answered
    uia.at_point[(306, 230)] = FakeElement(50006, "", parent=entry)  # an icon of its own
    for cell in (name, modified, kind, size):
        uia.at_point[(cell.CurrentBoundingRectangle.left + 5, 230)] = cell
    for point in uia.at_point:
        found = backend.element_at(*point)
        assert (found.name, found.role, found.item_type) == ("tool", "ListItem", "Windows バッチ ファイル"), point
        assert found.rect == Rect(304, 223, 598, 22)
    uia.focused = entry  # Enter on the selected entry
    assert backend.focused_element().item_type == "Windows バッチ ファイル"
    uia.focused = name  # keys go to the field itself, as before
    assert (backend.focused_element().role, backend.focused_element().item_type) == ("Edit", "")


@pytest.mark.parametrize("automation_id, column", [
    ("", "種類"), (None, "Type"), ("", "  TYPE "), (OSError("property not supported"), "種類"),
    ("System.ItemTypeText", "列 3"),  # a language the names do not cover
])  # fmt: skip
def test_the_type_column_is_known_by_the_property_it_shows_or_else_by_its_name(fake, backend, uia, automation_id, column):
    entry, _cells = explorer_row("setup", [("", "名前", "setup"), (automation_id, column, "  アプリケーション  ")])
    uia.at_point[(1, 1)] = entry
    assert backend.element_at(1, 1).item_type == "アプリケーション"


def test_entries_without_a_type_column_are_reported_as_they_are(fake, backend, uia):
    """Views without columns (icons, tiles), other lists, and the time a long row would cost."""
    entry, (name,) = explorer_row("photo", [("System.ItemNameDisplay", "Name", "photo")])
    uia.at_point[(1, 1)] = entry
    uia.at_point[(2, 2)] = name
    assert (backend.element_at(1, 1).role, backend.element_at(1, 1).item_type) == ("ListItem", "")
    assert (backend.element_at(2, 2).name, backend.element_at(2, 2).role) == ("Name", "Edit")  # a part stays a part
    long_row, _cells = explorer_row("row", [("", f"cell {i}", "x") for i in range(17)] + [("System.ItemTypeText", "Type", "far")])
    uia.at_point[(3, 3)] = long_row
    before = uia.sibling_queries
    assert backend.element_at(3, 3).item_type == ""
    assert uia.sibling_queries - before == 16  # 16 children looked at, no more
    named, _cells = explorer_row("report", [("System.ItemTypeText", "Type", "never read")])
    named.item_type = "PDF ドキュメント"
    uia.at_point[(4, 4)] = named
    before = uia.child_queries
    assert backend.element_at(4, 4).item_type == "PDF ドキュメント"
    assert uia.child_queries == before  # an entry that names its type is taken at its word
    button = FakeElement(50000, "Type", child=FakeElement(50004, "Type", value="アプリケーション"))
    uia.at_point[(5, 5)] = button
    assert backend.element_at(5, 5).item_type == ""  # only list entries have a type column
    for value in (None, 7, "   "):
        odd, _cells = explorer_row("odd", [("System.ItemTypeText", "Type", value)])
        uia.at_point[(6, 6)] = odd
        assert backend.element_at(6, 6).item_type == ""
    wide, _cells = explorer_row("wide", [("System.ItemTypeText", "Type", "型" * 300)])
    uia.at_point[(7, 7)] = wide
    assert backend.element_at(7, 7).item_type == "型" * 200


def test_a_failure_while_looking_for_the_type_column_never_costs_the_answer(fake, backend, uia):
    def gone(*_args: Any) -> Any:
        raise OSError("element not available")

    entry, (_name, modified, *_rest) = explorer_row()
    modified.next_sibling = OSError("element not available")  # the row went away meanwhile
    uia.at_point[(1, 1)] = entry
    found = backend.element_at(1, 1)
    assert (found.name, found.role, found.item_type) == ("tool", "ListItem", "")
    entry, (_name, _modified, kind, _size) = explorer_row()
    kind.GetCurrentPropertyValue = gone
    uia.at_point[(2, 2)] = entry
    assert (backend.element_at(2, 2).name, backend.element_at(2, 2).item_type) == ("tool", "")
    entry, (name, *_rest) = explorer_row()
    name.automation_id = RuntimeError("COM error")  # one cell that cannot say: the others still can
    uia.at_point[(3, 3)] = entry
    assert backend.element_at(3, 3).item_type == "Windows バッチ ファイル"


def test_focused_element(fake, backend, uia):
    assert backend.focused_element() is None
    uia.focused = FakeElement(50004, "Message", value="hello")
    element = backend.focused_element()
    assert (element.name, element.role, element.value) == ("Message", "Edit", "hello")


def test_com_errors_mean_no_answer(fake, backend, uia):
    uia.at_point[(1, 1)] = OSError("element not available")
    uia.focused = RuntimeError("COM error")
    assert backend.element_at(1, 1) is None
    assert backend.focused_element() is None
    broken = FakeElement(50000, "OK")
    broken.GetCurrentPropertyValue = None
    uia.at_point[(2, 2)] = FakeElement(50004, "x", value=None)
    assert backend.element_at(2, 2).value is None  # an empty VARIANT, not an error


def test_one_slow_answer_is_forgiven(fake, backend, uia):
    """A freshly started browser answers its first look-up slowly; its buttons must still be checked."""
    uia.at_point[(200, 200)] = FakeElement(50000, "送信する")
    uia.delay = 1.0
    assert backend.element_at(200, 200).name == "送信する"  # answered, but slowly
    uia.delay = 0.0
    assert backend.element_at(200, 200).name == "送信する"
    uia.delay = 1.0
    assert backend.element_at(200, 200).name == "送信する"  # slow again, but not twice in a row
    uia.delay = 0.0
    assert backend.element_at(200, 200).name == "送信する"
    assert uia.calls == 4


def test_a_process_that_stays_slow_is_skipped_for_a_minute(fake, backend, uia):
    fake.add_window(0x200, "Sluggish", pid=5000, rect=(1000, 0, 1900, 600))
    fake.z_order.insert(0, fake.z_order.pop())
    uia.at_point.update({(1500, 300): FakeElement(50000, "Slow"), (200, 200): FakeElement(50000, "Fast")})
    uia.delay = 1.0
    assert backend.element_at(1500, 300).name == "Slow"
    assert backend.element_at(1500, 300).name == "Slow"  # slow twice in a row
    uia.delay = 0.0
    assert backend.element_at(1500, 300) is None
    assert backend.element_at(200, 200).name == "Fast"  # other processes are unaffected
    assert uia.calls == 3
    fake.clock.sleep(61)
    uia.delay = 1.0
    assert backend.element_at(1500, 300).name == "Slow"  # asked again after a minute ...
    assert backend.element_at(1500, 300) is None  # ... and left alone at once, because it is still slow
    fake.clock.sleep(61)
    uia.delay = 0.0
    assert backend.element_at(1500, 300).name == "Slow"  # a quick answer wipes the slate clean
    uia.delay = 1.0
    assert backend.element_at(1500, 300).name == "Slow"
    uia.delay = 0.0
    assert backend.element_at(1500, 300).name == "Slow"


def test_a_hung_process_is_skipped_for_focus_queries_too(fake, backend, uia):
    uia.focused = OSError("timeout")
    uia.delay = 1.5
    assert backend.focused_element() is None
    assert backend.focused_element() is None  # timed out twice in a row
    uia.focused = FakeElement(50004, "Message")
    uia.delay = 0.0
    assert backend.focused_element() is None  # the foreground process is in the penalty box
    assert uia.calls == 2
    fake.add_window(0x200, "Other", pid=5000)
    fake.foreground = 0x200
    assert backend.focused_element().name == "Message"


def test_the_log_says_a_process_is_skipped_but_not_what_was_on_screen(fake, backend, uia, caplog):
    caplog.set_level(logging.DEBUG, logger="hayate.desktop.win_uia")
    fake.add_window(0x200, "Other", pid=5000, rect=(1000, 0, 1900, 600))
    fake.z_order.insert(0, fake.z_order.pop())
    gone = OSError("element not available")
    uia.at_point.update({(200, 200): FakeElement(50004, "口座番号", value="1234567"), (300, 300): gone, (1500, 300): gone})
    uia.delay = 1.0
    backend.element_at(200, 200)
    backend.element_at(200, 200)
    uia.delay = 0.0
    backend.element_at(300, 300)  # skipped: no look-up, nothing to log
    assert [record.levelname for record in caplog.records] == ["INFO"]
    assert "process 4000" in caplog.text and "口座番号" not in caplog.text and "1234567" not in caplog.text
    backend.element_at(1500, 300)  # another process: asked, and the failure is noted for debugging
    assert caplog.records[-1].levelname == "DEBUG" and "look-up failed" in caplog.records[-1].message


@pytest.fixture
def chrome(fake: FakeWindows, uia: FakeAutomation) -> FakeWindow:
    """A browser in front, right of the editor, started a moment ago: no accessibility tree yet."""
    window = fake.add_window(0x200, "送信フォーム - Google Chrome", class_name="Chrome_WidgetWin_1", pid=6000, rect=(1000, 0, 1900, 600))
    fake.z_order.insert(0, fake.z_order.pop())
    uia.at_point[(1500, 300)] = FakeElement(50000, "送信する", box=(1400, 250, 1600, 350))
    uia.build_time = 0.18
    return window


def test_a_fresh_chromium_window_is_asked_again_until_its_accessibility_tree_is_there(fake, backend, uia, chrome):
    """Chrome and Edge first answer with an empty document, which the safety check would let pass."""
    started = fake.clock.now
    element = backend.element_at(1500, 300)
    assert (element.name, element.role) == ("送信する", "Button")
    assert fake.clock.now - started == pytest.approx(0.2) and uia.calls == 5  # asked every 50 ms until the tree was there
    started = fake.clock.now
    assert backend.element_at(1500, 300).name == "送信する"
    assert fake.clock.now == started and uia.calls == 6  # a tree that is there is not waited for


def test_the_focus_in_a_fresh_chromium_window_is_looked_up_again_too(fake, backend, uia, chrome):
    fake.foreground = 0x200
    uia.focused = FakeElement(50004, "パスワード", password=1)
    element = backend.focused_element()
    assert (element.role, element.is_password) == ("Edit", True)


def test_answers_of_other_programs_are_final(fake, backend, uia):
    uia.build_time = 0.2  # whatever the editor answers first is all there is
    uia.at_point[(300, 300)] = FakeElement(50000, "Save")
    started = fake.clock.now
    assert backend.element_at(300, 300).role == "Document"
    uia.focused = FakeElement(50004, "Name")
    assert backend.focused_element().role == "Document"
    assert (uia.calls, uia.child_queries, fake.clock.now) == (2, 0, started)


def test_a_chromium_answer_with_content_or_a_control_is_final(fake, backend, uia, chrome):
    uia.build_time = None
    uia.at_point[(1100, 500)] = FakeElement(50030, "送信フォーム", box=(1000, 80, 1900, 600), child=FakeElement(50020, "ご注意ください"))
    uia.at_point[(1100, 550)] = FakeElement(50020, "ご注意ください")
    started = fake.clock.now
    assert backend.element_at(1100, 500).role == "Document"  # the background of a page that is there
    assert backend.element_at(1100, 550).role == "Text"
    assert backend.element_at(1500, 300).role == "Button"
    assert (uia.calls, uia.child_queries, fake.clock.now) == (3, 1, started)


@pytest.mark.parametrize("name", ["", "閉じる"])
def test_a_small_element_without_children_in_a_chromium_page_is_final(fake, backend, uia, chrome, name):
    """Chromium exposes every generic <div> as a group: an icon made of one is page content, not a placeholder."""
    uia.build_time = None  # the page is there
    for role in (50026, 50025, 50032, 50033, 50030, 59999):  # Group, Custom, Window, Pane, Document, unknown
        uia.at_point[(1100, 500)] = FakeElement(role, name, box=(1090, 490, 1110, 510))  # 20 x 20
        calls, started = uia.calls, fake.clock.now
        assert backend.element_at(1100, 500).name == name
        assert (uia.calls - calls, uia.child_queries, fake.clock.now) == (1, 0, started)
    uia.build_time, uia.built_at = 0.18, None  # a page of the same browser that has only just opened ...
    started = fake.clock.now
    assert backend.element_at(1500, 300).name == "送信する"  # ... is still waited for
    assert fake.clock.now - started == pytest.approx(0.2)


def test_an_empty_container_over_the_whole_page_is_final_unless_it_is_a_pane_or_a_document(fake, backend, uia, chrome):
    uia.build_time = None
    for role in (50026, 50025, 50032):  # Group (a dialog's backdrop, say), Custom, Window
        uia.at_point[(1100, 500)] = FakeElement(role, "", box=(1000, 0, 1900, 600))
        started = fake.clock.now
        assert backend.element_at(1100, 500).role == win_uia.role_for_control_type(role)
        assert fake.clock.now == started
    uia.at_point[(1100, 500)] = FakeElement(50030, "", box=(1000, 80, 1900, 600))  # a page without content
    started = fake.clock.now
    assert backend.element_at(1100, 500).role == "Document"
    assert fake.clock.now - started >= win_uia.TREE_WAIT_S  # it looks exactly like a page still being built


def test_a_chromium_window_that_builds_no_tree_is_waited_for_once_a_minute_at_most(fake, backend, uia, chrome, caplog):
    caplog.set_level(logging.DEBUG, logger="hayate.desktop.win_uia")
    uia.build_time = 1000.0
    started = fake.clock.now
    assert backend.element_at(1500, 300).role == "Document"  # the placeholder is all there is
    assert win_uia.TREE_WAIT_S <= fake.clock.now - started < win_uia.TREE_WAIT_S + 0.1
    started = fake.clock.now
    assert backend.element_at(1500, 300).role == "Document"
    assert fake.clock.now == started  # not waited for again
    fake.clock.sleep(61)
    started = fake.clock.now
    backend.element_at(1500, 300)
    assert fake.clock.now - started >= win_uia.TREE_WAIT_S  # a minute later it gets another chance
    assert [record.levelname for record in caplog.records if record.levelname != "DEBUG"] == ["INFO", "INFO"]
    assert "process 6000" in caplog.text and "送信" not in caplog.text


@pytest.mark.parametrize("name", ["", "Chrome Legacy Window"])
def test_a_pane_with_the_name_of_a_placeholder_is_one_even_with_children(fake, backend, uia, chrome, name):
    """Chrome and Edge answered ('Pane', '') on the test machines before their tree was there."""
    uia.placeholder = FakeElement(50033, name, box=(1000, 0, 1900, 600), child=FakeElement(50030, ""))
    started = fake.clock.now
    assert backend.element_at(1500, 300).name == "送信する"
    assert fake.clock.now - started == pytest.approx(0.2)


def test_a_named_pane_of_a_chromium_window_is_final(fake, backend, uia, chrome):
    uia.build_time = None
    uia.at_point[(1100, 500)] = FakeElement(50033, "サイドバー", box=(1000, 0, 1900, 600), child=FakeElement(50020, "メニュー"))
    uia.at_point[(1100, 550)] = FakeElement(50033, "", box=(1050, 520, 1350, 590), child=FakeElement(50000, "再生"))  # a widget
    started = fake.clock.now
    assert (backend.element_at(1100, 500).role, uia.calls, fake.clock.now) == ("Pane", 1, started)
    assert (backend.element_at(1100, 550).role, uia.calls, fake.clock.now) == ("Pane", 2, started)


def test_look_ups_that_run_into_the_timeout_while_the_tree_is_built_do_not_end_the_wait(fake, backend, uia, chrome):
    """Edge on a test machine: quick placeholders, a look-up that timed out, then the button after 1.8 s."""
    uia.build_time = None
    pane = FakeElement(50033, "", box=(1000, 0, 1900, 600), child=FakeElement(50030, ""))
    uia.answers = [pane, pane, OSError("UIA_E_TIMEOUT"), OSError("UIA_E_TIMEOUT")]
    uia.delays = [0.01, 0.01, 1.0, 0.6]
    started = fake.clock.now
    assert backend.element_at(1500, 300).name == "送信する"
    assert fake.clock.now - started == pytest.approx(0.01 + 0.05 + 0.01 + 0.05 + 1.0 + 0.05 + 0.6 + 0.05)
    uia.delays = [1.0]  # slow, but an answer: forgiven once ...
    assert backend.element_at(1500, 300).name == "送信する"
    assert backend.element_at(1500, 300).name == "送信する"  # ... as the slow look-ups while waiting were not counted


def test_a_chromium_window_that_fails_at_first_is_asked_again(fake, backend, uia, chrome):
    uia.placeholder = OSError("element not available")  # while its accessibility is being set up
    assert backend.element_at(1500, 300).name == "送信する"


def test_a_chromium_window_that_does_not_answer_is_not_asked_again(fake, backend, uia, chrome):
    uia.placeholder = OSError("timed out")
    uia.delay = 1.5
    assert backend.element_at(1500, 300) is None
    assert uia.calls == 1


def test_a_slow_first_answer_from_chromium_is_followed_up_and_forgiven(fake, backend, uia, chrome):
    uia.delays = [1.0]  # setting up its accessibility takes the browser a while
    assert backend.element_at(1500, 300).name == "送信する"
    uia.delays = [1.0]
    assert backend.element_at(1500, 300).name == "送信する"  # slow once more, but the last answer was quick
    assert backend.element_at(1500, 300).name == "送信する"


# ------------------------------------------------------------------------- access keys
def save_dialog() -> FakeElement:
    """「変更を保存しますか?」 with buttons that have access keys, one without, a disabled one, a
    check box and a split button, and controls whose access key presses nothing (it moves the
    focus, or the control type is not one of the four)."""
    return tree(
        FakeElement(50032, "メモ帳"),
        FakeElement(50020, "変更を保存しますか?"),
        tree(
            FakeElement(50033, ""),  # a pane around the buttons: the search goes all the way down
            FakeElement(50000, "保存する(S)", access_key="Alt+S", box=(100, 300, 180, 330)),
            FakeElement(50000, "保存しない(N)", access_key=" Alt+N ", box=(190, 300, 270, 330)),
            FakeElement(50000, "キャンセル", box=(280, 300, 360, 330)),
            FakeElement(50000, "詳細(D)", access_key="Alt+D", enabled=0),
        ),
        FakeElement(50002, "次回から確認しない(A)", access_key="Alt+A", box=(100, 340, 300, 360)),
        FakeElement(50004, "ファイル名(F)", access_key="Alt+F"),
        FakeElement(50031, "送信", access_key="Alt+O", box=(370, 300, 450, 330)),
        FakeElement(50013, "すべて(L)", access_key="Alt+L"),  # a radio button
    )


SAVE_DIALOG_CONTROLS = [
    ("保存する(S)", "Button", "Alt+S", Rect(100, 300, 80, 30)),
    ("保存しない(N)", "Button", "Alt+N", Rect(190, 300, 80, 30)),
    ("キャンセル", "Button", "", Rect(280, 300, 80, 30)),
    ("次回から確認しない(A)", "CheckBox", "Alt+A", Rect(100, 340, 200, 20)),
    ("送信", "SplitButton", "Alt+O", Rect(370, 300, 80, 30)),
]


def _seen(controls: list[ElementInfo]) -> list[tuple[str, str, str, Rect | None]]:
    assert all(control.enabled for control in controls)
    return [(control.name, control.role, control.access_key, control.rect) for control in controls]


def _join_access_key_searches() -> None:
    for thread in threading.enumerate():
        if thread.name == "hayate-access-keys":
            thread.join(5)


def test_access_keys_come_from_one_cached_search_of_the_foreground_window(fake, backend, uia):
    window = uia.by_handle[0x100] = save_dialog()
    assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS
    (search,) = uia.searches
    assert search.root is window and uia.from_handle == [0x100]
    assert search.condition.control_types() == set(win_uia.ACCESS_KEY_CONTROL_TYPES) == {50000, 50031, 50002, 50011}
    assert sorted(search.properties) == [30001, 30003, 30005, 30007, 30010]
    assert search.mode == 0  # cached properties only: the fake answers no Current... of what was found
    assert (uia.calls, uia.child_queries, uia.sibling_queries) == (0, 0, 0)  # no look-up beyond the search
    assert list(fake.apartments) == [threading.get_ident()]  # the search's thread left its apartment


def test_access_keys_of_an_open_classic_menu_take_the_place_of_the_window(fake, backend, uia):
    uia.by_handle[0x100] = save_dialog()
    fake.add_window(0x300, class_name="#32768", visible=False)  # Windows keeps one around, hidden
    fake.add_window(0x310, class_name="#32768")
    uia.by_handle[0x310] = tree(
        FakeElement(50009, "コンテキスト"),
        FakeElement(50011, "元に戻す(U)", access_key="U", box=(500, 100, 600, 120)),
        FakeElement(50011, "切り取り(T)", access_key="T", enabled=0),
        FakeElement(50038, ""),
        FakeElement(50011, "貼り付け(P)", access_key="P", box=(500, 140, 600, 160)),
    )
    assert _seen(backend.access_key_controls()) == [
        ("元に戻す(U)", "MenuItem", "U", Rect(500, 100, 100, 20)),
        ("貼り付け(P)", "MenuItem", "P", Rect(500, 140, 100, 20)),
    ]
    assert uia.from_handle == [0x310] and uia.focus_queries == 0  # the menu is known: the focus is not asked
    fake.windows[0x310].visible = False  # closed
    assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS


def test_access_keys_of_a_menu_that_has_the_focus_take_the_place_of_the_window(fake, backend, uia):
    """The menus of WinUI, Chromium and Office are no "#32768" windows; neither is a menu bar after Alt."""
    uia.by_handle[0x100] = save_dialog()
    popup = tree(
        FakeElement(50009, "メニュー"),
        FakeElement(50011, "新しいタブ(T)", access_key="T", box=(500, 100, 700, 130)),
        FakeElement(50011, "新しいウィンドウ(N)", access_key="N", box=(500, 130, 700, 160)),
    )
    for focused in (popup.first_child.next_sibling, popup):  # an item of the menu, or the menu itself
        uia.focused = focused
        assert [control.name for control in backend.access_key_controls()] == ["新しいタブ(T)", "新しいウィンドウ(N)"]
        assert uia.searches[-1].root is popup and uia.from_handle == []
    zoom = tree(FakeElement(50009, "設定など"), FakeElement(50000, "拡大"), FakeElement(50011, "印刷(P)", access_key="P"))
    uia.focused = zoom.first_child  # Edge has buttons in its menu: the letters still go to the menu
    assert [control.name for control in backend.access_key_controls()] == ["拡大", "印刷(P)"]
    bar = tree(
        FakeElement(50010, "アプリケーション"), FakeElement(50011, "ファイル(F)", access_key="Alt+F"), FakeElement(50011, "編集(E)", access_key="Alt+E")
    )
    uia.focused = bar.first_child
    assert [control.access_key for control in backend.access_key_controls()] == ["Alt+F", "Alt+E"]
    for focused in (
        tree(FakeElement(50021, "ツールバー"), FakeElement(50011, "表示")).first_child,  # a menu item outside a menu
        FakeElement(50011, "どこにも属さない"),
        tree(FakeElement(50032, "メモ帳"), FakeElement(50000, "保存する(S)")).first_child,
        None,
        OSError("no element has the focus"),
    ):
        uia.focused = focused
        assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS, focused
    assert uia.from_handle == [0x100] * 5


def _nested(control: FakeElement, *containers: FakeElement) -> FakeElement:
    """``control`` inside ``containers``, the innermost first; returns the outermost."""
    outer = control
    for container in containers:
        outer = tree(container, outer)
    return outer


def test_access_keys_of_a_menu_are_found_above_its_groups_and_entries_or_none_are_reported(fake, backend, uia, caplog):
    """Office puts its paste options in a group of the context menu, Edge its zoom buttons in an
    entry of its menu. The letters go to that menu; the window's controls would pass for its entries."""
    caplog.set_level(logging.DEBUG, logger="hayate.desktop.win_uia")
    uia.by_handle[0x100] = save_dialog()
    keep, text_only = FakeElement(50011, "元の書式を保持(K)", access_key="K"), FakeElement(50000, "テキストのみ保持(T)", access_key="T")
    context = tree(
        FakeElement(50009, "コンテキスト"),
        FakeElement(50011, "切り取り(X)", access_key="X"),
        tree(FakeElement(50026, "貼り付けのオプション:"), keep, text_only),
        FakeElement(50011, "削除(D)", access_key="D"),
    )
    for focused in (keep, text_only):  # an entry or a button in the group
        uia.focused = focused
        assert [control.name for control in backend.access_key_controls()] == ["切り取り(X)", "元の書式を保持(K)", "テキストのみ保持(T)", "削除(D)"]
        assert uia.searches[-1].root is context
    larger = FakeElement(50000, "拡大")
    edge = tree(FakeElement(50009, "設定など"), tree(FakeElement(50011, "ズーム"), larger), FakeElement(50011, "印刷(P)", access_key="P"))
    uia.focused = larger
    assert [control.name for control in backend.access_key_controls()] == ["ズーム", "拡大", "印刷(P)"]
    assert uia.searches[-1].root is edge
    deepest = FakeElement(50011, "奥の項目(O)", access_key="O")  # the menu four levels above the entry: still found
    far = _nested(deepest, *(FakeElement(50026, f"グループ {level}") for level in range(3)), FakeElement(50009, "メニュー"))
    uia.focused, uia.parent_queries = deepest, 0
    assert [control.name for control in backend.access_key_controls()] == ["奥の項目(O)"]
    assert uia.searches[-1].root is far and uia.parent_queries == 4
    assert uia.from_handle == []
    # In a menu entry, but the menu is not reached: none, never the window's controls
    too_deep = FakeElement(50011, "奥の項目(O)", access_key="O")
    _nested(too_deep, *(FakeElement(50026, f"グループ {level}") for level in range(4)), FakeElement(50009, "メニュー"))
    broken = FakeElement(50000, "拡大")
    tree(FakeElement(50011, "ズーム"), broken).parent = OSError("UIA_E_ELEMENTNOTAVAILABLE")  # the step to the menu fails
    for focused in (too_deep, broken):
        uia.focused, searches = focused, len(uia.searches)
        assert backend.access_key_controls() is None  # not known: the policy asks
        assert len(uia.searches) == searches and uia.from_handle == []
    assert caplog.text.count("the focus lies in a menu that was not found; not known") == 2
    # Outside a menu the window's controls stay the answer, also through groups and when a step fails
    applied = FakeElement(50000, "適用(A)")
    _nested(applied, FakeElement(50026, "オプション"), FakeElement(50032, "メモ帳"))
    buried = FakeElement(50000, "送信")
    _nested(buried, *(FakeElement(50026, f"div {level}") for level in range(6)), FakeElement(50030, "ページ"))
    lost = FakeElement(50000, "OK")
    lost.parent = OSError("UIA_E_ELEMENTNOTAVAILABLE")
    for focused, steps in ((applied, 2), (buried, 4), (lost, 1)):
        uia.focused, uia.parent_queries = focused, 0
        assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS, focused.CurrentName
        assert uia.parent_queries == steps, focused.CurrentName
    dialog_button = save_dialog().first_child.next_sibling.first_child  # 保存する(S) in its pane: one step, as before
    uia.focused, uia.parent_queries = dialog_button, 0
    assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS and uia.parent_queries == 1
    assert uia.from_handle == [0x100] * 4


def test_access_keys_are_given_up_on_after_the_budget_and_searches_do_not_pile_up(fake, backend, uia, caplog):
    """A browser with thousands of elements: the caller is about to press a key and does not wait."""
    caplog.set_level(logging.DEBUG, logger="hayate.desktop.win_uia")
    uia.by_handle[0x100] = save_dialog()
    uia.find_gate = threading.Event()
    try:
        started = time.monotonic()
        assert backend.access_key_controls() is None
        assert win_uia.ACCESS_KEY_BUDGET_S - 0.01 <= time.monotonic() - started < 2.0
        started = time.monotonic()
        assert backend.access_key_controls() is None  # the first search still runs: no second one beside it
        assert time.monotonic() - started < win_uia.ACCESS_KEY_BUDGET_S and len(uia.searches) == 1
    finally:
        uia.find_gate.set()
    _join_access_key_searches()
    uia.find_gate = None
    assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS  # one that ends in time answers again
    assert len(uia.searches) == 2 and list(fake.apartments) == [threading.get_ident()]
    infos = [record.getMessage() for record in caplog.records if record.levelname == "INFO"]
    assert len(infos) == 2 and "longer than 0.15 s" in infos[0] and "still running" in infos[1]
    assert "process 4000" in caplog.text and "保存" not in caplog.text


def test_access_keys_are_all_or_none_when_the_budget_runs_out_while_they_are_read(fake, backend, uia, caplog):
    """A part would pass for the whole: a letter of a control not read yet would seem to press nothing."""
    caplog.set_level(logging.INFO, logger="hayate.desktop.win_uia")
    uia.by_handle[0x100] = save_dialog()
    gate = threading.Event()
    uia.element_gate = (2, gate)  # reading the third element takes long
    try:
        controls = backend.access_key_controls()
    finally:
        gate.set()
    _join_access_key_searches()
    assert controls is None and "longer than 0.15 s; not known" in caplog.text
    uia.element_gate = None
    assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS


def test_access_keys_are_not_asked_of_a_process_that_ui_automation_skips(fake, backend, uia):
    uia.by_handle[0x100] = save_dialog()
    uia.focused = OSError("timeout")
    uia.delay = 1.5
    assert backend.focused_element() is None
    assert backend.focused_element() is None  # timed out twice in a row: left alone for a minute
    assert backend.access_key_controls() is None
    assert (uia.searches, uia.from_handle, uia.focus_queries) == ([], [], 0)
    fake.clock.sleep(61)
    assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS


def test_access_keys_are_not_known_when_ui_automation_fails(fake, backend, uia, caplog):
    caplog.set_level(logging.DEBUG, logger="hayate.desktop.win_uia")
    for failure in (OSError("element not available"), None):  # the window closed meanwhile
        uia.by_handle[0x100] = failure
        assert backend.access_key_controls() is None
    window = uia.by_handle[0x100] = save_dialog()
    for failure in (OSError("UIA_E_TIMEOUT"), RuntimeError("COM error")):
        uia.search_result = failure
        assert backend.access_key_controls() is None
    uia.search_result = None
    window.first_child.next_sibling.first_child.access_key = OSError("property not supported")  # 保存する(S)
    assert backend.access_key_controls() is None  # the others alone would pass for all of them
    assert {record.levelname for record in caplog.records} == {"DEBUG"}
    assert "保存" not in caplog.text and "process 4000" in caplog.text
    assert list(fake.apartments) == [threading.get_ident()]
    window.first_child.next_sibling.first_child.access_key = "Alt+S"
    assert _seen(backend.access_key_controls()) == SAVE_DIALOG_CONTROLS


def test_access_keys_of_a_window_without_such_controls_are_an_empty_list(fake, backend, uia):
    """A search that ran to its end and found nothing is complete: no letter presses anything there."""
    uia.by_handle[0x100] = tree(FakeElement(50032, "画像ビューアー"), FakeElement(50020, "写真.jpg"), FakeElement(50004, "コメント"))
    assert backend.access_key_controls() == []
    uia.search_result = "null"  # no match can also come back as no array at all
    assert backend.access_key_controls() == []
    assert len(uia.searches) == 2


def test_the_search_for_access_keys_sees_the_screen_as_the_backends_thread_does(fake, backend, uia, monkeypatch):
    """Its helper thread starts with the process's DPI awareness: where a compatibility setting
    holds the process below per-monitor, it borrows the backend's for the boxes it reads."""
    uia.by_handle[0x100] = tree(FakeElement(50032, "App"), FakeElement(50000, "保存", access_key="Alt+S"))
    seen: list[str] = []
    search = uia.find_all
    monkeypatch.setattr(uia, "find_all", lambda *args: seen.append(fake.awareness()) or search(*args))
    assert [control.name for control in backend.access_key_controls()] == ["保存"]
    assert seen == ["per_monitor_v2"] and fake.timeline == []  # a per-monitor aware process: nothing to borrow
    fake.dpi, fake.dpi_frozen = "unaware", True
    corrected = _backend(fake)  # this thread is made per-monitor aware; a new one is not
    assert [control.name for control in corrected.access_key_controls()] == ["保存"]
    assert seen[1:] == ["per_monitor_v2"]
    assert fake.awareness() == "per_monitor_v2"


def test_access_keys_and_names_are_trimmed_and_cut(fake, backend, uia, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="hayate.desktop.win_uia")
    uia.by_handle[0x100] = tree(
        FakeElement(50032, "App"),
        FakeElement(50000, "n" * 300, access_key="  Alt+" + "K" * 50),
        FakeElement(50000, None, access_key=None, box=(5, 5, 5, 40)),  # no name, no key, no size
        FakeElement(50011, "Item", access_key=7),
    )
    assert _seen(backend.access_key_controls()) == [
        ("n" * 200, "Button", ("Alt+" + "K" * 50)[:32], Rect(10, 20, 100, 30)),
        ("", "Button", "", None),
        ("Item", "MenuItem", "", Rect(10, 20, 100, 30)),
    ]
    uia.by_handle[0x100] = tree(FakeElement(50032, "長いページ"), *(FakeElement(50000, f"ボタン {i}") for i in range(300)))
    assert len(backend.access_key_controls()) == 300
    monkeypatch.setattr(win_uia, "ACCESS_KEY_LIMIT", 300)
    assert [control.name for control in backend.access_key_controls()][-1] == "ボタン 299"
    assert "not known" not in caplog.text
    monkeypatch.setattr(win_uia, "ACCESS_KEY_LIMIT", 299)  # more than are read: all or none, so not known
    assert backend.access_key_controls() is None
    assert "process 4000 has more than 299 such controls; not known" in caplog.text


def test_access_keys_need_a_window(fake, backend, uia):
    uia.by_handle[0x100] = save_dialog()
    fake.foreground = 0  # e.g. while the lock screen is up, or between two windows
    assert backend.access_key_controls() is None and uia.searches == []


# -------------------------------------------------------------------------- lifecycle
def test_close_releases_keys_and_resources_and_can_be_repeated(fake, backend, grabber, uia):
    backend.capture(Rect(0, 0, 2, 2))
    grabbed = backend._mss
    uia.at_point[(1, 1)] = FakeElement(50000, "OK")
    assert backend.element_at(1, 1) is not None
    backend.key_down("ctrl")
    backend.key_down("?")
    backend.close()
    assert not fake.injected_down and grabbed.closed
    assert backend.element_at(1, 1) is None
    assert backend.access_key_controls() is None  # nothing is asked any more: not known
    events = len(fake.timeline)
    backend.close()
    assert len(fake.timeline) == events


def test_close_survives_a_grabber_that_cannot_be_closed_and_blocked_input(fake, backend, grabber):
    backend.capture(Rect(0, 0, 2, 2))
    backend._mss.close = lambda: (_ for _ in ()).throw(RuntimeError("wrong thread"))
    backend.key_down("shift")
    fake.input_limit = 0
    backend.close()
    assert backend._mss is None
    fake.injected_down.clear()  # the release was blocked; nothing more the backend can do
