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

from support.desk import Rig, Target, note, shot

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform != "win32", reason="the Windows IME"),
    pytest.mark.skipif(os.environ.get("HAYATE_DESKTOP_TESTS") != "1", reason="moves the real pointer; set HAYATE_DESKTOP_TESTS=1"),
]

VK_RETURN, VK_ESCAPE, VK_K, VK_A, VK_S, VK_U = 0x0D, 0x1B, 0x4B, 0x41, 0x53, 0x55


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


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hwndActive", wintypes.HWND),
                ("hwndFocus", wintypes.HWND), ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND), ("rcCaret", wintypes.RECT)]


WM_IME_CONTROL, IMC_GETOPENSTATUS, IMC_SETOPENSTATUS = 0x0283, 0x0005, 0x0006


def _ime_window() -> int:
    """The IME window of whatever has the keyboard focus in the foreground."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    imm32 = ctypes.WinDLL("imm32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    imm32.ImmGetDefaultIMEWnd.argtypes = [wintypes.HWND]
    imm32.ImmGetDefaultIMEWnd.restype = wintypes.HWND
    info = _GUITHREADINFO()
    info.cbSize = ctypes.sizeof(info)
    focus = info.hwndFocus if user32.GetGUIThreadInfo(0, ctypes.byref(info)) else None
    return imm32.ImmGetDefaultIMEWnd(focus or user32.GetForegroundWindow()) or 0


def _ime_control(ime: int, command: int, value: int = 0) -> int | None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t,
                                           wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    answer = ctypes.c_size_t(0)
    delivered = user32.SendMessageTimeoutW(ime, WM_IME_CONTROL, command, value, 0x0002, 500, ctypes.byref(answer))
    return answer.value if delivered else None


def click_like_a_mouse(x: int, y: int) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SetCursorPos(x, y)
    time.sleep(0.08)
    for flags in (0x0002, 0x0004):
        event = _INPUT(type=0, mi=_MOUSEINPUT(dwFlags=flags))
        assert user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT)) == 1
        time.sleep(0.04)


@pytest.fixture(scope="module")
def ime_problem(tmp_path_factory):
    """Why the Japanese IME cannot be used here, or None when keys really get composed.

    A machine without the input method still reports the Japanese layout as loaded and
    "open", so the only proof is to press keys and see whether a composition starts.
    """
    probe = Target(tmp_path_factory.mktemp("ime-probe"), ime=True)
    try:
        try:
            state = probe.wait(lambda s: s["ime"] is not None and s["ime"]["open"], what="the IME to switch on", timeout=12)  # the window asks again for 10 s
        except AssertionError:
            state = probe.state()
        note(f"ime: the practice window reports {state['ime']}")
        if state["ime"] is None or not state["ime"]["open"] or state["ime"]["layout"] != "0411":
            return f"the Japanese IME could not be switched on: {state['ime']}"
        press_like_a_keyboard(VK_K, VK_A)
        try:
            state = probe.wait(_settled, what="the keys to arrive", timeout=5)
        except AssertionError:
            state = probe.state()
        note(f"ime: a keyboard's k,a -> composing {state['composing']!r}, field {state['name']!r}")
        if state["composing"] != "か":
            return f"keys are not composed here (k,a gave field {state['name']!r}): no Japanese input method is installed"
        return None
    finally:
        probe.close()


def _settled(state: dict) -> bool:
    """Both keys have arrived: "k" alone shows as ｋ in the composition until "a" turns it into か."""
    composing = state["composing"]
    return state["name"] != "" or (composing != "" and composing[-1] not in "kｋ")


@pytest.fixture
def target(tmp_path, ime_problem):
    if ime_problem is not None:
        if os.environ.get("HAYATE_IME_REQUIRED") == "1":
            pytest.fail(ime_problem)
        pytest.skip(ime_problem)
    t = Target(tmp_path, ime=True)
    try:
        t.wait(lambda s: s["ime"] is not None and s["ime"]["open"], what="the IME to switch on", timeout=12)  # the window asks again for 10 s
    except AssertionError:
        t.close()
        raise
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
    state = target.wait(_settled, what="the keys to arrive")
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
    started = time.monotonic()
    after = target.state()["ime"]
    while not after["open"] and time.monotonic() - started < 3:  # a busy machine may answer late
        time.sleep(0.1)
        after = target.state()["ime"]
    note(f"ime: after the agent typed, the practice window reports {after} ({time.monotonic() - started:.1f} s after the request ended)")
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


def _brief(state: dict) -> str:
    return f"composing {state['composing']!r}, name {state['name']!r}, mail {state['mail']!r}, focus {state['focus']}, ime {state['ime']}"


def test_facts_about_switching_the_ime_off_and_about_clicks_during_a_composition(target):
    """Recorded for whoever designs the IME handling; only the premises are asserted."""
    window = target.rect("window")
    around = (window[0] - 30, window[1] - 30, window[2] + 60, window[3] + 60)

    press_like_a_keyboard(VK_K, VK_A)
    target.wait(lambda s: s["composing"] == "か", what="the composition")
    time.sleep(1.2)  # the prediction window, if any, has appeared by now
    shot("ime-1-composing", around)

    ime = _ime_window()
    note(f"ime facts: IME window {ime:#x}, open status {_ime_control(ime, IMC_GETOPENSTATUS)}")
    note(f"ime facts: switching it off answered {_ime_control(ime, IMC_SETOPENSTATUS, 0)}")
    time.sleep(0.15)
    shot("ime-2-just-switched-off")
    time.sleep(0.4)
    note(f"ime facts: after switching off during a composition -> {_brief(target.state())}, status {_ime_control(ime, IMC_GETOPENSTATUS)}")

    press_like_a_keyboard(VK_K, VK_A)
    time.sleep(0.5)
    note(f"ime facts: k,a while switched off -> {_brief(target.state())}")

    note(f"ime facts: switching it on again answered {_ime_control(ime, IMC_SETOPENSTATUS, 1)}")
    time.sleep(0.15)
    shot("ime-3-just-switched-on")
    time.sleep(0.4)
    press_like_a_keyboard(VK_S, VK_U)
    time.sleep(0.5)
    note(f"ime facts: s,u after switching on again -> {_brief(target.state())}")
    press_like_a_keyboard(VK_ESCAPE)
    time.sleep(0.4)
    note(f"ime facts: Esc during the composition -> {_brief(target.state())}")

    # what a click does to a composition: in the same field, and in the field right below it
    press_like_a_keyboard(VK_K, VK_A)
    time.sleep(1.2)
    before = target.state()
    click_like_a_mouse(*target.center("name", 0.9))
    time.sleep(0.5)
    note(f"ime facts: click in the same field during a composition: {_brief(before)} -> {_brief(target.state())}")

    press_like_a_keyboard(VK_K, VK_A)
    time.sleep(1.2)
    before = target.state()
    click_like_a_mouse(*target.center("mail"))
    time.sleep(0.5)
    shot("ime-4-after-click-on-the-field-below", around)
    note(f"ime facts: click on the field below during a composition: {_brief(before)} -> {_brief(target.state())}")
    click_like_a_mouse(*target.center("memo"))
    time.sleep(0.5)
    note(f"ime facts: then a click on the memo field -> {_brief(target.state())}")
