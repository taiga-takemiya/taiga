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

from .base import BackendError, DesktopBackend, Monitor, MouseButton, Rect, UserInput, WindowInfo

try:
    from Xlib import XK, X, Xatom
    from Xlib import display as xdisplay
    from Xlib import error as xerror
    from Xlib.protocol import event as xevent
except ImportError as exc:  # declared for Linux only; say so instead of a bare import failure
    raise BackendError("The X11 backend needs the python-xlib package, which is not installed.") from exc

log = logging.getLogger(__name__)

_SPARE_LIMIT = 16  # key codes borrowed at most
_SETTLE = 0.25  # s a borrowed key code rests before it is rebound, when the client cannot confirm
_PING_TIMEOUT = 5.0  # s the focused client gets to confirm that it has caught up; GNOME calls it frozen after as long
_FOCUS_TIMEOUT = 0.5  # s a window manager gets to activate a window
_REGRAB_TIMEOUT = 3.0  # s a window manager gets at most to take in keyboard map changes
_CLICK_TIMEOUT = 0.3  # s a window manager gets to pass a click on to the application
_SELECTION_TIMEOUT = 0.5  # s a clipboard owner gets to answer
_HELPER_TIMEOUT = 10.0  # s the clipboard child gets for one command
_CLOSE_TIMEOUT = 2.0  # s close() waits for a call that is still running on another thread
_WHOLE_PROPERTY = 0x1FFFFFFF  # GetProperty length (in 4-byte units) that always covers the value
_ALL_DESKTOPS = 0xFFFFFFFF  # _NET_WM_DESKTOP of a window shown on every desktop
_JOURNAL = "_HAYATE_SPARE_KEYCODES"
_NO_SYMBOLS = (X.NoSymbol, X.NoSymbol)
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]+:")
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


def _keycodes_for(display: Any, keysym: int) -> list[int]:
    setup = display.display.info
    rows = display.get_keyboard_mapping(setup.min_keycode, setup.max_keycode - setup.min_keycode + 1)
    return [code for code, row in enumerate(rows, setup.min_keycode) if keysym in row]


# --------------------------------------------------------------------------- keyboard
@dataclass
class _Spare:
    """A key code without symbols on the layout that we may bind to any keysym."""

    keycode: int
    keysym: int = 0  # 0 while unbound
    last_used: float = 0.0  # time.monotonic() of the last key event sent with this binding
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
    a new symbol once the focused application has read the keys sent with the old one;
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
        self._ping_serial = int(time.time() * 1000) & 0x3FFFFFFF
        self._deaf: set[int] = set()  # windows that advertise _NET_WM_PING but did not answer the last one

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
            spare = self._bind([keysym])[keysym]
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
        self._held.clear()
        if self._spares is not None:
            # Applications must have read the last keys before their symbols disappear.
            rest = max((s.last_used for s in self._spares if s.keysym), default=0.0) + _SETTLE - time.monotonic()
            if rest > 0:
                time.sleep(rest)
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

    # --------------------------------------------------------------- typing
    def _type(self, keysyms: list[int], group: int) -> None:
        if self._spares is None and any(keysym not in self._tables[group] for keysym in keysyms):
            self._spares = self._claim()  # before looking at the layout: claiming can empty key codes
        layout = self._tables[group]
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
            spares = self._bind(wanted) if wanted else {}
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
                spare.last_used = now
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
    def _bind(self, keysyms: list[int]) -> dict[int, _Spare]:
        """Make borrowed key codes produce ``keysyms`` and return them by keysym."""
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
            reused = [spare.last_used for spare in idle if spare.keysym]
            if reused:
                self._let_clients_catch_up(max(reused))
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

    def _let_clients_catch_up(self, last_used: float) -> None:
        """Wait until the focused application has read every key sent so far.

        A busy application answers late, and rebinding before it has caught up changes what
        the keys still in its queue mean, so it gets long to answer. One that did not answer
        last time may never do so: it only gets as long as the rest that stands in for the
        answer takes anyway, so that it costs no more and is trusted again once it answers.
        """
        settled = last_used + _SETTLE
        target = self._ping_target()
        if target is not None:
            patience = settled - time.monotonic() if target.id in self._deaf else _PING_TIMEOUT
            if patience > 0 and self._answers(target, patience):
                return
        rest = settled - time.monotonic()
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

    def _answers(self, target: Any, patience: float) -> bool:
        """Ping ``target`` and wait up to ``patience`` seconds for its answer.

        Toolkits answer ``_NET_WM_PING`` in the order they handle events, so the answer
        proves that every earlier key event has been translated.
        """
        d, root = self._d, self._root
        protocols, ping = d.get_atom("WM_PROTOCOLS"), d.get_atom("_NET_WM_PING")
        self._ping_serial = self._ping_serial % 0x7FFFFFFF + 1
        expected = (ping, self._ping_serial, target.id)
        message = xevent.ClientMessage(window=target, client_type=protocols, data=(32, [*expected, 0, 0]))
        refused = xerror.CatchError()
        # The answer goes to the root window, addressed to SubstructureNotify listeners by
        # EWMH clients and to StructureNotify listeners by Qt.
        root.change_attributes(event_mask=X.SubstructureNotifyMask | X.StructureNotifyMask)
        try:
            target.send_event(message, onerror=refused)
            d.sync()
            answered = refused.get_error() is None and self._await(
                lambda event: event.type == X.ClientMessage
                and event.client_type == protocols
                and tuple(event.data[1][:3]) == expected,
                time.monotonic() + patience,
            )
        finally:
            root.change_attributes(event_mask=X.NoEventMask)
        if answered:
            self._deaf.discard(target.id)
        else:
            self._deaf.add(target.id)
        return answered

    def _ping_target(self) -> Any:
        """The focused client's window that takes ``_NET_WM_PING``, if there is one."""
        focus = self._d.get_input_focus().focus
        if isinstance(focus, int):
            return None  # no focus window (None or PointerRoot)
        protocols, ping = self._d.get_atom("WM_PROTOCOLS"), self._d.get_atom("_NET_WM_PING")
        window = focus
        for _ in range(8):  # the focus may sit on a child of the top-level window
            if ping in _cardinals(window, protocols):
                return window
            try:
                parent = window.query_tree().parent
            except xerror.XError:
                return None
            if isinstance(parent, int) or parent == self._root:
                return None
            window = parent
        return None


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

    def close(self) -> None:
        for pipe in (self._process.stdin, self._process.stdout):
            with contextlib.suppress(OSError):
                pipe.close()  # type: ignore[union-attr]
        try:
            self._process.wait(timeout=1.0)  # it leaves by itself when the command pipe closes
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
        self._any_text = atom("TEXT")  # the owner chooses the encoding
        self._text_kinds = (self._utf8, atom("text/plain;charset=utf-8"), self._any_text, Xatom.STRING)
        self._scratch = atom("_HAYATE_CLIPBOARD")  # property on our window that receives the text we ask for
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
            data = self._convert(kind, deadline)
            if data is not None:
                return data if encoding == "utf-8" else data.decode(encoding).encode("utf-8")
        return None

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
        """Put the text, converted to ``kind``, into the requestor's property ``where``."""
        assert self._text is not None
        if kind == self._targets:
            requestor.change_property(where, Xatom.ATOM, 32, [self._targets, self._timestamp, *self._text_kinds])
        elif kind == self._timestamp:
            requestor.change_property(where, Xatom.INTEGER, 32, [self._owned_since])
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
    def _convert(self, kind: int, deadline: float) -> bytes | None:
        """Ask the owner for the text as ``kind``; None if it declines or does not answer in time."""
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
        if notice is None or notice.property == X.NONE:
            return None
        reply = self._take()
        if reply is None or reply.property_type != self._incr:
            return bytes(reply.value) if reply is not None and reply.format == 8 else None
        pieces: list[bytes] = []
        while True:  # taking (deleting) the property asked the owner for the next piece
            arrived = self._await(
                lambda event: event.type == X.PropertyNotify
                and event.window == self._window
                and event.atom == self._scratch
                and event.state == X.PropertyNewValue,
                time.monotonic() + _SELECTION_TIMEOUT,
            )
            reply = self._take() if arrived is not None else None
            if reply is None or reply.format != 8:
                return None
            if not reply.value:
                return b"".join(pieces)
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
        if header is None or body is None:
            return
        try:
            if header[:1] == b"S":
                clipboard.set_text(body)
                reply(b"K")
            else:
                text = clipboard.get_text()
                if text is None:
                    reply(b"N")
                else:
                    reply(b"T", text)
        except BackendError as exc:
            reply(b"E", str(exc).encode())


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
        self._buttons_down: dict[str, int] = {}  # button name -> physical button we pressed for it
        # The takeover watchdog polls from its own thread, so it gets its own connection.
        self._poll_lock = threading.Lock()
        self._poll_display: Any = None
        self._escape_codes: list[int] | None = None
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

    # --------------------------------------------------------------- clipboard
    @_operation
    def get_clipboard_text(self) -> str | None:
        return self._clipboard_process().get_text()

    @_operation
    def set_clipboard_text(self, text: str) -> None:
        self._clipboard_process().set_text(text)

    def _clipboard_process(self) -> _ClipboardProcess:
        if self._clipboard is None or not self._clipboard.running:
            self._clipboard = _ClipboardProcess(self._display_name)
        return self._clipboard

    # ----------------------------------------------------------------- windows
    @_operation
    def list_windows(self) -> list[WindowInfo]:
        managed = _window_manager_present(self._display)
        if managed:
            handles = self._root_list("_NET_CLIENT_LIST_STACKING") or self._root_list("_NET_CLIENT_LIST")
        else:
            handles = [child.id for child in self._root.query_tree().children]
        active = self._active_handle(managed)
        desktop = self._root_list("_NET_CURRENT_DESKTOP")[:1] if managed else []
        windows = (self._window_info(handle, managed, active, desktop) for handle in reversed(handles))
        return [window for window in windows if window is not None]

    @_operation
    def foreground_window(self) -> WindowInfo | None:
        managed = _window_manager_present(self._display)
        active = self._active_handle(managed)
        if not active:
            return None
        return self._window_info(active, managed, active, self._root_list("_NET_CURRENT_DESKTOP")[:1] if managed else [])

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
            if self._active_handle(managed) == handle:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def _root_list(self, name: str) -> list[int]:
        return _cardinals(self._root, self._display.get_atom(name))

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

    def _window_info(self, handle: int, managed: bool, active: int, desktop: list[int]) -> WindowInfo | None:
        d = self._display
        window = d.create_resource_object("window", handle)
        try:
            attributes = window.get_attributes()
            geometry = window.get_geometry()
            origin = self._root.translate_coords(window, 0, 0)
        except xerror.XError:
            return None  # closed while we were looking
        viewable = attributes.map_state == X.IsViewable
        if not managed and (not viewable or attributes.override_redirect or attributes.win_class != X.InputOutput):
            return None
        kinds = _cardinals(window, d.get_atom("_NET_WM_WINDOW_TYPE"))
        if d.get_atom("_NET_WM_WINDOW_TYPE_DOCK") in kinds or d.get_atom("_NET_WM_WINDOW_TYPE_DESKTOP") in kinds:
            return None
        state = _cardinals(window, d.get_atom("_NET_WM_STATE"))
        home = _cardinals(window, d.get_atom("_NET_WM_DESKTOP"))[:1]
        elsewhere = bool(home and desktop) and home[0] != _ALL_DESKTOPS and home != desktop
        left, right, top, bottom = (_cardinals(window, d.get_atom("_NET_FRAME_EXTENTS")) + [0] * 4)[:4]
        pid = (_cardinals(window, d.get_atom("_NET_WM_PID"))[:1] or [0])[0]
        title = _text(_read_property(window, d.get_atom("_NET_WM_NAME"))) or _text(_read_property(window, Xatom.WM_NAME))
        classes = _text(_read_property(window, Xatom.WM_CLASS)).rstrip("\0")  # instance and class, "\0" between
        return WindowInfo(
            handle=handle,
            title=title.rstrip("\0"),
            app=self._app_name(pid, classes),
            rect=Rect(origin.x - left, origin.y - top, geometry.width + left + right, geometry.height + top + bottom),
            # Not showing its content: iconified, shaded or on another desktop. focus_window brings it back.
            minimized=not viewable or elsewhere or d.get_atom("_NET_WM_STATE_HIDDEN") in state,
            maximized=d.get_atom("_NET_WM_STATE_MAXIMIZED_VERT") in state
            and d.get_atom("_NET_WM_STATE_MAXIMIZED_HORZ") in state,
            foreground=handle == active,
            pid=pid,
            class_name=classes,
        )

    @staticmethod
    def _app_name(pid: int, classes: str) -> str:
        if pid:
            with contextlib.suppress(OSError):
                return os.path.basename(os.readlink(f"/proc/{pid}/exe")).removesuffix(" (deleted)")
        return next((name for name in classes.split("\0") if name), "")

    # ------------------------------------------------------------------- shell
    @_operation
    def open_target(self, target: str) -> None:
        target = target.strip()
        path = os.path.expanduser(target)
        if not _URI.match(target) or os.path.exists(path):  # a file name may contain a colon too
            # A bare word is an application name first, even if the working directory happens to
            # hold a file of that name. Anything written as a path is opened, never executed.
            program = shutil.which(target) if target and os.sep not in target and not target.startswith("~") else None
            if program is not None:
                self._launch([program])
                return
            if not target or not os.path.exists(path):
                raise BackendError(f"Could not find '{target}' to open.")
            target = os.path.abspath(path)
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
