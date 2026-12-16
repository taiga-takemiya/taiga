"""Typing while the Japanese IME is switched on (Windows).

A Japanese user's window usually has the IME on. Keys sent to such a window start a
composition ("ka" becomes か and waits for conversion) unless the sender takes care, which
is the classic way for an automation tool to produce garbage. The practice window switches
its own IME on, a plain keyboard press proves that the IME really composes, and then the
agent's typing has to arrive exactly as written and leave the IME on for the user.

Needs the Japanese input method to be installed; with ``HAYATE_IME_REQUIRED=1`` a missing or
inactive IME is a failure instead of a skip.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes

import pytest

from support.desk import Rig, Target, note

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform != "win32", reason="the Windows IME"),
    pytest.mark.skipif(os.environ.get("HAYATE_DESKTOP_TESTS") != "1", reason="moves the real pointer; set HAYATE_DESKTOP_TESTS=1"),
]

VK_RETURN, VK_K, VK_A = 0x0D, 0x4B, 0x41


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _MOUSEINPUT(ctypes.Structure):  # only here to give the union its real size
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _UNION)]


def press_like_a_keyboard(*keys: int) -> None:
    """Plain key presses with scan codes, the way a physical keyboard reports them."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
    for vk in keys:
        scan = user32.MapVirtualKeyW(vk, 0)
        for flags in (0, 0x0002):
            event = _INPUT(type=1, ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))
            assert user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT)) == 1
            time.sleep(0.03)


@pytest.fixture
def target(tmp_path):
    t = Target(tmp_path, ime=True)
    try:
        state = t.wait(lambda s: s["ime"] is not None and s["ime"]["open"], what="the IME to switch on", timeout=6)
    except AssertionError:
        state = t.state()
    ready = state["ime"] is not None and state["ime"]["open"] and state["ime"]["layout"] == "0411"
    note(f"ime: the practice window reports {state['ime']}")
    if not ready:
        t.close()
        message = f"the Japanese IME could not be switched on: {state['ime']}"
        if os.environ.get("HAYATE_IME_REQUIRED") == "1":
            pytest.fail(message)
        pytest.skip(message)
    yield t
    t.close()


@pytest.fixture
def rig(tmp_path, target):
    r = Rig(tmp_path, target)
    yield r
    r.close()


def test_the_ime_really_composes_what_a_keyboard_sends(target):
    """The premise of the other checks: here "k", "a" does not arrive as "ka"."""
    assert target.state()["focus"] == "name"
    press_like_a_keyboard(VK_K, VK_A)
    state = target.wait(lambda s: s["composing"] != "" or s["name"] != "", what="the keys to arrive")
    note(f"ime: a keyboard's k,a -> composing {state['composing']!r}, field {state['name']!r}")
    assert state["composing"] == "か" and state["name"] == ""
    press_like_a_keyboard(VK_RETURN)
    state = target.wait(lambda s: s["name"] != "", what="the composition to be committed")
    assert state["name"] == "か" and state["composing"] == ""


def test_the_agent_types_exactly_what_it_was_told_while_the_ime_is_on(rig, target):
    text = "yamada taro 山田 太郎 ABC 123 kana"
    done = rig.run(
        lambda: [rig.click("name"), {"action": "type", "text": text}],
        lambda: [rig.click("mail"), {"action": "type", "text": "taro@example.com"}],
        lambda: [rig.click("memo"), {"action": "type", "text": "ashita 10ji ni denwa\n資料を送る"}],
    )
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: s["memo"] != "" and s["mail"] != "")
    assert state["name"] == text
    assert state["mail"] == "taro@example.com"
    assert state["memo"] == "ashita 10ji ni denwa\n資料を送る"
    assert state["composing"] == ""
    time.sleep(0.5)
    after = target.state()["ime"]
    note(f"ime: after the agent typed, the practice window reports {after}")
    assert after["open"], "the IME was left switched off for the user"


def test_shortcuts_work_and_an_unfinished_composition_is_not_mixed_in(rig, target):
    press_like_a_keyboard(VK_K, VK_A)  # the user was in the middle of typing か
    target.wait(lambda s: s["composing"] == "か", what="the user's composition")
    done = rig.run(
        lambda: [rig.click("mail"), {"action": "type", "text": "abc"}],
        lambda: [{"action": "key", "text": "ctrl+a"}, {"action": "type", "text": "sato@example.com"}],
        lambda: [rig.click("name"), {"action": "key", "text": "ctrl+a"}, {"action": "type", "text": "佐藤 花子"}, rig.click("add")],
    )
    assert done.outcome == "done", rig.outs
    state = target.wait(lambda s: s["items"] != [])
    note(f"ime: with a composition open -> mail {state['mail']!r}, name {state['name']!r}, items {state['items']}")
    assert state["mail"] == "sato@example.com"
    assert state["name"] == "佐藤 花子" and state["items"] == ["佐藤 花子"]
