"""In-memory desktop used by unit tests and by the UI demo mode.

It keeps a framebuffer, a z-ordered list of windows, a pointer and a clipboard, and
records every injected input in ``events`` so tests can assert on exactly what the agent
did. Simple "hot spots" make the screen react to clicks, which is enough to test settle
detection, the never-click-what-you-have-not-seen rule and the action executor.

For the safety checks it can also play the awkward cases: owned and tool windows that only
``all_windows`` reports (a password manager's dialog or tray pop-up), window classes, the
item type of a list entry, a focused control and a Tab order, a clipboard that is marked
private or owned by another window, things the human does (activating a window, copying),
and a window that appears, moves or closes right before or right after a capture.
"""

from __future__ import annotations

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
        #: What ``clipboard_is_private`` reports for the current content; writing the clipboard clears it.
        self.clipboard_private = False
        #: The window that put the current clipboard content there (None: the agent or unknown).
        self.clipboard_owner: WindowInfo | None = None
        self.list_calls = 0  # list_windows() + all_windows() calls, for tests that count them

    # ------------------------------------------------------------- test API
    def draw(self) -> ImageDraw.ImageDraw:
        """An ImageDraw on the framebuffer (coordinates relative to the virtual origin)."""
        return ImageDraw.Draw(self._screen)

    def fill(self, rect: Rect, color: tuple[int, int, int]) -> None:
        with self._lock:
            ox, oy = self._origin
            self._screen.paste(color, (rect.left - ox, rect.top - oy, rect.right - ox, rect.bottom - oy))

    def add_window(
        self, title: str, rect: Rect, app: str = "app.exe", *, color: tuple[int, int, int] | None = (255, 255, 255),
        minimized: bool = False, maximized: bool = False, pid: int = 0,
    ) -> WindowInfo:
        """Add a window on top of the others (it becomes the foreground window)."""
        with self._lock:
            self._next_handle += 1
            win = WindowInfo(self._next_handle, title, app, rect, minimized, maximized, True, pid or self._next_handle)
            self._windows = [win] + [replace(w, foreground=False) for w in self._windows]
            if color is not None and not minimized:
                self.fill(rect, color)
            return win

    def remove_window(self, handle: int) -> None:
        with self._lock:
            self._windows = [w for w in self._windows if w.handle != handle]
            if self._windows and not any(w.foreground for w in self._windows):
                self._windows[0] = replace(self._windows[0], foreground=True)

    def add_button(
        self, rect: Rect, name: str, on_click: Callable[["FakeBackend"], None] | None = None, *,
        role: str = "Button", color: tuple[int, int, int] = (0, 103, 192), is_password: bool = False,
    ) -> ElementInfo:
        element = ElementInfo(name=name, role=role, rect=rect, is_password=is_password)
        self.fill(rect, color)
        with self._lock:
            self.elements.append(element)
            if on_click is not None:
                self.hotspots.append(HotSpot(rect, on_click, element))
        return element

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
        with self._lock:
            self.capture_count += 1
            ox, oy = self._origin
            box = (rect.left - ox, rect.top - oy, rect.right - ox, rect.bottom - oy)
            return self._screen.crop(box).convert("RGB")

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

    def key_up(self, key: str) -> None:
        with self._lock:
            self.events.append(("key_up", key))
            if key in self.held_keys:
                self.held_keys.remove(key)

    def type_text(self, text: str) -> None:
        with self._lock:
            self.events.append(("type", text))
            self.typed.append(text)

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
        with self._lock:
            self._clipboard = text
            self.events.append(("clipboard", text))

    # -------------------------------------------------------------- windows
    def list_windows(self) -> list[WindowInfo]:
        with self._lock:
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
