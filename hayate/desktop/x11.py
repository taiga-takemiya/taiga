"""X11 desktop backend: XTEST input, RANDR monitors, EWMH windows, mss capture.

It lets the whole stack run for real under Xvfb during development and serves Linux users
on X11.

Coordinates are root-window pixels. Qt's xcb platform places the app's own windows in the
same space, so the two agree without conversion; the primary monitor is therefore not moved
to (0, 0) when it sits to the right of or below another one.

Keys and characters the keyboard layout cannot produce are sent through key codes the layout
leaves without symbols: such a code is bound to the wanted keysym (the xdotool technique),
stays bound while it is likely to be needed again, and is emptied in ``close()``. The codes
in use are recorded on the root window so that a later run can give back what a killed one
left behind.

The clipboard is served by a small child process, see ``_ClipboardProcess``.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import logging
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any, Callable

import mss
from mss.exception import ScreenShotError
from PIL import Image

from .base import BackendError, DesktopBackend, ElementInfo, Monitor, MouseButton, Rect, UserInput, WindowInfo

try:
    from Xlib import XK, X, Xatom
    from Xlib import display as xdisplay
    from Xlib import error as xerror
    from Xlib.ext import res as xres
    from Xlib.protocol import event as xevent
    from Xlib.protocol import request as xrequest
except ImportError as exc:  # say what is missing instead of failing with a bare import error
    raise BackendError("The X11 backend needs the python-xlib package, which is not installed.") from exc

log = logging.getLogger(__name__)

_SPARE_LIMIT = 16  # key codes borrowed at most
# A borrowed key code rests this long after its last key before it is rebound, when the application
# cannot confirm that it has read the key; it must outlast the application falling behind (an
# xterm stopped for 1 s got wrong characters after 0.25 s).
_SETTLE = 1.0
_PING_TIMEOUT = 2.0  # s an application gets to confirm that it has read the keys; under load the slowest answer took 0.46 s
_RESTORE_TIMEOUT = 1.0  # s close() waits for the last keys to be read; the application gives it 3 s in all
_NOT_RESPONDING = "The application is not responding, so typing was stopped."
_IME_TIMEOUT = 0.5  # s an input method's command-line tool gets to answer
_FOCUS_TIMEOUT = 1.0  # s a window manager gets to activate a window (0.5 s was missed on a busy CI machine)
_REGRAB_TIMEOUT = 3.0  # s a window manager gets at most to take in keyboard map changes
_CLICK_TIMEOUT = 0.3  # s a window manager gets to pass a click on to the application
_SELECTION_TIMEOUT = 0.5  # s a clipboard owner gets to answer
_HELPER_TIMEOUT = 10.0  # s the clipboard child gets for one command
_HAND_OVER_TIMEOUT = 1.0  # s a clipboard manager gets to take the text over from the leaving helper
_REPLACED_KEEP = 16  # private or owned texts the backend replaced whose privacy it remembers (as on Windows)
_CLOSE_TIMEOUT = 2.0  # s close() waits for a call that is still running on another thread
_WHOLE_PROPERTY = 0x1FFFFFFF  # GetProperty length (in 4-byte units) that always covers the value
_ALL_DESKTOPS = 0xFFFFFFFF  # _NET_WM_DESKTOP of a window shown on every desktop
_OPAQUE = 0xFFFFFFFF  # _NET_WM_WINDOW_OPACITY of a window that hides what is behind it
_ARGB_DEPTH = 32  # a window of this depth has an alpha channel that a compositor blends
_FRAME_DEPTH = 4  # levels between a client window and the root looked through for its frame
_XSETTINGS_KEEP = 10.0  # s the double-click settings are kept before they are read again
# The double click where no settings manager tells (Xvfb, a bare window manager): GTK and Qt
# then use 400 ms and 5 px each way, which a 10 x 10 px box covers; 0.5 s is Windows' time.
_DOUBLE_CLICK_FALLBACK = (0.5, 10, 10)
_JOURNAL = "_HAYATE_SPARE_KEYCODES"
_NO_SYMBOLS = (X.NoSymbol, X.NoSymbol)
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{1,31}:")  # a scheme of 2 to 32 characters, as the safety policy reads one
_FRAME = struct.Struct(">cI")  # clipboard child protocol: one-byte kind, payload length
_IMPORT_ROOT = str(Path(__file__).resolve().parents[__name__.count(".")])

_BUTTONS: dict[str, int] = {"left": 1, "middle": 2, "right": 3}

_KEYSYMS: dict[str, int] = {
    "enter": XK.XK_Return, "esc": XK.XK_Escape, "tab": XK.XK_Tab, "space": XK.XK_space,
    "backspace": XK.XK_BackSpace, "delete": XK.XK_Delete, "insert": XK.XK_Insert,
    "home": XK.XK_Home, "end": XK.XK_End, "pageup": XK.XK_Prior, "pagedown": XK.XK_Next,
    "up": XK.XK_Up, "down": XK.XK_Down, "left": XK.XK_Left, "right": XK.XK_Right,
    "ctrl": XK.XK_Control_L, "shift": XK.XK_Shift_L, "alt": XK.XK_Alt_L, "win": XK.XK_Super_L,
    "printscreen": XK.XK_Print, "capslock": XK.XK_Caps_Lock, "numlock": XK.XK_Num_Lock,
    "scrolllock": XK.XK_Scroll_Lock, "pause": XK.XK_Pause, "menu": XK.XK_Menu,
    # XF86Audio{RaiseVolume,LowerVolume,Mute,Next,Prev,Play}
    "volumeup": 0x1008FF13, "volumedown": 0x1008FF11, "volumemute": 0x1008FF12,
    "medianext": 0x1008FF17, "mediaprev": 0x1008FF16, "mediaplaypause": 0x1008FF14,
    # Zenkaku_Hankaku, Henkan_Mode, Muhenkan, Hiragana_Katakana
    "hankaku_zenkaku": 0xFF2A, "henkan": 0xFF23, "muhenkan": 0xFF22, "kana": 0xFF27,
    **{f"f{number}": XK.XK_F1 + number - 1 for number in range(1, 25)},
}

_TEXT_KEYS: dict[str, int] = {"\n": XK.XK_Return, "\r": XK.XK_Return, "\t": XK.XK_Tab}

# The standard _NET_WM_WINDOW_TYPE values. A window lists several, the preferred first, and
# counts as the first standard one (Qt puts a KDE type before it for frameless windows).
_WINDOW_TYPES = tuple(f"_NET_WM_WINDOW_TYPE_{kind}" for kind in (
    "DESKTOP", "DOCK", "TOOLBAR", "MENU", "UTILITY", "SPLASH", "DIALOG",
    "DROPDOWN_MENU", "POPUP_MENU", "TOOLTIP", "NOTIFICATION", "COMBO", "DND", "NORMAL",
))
_APP_WINDOW_TYPES = ("_NET_WM_WINDOW_TYPE_NORMAL", "_NET_WM_WINDOW_TYPE_DIALOG")
_SHELL_WINDOW_TYPES = ("_NET_WM_WINDOW_TYPE_DOCK", "_NET_WM_WINDOW_TYPE_DESKTOP")
# The clipboard target KeePassXC and other password managers add to a secret, with the value
# "secret", so that clipboard managers do not record it (KDE's convention).
_SECRET_HINT = "x-kde-passwordManagerHint"


def _char_keysym(char: str) -> int:
    """Keysym that produces a character, or 0 for one that is not text."""
    code = ord(char)
    if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF:
        return code  # Latin-1 keysyms equal their code points
    if code < 0xA0 or 0xD800 <= code <= 0xDFFF:
        return 0  # control characters and lone surrogates
    return 0x01000000 | code  # the Unicode keysym range


def _key_keysym(key: str) -> int:
    keysym = _KEYSYMS.get(key)
    if keysym is None and len(key) == 1:
        keysym = _char_keysym(key)
    if not keysym:
        raise BackendError(f"Unknown key '{key}'.")
    return keysym


def _text_keysyms(text: str) -> list[int]:
    keysyms = []
    for char in text.replace("\r\n", "\n"):
        keysym = _TEXT_KEYS.get(char) or _char_keysym(char)
        if keysym:
            keysyms.append(keysym)
    return keysyms


def _int16(value: int) -> int:
    """Clamp a coordinate to what the wire format carries; the server clamps to the screen anyway."""
    return max(-0x8000, min(0x7FFF, int(value)))


def _open_display(name: str | None) -> Any:
    try:
        display = xdisplay.Display(name or None)
    except (xerror.DisplayError, xerror.XauthError, xerror.XNoAuthError, xerror.ConnectionClosedError, OSError) as exc:
        raise BackendError("Could not connect to the X display.") from exc
    # python-xlib 0.33 lets RANDR and DAMAGE overwrite the BadRequest/BadValue entries of an
    # error table that all displays share. Decoding such an error then fails inside the reply
    # reader, after which every round trip on the connection spins forever. Use a clean table.
    display.display.error_classes = dict(xerror.xerror_class)
    return display


def _close_quietly(display: Any) -> None:
    if display is not None:
        with contextlib.suppress(xerror.ConnectionClosedError, OSError):
            display.close()


def _wedged(display: Any) -> bool:
    """True if an exception escaped python-xlib mid-exchange (Ctrl+C on the calling thread).

    The connection then believes someone is still reading and every further round trip
    spins forever, so it must not be used again.
    """
    return bool(display.display.recv_active or display.display.send_active)


def _read_property(window: Any, atom: int) -> Any:
    """The whole property in one request; None if the property or the window does not exist.

    python-xlib's ``get_full_property`` reads in two requests. A client that shortens the
    property in between (window titles do) turns the second one into an X error.
    """
    try:
        return window.get_property(atom, X.AnyPropertyType, 0, _WHOLE_PROPERTY)
    except xerror.XError:
        return None


def _cardinals(window: Any, atom: int) -> list[int]:
    reply = _read_property(window, atom)
    return list(reply.value) if reply is not None and reply.format == 32 else []


def _text(reply: Any) -> str:
    if reply is None or reply.format != 8:
        return ""
    data = bytes(reply.value)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _window_manager_present(display: Any) -> bool:
    """True if a live EWMH window manager runs (its check window must point back at itself)."""
    check = display.get_atom("_NET_SUPPORTING_WM_CHECK")
    handle = _cardinals(display.screen().root, check)[:1]
    return bool(handle) and _cardinals(display.create_resource_object("window", handle[0]), check)[:1] == handle


def _unquote(target: str) -> str:
    """A target of ``open_target`` without the blanks and quotes around it, as the safety policy
    reads it: a pair of double or single quotes around it is removed, as often as there is one.
    Quotes inside stay."""
    text = target.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _keycodes_for(display: Any, keysym: int) -> list[int]:
    setup = display.display.info
    rows = display.get_keyboard_mapping(setup.min_keycode, setup.max_keycode - setup.min_keycode + 1)
    return [code for code, row in enumerate(rows, setup.min_keycode) if keysym in row]


def _xsettings(data: bytes) -> dict[str, int | str]:
    """The integer and string settings of an ``_XSETTINGS_SETTINGS`` property (XSETTINGS 0.5).

    Colours are skipped. A property that ends early or has a setting of an unknown type keeps
    what comes before: nothing after such a setting can be found.
    """
    settings: dict[str, int | str] = {}
    if len(data) < 12:
        return settings
    order = "<" if data[0] == 0 else ">"  # LSBFirst is 0
    (count,) = struct.unpack_from(order + "I", data, 8)
    offset = 12
    try:
        for _ in range(min(count, 4096)):
            kind, length = struct.unpack_from(order + "BxH", data, offset)
            name = data[offset + 4 : offset + 4 + length].decode("utf-8", "replace")
            offset += 4 + length + -length % 4 + 4  # name, padding, serial of the last change
            if kind == 0:
                (settings[name],) = struct.unpack_from(order + "i", data, offset)
                offset += 4
            elif kind == 1:
                (size,) = struct.unpack_from(order + "I", data, offset)
                if offset + 4 + size > len(data):
                    break
                settings[name] = data[offset + 4 : offset + 4 + size].decode("utf-8", "replace")
                offset += 4 + size + -size % 4
            elif kind == 2:
                offset += 8
            else:
                break
    except struct.error:
        pass  # the property ends early
    return settings


# --------------------------------------------------------------------------- keyboard
@dataclass
class _Spare:
    """A key code without symbols on the layout that we may bind to any keysym."""

    keycode: int
    keysym: int = 0  # 0 while unbound
    last_used: float = 0.0  # time.monotonic() of the last key event sent with this binding
    reader: int = 0  # the window those keys went to, if it answers _NET_WM_PING; else 0
    pinned: bool = False  # held down by key_down, so it must keep its symbol


@dataclass
class _HeldKey:
    keycode: int
    shifted: bool  # Shift was pressed for this key and goes up with it
    spare: _Spare | None


class _Keyboard:
    """Key and text injection on the worker thread's connection.

    Keys the layout can produce are pressed as they are; everything else borrows a key code.
    Applications translate key codes with their own copy of the keyboard map, which they
    re-read when they get round to the change notice. A borrowed code is therefore only given
    a new symbol once the application that got the keys sent with the old one has read them;
    rebinding earlier would change what those keys mean.
    """

    def __init__(self, display: Any, sync: Callable[[], None]) -> None:
        self._d = display
        self._root = display.screen().root
        self._sync = sync
        setup = display.display.info
        self._first: int = setup.min_keycode
        self._count: int = setup.max_keycode - setup.min_keycode + 1
        self._stale = True  # the cached map must be re-read before use
        self._rows: list[tuple[int, ...]] = []
        # keysym -> (key code, needs Shift) for layout group 1, group 2 and "whatever the group"
        self._tables: tuple[dict[int, tuple[int, bool]], ...] = ({}, {}, {})
        self._shift_code = 0
        self._lock_code = 0
        self._spares: list[_Spare] | None = None  # claimed on first need
        self._bound: dict[int, _Spare] = {}
        self._owner: Any = None  # window that tells other instances this one is alive
        self._changes = 0  # keyboard map changes the window manager may still be working on
        self._held: dict[str, _HeldKey] = {}
        self._released_last = 0  # key code of the last key that went up
        self._protocols = display.get_atom("WM_PROTOCOLS")
        self._net_wm_ping = display.get_atom("_NET_WM_PING")
        self._ping_serial = int(time.time() * 1000) & 0x3FFFFFFF
        self._pings: dict[int, tuple[int, float]] = {}  # serial -> (window, time sent) of pings not answered yet
        self._answered: dict[int, float] = {}  # window -> when the last ping it answered was sent
        self._deaf: set[int] = set()  # windows that take _NET_WM_PING but have not answered one since we met them

    # ------------------------------------------------------------------ keys
    def press(self, key: str) -> None:
        if key in self._held:
            return  # X ignores a second press of a key that is down as well
        keysym = _key_keysym(key)
        self._refresh()
        spare = None
        found = self._tables[self._group()].get(keysym)
        if found is None:
            if "shift" in self._held and len(key.upper()) == 1:
                keysym = _char_keysym(key.upper())  # a borrowed key code has no Shift level: give it the capital
            reader = self._reader()
            spare = self._bind([keysym], reader)[keysym]
            spare.reader = reader
            found = (spare.keycode, False)
        self._let_window_manager_catch_up()  # a shortcut it has for the key must be grabbed on the new key code
        keycode, shifted = found
        shifted = shifted and "shift" not in self._held
        if shifted and not self._borrowing_shift():
            self._fake(X.KeyPress, self._shift_code)
        self._tap_down(keycode)
        self._held[key] = _HeldKey(keycode, shifted, spare)
        if spare is not None:
            spare.pinned = True
        try:
            self._sync()
        except BackendError:
            with contextlib.suppress(BackendError):
                self.release(key)  # never leave a key down behind an error
            raise

    def release(self, key: str) -> None:
        held = self._held.pop(key, None)
        if held is None:
            # Not pressed through this backend. Releasing a key the layout has is still worth
            # it: it frees one an interrupted run left down and is a no-op otherwise.
            self._refresh()
            found = self._tables[self._group()].get(_key_keysym(key))
            if found is None:
                return
            keycode = found[0]
        else:
            keycode = held.keycode
        if not (keycode == self._shift_code and self._borrowing_shift()):
            self._fake(X.KeyRelease, keycode)
            self._released_last = keycode
        if held is not None:
            if held.spare is not None:
                held.spare.pinned = False
                held.spare.last_used = time.monotonic()
            if held.shifted and not self._borrowing_shift() and "shift" not in self._held:
                self._fake(X.KeyRelease, self._shift_code)
        self._sync()

    def type(self, text: str) -> None:
        keysyms = _text_keysyms(text)
        if not keysyms:
            return
        self._refresh()
        mask = self._root.query_pointer().mask
        group = min(mask >> 13 & 3, 2)
        if not mask & X.LockMask:
            self._type(keysyms, group)
        else:
            # Caps Lock capitalises what is typed, also on borrowed key codes: switch it off meanwhile.
            self._tap_lock()
            if self._root.query_pointer().mask & X.LockMask:
                raise BackendError("Caps Lock is on and could not be switched off for typing.")
            try:
                self._type(keysyms, group)
            finally:
                self._tap_lock()
        self._let_window_manager_catch_up()

    def restore(self, display: Any) -> None:
        """Release held keys and empty the borrowed key codes, through ``display``."""
        for held in self._held.values():
            display.xtest_fake_input(X.KeyRelease, held.keycode)
            if held.shifted:
                display.xtest_fake_input(X.KeyRelease, self._shift_code)
            if held.spare is not None:
                held.spare.pinned, held.spare.last_used = False, time.monotonic()
        self._held.clear()
        if self._spares is not None:
            self._let_readers_finish(display)
            rows = display.get_keyboard_mapping(self._first, self._count)
            for spare in self._spares:
                if spare.keysym and tuple(rows[spare.keycode - self._first][:2]) == (spare.keysym, spare.keysym):
                    display.change_keyboard_mapping(spare.keycode, [_NO_SYMBOLS])
            root, journal = display.screen().root, display.get_atom(_JOURNAL)
            mine = self._owner.id if self._owner is not None else 0
            entries = _cardinals(root, journal)
            kept = [v for owner, code in zip(entries[0::2], entries[1::2]) if owner != mine for v in (owner, code)]
            if kept:
                root.change_property(journal, Xatom.CARDINAL, 32, kept)
            else:
                root.delete_property(journal)
            self._spares = None
            self._bound.clear()
        display.sync()

    def _let_readers_finish(self, display: Any) -> None:
        """Before the borrowed key codes are emptied: wait, briefly, until their last keys have been read."""
        assert self._spares is not None
        deadline = time.monotonic() + _RESTORE_TIMEOUT
        bound = [spare for spare in self._spares if spare.keysym]
        for reader in {spare.reader for spare in bound}:
            last_used = max(spare.last_used for spare in bound if spare.reader == reader)
            # Another connection is only used when this one cannot be: then there is nobody to ask.
            if display is self._d and self._has_read(reader, last_used, deadline - time.monotonic()):
                continue
            rest = min(last_used + _SETTLE, deadline) - time.monotonic()
            if rest > 0:
                time.sleep(rest)

    # --------------------------------------------------------------- typing
    def _type(self, keysyms: list[int], group: int) -> None:
        if self._spares is None and any(keysym not in self._tables[group] for keysym in keysyms):
            self._spares = self._claim()  # before looking at the layout: claiming can empty key codes
        layout = self._tables[group]
        reader = self._reader() if any(keysym not in layout for keysym in keysyms) else 0
        capacity = sum(not spare.pinned for spare in self._spares or ())
        position = 0
        while position < len(keysyms):
            # Take as many keys as the borrowed key codes can serve without being rebound.
            wanted: list[int] = []
            end = position
            while end < len(keysyms):
                keysym = keysyms[end]
                if keysym not in layout and keysym not in wanted:
                    if len(wanted) == capacity:
                        break
                    wanted.append(keysym)
                end += 1
            if end == position:
                raise BackendError("The keyboard has no free key codes for characters that are not on its layout.")
            spares = self._bind(wanted, reader) if wanted else {}
            shift_down = "shift" in self._held or self._borrowing_shift()
            for keysym in keysyms[position:end]:
                spare = spares.get(keysym)
                keycode, shifted = (spare.keycode, False) if spare is not None else layout[keysym]
                shifted = shifted and not shift_down
                if shifted:
                    self._fake(X.KeyPress, self._shift_code)
                self._tap_down(keycode)
                self._fake(X.KeyRelease, keycode)
                if shifted:
                    self._fake(X.KeyRelease, self._shift_code)
                self._released_last = keycode
            self._sync()
            now = time.monotonic()
            for spare in spares.values():
                spare.last_used, spare.reader = now, reader
            position = end

    def _tap_lock(self) -> None:
        if self._lock_code:
            self._fake(X.KeyPress, self._lock_code)
            self._fake(X.KeyRelease, self._lock_code)
            self._sync()

    def _tap_down(self, keycode: int) -> None:
        # A press that follows the release of the same key at the same instant looks like
        # auto-repeat to toolkits, so have the server keep the two a millisecond apart.
        self._fake(X.KeyPress, keycode, 1 if keycode == self._released_last else 0)

    def _fake(self, kind: int, keycode: int, delay: int = 0) -> None:
        self._d.xtest_fake_input(kind, keycode, delay)

    def _group(self) -> int:
        """Index into ``_tables`` for the layout group that is active now."""
        return min(self._root.query_pointer().mask >> 13 & 3, 2)

    def _borrowing_shift(self) -> bool:
        return any(held.shifted for held in self._held.values())

    # ------------------------------------------------------------ the layout
    def _refresh(self) -> None:
        """Bring the cached keyboard map up to date if the server announced a change."""
        self._drain()
        if not self._stale:
            return
        self._stale = False
        self._rows = [tuple(row) for row in self._d.get_keyboard_mapping(self._first, self._count)]
        modifiers = self._d.get_modifier_mapping()
        self._shift_code = next((code for code in modifiers[X.ShiftMapIndex] if code), 0)
        self._lock_code = next((code for code in modifiers[X.LockMapIndex] if code), 0)
        if self._spares is not None:
            self._check_spares()
        borrowed = {spare.keycode for spare in self._spares or ()}
        self._tables = tuple(self._table(group, borrowed) for group in range(3))

    def _table(self, group: int, borrowed: set[int]) -> dict[int, tuple[int, bool]]:
        table: dict[int, tuple[int, bool]] = {}
        for shifted in (False, True):  # prefer a key that needs no Shift
            if shifted and not self._shift_code:
                break
            for keycode, row in enumerate(self._rows, self._first):
                if keycode in borrowed:
                    continue
                first = row[0:2]
                second = row[2:4] if any(row[2:4]) else first
                if group == 2 and first != second:
                    continue  # differs between groups and we cannot see groups 3 and 4
                levels = second if group == 1 else first
                keysym = levels[shifted] if shifted < len(levels) else 0
                if keysym and keysym not in table:
                    table[keysym] = (keycode, shifted)
        return table

    def _check_spares(self) -> None:
        """Forget borrowed key codes that somebody else has reset or taken over."""
        assert self._spares is not None
        for spare in list(self._spares):
            row = self._rows[spare.keycode - self._first]
            if spare.keysym and row[:2] == (spare.keysym, spare.keysym):
                continue
            if self._bound.get(spare.keysym) is spare:
                del self._bound[spare.keysym]
            spare.keysym = 0
            if any(row):
                self._spares.remove(spare)

    def _drain(self) -> None:
        while self._d.pending_events():
            self._seen(self._d.next_event())

    def _seen(self, event: Any) -> None:
        if event.type == X.MappingNotify and event.request != X.MappingPointer:
            self._stale = True

    def _await(self, wanted: Callable[[Any], bool], deadline: float) -> bool:
        while True:
            while self._d.pending_events():
                event = self._d.next_event()
                if wanted(event):
                    return True
                self._seen(event)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            select.select([self._d.fileno()], [], [], remaining)

    # --------------------------------------------------- borrowed key codes
    def _bind(self, keysyms: list[int], reader: int) -> dict[int, _Spare]:
        """Make borrowed key codes produce ``keysyms`` for keys about to go to ``reader``; return them by keysym."""
        if self._spares is None:
            self._spares = self._claim()
        missing = [keysym for keysym in keysyms if keysym not in self._bound]
        if missing:
            idle = sorted(
                (spare for spare in self._spares if not spare.pinned and spare.keysym not in keysyms),
                key=lambda spare: spare.last_used,
            )[: len(missing)]
            if len(idle) < len(missing):
                raise BackendError("The keyboard has no free key codes for keys that are not on its layout.")
            reused = [spare for spare in idle if spare.keysym]
            if reused:
                self._let_clients_catch_up(reused, reader)
            for spare, keysym in zip(idle, missing):
                if self._bound.get(spare.keysym) is spare:
                    del self._bound[spare.keysym]
                self._d.change_keyboard_mapping(spare.keycode, [(keysym, keysym)])
                self._changes += 1
                spare.keysym = keysym
                self._bound[keysym] = spare
            try:
                self._sync()
            except BackendError:
                self._stale = True  # find out what the server really holds
                raise
        return {keysym: self._bound[keysym] for keysym in keysyms}

    def _claim(self) -> list[_Spare]:
        """Choose the key codes to borrow and give back those a dead instance left bound."""
        d, root = self._d, self._root
        journal = d.get_atom(_JOURNAL)
        recorded = _read_property(root, journal)
        entries = list(recorded.value) if recorded is not None and recorded.format == 32 else []
        pairs = list(zip(entries[0::2], entries[1::2]))  # (owner window, key code)
        alive = {owner: self._is_instance(owner) for owner in {owner for owner, _ in pairs}}
        taken = {code for owner, code in pairs if alive[owner]}
        last = self._first + self._count - 1
        abandoned = [
            code for owner, code in pairs
            if not alive[owner] and code not in taken and self._first <= code <= last
            and _looks_borrowed(self._rows[code - self._first])
        ]
        for code in abandoned:
            d.change_keyboard_mapping(code, [_NO_SYMBOLS])
        self._changes += len(abandoned)
        if abandoned:
            self._sync()
            self._stale = True
            self._refresh()
        free = [code for code, row in enumerate(self._rows, self._first) if not any(row) and code not in taken]
        # The lowest free key code is the one xdotool borrows; leave it alone when we can.
        chosen = free[1:][-_SPARE_LIMIT:] or free
        kept = [value for owner, code in pairs if alive[owner] for value in (owner, code)]
        mine: list[int] = []
        if chosen:
            # It also receives the window manager's answers, see _let_window_manager_catch_up.
            self._owner = root.create_window(-1, -1, 1, 1, 0, X.CopyFromParent, event_mask=X.PropertyChangeMask)
            self._owner.change_property(journal, Xatom.CARDINAL, 32, chosen)  # marks the window as ours
            mine = [value for code in chosen for value in (self._owner.id, code)]
        if recorded is not None and (recorded.format != 32 or len(kept) != len(entries)):
            # Entries of dead instances (or something that is not ours at all) go away.
            if kept or mine:
                root.change_property(journal, Xatom.CARDINAL, 32, kept + mine)
            else:
                root.delete_property(journal)
        elif mine:
            # Appending cannot lose what another instance records at the same moment.
            root.change_property(journal, Xatom.CARDINAL, 32, mine, X.PropModeAppend)
        self._sync()
        return [_Spare(code) for code in reversed(chosen)]

    def _is_instance(self, owner: int) -> bool:
        """True if ``owner`` is the marker window of a backend that is still connected."""
        return _read_property(self._d.create_resource_object("window", owner), self._d.get_atom(_JOURNAL)) is not None

    def _let_clients_catch_up(self, spares: list[_Spare], typing_into: int) -> None:
        """Wait until the applications that got keys through ``spares`` have read them.

        An application that cannot be asked gets ``_SETTLE`` after its last key instead. The
        one being typed into that has answered before but does not now is hung or far behind:
        typing stops with an error rather than change what the keys in its queue mean, and the
        caller regains control. Another application that stops answering does not hold up
        typing elsewhere: it gets the rest, like one that cannot be asked.
        """
        for reader in {spare.reader for spare in spares}:
            last_used = max(spare.last_used for spare in spares if spare.reader == reader)
            if self._has_read(reader, last_used, _PING_TIMEOUT):
                continue
            if reader and reader == typing_into and reader in self._answered:
                raise BackendError(_NOT_RESPONDING)
            rest = last_used + _SETTLE - time.monotonic()
            if rest > 0:
                time.sleep(rest)

    def _let_window_manager_catch_up(self) -> None:
        """Wait until the window manager has taken in the keyboard map changes made so far.

        Window managers read the keyboard anew and grab their shortcuts again for every
        change (openbox is busy for some 15 ms each time). Until then a click that they look
        at first or a request to activate a window waits in their queue, and keys sent in the
        meantime overtake it. They handle events in order, so the answer to a question asked
        now tells that the changes are behind them.
        """
        changes, self._changes = self._changes, 0
        if not changes or self._owner is None:
            return
        d, root = self._d, self._root
        question, answer = d.get_atom("_NET_REQUEST_FRAME_EXTENTS"), d.get_atom("_NET_FRAME_EXTENTS")
        if question not in _cardinals(root, d.get_atom("_NET_SUPPORTED")) or not _window_manager_present(d):
            return
        message = xevent.ClientMessage(window=self._owner, client_type=question, data=(32, [0] * 5))
        root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        d.sync()
        self._await(
            lambda event: event.type == X.PropertyNotify and event.window == self._owner and event.atom == answer,
            time.monotonic() + min(_REGRAB_TIMEOUT, 0.1 + 0.05 * changes),
        )

    def _has_read(self, reader: int, since: float, patience: float) -> bool:
        """Whether the application of ``reader`` has read the keys sent to it up to ``since``.

        Toolkits answer ``_NET_WM_PING`` in the order they handle events, so an answer to a
        ping sent after the keys proves that they have been translated; if no such answer has
        come in yet, ``reader`` is pinged and gets up to ``patience`` seconds. One that has not
        answered since we met it gets no longer than the rest that stands in for an answer
        takes anyway, so asking costs nothing and it is trusted once it answers.
        """
        if not reader:
            return False
        if self._answered.get(reader, -1.0) >= since:
            return True
        if reader in self._deaf:
            patience = min(patience, since + _SETTLE - time.monotonic())
        return patience > 0 and self._ask(reader, since, patience)

    def _ask(self, reader: int, since: float, patience: float) -> bool:
        """Ping ``reader``; True once it has answered a ping sent after ``since``, or if it is gone."""
        d, root = self._d, self._root
        window = d.create_resource_object("window", reader)
        sent = time.monotonic()
        self._ping_serial = self._ping_serial % 0x7FFFFFFF + 1
        self._pings = {serial: ping for serial, ping in self._pings.items() if ping[1] > sent - 60.0}
        self._pings[self._ping_serial] = (reader, sent)
        data = [self._net_wm_ping, self._ping_serial, reader, 0, 0]
        message = xevent.ClientMessage(window=window, client_type=self._protocols, data=(32, data))
        refused = xerror.CatchError()
        # The answer goes to the root window, addressed to SubstructureNotify listeners by
        # EWMH clients and to StructureNotify listeners by Qt.
        root.change_attributes(event_mask=X.SubstructureNotifyMask | X.StructureNotifyMask)
        try:
            window.send_event(message, onerror=refused)
            d.sync()
            if refused.get_error() is not None:
                return True  # the window is gone: nothing is left that could read its keys wrongly
            return self._await(
                lambda event: self._pong(event) and self._answered.get(reader, -1.0) >= since,
                time.monotonic() + patience,
            )
        finally:
            root.change_attributes(event_mask=X.NoEventMask)

    def _pong(self, event: Any) -> bool:
        """Note ``event`` if it answers one of our pings; True if it does."""
        if event.type != X.ClientMessage or event.client_type != self._protocols:
            return False
        kind, serial, window = event.data[1][:3]
        ping = self._pings.pop(serial, None) if kind == self._net_wm_ping else None
        if ping is None or ping[0] != window:
            return False
        self._answered[window] = max(self._answered.get(window, -1.0), ping[1])
        self._deaf.discard(window)
        return True

    def _reader(self) -> int:
        """The window keys sent now go to, if it takes ``_NET_WM_PING`` (the focused client's top-level window); else 0.

        A window met for the first time is pinged at once, before it has any of our keys to
        read: whether it answers at all is best learnt while it is not stuck. One that does
        answer and later does not has stopped; one that never does is merely deaf.
        """
        focus = self._d.get_input_focus().focus
        if isinstance(focus, int):
            return 0  # no focus window (None or PointerRoot)
        window = focus
        for _ in range(8):  # the focus may sit on a child of the top-level window
            if self._net_wm_ping in _cardinals(window, self._protocols):
                met = window.id in self._answered or window.id in self._deaf
                if not met and not self._has_read(window.id, time.monotonic(), _PING_TIMEOUT):
                    self._deaf.add(window.id)
                return window.id
            try:
                parent = window.query_tree().parent
            except xerror.XError:
                return 0
            if isinstance(parent, int) or parent == self._root:
                return 0
            window = parent
        return 0


def _looks_borrowed(row: tuple[int, ...]) -> bool:
    """True for a key code that still holds what a backend bound: one keysym on every level it set."""
    return len(row) > 1 and bool(row[0]) and row[1] == row[0] and all(keysym in (0, row[0]) for keysym in row[2:])


# -------------------------------------------------------------------------- clipboard
class _ClipboardProcess:
    """Parent side of the child process that owns and reads the CLIPBOARD selection.

    A selection owner has to answer whenever another client asks for the text. A thread of
    this process cannot promise that: PySide6 keeps the interpreter lock while one of the
    app's own widgets waits for a paste, so the owner thread could not run and the paste
    would hang for seconds and come back empty. A separate process is not affected, and it
    cannot outlive us because it exits when its command pipe closes.
    """

    def __init__(self, display_name: str) -> None:
        if getattr(sys, "frozen", False) or not sys.executable:
            # In a frozen build sys.executable is the application itself; starting it would open a second instance.
            raise BackendError("The clipboard is not available in this build.")
        code = f"import sys; sys.path.insert(0, sys.argv[1]); from {__name__} import _serve_clipboard; _serve_clipboard()"
        try:
            self._process = subprocess.Popen(
                [sys.executable, "-P", "-c", code, _IMPORT_ROOT],  # -P: do not import from the working directory
                env={**os.environ, "DISPLAY": display_name},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, start_new_session=True,
            )
        except OSError as exc:
            raise BackendError("The clipboard helper could not be started.") from exc
        assert self._process.stdin is not None and self._process.stdout is not None
        self._commands = self._process.stdin.fileno()
        self._replies = self._process.stdout.fileno()
        os.set_blocking(self._commands, False)
        try:
            self._request(None)  # the child reports once it is connected to the display
        except BackendError:
            self.close()
            raise

    @property
    def running(self) -> bool:
        return self._process.poll() is None

    def get_text(self) -> str | None:
        kind, body = self._request(b"G")
        return body.decode("utf-8", "replace") if kind == b"T" else None

    def set_text(self, text: str) -> None:
        self._request(b"S", text.encode("utf-8", "replace"))

    def examine(self) -> tuple[bool, int, bool]:
        """See ``_Clipboard.examine``."""
        kind, body = self._request(b"P")
        if kind == b"O":
            return False, 0, True
        return (True, 0, False) if kind == b"Y" else (False, struct.unpack(">I", body)[0], False)

    def close(self) -> None:
        for pipe in (self._process.stdin, self._process.stdout):
            with contextlib.suppress(OSError):
                pipe.close()  # type: ignore[union-attr]
        try:
            # It leaves by itself when the command pipe closes, after a clipboard manager took its text.
            self._process.wait(timeout=_HAND_OVER_TIMEOUT + 1.0)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()

    def _request(self, kind: bytes | None, payload: bytes = b"") -> tuple[bytes, bytes]:
        """Send one command (None: just wait for the child's greeting) and return its reply."""
        deadline = time.monotonic() + _HELPER_TIMEOUT
        try:
            if kind is not None:
                self._send(_FRAME.pack(kind, len(payload)) + payload, deadline)
            answer, size = _FRAME.unpack(self._receive(_FRAME.size, deadline))
            body = self._receive(size, deadline)
        except TimeoutError as exc:
            self.close()
            raise BackendError("The clipboard helper did not respond.") from exc
        except OSError as exc:
            self.close()
            raise BackendError("The clipboard helper stopped unexpectedly.") from exc
        if answer == b"E":
            raise BackendError(body.decode("utf-8", "replace"))
        return answer, body

    def _send(self, data: bytes, deadline: float) -> None:
        view = memoryview(data)
        while view:
            if not select.select([], [self._commands], [], max(deadline - time.monotonic(), 0))[1]:
                raise TimeoutError
            with contextlib.suppress(BlockingIOError):
                view = view[os.write(self._commands, view):]

    def _receive(self, size: int, deadline: float) -> bytes:
        chunks = []
        while size:
            if not select.select([self._replies], [], [], max(deadline - time.monotonic(), 0))[0]:
                raise TimeoutError
            chunk = os.read(self._replies, min(size, 1 << 20))
            if not chunk:
                raise BrokenPipeError
            chunks.append(chunk)
            size -= len(chunk)
        return b"".join(chunks)


@dataclass
class _Transfer:
    """A text too long for one request, handed to a requestor piece by piece (ICCCM INCR)."""

    window: Any
    kind: int
    data: bytes
    touched: float


class _Clipboard:
    """CLIPBOARD owner and reader; runs inside the clipboard child process."""

    def __init__(self, display_name: str | None) -> None:
        self._d = _open_display(display_name)
        self._d.set_error_handler(lambda *_: None)  # requestors vanish at will; nothing to be done
        self._window = self._d.screen().root.create_window(
            -1, -1, 1, 1, 0, X.CopyFromParent, event_mask=X.PropertyChangeMask
        )
        atom = self._d.get_atom
        self._selection = atom("CLIPBOARD")
        self._targets = atom("TARGETS")
        self._timestamp = atom("TIMESTAMP")
        self._incr = atom("INCR")
        self._utf8 = atom("UTF8_STRING")
        self._multiple = atom("MULTIPLE")
        self._secret_hint = atom(_SECRET_HINT)
        self._any_text = atom("TEXT")  # the owner chooses the encoding
        self._text_kinds = (self._utf8, atom("text/plain;charset=utf-8"), self._any_text, Xatom.STRING)
        self._scratch = atom("_HAYATE_CLIPBOARD")  # property on our window that receives the text we ask for
        self._manager = atom("CLIPBOARD_MANAGER")
        self._save_targets = atom("SAVE_TARGETS")
        self._to_save = atom("_HAYATE_SAVE_TARGETS")  # property on our window: what a clipboard manager is to keep
        self._clock = atom("_HAYATE_CLOCK")  # property on our window that we touch to learn the server time
        self._piece = self._d.display.info.max_request_length * 4 - 100  # most bytes one request carries
        self._text: bytes | None = None  # UTF-8; None while somebody else owns the selection
        self._owned_since = X.CurrentTime
        self._outgoing: dict[tuple[int, int], _Transfer] = {}

    def fileno(self) -> int:
        return self._d.fileno()

    def idle_timeout(self) -> float | None:
        return 5.0 if self._outgoing else None

    def pump(self) -> None:
        """Answer everything other clients have asked for so far.

        The caller then waits on the socket, so the look for events that finds none must be
        the last exchange with the server: an event read after it would lie unnoticed in
        python-xlib's queue until something else arrives.
        """
        self._drop_stalled()
        while self._d.pending_events():
            while self._d.pending_events():
                self._handle(self._d.next_event())
            self._d.sync()  # sends the answers; may bring in more requests

    def set_text(self, data: bytes) -> None:
        now = self._server_time()
        self._window.set_selection_owner(self._selection, now)
        if self._d.get_selection_owner(self._selection) != self._window:
            raise BackendError("Could not take ownership of the clipboard.")
        self._text, self._owned_since = data, now

    def get_text(self) -> bytes | None:
        owner = self._d.get_selection_owner(self._selection)
        if owner == X.NONE:
            return None
        if owner == self._window:
            return self._text
        deadline = time.monotonic() + _SELECTION_TIMEOUT
        for kind, encoding in ((self._utf8, "utf-8"), (Xatom.STRING, "latin-1")):
            try:
                data = self._convert(kind, deadline)
            except TimeoutError:
                return None
            if data is not None and data[0] == 8:
                text = bytes(data[1])
                return text if encoding == "utf-8" else text.decode(encoding).encode("utf-8")
        return None

    def examine(self) -> tuple[bool, int, bool]:
        """Whether the text must not be handed on, the window that owns it (0: nobody or we do),
        and whether we do.

        The text must not be handed on when its owner marks it as a secret, and when the owner
        does not answer in time: then it cannot show that the text is none. Our own text carries
        the mark for another reason (``_deliver``) and is not judged here: the backend knows
        how private it is.
        """
        owner = self._d.get_selection_owner(self._selection)
        if owner == X.NONE or owner == self._window:
            return False, 0, owner == self._window
        deadline = time.monotonic() + _SELECTION_TIMEOUT
        try:
            offered = self._convert(self._targets, deadline)
            if offered is None or offered[0] != 32 or self._secret_hint not in offered[1]:
                return False, owner.id, False
            hint = self._convert(self._secret_hint, deadline)
        except TimeoutError:
            return True, owner.id, False
        # An owner that offers the mark and then withholds it is taken at its first word.
        return hint is None or hint[0] != 8 or bytes(hint[1]).strip() == b"secret", owner.id, False

    def hand_over(self) -> None:
        """Give the text we still own to a clipboard manager, as the helper leaves.

        Otherwise the text would go with the helper when Hayate quits, also the user's text that
        it put back after a paste, which the program they copied it from would have kept. This
        is freedesktop's ClipboardManager convention, which Qt and GTK programs follow on exit:
        the owner of CLIPBOARD_MANAGER is asked to convert it to SAVE_TARGETS (the targets to keep
        listed in our property), fetches the text from us, owns the clipboard from then on and
        replies. The managers that descend from GNOME's settings daemon (MATE's, Cinnamon's,
        Xfce's) fetch everything with one MULTIPLE request (``_deliver_several``); Klipper takes
        no part and keeps its own history instead. Without a manager, or without a reply within
        ``_HAND_OVER_TIMEOUT``, the text goes, as with any program that quits. Never raises: the
        helper is leaving anyway.
        """
        try:
            if self._text is None or self._d.get_selection_owner(self._selection) != self._window:
                return
            if self._d.get_selection_owner(self._manager) == X.NONE:
                return
            stamp = self._server_time()
            kept = [self._utf8, self._text_kinds[1], Xatom.STRING, self._secret_hint]  # the mark goes along
            self._window.change_property(self._to_save, Xatom.ATOM, 32, kept)
            self._window.convert_selection(self._manager, self._save_targets, self._to_save, stamp)
            self._d.sync()
            self._await(  # its requests for the text are answered meanwhile
                lambda event: event.type == X.SelectionNotify and event.selection == self._manager,
                time.monotonic() + _HAND_OVER_TIMEOUT,
            )
        except Exception:  # X errors, a server that went away: nothing is left to do
            pass

    # ---------------------------------------------------------------- events
    def _handle(self, event: Any) -> None:
        if event.type == X.SelectionRequest:
            self._answer(event)
        elif event.type == X.SelectionClear:
            if event.atom == self._selection and event.time >= self._owned_since:
                self._text = None
        elif event.type == X.PropertyNotify and event.state == X.PropertyDelete:
            self._continue_transfer(event.window.id, event.atom)

    def _await(self, wanted: Callable[[Any], bool], deadline: float) -> Any:
        """The first event matching ``wanted``; everything else is handled as usual meanwhile."""
        while True:
            handled = False
            while self._d.pending_events():
                event = self._d.next_event()
                if wanted(event):
                    return event
                self._handle(event)
                handled = True
            if handled:
                self._d.sync()
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            select.select([self._d.fileno()], [], [], remaining)

    def _server_time(self) -> int:
        """A current server time stamp; selections must not be claimed or asked for without one."""
        self._window.change_property(self._clock, Xatom.STRING, 8, b"", X.PropModeAppend)
        self._d.sync()
        notice = self._await(
            lambda event: event.type == X.PropertyNotify and event.window == self._window and event.atom == self._clock,
            time.monotonic() + 2.0,
        )
        if notice is None:
            raise BackendError("The X server did not report its time.")
        return notice.time

    # --------------------------------------------------------------- serving
    def _answer(self, request: Any) -> None:
        where = request.property or request.target  # obsolete clients leave the property unset
        done = request.selection == self._selection and self._text is not None and self._deliver(
            request.requestor, request.target, where
        )
        request.requestor.send_event(
            xevent.SelectionNotify(
                time=request.time, requestor=request.requestor, selection=request.selection,
                target=request.target, property=where if done else X.NONE,
            )
        )

    def _deliver(self, requestor: Any, kind: int, where: int) -> bool:
        """Put the text, converted to ``kind``, into the requestor's property ``where``.

        Every text of ours carries the mark of a secret (``_SECRET_HINT``): clipboard managers
        such as Klipper and CopyQ then keep it out of their history, as Windows keeps the
        assistant's text out of clipboard history. That is the assistant's text and the user's
        text put back after a paste, which a manager recorded when the user copied it.
        """
        assert self._text is not None
        if kind == self._targets:
            offered = [self._targets, self._timestamp, self._multiple, self._secret_hint, *self._text_kinds]
            requestor.change_property(where, Xatom.ATOM, 32, offered)
        elif kind == self._timestamp:
            requestor.change_property(where, Xatom.INTEGER, 32, [self._owned_since])
        elif kind == self._secret_hint:  # typed like the mark KeePassXC's Qt puts there
            requestor.change_property(where, self._secret_hint, 8, b"secret")
        elif kind == self._multiple:
            return self._deliver_several(requestor, where)
        elif kind in self._text_kinds:
            data = self._text
            if kind == Xatom.STRING:
                data = data.decode("utf-8", "replace").encode("latin-1", "replace")
            elif kind == self._any_text:
                kind = self._utf8
            if len(data) <= self._piece:
                requestor.change_property(where, kind, 8, data)
            else:
                # Announce the size; the requestor then deletes the property once per piece it is ready for.
                requestor.change_attributes(event_mask=X.PropertyChangeMask)
                requestor.change_property(where, self._incr, 32, [len(data)])
                self._outgoing[(requestor.id, where)] = _Transfer(requestor, kind, data, time.monotonic())
        else:
            return False
        return True

    def _deliver_several(self, requestor: Any, where: int) -> bool:
        """ICCCM MULTIPLE: ``where`` holds pairs of a target and a property to put it into; a pair
        whose target cannot be delivered gets None as its property. Clipboard managers ask for
        everything at once this way when they take over the text (``hand_over``)."""
        pairs = requestor.get_property(where, X.AnyPropertyType, 0, _WHOLE_PROPERTY)
        if pairs is None or pairs.format != 32 or len(pairs.value) % 2:
            return False
        values = [int(value) for value in pairs.value]
        for index in range(0, len(values), 2):
            target, into = values[index], values[index + 1]
            if target == self._multiple or into == X.NONE or not self._deliver(requestor, target, into):
                values[index + 1] = X.NONE
        requestor.change_property(where, pairs.property_type, 32, values)
        return True

    def _continue_transfer(self, window: int, where: int) -> None:
        transfer = self._outgoing.get((window, where))
        if transfer is None:
            return
        piece, transfer.data = transfer.data[: self._piece], transfer.data[self._piece:]
        transfer.window.change_property(where, transfer.kind, 8, piece)
        transfer.touched = time.monotonic()
        if not piece:  # the empty piece ends the transfer
            self._finish_transfer(window, where)

    def _finish_transfer(self, window: int, where: int) -> None:
        transfer = self._outgoing.pop((window, where))
        if not any(other == window for other, _ in self._outgoing):
            transfer.window.change_attributes(event_mask=X.NoEventMask)

    def _drop_stalled(self) -> None:
        """Give up on requestors that stopped fetching their pieces."""
        limit = time.monotonic() - 10.0
        stalled = [key for key, transfer in self._outgoing.items() if transfer.touched < limit]
        for window, where in stalled:
            self._finish_transfer(window, where)
        if stalled:
            self._d.sync()

    # --------------------------------------------------------------- reading
    def _convert(self, kind: int, deadline: float) -> tuple[int, Any] | None:
        """Ask the owner for the selection as ``kind``.

        Returns the format and value of what it hands over (a transfer in pieces joined into
        one value), None if it declines; raises ``TimeoutError`` if it does not answer in time.
        """
        stamp = self._server_time()
        self._window.delete_property(self._scratch)
        self._window.convert_selection(self._selection, kind, self._scratch, stamp)
        self._d.sync()
        notice = self._await(
            lambda event: event.type == X.SelectionNotify
            and event.selection == self._selection
            and event.target == kind
            and event.time == stamp,
            deadline,
        )
        if notice is None:
            raise TimeoutError
        reply = self._take() if notice.property != X.NONE else None
        if reply is None or reply.property_type != self._incr:
            return (reply.format, reply.value) if reply is not None else None
        pieces: list[bytes] = []
        while True:  # taking (deleting) the property asked the owner for the next piece
            arrived = self._await(
                lambda event: event.type == X.PropertyNotify
                and event.window == self._window
                and event.atom == self._scratch
                and event.state == X.PropertyNewValue,
                time.monotonic() + _SELECTION_TIMEOUT,
            )
            if arrived is None:
                raise TimeoutError
            reply = self._take()
            if reply is None or reply.format != 8:
                return None
            if not reply.value:
                return 8, b"".join(pieces)
            pieces.append(bytes(reply.value))

    def _take(self) -> Any:
        return self._window.get_property(self._scratch, X.AnyPropertyType, 0, _WHOLE_PROPERTY, delete=True)


def _serve_clipboard() -> None:
    """Body of the clipboard child process: framed commands on stdin, framed replies on stdout."""

    def read(size: int) -> bytes | None:
        data = b""
        while len(data) < size:
            chunk = os.read(0, size - len(data))
            if not chunk:
                return None  # the parent is gone
            data += chunk
        return data

    def reply(kind: bytes, body: bytes = b"") -> None:
        view = memoryview(_FRAME.pack(kind, len(body)) + body)
        while view:
            view = view[os.write(1, view):]

    try:
        clipboard = _Clipboard(None)
    except BackendError as exc:
        reply(b"E", str(exc).encode())
        return
    reply(b"K")
    while True:
        clipboard.pump()
        if 0 not in select.select([clipboard.fileno(), 0], [], [], clipboard.idle_timeout())[0]:
            continue
        header = read(_FRAME.size)
        body = read(_FRAME.unpack(header)[1]) if header is not None else None
        if header is None or body is None:  # the backend closed, or its process is gone
            clipboard.hand_over()
            return
        try:
            if header[:1] == b"S":
                clipboard.set_text(body)
                reply(b"K")
            elif header[:1] == b"P":
                private, owner, ours = clipboard.examine()
                if ours:
                    reply(b"O")
                elif private:
                    reply(b"Y")
                else:
                    reply(b"N", struct.pack(">I", owner))
            else:
                text = clipboard.get_text()
                if text is None:
                    reply(b"N")
                else:
                    reply(b"T", text)
        except BackendError as exc:
            reply(b"E", str(exc).encode())


class _SelectionWatch:
    """Counts the changes of the CLIPBOARD selection that XFixes reports, on a connection of its own.

    XFixes sends an event whenever a program takes the selection, also when it already had
    it (GTK and Qt applications and the clipboard child take it anew on every copy), and when
    the owner's window or connection goes away. Nothing else is selected on this connection,
    so the events wait in its queue until ``count`` takes them in: no thread is needed.
    """

    def __init__(self, display_name: str) -> None:
        from Xlib.ext import xfixes  # loaded by python-xlib only for a server that has XFIXES

        self._display = _open_display(display_name)
        try:
            if not self._display.has_extension("XFIXES"):
                raise BackendError("The X server lacks the XFIXES extension.")
            self._display.xfixes_query_version()  # announces the version this client speaks, as required first
            self._clipboard = self._display.get_atom("CLIPBOARD")
            changes = (
                xfixes.XFixesSetSelectionOwnerNotifyMask
                | xfixes.XFixesSelectionWindowDestroyNotifyMask
                | xfixes.XFixesSelectionClientCloseNotifyMask
            )
            self._display.xfixes_select_selection_input(self._display.screen().root, self._clipboard, changes)
            self._display.sync()
        except BaseException:
            _close_quietly(self._display)
            raise
        self._count = 1

    def count(self) -> int:
        """The number of changes so far, starting from 1."""
        self._display.sync()  # every event the server sent before answering this is in the queue now
        while self._display.pending_events():
            if getattr(self._display.next_event(), "selection", None) == self._clipboard:
                self._count += 1
        return self._count

    def close(self) -> None:
        _close_quietly(self._display)


# ---------------------------------------------------------------------- input methods
class _InputMethods:
    """Switches the input method off while keys are sent, and back on afterwards (Fcitx 5, IBus).

    XTEST keys pass through the input method like the user's own: switched on with a Japanese
    engine it turns ASCII into kana, and a conversion the user left open takes in what is
    typed. Each input method's own command-line tool switches it. Every step gives up after
    ``_IME_TIMEOUT``, and a tool that did not answer in time is not asked again.
    """

    def __init__(self, display_name: str) -> None:
        self._env = {**os.environ, "DISPLAY": display_name}
        self._fcitx_off = False  # Fcitx was active and has been deactivated
        self._ibus_engine = ""  # the IBus engine that a keyboard layout engine replaced
        self._layout_engine: str | None = None  # IBus engine that leaves keys alone, once looked up
        self._hung: set[str] = set()

    def switch_off(self) -> None:
        # 2: Fcitx 5 is active, 1: it runs but is inactive. 0 ("closed") is not taken as proof
        # that it runs: it has nothing to switch off then, and IBus may be the one in use.
        state = self._run("fcitx5-remote")
        if state in ("1", "2"):
            if state == "2" and self._run("fcitx5-remote", "-c") is not None:
                self._fcitx_off = True
            return
        engine = self._run("ibus", "engine")
        if engine and not engine.startswith("xkb:"):
            layout = self._ibus_layout_engine()
            if layout and self._run("ibus", "engine", layout) is not None:
                self._ibus_engine = self._ibus_engine or engine

    def restore(self) -> None:
        fcitx, self._fcitx_off = self._fcitx_off, False
        engine, self._ibus_engine = self._ibus_engine, ""
        if fcitx:
            self._run("fcitx5-remote", "-o")
        if engine:
            self._run("ibus", "engine", engine)

    def _ibus_layout_engine(self) -> str:
        """The first keyboard layout engine (``xkb:...``) the user set up for IBus; "" if none."""
        if self._layout_engine is None:
            # Printed as "SCHEMA: org.freedesktop.ibus.general" and then indented "  key: value" lines.
            config = self._run("ibus", "read-config") or ""
            preload = next((line.strip() for line in config.splitlines() if line.strip().startswith("preload-engines:")), "")
            names = re.findall(r"'([^']*)'", preload)
            self._layout_engine = next((name for name in names if name.startswith("xkb:")), "")
        return self._layout_engine

    def _run(self, *command: str) -> str | None:
        """What the tool printed, or None if it is missing, failed or did not answer in time."""
        program = shutil.which(command[0]) if command[0] not in self._hung else None
        if program is None:
            return None
        try:
            done = subprocess.run(
                [program, *command[1:]], env=self._env, stdin=subprocess.DEVNULL, capture_output=True,
                timeout=_IME_TIMEOUT, check=False,
            )
        except subprocess.TimeoutExpired:
            self._hung.add(command[0])
            return None
        except OSError:
            return None
        return done.stdout.decode("utf-8", "replace").strip() if done.returncode == 0 else None


# ---------------------------------------------------------------------------- backend
def _operation(method: Callable[..., Any]) -> Callable[..., Any]:
    """Run a public method under the backend lock and report X failures as ``BackendError``."""

    @wraps(method)
    def wrapper(self: X11Backend, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            if self._closed:
                raise BackendError("The desktop connection is closed.")
            self._errors.clear()  # whatever an earlier call left unreported is not this call's failure
            try:
                return method(self, *args, **kwargs)
            except xerror.XError as exc:
                raise BackendError(f"The X server rejected the request ({type(exc).__name__}).") from exc
            except (xerror.ConnectionClosedError, OSError) as exc:
                raise BackendError("The connection to the X server was lost.") from exc

    return wrapper


@dataclass(frozen=True)
class _Desk:
    """What the windows of one listing are judged against."""

    managed: bool  # an EWMH window manager runs
    tops: frozenset[int]  # the top-level windows on the screen; one that is transient for another is owned by it
    foreground: frozenset[int]  # the window with the keyboard and the windows that own it
    desktop: tuple[int, ...]  # the current virtual desktop, () if unknown


class X11Backend(DesktopBackend):
    """Desktop primitives for an X11 display (the one in ``DISPLAY`` unless named)."""

    name = "x11"
    supports_capture_exclusion = False  # X11 cannot hide windows from capture; the observer paints them out

    def __init__(self, display_name: str | None = None) -> None:
        # One worker thread uses the backend, but close() may also come from atexit on another one.
        self._lock = threading.RLock()
        self._closed = False
        self._errors: list[Any] = []  # X errors for requests that have no reply, collected until the next sync
        self._display = _open_display(display_name)
        self._display.set_error_handler(lambda error, _request: self._errors.append(error))
        self._display_name: str = self._display.get_display_name()
        self._root = self._display.screen().root
        self._atom_names: dict[int, str] = {}
        self._screenshots: Any = None
        self._clipboard: _ClipboardProcess | None = None
        # How private the texts were that set_clipboard_text replaced (keyed hash -> privacy), and
        # how private the text is that the helper offers now; see set_clipboard_text.
        self._replaced: dict[bytes, tuple[bool, tuple[WindowInfo, ...]]] = {}
        self._digest_key = os.urandom(16)
        self._own_privacy: tuple[bool, tuple[WindowInfo, ...]] = (False, ())
        self._input_methods = _InputMethods(self._display_name)
        self._buttons_down: dict[str, int] = {}  # button name -> physical button we pressed for it
        # The takeover watchdog polls from its own thread, so it gets its own connection.
        self._poll_lock = threading.Lock()
        self._poll_display: Any = None
        self._escape_codes: list[int] | None = None
        self._selection_watch: _SelectionWatch | None = None
        self._selection_watch_failed = False  # no XFIXES, or its connection failed: clipboard changes go uncounted
        self._double_click: tuple[float, int, int] | None = None
        self._double_click_until = 0.0
        try:
            if not self._display.has_extension("XTEST"):
                raise BackendError("The X server lacks the XTEST extension that mouse and keyboard control needs.")
            self._keyboard = _Keyboard(self._display, self._sync)
            self._release_stuck_input()
            pointer = self._root.query_pointer()
            self._last_input = UserInput((pointer.root_x, pointer.root_y))
            self._poll_display = _open_display(self._display_name)
        except BaseException:
            _close_quietly(self._display)
            raise
        atexit.register(self.close)  # borrowed key codes must not stay bound after the process

    # ------------------------------------------------------------------ screen
    @_operation
    def monitors(self) -> list[Monitor]:
        found = self._randr_monitors()
        if not found:
            geometry = self._root.get_geometry()
            found = [(Rect(0, 0, geometry.width, geometry.height), True, "")]
        found.sort(key=lambda monitor: (not monitor[1], monitor[0].left, monitor[0].top))
        monitors: list[Monitor] = []
        for rect, primary, name in found:
            if all(rect != other.rect for other in monitors):  # mirrored outputs show the same pixels
                monitors.append(Monitor(len(monitors), rect, primary and not monitors, 1.0, name))
        if not monitors[0].primary:
            monitors[0] = Monitor(0, monitors[0].rect, True, 1.0, monitors[0].name)
        return monitors

    def _randr_monitors(self) -> list[tuple[Rect, bool, str]]:
        d, root = self._display, self._root
        if not d.has_extension("RANDR"):
            return []
        try:
            if hasattr(root, "xrandr_get_monitors"):  # RANDR 1.5
                return [
                    (Rect(m.x, m.y, m.width_in_pixels, m.height_in_pixels), bool(m.primary), self._atom_name(m.name))
                    for m in root.xrandr_get_monitors().monitors
                    if m.width_in_pixels and m.height_in_pixels
                ]
            resources = root.xrandr_get_screen_resources()
            primary = root.xrandr_get_output_primary().output
            found = []
            for crtc in resources.crtcs:
                info = d.xrandr_get_crtc_info(crtc, resources.config_timestamp)
                if info.mode and info.outputs and info.width and info.height:
                    name = d.xrandr_get_output_info(info.outputs[0], resources.config_timestamp).name
                    found.append((Rect(info.x, info.y, info.width, info.height), primary in info.outputs, name))
            return found
        except xerror.XError:
            return []  # an older RANDR than the request needs; the root window still describes the screen

    def _atom_name(self, atom: int) -> str:
        if atom not in self._atom_names:
            self._atom_names[atom] = self._display.get_atom_name(atom)
        return self._atom_names[atom]

    @_operation
    def capture(self, rect: Rect) -> Image.Image:
        if rect.width <= 0 or rect.height <= 0:
            raise BackendError("The capture area is empty.")
        geometry = self._root.get_geometry()
        visible = rect.intersection(Rect(0, 0, geometry.width, geometry.height))
        if visible is None:
            raise BackendError("The capture area is outside the screen.")
        shot = self._grab(visible)
        if visible == rect:
            return shot
        image = Image.new("RGB", (rect.width, rect.height))  # what lies off-screen stays black
        image.paste(shot, (visible.left - rect.left, visible.top - rect.top))
        return image

    def _grab(self, area: Rect) -> Image.Image:
        region = {"left": area.left, "top": area.top, "width": area.width, "height": area.height}
        for retry in (False, True):
            try:
                if self._screenshots is None:
                    # mss.mss is the constructor before mss 10.2 and deprecated from then on.
                    self._screenshots = (getattr(mss, "MSS", None) or mss.mss)(display=self._display_name)
                shot = self._screenshots.grab(region)
                return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            except ScreenShotError as exc:
                self._close_screenshots()  # its buffers are sized for the screen as it was; start over once
                if retry:
                    raise BackendError("Could not capture the screen.") from exc
        raise AssertionError("unreachable")

    def _close_screenshots(self) -> None:
        if self._screenshots is not None:
            # mss before 10.2 keeps its handles per thread and fails when another thread closes it.
            with contextlib.suppress(Exception):
                self._screenshots.close()
            self._screenshots = None

    @_operation
    def cursor_pos(self) -> tuple[int, int]:
        pointer = self._root.query_pointer()
        return (pointer.root_x, pointer.root_y)

    def poll_user_input(self) -> UserInput:
        if self._closed or not self._poll_lock.acquire(blocking=False):
            return self._last_input
        try:
            d = self._poll_display
            if d is None:
                d = self._poll_display = _open_display(self._display_name)
                self._escape_codes = None
            remapped = False
            while d.pending_events():
                remapped = d.next_event().type == X.MappingNotify or remapped
            if remapped or self._escape_codes is None:
                self._escape_codes = _keycodes_for(d, XK.XK_Escape)
            pointer = d.screen().root.query_pointer()
            keys = d.query_keymap()
            escape = any(keys[code >> 3] >> (code & 7) & 1 for code in self._escape_codes)
            self._last_input = UserInput((pointer.root_x, pointer.root_y), escape)
        except Exception:  # noqa: BLE001 (the watchdog must keep running on the last known value)
            _close_quietly(self._poll_display)
            self._poll_display = None  # reconnect on the next poll
        finally:
            self._poll_lock.release()
        return self._last_input

    # ------------------------------------------------------------------- mouse
    @_operation
    def move(self, x: int, y: int) -> None:
        self._display.xtest_fake_input(X.MotionNotify, x=_int16(x), y=_int16(y), root=self._root)
        self._sync()

    @_operation
    def mouse_down(self, button: MouseButton = "left") -> None:
        physical = self._physical_button(self._logical_button(button))
        # Qt and Chromium do not count a press as a second click when it carries the time stamp
        # of the first, so have the server put a millisecond between a press and what came before.
        self._display.xtest_fake_input(X.ButtonPress, physical, 1)
        self._buttons_down[button] = physical
        self._sync()

    @_operation
    def mouse_up(self, button: MouseButton = "left") -> None:
        logical = self._logical_button(button)
        physical = self._buttons_down.pop(button, 0) or self._physical_button(logical)
        self._display.xtest_fake_input(X.ButtonRelease, physical)
        self._sync()
        # A window manager that looks at clicks first (to focus or raise the window) keeps the
        # pointer frozen until it has decided, and the release waits in a queue. Keys sent now
        # would reach the application before the click, so wait until the release has happened.
        deadline = time.monotonic() + _CLICK_TIMEOUT
        while self._root.query_pointer().mask & (X.Button1Mask << (logical - 1)) and time.monotonic() < deadline:
            time.sleep(0.001)

    @_operation
    def scroll(self, dx: int, dy: int) -> None:
        for notches, forward, backward in ((dy, 5, 4), (dx, 7, 6)):
            if notches:
                physical = self._physical_button(forward if notches > 0 else backward)
                for _ in range(abs(notches)):
                    self._display.xtest_fake_input(X.ButtonPress, physical)
                    self._display.xtest_fake_input(X.ButtonRelease, physical)
        self._sync()

    @staticmethod
    def _logical_button(button: str) -> int:
        try:
            return _BUTTONS[button]
        except KeyError:
            raise BackendError(f"Unknown mouse button '{button}'.") from None

    def _physical_button(self, logical: int) -> int:
        """XTEST presses physical buttons, which the pointer mapping (left-handed mice) may reorder."""
        for physical, mapped in enumerate(self._display.get_pointer_mapping(), start=1):
            if mapped == logical:
                return physical
        raise BackendError(f"Mouse button {logical} is not available on this pointer.")

    @_operation
    def double_click_limits(self) -> tuple[float, int, int]:
        """What the desktop's settings manager publishes through XSETTINGS (GNOME, Xfce, KDE and
        xsettingsd do): ``Net/DoubleClickTime`` in ms, and ``Net/DoubleClickDistance``, the pixels
        the second press may be off in each direction, so a box twice as wide and high. GTK and
        Qt applications follow these. Without a settings manager, or for a value it leaves out,
        ``_DOUBLE_CLICK_FALLBACK``: the toolkits' own defaults (400 ms, 5 px) fit inside it, and
        the base default's 4 x 4 px box would be smaller than what they accept. Read again
        after ``_XSETTINGS_KEEP`` s at most: three round trips, and the values rarely change.
        """
        now = time.monotonic()
        if self._double_click is None or now >= self._double_click_until:
            seconds, width, height = _DOUBLE_CLICK_FALLBACK
            settings = self._xsettings()
            interval, distance = settings.get("Net/DoubleClickTime"), settings.get("Net/DoubleClickDistance")
            if isinstance(interval, int) and interval > 0:
                seconds = interval / 1000
            if isinstance(distance, int) and distance >= 0:
                width = height = 2 * distance
            self._double_click, self._double_click_until = (seconds, width, height), now + _XSETTINGS_KEEP
        return self._double_click

    def _xsettings(self) -> dict[str, int | str]:
        """The settings an XSETTINGS manager publishes for this screen; {} without one."""
        d = self._display
        owner = d.get_selection_owner(d.get_atom(f"_XSETTINGS_S{d.get_default_screen()}"))
        if not owner:  # X.NONE
            return {}
        reply = _read_property(owner, d.get_atom("_XSETTINGS_SETTINGS"))  # None if the manager has just gone
        return _xsettings(bytes(reply.value)) if reply is not None and reply.format == 8 else {}

    # ---------------------------------------------------------------- keyboard
    @_operation
    def key_down(self, key: str) -> None:
        self._keyboard.press(key)

    @_operation
    def key_up(self, key: str) -> None:
        self._keyboard.release(key)

    @_operation
    def type_text(self, text: str) -> None:
        self._keyboard.type(text)

    def prepare_input(self) -> None:
        """Switch an input method that is on (Fcitx 5, IBus) off until ``restore_input``; never raises."""
        try:
            self._input_methods.switch_off()
        except Exception:  # best effort by contract: the keys are sent all the same
            log.debug("Could not switch the input method off", exc_info=True)

    def restore_input(self) -> None:
        try:
            self._input_methods.restore()
        except Exception:  # best effort by contract
            log.debug("Could not switch the input method back on", exc_info=True)

    # --------------------------------------------------------------- clipboard
    @_operation
    def get_clipboard_text(self) -> str | None:
        return self._clipboard_process().get_text()

    @_operation
    def set_clipboard_text(self, text: str) -> None:
        """Put ``text`` on the clipboard, marked so that clipboard managers keep it out of their
        history (``_Clipboard._deliver``).

        A text this backend replaced earlier comes back exactly as private as it was then, as on
        Windows: that is how the executor puts the user's text back after a paste, and a password
        must not stop being one, nor text from a protected program stop being protected.
        """
        helper = self._clipboard_process()
        self._note_replaced(helper)
        helper.set_text(text)
        self._own_privacy = self._replaced.get(self._digest(text), (False, ()))

    def _note_replaced(self, helper: _ClipboardProcess) -> None:
        """Remember how private the text on the clipboard is, which is about to be replaced.

        Kept is a keyed hash of the text, never the text, and only for text that was private or
        had an owner: the assistant's own text needs no entry, so a long run of pastes does not
        push the user's text out. An owner that cannot be looked at any more makes the text count
        as private: a protected program's text must not come back unprotected.
        """
        text = helper.get_text()
        if text is None:
            return
        private, owner, ours = helper.examine()
        if ours:
            privacy = self._own_privacy
        else:
            try:
                windows = tuple(self._owner_windows(owner)) if owner else ()
            except xerror.XError:  # the owner went away meanwhile
                private, windows = True, ()
            privacy = (private, windows)
        digest = self._digest(text)
        self._replaced.pop(digest, None)  # a later copy of the same text decides
        if privacy[0] or privacy[1]:
            self._replaced[digest] = privacy
            while len(self._replaced) > _REPLACED_KEEP:
                del self._replaced[next(iter(self._replaced))]

    def _digest(self, text: str) -> bytes:
        """A hash of clipboard text, keyed per process so that it cannot be looked up in a table of common passwords."""
        return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), key=self._digest_key, digest_size=16).digest()

    def clipboard_is_private(self, is_protected: Callable[[WindowInfo], bool] | None = None) -> bool:
        """Whether the clipboard content must not be handed to the model; never raises.

        Private is text that its owner marks as a secret, as KeePassXC and other password
        managers do on X11 (``x-kde-passwordManagerHint``), and text whose owner belongs to a
        process with a window ``is_protected`` calls protected. The owner is often an invisible
        window of the program that copied, without a process id of its own (Qt's); X-Resource
        tells its process. Content that cannot be examined, because the owner does not answer
        in time or the helper fails, counts as private. The backend's own text does not, although
        it carries the mark; a text it put back is as private as it was when it replaced it
        (``set_clipboard_text``).
        """
        try:
            return self._clipboard_is_private(is_protected)
        except Exception:  # best effort by contract
            log.debug("The clipboard could not be examined; treating it as private", exc_info=True)
            return True

    @_operation
    def _clipboard_is_private(self, is_protected: Callable[[WindowInfo], bool] | None) -> bool:
        marked, owner, ours = self._clipboard_process().examine()
        if ours:  # the helper's text: as private as set_clipboard_text found it
            marked, windows = self._own_privacy
        elif marked or is_protected is None or not owner:
            return marked
        else:
            windows = tuple(self._owner_windows(owner))
        return marked or (is_protected is not None and any(is_protected(info) for info in windows))

    def _owner_windows(self, owner: int) -> list[WindowInfo]:
        """The window that owns the clipboard and the windows of its process, for ``is_protected``."""
        window = self._display.create_resource_object("window", owner)
        pid = self._window_pid(window)
        classes = _text(_read_property(window, Xatom.WM_CLASS)).rstrip("\0")
        named = WindowInfo(owner, "", self._app_name(pid, classes), Rect(0, 0, 0, 0), pid=pid, class_name=classes)
        return [named, *(info for info in self._windows(everything=True) if pid and info.pid == pid)]

    def _clipboard_process(self) -> _ClipboardProcess:
        if self._clipboard is None or not self._clipboard.running:
            self._clipboard = _ClipboardProcess(self._display_name)
        return self._clipboard

    @_operation
    def clipboard_sequence(self) -> int | None:
        """How often the clipboard (the CLIPBOARD selection) has changed since the first call,
        which answers 1: see ``_SelectionWatch``. This backend's own copies count too. A program
        that copies counts even when the text stays the same, as it does on Windows. None
        without XFIXES, and from the moment its connection fails: a new count could not be
        told from the old one."""
        if self._selection_watch is None and not self._selection_watch_failed:
            try:
                self._selection_watch = _SelectionWatch(self._display_name)
            except Exception:  # an old server or python-xlib: the caller cannot tell, as documented
                log.debug("Clipboard changes cannot be counted", exc_info=True)
                self._selection_watch_failed = True
        if self._selection_watch is None:
            return None
        try:
            return self._selection_watch.count()
        except Exception:
            log.debug("The connection that counts clipboard changes failed", exc_info=True)
            self._selection_watch.close()
            self._selection_watch, self._selection_watch_failed = None, True
            return None

    # ----------------------------------------------------------------- windows
    @_operation
    def list_windows(self) -> list[WindowInfo]:
        return self._windows(everything=False)

    @_operation
    def all_windows(self) -> list[WindowInfo]:
        return self._windows(everything=True)

    @_operation
    def foreground_window(self) -> WindowInfo | None:
        managed = _window_manager_present(self._display)
        active = self._active_handle(managed)
        if not active:
            return None
        window = self._display.create_resource_object("window", active)
        if self._window_type(window) in {self._display.get_atom(kind) for kind in _SHELL_WINDOW_TYPES}:
            return None  # a panel or the desktop itself: no application has the keyboard
        return self._window_info(active, self._desk(managed, frozenset()))

    @_operation
    def focus_window(self, handle: int) -> bool:
        window = self._display.create_resource_object("window", handle)
        try:
            attributes = window.get_attributes()
        except xerror.XError:
            return False  # no such window (any more)
        managed = _window_manager_present(self._display)
        gone = xerror.CatchError()
        if attributes.map_state == X.IsUnmapped:
            window.map(onerror=gone)  # also how a client asks to leave the iconic state
        if managed:
            desktop = _cardinals(window, self._display.get_atom("_NET_WM_DESKTOP"))[:1]
            if desktop and desktop[0] != _ALL_DESKTOPS and desktop != self._root_list("_NET_CURRENT_DESKTOP")[:1]:
                self._ask_window_manager(self._root, "_NET_CURRENT_DESKTOP", [desktop[0], X.CurrentTime])
            self._ask_window_manager(window, "_NET_ACTIVE_WINDOW", [2, X.CurrentTime, 0])  # 2: a pager asks
        else:
            window.configure(stack_mode=X.Above, onerror=gone)
            window.set_input_focus(X.RevertToPointerRoot, X.CurrentTime, onerror=gone)
        deadline = time.monotonic() + _FOCUS_TIMEOUT
        while True:
            self._display.sync()
            if self._in_front(handle, managed):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def _in_front(self, handle: int, managed: bool) -> bool:
        """Whether ``handle`` has the keyboard, itself or through a modal dialog of its own.

        A window manager asked to activate a window that has a modal dialog activates the
        dialog instead, which is as far forward as the window can come.
        """
        d = self._display
        active = self._active_handle(managed)
        if active == handle:
            return True
        if not active:
            return False
        state = _cardinals(d.create_resource_object("window", active), d.get_atom("_NET_WM_STATE"))
        return d.get_atom("_NET_WM_STATE_MODAL") in state and handle in self._owners(active)

    def _root_list(self, name: str) -> list[int]:
        return _cardinals(self._root, self._display.get_atom(name))

    def _windows(self, everything: bool) -> list[WindowInfo]:
        """Top-level windows front-most first: the application windows, or with ``everything`` all of them.

        All of them are the window manager's clients of every type, and in front of them the
        windows that bypass it (menus, tooltips, drop-down lists). Those are put front-most
        although the window manager may stack a window above one: what belongs to a protected
        application is then blanked out wherever it may show. Without a window manager the
        windows are the root window's children on the screen, in their stacking order.
        """
        managed = _window_manager_present(self._display)
        children = self._root.query_tree().children if everything or not managed else []  # bottom to top
        shown = self._shown(children)
        if managed:
            clients = self._root_list("_NET_CLIENT_LIST_STACKING") or self._root_list("_NET_CLIENT_LIST")
            popups = [handle for handle, attributes in shown.items() if attributes.override_redirect]
            handles, tops = popups[::-1] + clients[::-1], frozenset(clients)
        else:
            handles = list(shown)[::-1]
            tops = frozenset(handle for handle, attributes in shown.items() if not attributes.override_redirect)
        desk = self._desk(managed, tops)
        windows = (self._window_info(handle, desk, app_windows_only=not everything) for handle in handles)
        return [window for window in windows if window is not None]

    def _shown(self, windows: list[Any]) -> dict[int, Any]:
        """Attributes of those ``windows`` that are on the screen and can show something, by handle, in order."""
        asked = [  # all at once: a desktop has a hundred windows and more, most of them never mapped
            (window.id, xrequest.GetWindowAttributes(display=self._display.display, defer=True, window=window.id))
            for window in windows
        ]
        shown = {}
        for handle, attributes in asked:
            try:
                attributes.reply()
            except xerror.XError:
                continue  # closed meanwhile
            if attributes.map_state == X.IsViewable and attributes.win_class == X.InputOutput:
                shown[handle] = attributes
        return shown

    def _desk(self, managed: bool, tops: frozenset[int]) -> _Desk:
        active = self._active_handle(managed)
        foreground = frozenset([active, *self._owners(active)]) if active else frozenset()
        return _Desk(managed, tops, foreground, tuple(self._root_list("_NET_CURRENT_DESKTOP")[:1]) if managed else ())

    def _owners(self, handle: int) -> list[int]:
        """The windows ``handle`` is transient for, nearest first (a dialog's main window, ...)."""
        owners: list[int] = []
        while len(owners) < 8:
            window = self._display.create_resource_object("window", handle)
            handle = (_cardinals(window, Xatom.WM_TRANSIENT_FOR)[:1] or [0])[0]
            if not handle or handle in owners:
                break
            owners.append(handle)
        return owners

    def _window_type(self, window: Any) -> int:
        """The first standard type the window gives itself (``_NET_WM_WINDOW_TYPE``), 0 if none."""
        known = {self._display.get_atom(kind) for kind in _WINDOW_TYPES}
        return next((kind for kind in _cardinals(window, self._display.get_atom("_NET_WM_WINDOW_TYPE")) if kind in known), 0)

    def _is_app_window(self, window: Any, state: list[int], tops: frozenset[int]) -> bool:
        """Whether a top-level window is one the user switches to, as Alt+Tab on Windows lists them.

        Left out are windows owned by another top-level window (WM_TRANSIENT_FOR names it:
        dialogs, tool windows), windows of a type that is no application window (tool windows,
        splash screens, panels, the desktop) and windows that ask to stay off the taskbar. Qt
        makes a dialog without a parent transient for an invisible group leader, which owns
        nothing on the screen: such a dialog counts, as an unowned dialog does on Windows.
        """
        d = self._display
        if set(_cardinals(window, Xatom.WM_TRANSIENT_FOR)[:1]) & tops:
            return False
        kind = self._window_type(window)
        if kind and kind not in {d.get_atom(app_kind) for app_kind in _APP_WINDOW_TYPES}:
            return False
        return d.get_atom("_NET_WM_STATE_SKIP_TASKBAR") not in state

    def _window_pid(self, window: Any) -> int:
        """The process a window belongs to: its ``_NET_WM_PID``, else its client's as X-Resource knows it; 0 if unknown."""
        d = self._display
        pid = (_cardinals(window, d.get_atom("_NET_WM_PID"))[:1] or [0])[0]
        if pid or not d.has_extension(xres.extname):
            return pid
        try:
            reply = d.res_query_client_ids([{"client": window.id, "mask": xres.LocalClientPIDMask}])
        except xerror.XError:
            return 0
        return next((found.value[0] for found in reply.ids if found.spec.mask & xres.LocalClientPIDMask and found.value), 0)

    def _ask_window_manager(self, window: Any, message: str, values: list[int]) -> None:
        request = xevent.ClientMessage(
            window=window, client_type=self._display.get_atom(message), data=(32, (values + [0] * 5)[:5])
        )
        self._root.send_event(request, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)

    def _active_handle(self, managed: bool) -> int:
        """Handle of the top-level window that receives keyboard input, or 0."""
        if managed:
            return (self._root_list("_NET_ACTIVE_WINDOW")[:1] or [0])[0]
        focus = self._display.get_input_focus().focus
        if focus == X.PointerRoot:  # keys go to whatever is under the pointer
            child = self._root.query_pointer().child
            return 0 if isinstance(child, int) else child.id
        if isinstance(focus, int):
            return 0
        try:
            while True:  # the focus may sit on a child of the top-level window
                parent = focus.query_tree().parent
                if isinstance(parent, int):
                    return 0  # the root window itself
                if parent == self._root:
                    return focus.id
                focus = parent
        except xerror.XError:
            return 0

    def _window_info(self, handle: int, desk: _Desk, app_windows_only: bool = False) -> WindowInfo | None:
        d = self._display
        window = d.create_resource_object("window", handle)
        try:
            attributes = window.get_attributes()
            geometry = window.get_geometry()
            origin = self._root.translate_coords(window, 0, 0)
        except xerror.XError:
            return None  # closed while we were looking
        viewable = attributes.map_state == X.IsViewable
        managed = desk.managed and not attributes.override_redirect
        if attributes.win_class != X.InputOutput or not (viewable or managed):
            return None  # shows nothing; only a window manager's client also counts while it is minimized
        state = _cardinals(window, d.get_atom("_NET_WM_STATE"))
        if app_windows_only and (attributes.override_redirect or not self._is_app_window(window, state, desk.tops)):
            return None
        home = _cardinals(window, d.get_atom("_NET_WM_DESKTOP"))[:1]
        elsewhere = bool(home and desk.desktop) and home[0] != _ALL_DESKTOPS and tuple(home) != desk.desktop
        left, right, top, bottom = (_cardinals(window, d.get_atom("_NET_FRAME_EXTENTS")) + [0] * 4)[:4]
        pid = self._window_pid(window)
        title = _text(_read_property(window, d.get_atom("_NET_WM_NAME"))) or _text(_read_property(window, Xatom.WM_NAME))
        classes = _text(_read_property(window, Xatom.WM_CLASS)).rstrip("\0")  # instance and class, "\0" between
        # A compositor lets what is behind show through a window that asks for less than full
        # opacity, or that has an alpha channel (many draw shadows or rounded corners in one).
        # The opacity may also sit on the window manager's frame around it, where compositors
        # read it, window managers copy a client's and transset puts it.
        translucent = self._opacity(window) < _OPAQUE or geometry.depth == _ARGB_DEPTH
        if not translucent and managed:
            frame = self._frame(window)
            translucent = frame is not None and self._opacity(frame) < _OPAQUE
        return WindowInfo(
            handle=handle,
            title=title.rstrip("\0"),
            app=self._app_name(pid, classes),
            rect=Rect(origin.x - left, origin.y - top, geometry.width + left + right, geometry.height + top + bottom),
            # Not showing its content: iconified, shaded or on another desktop. focus_window brings it back.
            minimized=not viewable or elsewhere or d.get_atom("_NET_WM_STATE_HIDDEN") in state,
            maximized=d.get_atom("_NET_WM_STATE_MAXIMIZED_VERT") in state
            and d.get_atom("_NET_WM_STATE_MAXIMIZED_HORZ") in state,
            foreground=handle in desk.foreground,
            pid=pid,
            class_name=classes,
            translucent=translucent,
        )

    def _opacity(self, window: Any) -> int:
        """``_NET_WM_WINDOW_OPACITY`` of a window, full when it has none."""
        return (_cardinals(window, self._display.get_atom("_NET_WM_WINDOW_OPACITY"))[:1] or [_OPAQUE])[0]

    def _frame(self, window: Any) -> Any | None:
        """The window manager's frame around ``window``: the ancestor that is a child of the root
        window. None where ``window`` is one itself (no frame), where the frame lies deeper than
        ``_FRAME_DEPTH`` levels, and where the window has gone meanwhile.

        A frame's depth is no sign: window managers give frames an alpha channel for rounded
        corners and shadows. And a compositor that applies opacity by rules of its own (picom's
        opacity-rule, a window manager's window rules) sets no property: such opacity is not seen.
        """
        current = window
        try:
            for _ in range(_FRAME_DEPTH):
                parent = current.query_tree().parent
                if isinstance(parent, int) or parent == self._root:  # 0 above the root itself
                    return current if current is not window else None
                current = parent
        except xerror.XError:
            pass  # closed meanwhile
        return None

    @staticmethod
    def _app_name(pid: int, classes: str) -> str:
        if pid:
            with contextlib.suppress(OSError):
                return os.path.basename(os.readlink(f"/proc/{pid}/exe")).removesuffix(" (deleted)")
        return next((name for name in classes.split("\0") if name), "")

    # ----------------------------------------------------------- accessibility
    def access_key_controls(self) -> list[ElementInfo]:
        """None known: this backend has no accessibility interface (AT-SPI would be needed), so
        it cannot tell which controls a letter or Alt+letter would press."""
        return []

    # ------------------------------------------------------------------- shell
    @_operation
    def open_target(self, target: str) -> None:
        """See ``DesktopBackend.open_target``. "~" is expanded. A path must exist as the kernel
        reads it as written ("file/" is no folder), and xdg-open gets what it resolves to
        (``os.path.realpath``), so that "link/.." cannot point the check and the opener at
        different places. What starts with a scheme is a link even where a file of that name
        exists, since the safety policy judged it as one ("https:x.desktop" must not open a
        local launcher); "./memo:12月.txt" opens such a file. Quotes around the target go, as the
        policy drops them; a double quote left inside anything but a link is refused, since the
        policy judged the target without it and a file of the quoted name could exist."""
        target = _unquote(target)
        if not target:
            raise BackendError("Nothing to open: the target is empty.")
        if "\0" in target:  # no file name or URL holds one; what reads it as a C string would stop there
            raise BackendError("Nothing to open: the target contains a NUL character.")
        path = os.path.expanduser(target)
        uri = bool(_URI.match(target))
        if not uri and '"' in target:
            raise BackendError(f"Nothing was opened: {target!r} has quotes inside it. Give the name or path without quotes.")
        if not uri and (os.sep in target or target.startswith("~")):  # written as a path: opened, never executed
            if not os.path.exists(path):
                raise BackendError(f"Nothing exists at {target!r}.")
            self._xdg_open(os.path.realpath(path))
            return
        if not uri:
            # A bare word is an application name first, even if the working directory happens to
            # hold a file of that name.
            program = shutil.which(target)
            if program is not None:
                self._launch([program])
                return
            if not os.path.exists(path):
                raise BackendError(f"Could not find '{target}' to open.")
            target = os.path.abspath(path)
        self._xdg_open(target)

    def _xdg_open(self, target: str) -> None:
        opener = shutil.which("xdg-open")
        if opener is None:
            raise BackendError("xdg-open is not installed, so files and links cannot be opened.")
        process = self._launch([opener, target])
        try:
            failed = process.wait(timeout=0.5) != 0  # it reports unknown files and missing handlers quickly
        except subprocess.TimeoutExpired:
            failed = False
        if failed:
            raise BackendError(f"xdg-open could not open '{target}'.")

    def _launch(self, command: list[str]) -> subprocess.Popen[bytes]:
        home = os.path.expanduser("~")
        try:
            process = subprocess.Popen(
                command,
                env={**os.environ, "DISPLAY": self._display_name},
                cwd=home if os.path.isdir(home) else None,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise BackendError(f"Could not start '{os.path.basename(command[0])}'.") from exc
        threading.Thread(target=process.wait, name="hayate-x11-reaper", daemon=True).start()  # no zombies
        return process

    # --------------------------------------------------------------- lifecycle
    def close(self) -> None:
        locked = self._lock.acquire(timeout=_CLOSE_TIMEOUT)
        try:
            if self._closed:
                return
            self._closed = True
            atexit.unregister(self.close)
            self._restore_input(locked)
            if locked:  # otherwise the worker thread may be switching it this moment
                self.restore_input()
            if self._clipboard is not None:
                self._clipboard.close()
                self._clipboard = None
            if self._poll_lock.acquire(timeout=_CLOSE_TIMEOUT):
                try:
                    _close_quietly(self._poll_display)
                    self._poll_display = None
                finally:
                    self._poll_lock.release()
            if locked:  # otherwise another thread is still inside a call on these
                self._close_screenshots()
                if self._selection_watch is not None:
                    self._selection_watch.close()
                    self._selection_watch = None
                _close_quietly(self._display)
        finally:
            if locked:
                self._lock.release()

    def _restore_input(self, own_display: bool) -> None:
        """Let go of buttons and keys and give the borrowed key codes back; must not raise."""
        usable = own_display and not _wedged(self._display)
        display = self._display
        try:
            if not usable:
                display = _open_display(self._display_name)
            for physical in self._buttons_down.values():
                display.xtest_fake_input(X.ButtonRelease, physical)
            self._buttons_down.clear()
            self._keyboard.restore(display)
        except (BackendError, xerror.XError, xerror.ConnectionClosedError, OSError) as exc:
            log.warning("Could not restore the keyboard of the X display (%s).", type(exc).__name__)
        finally:
            if display is not self._display:
                _close_quietly(display)

    # ----------------------------------------------------------------- helpers
    def _sync(self) -> None:
        """Wait until the server has processed everything sent so far; report what it refused."""
        self._display.sync()
        if self._errors:
            error = self._errors[0]
            self._errors.clear()
            raise BackendError(f"The X server rejected the request ({type(error).__name__}).")

    def _release_stuck_input(self) -> None:
        """Let go of keys and buttons that a killed instance left pressed.

        Only the XTEST device is affected: what the user is physically holding stays down.
        """
        d = self._display
        for index, bits in enumerate(d.query_keymap()):
            for bit in range(8):
                if bits >> bit & 1:
                    d.xtest_fake_input(X.KeyRelease, index * 8 + bit)
        mask = self._root.query_pointer().mask
        for physical, logical in enumerate(d.get_pointer_mapping(), start=1):
            if 1 <= logical <= 5 and mask & (X.Button1Mask << (logical - 1)):
                d.xtest_fake_input(X.ButtonRelease, physical)
        self._sync()
