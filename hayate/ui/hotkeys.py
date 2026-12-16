"""System-wide hot keys (summon the panel, hold to talk).

Windows posts ``WM_HOTKEY`` to the thread that registered the key, so everything here
runs on the GUI thread: registration, and a native event filter that picks the message
out of Qt's event loop. Windows reports the press only; the release (needed for hold to
talk) is found by polling the key state while a hot key is down.

Parsing and validation are pure functions, usable and tested on every platform. Off
Windows nothing can be registered: ``register`` returns False and the panel stays
reachable through the tray icon.
"""

from __future__ import annotations

import logging
import time
import unicodedata
from ctypes import wintypes
from dataclasses import dataclass
from typing import Protocol

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication, QObject, QTimer, Signal

from ..desktop.keys import MODIFIERS, KeyParseError, parse_combo
from ..desktop.win32 import VK_CONTROL, VK_LWIN, VK_MENU, VK_RWIN, VK_SHIFT, fixed_key
from . import native

log = logging.getLogger("hayate.hotkeys")

RELEASE_POLL_MS = 30
#: The main key of a hot key usually comes up a few tens of milliseconds before its Ctrl and Alt. A
#: hot key counts as down (``released`` waits) until they are up too, for at most this long after the
#: main key: whoever waits for the release (the agent's input does) must not go on while Ctrl+Alt are
#: still held, and a modifier reported down for longer (held for another shortcut, or stuck) must not
#: keep it down. A tap or a long press is told by the main key alone (``main_released``).
MODIFIER_RELEASE_WAIT_MS = 1000
_MODIFIER_KEYS = (
    (native.MOD_CONTROL, (VK_CONTROL,)),
    (native.MOD_ALT, (VK_MENU,)),
    (native.MOD_SHIFT, (VK_SHIFT,)),
    (native.MOD_WIN, (VK_LWIN, VK_RWIN)),
)
_MODIFIER_FLAGS = {"alt": native.MOD_ALT, "ctrl": native.MOD_CONTROL, "shift": native.MOD_SHIFT, "win": native.MOD_WIN}
#: Keys that toggle a state or are modifiers themselves: pressing them as a hot key would confuse.
_UNSUITABLE = frozenset({*MODIFIERS, "capslock", "numlock", "scrolllock"})
#: Combinations nearly every program relies on: as a hot key they would stop working everywhere.
_RESERVED = frozenset({
    "ctrl+a", "ctrl+c", "ctrl+s", "ctrl+v", "ctrl+x", "ctrl+y", "ctrl+z",
    "alt+f4", "alt+tab", "ctrl+alt+delete",
})
_NATIVE_EVENT_TYPES = (b"windows_generic_MSG", b"windows_dispatcher_MSG")


class HotkeyError(ValueError):
    """The text is not a combination that can be a system-wide hot key.

    ``reserved`` is True when the combination is well formed but belongs to Windows or
    to everyday editing (copy, paste, close window, ...).
    """

    def __init__(self, message: str, *, reserved: bool = False):
        super().__init__(message)
        self.reserved = reserved


@dataclass(frozen=True)
class Hotkey:
    modifiers: int  # MOD_* flags
    vk: int  # virtual-key code of the main key
    text: str  # canonical form, e.g. "ctrl+alt+space"
    label: str  # for display, e.g. "Ctrl+Alt+Space"


def vk_for(key: str) -> int | None:
    """Virtual-key code for a canonical key name, or None when it cannot be a hot key.

    Letters, digits, function keys, space and the named keys qualify; punctuation does
    not, because its key code depends on the keyboard layout.
    """
    if key in _UNSUITABLE:
        return None
    found = fixed_key(key)
    return found[0] if found is not None else None


def parse_hotkey(combo: str) -> Hotkey:
    """Validate a combination such as ``ctrl+alt+space``; raises ``HotkeyError``.

    At least one of Ctrl / Alt / Win is required: a bare key, or a key with only Shift,
    would take an ordinary typing key away from every application. A few universal
    shortcuts (copy, paste, close window, ...) are refused for the same reason.
    Full-width text (typed with the Japanese input method on) is read as half-width.
    """
    try:
        parsed = parse_combo(unicodedata.normalize("NFKC", combo))
    except KeyParseError as e:
        raise HotkeyError(str(e)) from None
    if not any(m != "shift" for m in parsed.modifiers):
        raise HotkeyError("a hot key needs Ctrl, Alt or Win")
    vk = vk_for(parsed.key)
    if vk is None:
        raise HotkeyError(f"{parsed.key!r} cannot be used as a hot key")
    text = parsed.canonical()
    if text in _RESERVED:
        raise HotkeyError(f"{text!r} is needed by Windows or by most programs", reserved=True)
    flags = 0
    for modifier in parsed.modifiers:
        flags |= _MODIFIER_FLAGS[modifier]
    return Hotkey(flags, vk, text, parsed.display())


class HotkeySystem(Protocol):
    """The operating-system side; replaced by a fake in tests."""

    def register(self, hotkey_id: int, modifiers: int, vk: int) -> bool: ...

    def unregister(self, hotkey_id: int) -> None: ...

    def key_is_down(self, vk: int) -> bool: ...


class _NativeSystem:
    register = staticmethod(native.register_hotkey)
    unregister = staticmethod(native.unregister_hotkey)
    key_is_down = staticmethod(native.key_is_down)


class _MessageFilter(QAbstractNativeEventFilter):
    """Hands ``WM_HOTKEY`` messages of the GUI thread to the manager."""

    def __init__(self, manager: "HotkeyManager"):
        super().__init__()
        self._manager = manager

    def nativeEventFilter(self, event_type, message):  # noqa: N802 (Qt name)
        # PySide6 wants a (handled, result) pair; anything else counts as "not handled".
        if bytes(event_type) in _NATIVE_EVENT_TYPES:
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == native.WM_HOTKEY and self._manager.dispatch(int(msg.wParam)):
                return True, 0
        return False, 0


@dataclass
class _Entry:
    hotkey_id: int
    hotkey: Hotkey
    down: bool = False  # the hot key as a whole: its main key, then its Ctrl, Alt, ... (``released``)
    main_down: bool = False  # its main key, as far as ``main_pressed`` / ``main_released`` told it
    main_up_at: float | None = None  # monotonic time the main key was first seen up while ``down``


class HotkeyManager(QObject):
    """Registers our hot keys and reports them going down and coming up.

    Two pairs of signals, each with the name given to register(). ``pressed`` / ``released``:
    the hot key as a whole, down until its Ctrl, Alt, ... are up too (MODIFIER_RELEASE_WAIT_MS);
    the main key pressed again meanwhile does not start another press. Whoever must not go on
    while the user's keys are down waits for these (the agent's input does).
    ``main_pressed`` / ``main_released``: its main key, which is how the user taps or holds the
    key: ``main_released`` comes as soon as the main key is up, whatever Ctrl and Alt do, and the
    main key pressed again while they stay down is a press of its own. A ``pressed`` comes just
    before the first ``main_pressed`` of it, and a ``released`` after the last ``main_released``.
    """

    pressed = Signal(str)
    released = Signal(str)
    main_pressed = Signal(str)
    main_released = Signal(str)

    def __init__(self, parent: QObject | None = None, *, system: HotkeySystem | None = None):
        super().__init__(parent)
        self._system: HotkeySystem = system or _NativeSystem()
        self._entries: dict[str, _Entry] = {}
        self._next_id = 1
        self._filter: _MessageFilter | None = None
        self._poll = QTimer(self)
        self._poll.setInterval(RELEASE_POLL_MS)
        self._poll.timeout.connect(self._check_released)

    @property
    def supported(self) -> bool:
        """Can hot keys be registered at all on this system?"""
        return native.is_windows() or not isinstance(self._system, _NativeSystem)

    def registered(self, name: str) -> str | None:
        """Canonical text of the combination registered under ``name``, if any."""
        entry = self._entries.get(name)
        return entry.hotkey.text if entry is not None else None

    def register(self, name: str, combo: str) -> bool:
        """Bind ``combo`` to ``name``. On failure the previous binding of ``name`` stays.

        False when the combination is not valid or Windows refuses it (taken by another
        program, or by another of our own names).
        """
        try:
            hotkey = parse_hotkey(combo)
        except HotkeyError as e:
            # The reason only: what was typed into the settings field stays out of the log.
            log.info("hot key %s rejected (%s)", name, "reserved combination" if e.reserved else "not a valid combination")
            return False
        current = self._entries.get(name)
        if current is not None and (current.hotkey.modifiers, current.hotkey.vk) == (hotkey.modifiers, hotkey.vk):
            return True
        hotkey_id = self._next_id
        if not self._system.register(hotkey_id, hotkey.modifiers, hotkey.vk):
            return False
        self._next_id += 1
        if current is not None:
            self._release(name, current)
        self._entries[name] = _Entry(hotkey_id, hotkey)
        self._install_filter()
        log.info("hot key %s = %s", name, hotkey.text)
        return True

    def unregister(self, name: str) -> None:
        entry = self._entries.pop(name, None)
        if entry is not None:
            self._release(name, entry)

    def unregister_all(self) -> None:
        for name in list(self._entries):
            self.unregister(name)
        if self._filter is not None:
            app = QCoreApplication.instance()
            if app is not None:
                app.removeNativeEventFilter(self._filter)
            self._filter = None

    def dispatch(self, hotkey_id: int) -> bool:
        """A ``WM_HOTKEY`` with this id arrived. True when it is one of ours.

        The keys are registered without auto-repeat (MOD_NOREPEAT), so each message is a fresh
        press of the main key: while the main key is not known to have come up since the last
        one, it changes nothing."""
        for name, entry in list(self._entries.items()):
            if entry.hotkey_id == hotkey_id:
                if not entry.down:
                    entry.down = True
                    entry.main_up_at = None
                    self._poll.start()
                    self.pressed.emit(name)
                    if entry.down:  # (unless that unregistered it, which reported it up)
                        entry.main_down = True
                        self.main_pressed.emit(name)
                elif not entry.main_down:
                    entry.main_down = True  # pressed again while its Ctrl+Alt stayed down
                    entry.main_up_at = None
                    self.main_pressed.emit(name)
                return True
        return False

    # ------------------------------------------------------------ internals
    def _install_filter(self) -> None:
        if self._filter is not None or not native.is_windows():
            return
        app = QCoreApplication.instance()
        if app is not None:
            self._filter = _MessageFilter(self)  # keep the reference: Qt does not own it
            app.installNativeEventFilter(self._filter)

    def _release(self, name: str, entry: _Entry) -> None:
        self._system.unregister(entry.hotkey_id)
        if entry.down:
            main_down = entry.main_down
            entry.down = entry.main_down = False
            if main_down:
                self.main_released.emit(name)
            self.released.emit(name)

    def _check_released(self) -> None:
        held = False
        now = time.monotonic()
        for name, entry in list(self._entries.items()):
            if not entry.down:
                continue
            if self._system.key_is_down(entry.hotkey.vk):
                entry.main_up_at = None
                held = True
                continue
            if entry.main_down:
                entry.main_down = False
                self.main_released.emit(name)
                if not entry.down:
                    continue  # unregistered meanwhile, which reported it up
            if entry.main_up_at is None:
                entry.main_up_at = now
            if now - entry.main_up_at < MODIFIER_RELEASE_WAIT_MS / 1000 and self._modifiers_down(entry.hotkey):
                held = True  # its Ctrl, Alt, ... are still down: see MODIFIER_RELEASE_WAIT_MS
                continue
            entry.down = False
            entry.main_up_at = None
            self.released.emit(name)
        if not held:
            self._poll.stop()

    def _modifiers_down(self, hotkey: Hotkey) -> bool:
        return any(
            self._system.key_is_down(vk)
            for flag, vks in _MODIFIER_KEYS
            if hotkey.modifiers & flag
            for vk in vks
        )
