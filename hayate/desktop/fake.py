"""In-memory desktop used by unit tests and by the UI demo mode.

It keeps a framebuffer, a z-ordered list of windows, a pointer and a clipboard, and
records every injected input in ``events`` so tests can assert on exactly what the agent
did. Simple "hot spots" make the screen react to clicks, which is enough to test settle
detection, the never-click-what-you-have-not-seen rule and the action executor.

For the safety checks it can also play the awkward cases: owned and tool windows that only
``all_windows`` reports (a password manager's dialog or tray pop-up), window classes and
translucent windows, the item type and access key of a control, a focused control and a Tab
order, the controls an access key can press, a clipboard that is marked private or owned by
another window (with a sequence number, and an application that copies or not when the agent
presses a copy key), things the human does (activating a window, copying), and a window that
appears, moves or closes right before or right after a capture. As on a real desktop, a press
activates the window under the pointer, and a text the agent writes back onto the clipboard is
as private as it was when it was replaced (what the Windows backend does).
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable

from PIL import Image, ImageDraw

from .base import (
    BackendError,
    DesktopBackend,
    ElementInfo,
    Monitor,
    MouseButton,
    Rect,
    UserInput,
    WindowInfo,
)


@dataclass
class HotSpot:
    """A rectangle that reacts to a left click."""

    rect: Rect
    on_click: Callable[["FakeBackend"], None]
    element: ElementInfo | None = None


@dataclass
class _CaptureHook:
    change: Callable[["FakeBackend"], None]
    after: bool
    region: Rect | None


class FakeBackend(DesktopBackend):
    name = "fake"
    supports_capture_exclusion = True

    def __init__(self, width: int = 1280, height: int = 720, scale: float = 1.0, monitors: list[Monitor] | None = None):
        self._monitors = monitors or [Monitor(0, Rect(0, 0, width, height), True, scale, "FAKE-1")]
        v = self.virtual_rect()
        self._origin = (v.left, v.top)
        self._lock = threading.RLock()
        self._screen = Image.new("RGB", (v.width, v.height), (236, 238, 242))
        self._cursor = (v.left + v.width // 2, v.top + v.height // 2)
        self._escape_down = False
        self._clipboard: str | None = None
        self._windows: list[WindowInfo] = []
        self._next_handle = 100
        self.hotspots: list[HotSpot] = []
        self.elements: list[ElementInfo] = []
        self.events: list[tuple] = []
        self.opened: list[str] = []
        self.open_handler: Callable[["FakeBackend", str], None] | None = None
        self.held_keys: list[str] = []
        self.held_buttons: list[str] = []
        self.typed: list[str] = []
        self.capture_count = 0
        self.closed = False
        self._owned: set[int] = set()  # handles that all_windows() reports but list_windows() does not
        self._colors: dict[int, tuple[int, int, int]] = {}
        self._capture_hooks: list[_CaptureHook] = []
        #: The control with the keyboard focus (``focused_element``); None by default.
        self.focused: ElementInfo | None = None
        #: When not empty, Tab (a key press or "\t" in typed text) moves ``focused`` along this list.
        self.focus_order: list[ElementInfo] = []
        #: What ``clipboard_is_private`` reports for the current content; the agent's text is not
        #: private (a text written back is as private as it was, see ``set_clipboard_text``).
        self.clipboard_private = False
        #: The window that put the current clipboard content there (None: the agent or unknown).
        self.clipboard_owner: WindowInfo | None = None
        #: What ``clipboard_sequence`` reports: counts every change of the clipboard content.
        self.clipboard_changes = 0
        #: What the focused application does when the agent presses Ctrl+C, Ctrl+X or
        #: Ctrl+Insert (e.g. ``lambda b: b.user_copies("text", owner=window)``); None: it copies
        #: nothing, as a console does on Ctrl+C or any window without a selection.
        self.copy_handler: Callable[["FakeBackend"], None] | None = None
        #: What ``access_key_controls`` reports; None: "not known" (a search that ran out of time).
        self.access_controls: list[ElementInfo] | None = []
        #: What ``double_click_limits`` reports.
        self.double_click: tuple[float, int, int] = (0.5, 4, 4)
        self.list_calls = 0  # list_windows() + all_windows() calls, for tests that count them
        self._no_activate: set[int] = set()  # added with activate=False: a press does not activate them
        self._owners: dict[int, int] = {}  # owned window -> its owner, which it stays in front of
        #: (private, owner) of the texts set_clipboard_text replaced while they were private or had
        #: an owner, by a keyed hash of the text (as the Windows backend keeps them)
        self._replaced: dict[bytes, tuple[bool, WindowInfo | None]] = {}
        self._digest_key = os.urandom(16)

    # ------------------------------------------------------------- test API
    def draw(self) -> ImageDraw.ImageDraw:
        """An ImageDraw on the framebuffer (coordinates relative to the virtual origin)."""
        return ImageDraw.Draw(self._screen)

    def fill(self, rect: Rect, color: tuple[int, int, int]) -> None:
        with self._lock:
            ox, oy = self._origin
            self._screen.paste(color, (rect.left - ox, rect.top - oy, rect.right - ox, rect.bottom - oy))

    def add_window(
        self, title: str, rect: Rect, app: str | None = None, *, color: tuple[int, int, int] | None = (255, 255, 255),
        minimized: bool = False, maximized: bool = False, pid: int = 0, class_name: str = "",
        owned: bool = False, owner: WindowInfo | None = None, activate: bool = True, translucent: bool = False,
    ) -> WindowInfo:
        """Add a window on top of the others.

        It becomes the foreground window unless ``activate`` is False (a notification or a
        tooltip that does not take the focus). ``owned`` (implied by ``owner``) makes it a
        dialog, pop-up menu or tool window: ``all_windows`` reports it, ``list_windows`` does
        not. An owned window takes the owner's app name and process unless given others.
        ``translucent`` marks a window that lets what is behind it show through (the test paints
        the mixed pixels itself). ``app`` defaults to "app.exe".
        """
        with self._lock:
            self._next_handle += 1
            handle = self._next_handle
            if app is None:
                app = owner.app if owner is not None else "app.exe"
            if not pid:
                pid = owner.pid if owner is not None and owner.pid else handle
            win = WindowInfo(handle, title, app, rect, minimized, maximized, activate, pid, class_name, translucent)
            rest = [replace(w, foreground=False) for w in self._windows] if activate else list(self._windows)
            self._windows = [win] + rest
            if owned or owner is not None:
                self._owned.add(handle)
            if not activate:
                self._no_activate.add(handle)
            if owner is not None:
                self._owners[handle] = owner.handle
            if color is not None:
                self._colors[handle] = color
                if not minimized:
                    self.fill(rect, color)
            return win

    def remove_window(self, handle: int) -> None:
        with self._lock:
            self._windows = [w for w in self._windows if w.handle != handle]
            self._owned.discard(handle)
            self._no_activate.discard(handle)
            self._owners.pop(handle, None)
            self._colors.pop(handle, None)
            if self._windows and not any(w.foreground for w in self._windows):
                self._windows[0] = replace(self._windows[0], foreground=True)

    def move_window(self, handle: int, rect: Rect, *, color: tuple[int, int, int] | None = None) -> WindowInfo:
        """Give a window a new place (the human dragged it); it is painted there in ``color`` or
        in the colour it was added with. The pixels at the old place are left as they are."""
        with self._lock:
            index = self._index(handle)
            win = replace(self._windows[index], rect=rect)
            self._windows[index] = win
            paint = color if color is not None else self._colors.get(handle)
            if paint is not None and not win.minimized:
                self.fill(rect, paint)
            return win

    def set_minimized(self, handle: int, minimized: bool = True) -> WindowInfo:
        """Minimise or restore a window (restoring paints it again in its colour)."""
        with self._lock:
            index = self._index(handle)
            win = replace(self._windows[index], minimized=minimized)
            self._windows[index] = win
            if not minimized and handle in self._colors:
                self.fill(win.rect, self._colors[handle])
            return win

    def set_title(self, handle: int, title: str) -> WindowInfo:
        """Give a window another title (a browser that shows another page in the same window)."""
        with self._lock:
            index = self._index(handle)
            win = replace(self._windows[index], title=title)
            self._windows[index] = win
            return win

    def user_activates_window(self, handle: int) -> None:
        """Simulate the human clicking a window: it comes to the front and gets the focus
        (not recorded as an agent event)."""
        with self._lock:
            index = self._index(handle)
            win = replace(self._windows[index], foreground=True, minimized=False)
            rest = [replace(w, foreground=False) for w in self._windows if w.handle != handle]
            self._windows = [win] + rest

    def user_copies(self, text: str | None, *, private: bool = False, owner: WindowInfo | None = None) -> None:
        """Simulate the human (or another application) copying: not recorded as an agent event.

        ``private`` marks the content as not to be recorded (what password managers do);
        ``owner`` is the window that put it there.
        """
        with self._lock:
            self._clipboard = text
            self.clipboard_private = private
            self.clipboard_owner = owner
            self.clipboard_changes += 1

    def on_capture(self, change: Callable[["FakeBackend"], None], *, after: bool = False, region: Rect | None = None) -> None:
        """Run ``change(self)`` once, at the next capture (of exactly ``region``, when given):
        just before the pixels are taken, or with ``after=True`` just after. This plays a window
        that appears, moves or closes between a window list and a capture."""
        with self._lock:
            self._capture_hooks.append(_CaptureHook(change, after, region))

    def add_button(
        self, rect: Rect, name: str, on_click: Callable[["FakeBackend"], None] | None = None, *,
        role: str = "Button", color: tuple[int, int, int] = (0, 103, 192), is_password: bool = False,
        item_type: str = "", value: str | None = None, access_key: str = "",
    ) -> ElementInfo:
        element = ElementInfo(
            name=name, role=role, rect=rect, value=value, is_password=is_password, item_type=item_type, access_key=access_key
        )
        self.fill(rect, color)
        with self._lock:
            self.elements.append(element)
            if on_click is not None:
                self.hotspots.append(HotSpot(rect, on_click, element))
        return element

    def _index(self, handle: int) -> int:
        for index, w in enumerate(self._windows):
            if w.handle == handle:
                return index
        raise KeyError(f"no window with handle {handle}")

    def _run_capture_hooks(self, rect: Rect, after: bool) -> None:
        with self._lock:
            due = [h for h in self._capture_hooks if h.after == after and (h.region is None or h.region == rect)]
            self._capture_hooks = [h for h in self._capture_hooks if h not in due]
        for hook in due:
            hook.change(self)

    def _move_focus(self, backwards: bool = False) -> None:
        with self._lock:
            if not self.focus_order:
                return
            if self.focused in self.focus_order:
                index = self.focus_order.index(self.focused) + (-1 if backwards else 1)
            else:
                index = -1 if backwards else 0
            self.focused = self.focus_order[index % len(self.focus_order)]

    def user_moves_mouse(self, x: int, y: int) -> None:
        """Simulate the human moving the pointer (not recorded as an agent event)."""
        with self._lock:
            self._cursor = (x, y)

    def user_holds_escape(self, down: bool = True) -> None:
        with self._lock:
            self._escape_down = down

    def events_of(self, kind: str) -> list[tuple]:
        return [e for e in self.events if e[0] == kind]

    def clicks(self) -> list[tuple[int, int, str]]:
        """(x, y, button) for every completed press+release at the same spot."""
        out = []
        down: dict[str, tuple[int, int]] = {}
        for e in self.events:
            if e[0] == "down":
                down[e[1]] = (e[2], e[3])
            elif e[0] == "up" and e[1] in down:
                x, y = down.pop(e[1])
                out.append((x, y, e[1]))
        return out

    # --------------------------------------------------------------- screen
    def monitors(self) -> list[Monitor]:
        return list(self._monitors)

    def capture(self, rect: Rect) -> Image.Image:
        self._run_capture_hooks(rect, after=False)
        with self._lock:
            self.capture_count += 1
            ox, oy = self._origin
            box = (rect.left - ox, rect.top - oy, rect.right - ox, rect.bottom - oy)
            shot = self._screen.crop(box).convert("RGB")
        self._run_capture_hooks(rect, after=True)
        return shot

    def cursor_pos(self) -> tuple[int, int]:
        with self._lock:
            return self._cursor

    def poll_user_input(self) -> UserInput:
        with self._lock:
            return UserInput(self._cursor, self._escape_down)

    # ---------------------------------------------------------------- mouse
    def move(self, x: int, y: int) -> None:
        with self._lock:
            x, y = self.virtual_rect().clamp_point(x, y)
            self._cursor = (x, y)
            self.events.append(("move", x, y))

    def mouse_down(self, button: MouseButton = "left") -> None:
        with self._lock:
            x, y = self._cursor
            self.events.append(("down", button, x, y))
            self.held_buttons.append(button)
            self._activate_at(x, y)

    def _activate_at(self, x: int, y: int) -> None:
        """A press activates the front-most window under the pointer (owned windows included),
        unless it was added with ``activate=False`` (a notification, an overlay). It comes to the
        front with the windows it owns, which stay in front of it."""
        for w in self._windows:
            if w.minimized or not w.rect.contains(x, y):
                continue
            if w.handle in self._no_activate or w.foreground:
                return
            owned = [replace(o, foreground=False) for o in self._windows if self._owners.get(o.handle) == w.handle]
            moved = {o.handle for o in owned} | {w.handle}
            rest = [replace(o, foreground=False) for o in self._windows if o.handle not in moved]
            self._windows = owned + [replace(w, foreground=True)] + rest
            return

    def mouse_up(self, button: MouseButton = "left") -> None:
        with self._lock:
            x, y = self._cursor
            self.events.append(("up", button, x, y))
            if button in self.held_buttons:
                self.held_buttons.remove(button)
            spots = [h for h in self.hotspots if button == "left" and h.rect.contains(x, y)]
        for spot in spots[:1]:
            spot.on_click(self)

    def scroll(self, dx: int, dy: int) -> None:
        with self._lock:
            self.events.append(("scroll", dx, dy, *self._cursor))

    # ------------------------------------------------------------- keyboard
    def key_down(self, key: str) -> None:
        with self._lock:
            self.events.append(("key_down", key))
            self.held_keys.append(key)
            if key == "tab":
                self._move_focus(backwards="shift" in self.held_keys)
            copies = key in ("c", "x", "insert") and "ctrl" in self.held_keys and "alt" not in self.held_keys
            handler = self.copy_handler if copies else None
        if handler is not None:
            handler(self)

    def key_up(self, key: str) -> None:
        with self._lock:
            self.events.append(("key_up", key))
            if key in self.held_keys:
                self.held_keys.remove(key)

    def type_text(self, text: str) -> None:
        with self._lock:
            self.events.append(("type", text))
            self.typed.append(text)
            for _ in range(text.count("\t")):
                self._move_focus()

    def prepare_input(self) -> None:
        with self._lock:
            self.events.append(("prepare_input",))

    def restore_input(self) -> None:
        with self._lock:
            self.events.append(("restore_input",))

    # ------------------------------------------------------------ clipboard
    def get_clipboard_text(self) -> str | None:
        with self._lock:
            return self._clipboard

    def set_clipboard_text(self, text: str) -> None:
        """The agent's text: not private, no owner. A text that this call replaced earlier while it
        was private or had an owner comes back exactly as it was then, as on Windows: that is how
        the executor puts the user's text back after a paste."""
        with self._lock:
            if self._clipboard is not None:
                replaced = self._digest(self._clipboard)
                self._replaced.pop(replaced, None)  # a later copy of the same text decides
                if self.clipboard_private or self.clipboard_owner is not None:
                    self._replaced[replaced] = (self.clipboard_private, self.clipboard_owner)
                    while len(self._replaced) > 32:
                        del self._replaced[next(iter(self._replaced))]
            self._clipboard = text
            self.clipboard_private, self.clipboard_owner = self._replaced.get(self._digest(text), (False, None))
            self.clipboard_changes += 1
            self.events.append(("clipboard", text))

    def _digest(self, text: str) -> bytes:
        return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), key=self._digest_key, digest_size=16).digest()

    def clipboard_is_private(self, is_protected: Callable[[WindowInfo], bool] | None = None) -> bool:
        with self._lock:
            owner = self.clipboard_owner
            if self.clipboard_private:
                return True
        return owner is not None and is_protected is not None and bool(is_protected(owner))

    def clipboard_sequence(self) -> int | None:
        with self._lock:
            return self.clipboard_changes

    # -------------------------------------------------------------- windows
    def list_windows(self) -> list[WindowInfo]:
        with self._lock:
            self.list_calls += 1
            return [w for w in self._windows if w.handle not in self._owned]

    def all_windows(self) -> list[WindowInfo]:
        with self._lock:
            self.list_calls += 1
            return list(self._windows)

    def foreground_window(self) -> WindowInfo | None:
        with self._lock:
            for w in self._windows:
                if w.foreground:
                    return w
            return None

    def focus_window(self, handle: int) -> bool:
        with self._lock:
            for w in self._windows:
                if w.handle == handle:
                    rest = [replace(o, foreground=False) for o in self._windows if o.handle != handle]
                    self._windows = [replace(w, foreground=True, minimized=False)] + rest
                    self.events.append(("focus", handle))
                    return True
            return False

    # ---------------------------------------------------------------- shell
    def open_target(self, target: str) -> None:
        with self._lock:
            self.events.append(("open", target))
            self.opened.append(target)
        if target.startswith("missing"):
            raise BackendError(f"'{target}' が見つかりません")
        if self.open_handler is not None:
            self.open_handler(self, target)

    # -------------------------------------------------------- accessibility
    def element_at(self, x: int, y: int) -> ElementInfo | None:
        with self._lock:
            for el in reversed(self.elements):
                if el.rect is not None and el.rect.contains(x, y):
                    return el
            return None

    def focused_element(self) -> ElementInfo | None:
        with self._lock:
            return self.focused

    def access_key_controls(self) -> list[ElementInfo] | None:
        with self._lock:
            return None if self.access_controls is None else list(self.access_controls)

    def double_click_limits(self) -> tuple[float, int, int]:
        return self.double_click

    def close(self) -> None:
        self.closed = True


def demo_desktop(width: int = 1280, height: int = 720) -> FakeBackend:
    """A small scene for demos: a notepad-like window and a button that changes the screen."""
    fb = FakeBackend(width, height)
    win = fb.add_window("無題 - メモ帳", Rect(120, 80, 760, 480), "notepad.exe")
    d = fb.draw()
    d.rectangle((win.rect.left, win.rect.top, win.rect.right - 1, win.rect.top + 32), fill=(243, 243, 243))
    d.text((win.rect.left + 12, win.rect.top + 9), "Notepad", fill=(30, 30, 30))

    def pressed(b: FakeBackend) -> None:
        b.fill(Rect(940, 200, 240, 120), (220, 245, 225))
        time.sleep(0)

    fb.add_button(Rect(940, 120, 160, 44), "OK", pressed)
    return fb
