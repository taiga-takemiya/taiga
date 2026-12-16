"""Platform-neutral desktop primitives.

Everything above this layer (action executor, safety checks, MCP tools, UI) talks to a
``DesktopBackend``. A backend only implements thin primitives; timing, batching, drag
interpolation, paste-vs-type decisions and settling live in ``hayate.agent.executor`` so
they are shared by every platform and can be tested without Windows.

Coordinate convention: every x/y/Rect here is in *physical* pixels of the virtual desktop
(the same space Win32 uses in a per-monitor-DPI-aware process). The primary monitor's
top-left is (0, 0); monitors to the left of or above it have negative coordinates.

Threading: a backend instance is used from one dedicated worker thread only (see
``hayate.agent.executor.DesktopWorker``). Backends may rely on that, e.g. for COM.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Literal

if TYPE_CHECKING:  # Pillow is only needed by implementations
    from PIL import Image

MouseButton = Literal["left", "right", "middle"]


class BackendError(Exception):
    """A desktop operation failed. The message is shown to the model, keep it short."""


class UserKeyHeld(BackendError):
    """The user held Ctrl, Alt, Shift or Win, so the input was not sent (the screen may have changed)."""


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)

    @property
    def area(self) -> int:
        return max(self.width, 0) * max(self.height, 0)

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def intersection(self, other: "Rect") -> "Rect | None":
        left = max(self.left, other.left)
        top = max(self.top, other.top)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        if right <= left or bottom <= top:
            return None
        return Rect(left, top, right - left, bottom - top)

    def inflated(self, margin: int) -> "Rect":
        return Rect(self.left - margin, self.top - margin, self.width + 2 * margin, self.height + 2 * margin)

    def clamp_point(self, x: int, y: int) -> tuple[int, int]:
        return (min(max(x, self.left), self.right - 1), min(max(y, self.top), self.bottom - 1))


@dataclass(frozen=True)
class Monitor:
    index: int  # 0-based, stable for the lifetime of the backend
    rect: Rect
    primary: bool
    scale: float = 1.0  # DPI scale factor, e.g. 1.5 for "150%"
    name: str = ""


@dataclass(frozen=True)
class WindowInfo:
    handle: int
    title: str
    app: str  # executable name without path, e.g. "notepad.exe"; "" if unknown
    rect: Rect
    minimized: bool = False
    maximized: bool = False
    foreground: bool = False
    pid: int = 0
    #: Window class: the Win32 class name on Windows ("ConsoleWindowClass"), WM_CLASS on X11
    #: (instance and class, separated by "\0" when a backend reports both); "" if unknown.
    class_name: str = ""
    #: The window lets what is behind it show through, so it does not hide a protected window
    #: behind it. Windows: a layered window, unless its alpha is 255 with no colour key; a
    #: layered window whose attributes cannot be read counts as True; a Windows Terminal window
    #: (class CASCADIA_HOSTING_WINDOW_CLASS) is always True; other transparency that only DWM
    #: applies (acrylic, blur behind, DirectComposition content with alpha) is not detected and
    #: counts as False. X11: _NET_WM_WINDOW_OPACITY below full on the window or on its window
    #: manager's frame, or a 32-bit (ARGB) visual; opacity a compositor applies by its own rules
    #: is not seen. Best effort.
    translucent: bool = False


@dataclass(frozen=True)
class UserInput:
    """Snapshot used to notice the human taking over."""

    cursor: tuple[int, int]
    escape_down: bool = False


@dataclass(frozen=True)
class ElementInfo:
    """What the accessibility layer knows about the control under a point (best effort)."""

    name: str
    role: str  # e.g. "Button", "Edit", "Hyperlink", "MenuItem"; "" if unknown
    rect: Rect | None = None
    value: str | None = None
    enabled: bool = True
    is_password: bool = False
    #: What kind of item a list entry is, as the accessibility layer words it (Explorer:
    #: "アプリケーション", "ショートカット", "Windows バッチ ファイル", "PDF ドキュメント" ...);
    #: best effort, "" if unknown. The safety policy uses it to tell programs from documents
    #: when Explorer hides file name extensions.
    item_type: str = ""
    #: The access key (mnemonic) that presses this control, as the accessibility layer reports it
    #: ("Alt+N", "N"); "" if unknown. A name such as "保存しない(N)" shows it as well.
    access_key: str = ""


class DesktopBackend(ABC):
    """Thin, synchronous desktop primitives. All methods may block briefly."""

    #: short identifier: "windows", "x11", "fake"
    name: str = "base"

    #: True when windows excluded via the UI's capture-exclusion never appear in ``capture``
    supports_capture_exclusion: bool = False

    # ------------------------------------------------------------------ screen
    @abstractmethod
    def monitors(self) -> list[Monitor]:
        """All monitors, primary first is not required; ``index`` identifies them."""

    @abstractmethod
    def capture(self, rect: Rect) -> "Image.Image":
        """Grab ``rect`` (physical px) as an RGB image of exactly rect.width x rect.height."""

    @abstractmethod
    def cursor_pos(self) -> tuple[int, int]:
        ...

    @abstractmethod
    def poll_user_input(self) -> UserInput:
        """Pointer position and whether Esc is physically held.

        Unlike every other method this one is called from a *second* thread (the
        takeover watchdog), so it must be thread-safe and must never block.
        """

    # ------------------------------------------------------------------- mouse
    @abstractmethod
    def move(self, x: int, y: int) -> None:
        """Move the pointer, generating real mouse-move input."""

    @abstractmethod
    def mouse_down(self, button: MouseButton = "left") -> None:
        """Press ``button`` where the pointer is.

        Like ``scroll``, ``key_down`` and ``type_text``, it may refuse with ``BackendError`` and
        send nothing where the input would not do what the caller checked it for: the Windows
        backend refuses while the user holds Ctrl, Alt, Shift or Win, and also once they let go
        of one they held for more than a moment, as the screen may have changed meanwhile.
        Releases (``mouse_up``, ``key_up``) are never refused for that, nor is Esc while a button
        the agent pressed is down, which cancels a drag before the button is let go.
        """

    @abstractmethod
    def mouse_up(self, button: MouseButton = "left") -> None:
        ...

    @abstractmethod
    def scroll(self, dx: int, dy: int) -> None:
        """Scroll at the current pointer position by wheel notches.

        ``dy > 0`` scrolls the content down (towards the end of the document),
        ``dx > 0`` scrolls right.
        """

    # ---------------------------------------------------------------- keyboard
    @abstractmethod
    def key_down(self, key: str) -> None:
        """Press a key given by its canonical name from ``hayate.desktop.keys``."""

    @abstractmethod
    def key_up(self, key: str) -> None:
        ...

    @abstractmethod
    def type_text(self, text: str) -> None:
        """Type literal text as Unicode key events (no shortcuts, layout independent).

        ``"\\n"`` presses Enter and ``"\\t"`` presses Tab.
        """

    def prepare_input(self) -> None:
        """Keys are about to be sent to whatever has the keyboard focus.

        A backend makes sure here that keys will mean what they say: an input method that is
        switched on is switched off (which also ends a conversion the user left unfinished),
        and what was changed is remembered for ``restore_input``. Best effort, never raises.
        """

    def restore_input(self) -> None:
        """Undo what ``prepare_input`` changed. Called when a request ends, however it ends."""

    # --------------------------------------------------------------- clipboard
    @abstractmethod
    def get_clipboard_text(self) -> str | None:
        ...

    @abstractmethod
    def set_clipboard_text(self, text: str) -> None:
        ...

    def clipboard_is_private(self, is_protected: Callable[[WindowInfo], bool] | None = None) -> bool:
        """Whether the clipboard content must not be handed to the model.

        True when the content is marked as not to be recorded (on Windows the formats
        ``ExcludeClipboardContentFromMonitorProcessing`` or ``CanIncludeInClipboardHistory`` = 0,
        which password managers set), or, when ``is_protected`` is given, when the window that
        owns the clipboard is one it calls protected (the caller passes the safety policy's
        block-list test, which the backend does not know). Best effort, never raises; the base
        implementation knows nothing and returns False.
        """
        return False

    def clipboard_sequence(self) -> int | None:
        """A number that changes whenever the clipboard content changes (Windows:
        ``GetClipboardSequenceNumber``), so that the caller can tell whether a copy key really
        copied something. None when the backend cannot tell (the base implementation)."""
        return None

    # ----------------------------------------------------------------- windows
    @abstractmethod
    def list_windows(self) -> list[WindowInfo]:
        """Visible top-level application windows, front-most first.

        The Alt+Tab-like list: what the model is told about and what ``focus_window`` picks
        from. Owned windows (dialogs, pop-up menus) and tool windows are left out.
        """

    def all_windows(self) -> list[WindowInfo]:
        """Every visible top-level window, front-most first, with its process name.

        Unlike ``list_windows`` this includes owned windows (dialogs, pop-up menus) and tool
        windows, so that a dialog or tray pop-up of a protected application can be found and
        blanked out even when its main window is minimised. Used for masking and for "is this
        point inside a protected window" tests only; never shown to the model. The base
        implementation returns ``list_windows()``.
        """
        return self.list_windows()

    @abstractmethod
    def foreground_window(self) -> WindowInfo | None:
        ...

    @abstractmethod
    def focus_window(self, handle: int) -> bool:
        """Bring a window to the front (restoring it if minimised). True on success."""

    # ------------------------------------------------------------------- shell
    @abstractmethod
    def open_target(self, target: str) -> None:
        """Open an app name, file, folder, URL or URI with the OS shell.

        ``target`` is one item, never a command line: it is not split into a program and
        arguments. It is read as the safety policy reads it: the blanks around it go, and so
        does a pair of double or single quotes around it, as often as there is one ('"a b.txt"'
        is a b.txt). A double quote left inside anything but a URL or URI is refused with
        ``BackendError`` and nothing is opened: the policy judged the target without it, and a
        file of the quoted name could exist. What it is decides what may be opened:

        - A path: a separator anywhere or a leading "~"; on Windows also a drive letter ("C:")
          and a UNC or "//host" path (on X11 only "/" separates). Only what exists there after
          the OS has normalised the path opens: an existing folder as that very folder, an
          existing file as that very file. A program whose name merely extends the path (the
          shell runs "C:\\x\\setup.exe" for "C:\\x\\setup", even when "C:\\x\\setup" is a
          folder) is never run. Where nothing exists, ``BackendError("Nothing exists at …")``
          is raised without asking the shell and without trying the target as an application
          name. Whether "~" means the home folder is the platform's convention: X11 expands
          it, Windows does not (there "~\\x" is a folder called "~" in the current directory).
        - A bare name (no drive, no separator): Windows hands it to the shell and then looks
          among the applications of the Start menu; X11 looks for a program of that name on
          PATH and then for a file of that name in the current directory.
        - A URL or URI with a scheme of 2 to 32 characters ("https:", "mailto:",
          "ms-settings:"): handed to the shell as it is, also where a file of that very name
          exists (on X11, where a file name may hold a colon, "./memo:1.txt" opens that file).

        Raises ``BackendError`` if nothing can be opened, also for an empty target and one with
        a NUL character.
        """

    # ----------------------------------------------------------- accessibility
    def element_at(self, x: int, y: int) -> ElementInfo | None:
        """Accessibility info for the control at a point, or None when unavailable.

        Must return within a fraction of a second even if the target app is hung.
        """
        return None

    def focused_element(self) -> ElementInfo | None:
        """Accessibility info for the control that has keyboard focus, or None."""
        return None

    def access_key_controls(self) -> list[ElementInfo] | None:
        """The controls a letter or Alt+letter can press right now: the buttons, check boxes and
        menu items of an open menu, or else of the foreground window, each with its name and
        ``access_key``. For the safety check of access keys; best effort, must return quickly.

        A list is complete: ``[]`` means a search ran to its end and found nothing such a key can
        press. None means "not known": the accessibility layer cannot be used on this machine,
        there is no window to search, or the search ran out of time, failed, found too many
        controls or did not reach the menu that has the focus; the policy then asks before a key
        press that may choose an access key. The base implementation, for backends without any
        accessibility layer (X11), returns ``[]``."""
        return []

    def double_click_limits(self) -> tuple[float, int, int]:
        """(seconds, width, height): two presses of the left button at most this far apart in
        time, the second inside a width x height px box around the first, are one double click
        for the system (Windows: ``GetDoubleClickTime``, ``SM_CXDOUBLECLK``,
        ``SM_CYDOUBLECLK``). The base implementation gives the Windows defaults."""
        return (0.5, 4, 4)

    # -------------------------------------------------------------- privileges
    def is_elevated(self) -> bool:
        """Whether the assistant itself runs with raised rights (Windows: an elevated token, as
        after 「管理者として実行」), so that the app can warn the user.

        Then nothing keeps the agent's input out of programs that run as administrator (Windows
        blocks input into those only for programs without raised rights), and what
        ``open_target`` starts gets the raised rights too, without a UAC prompt. Behaviour does
        not change with it. Known from the start: cheap, never raises, and may be called from
        any thread. The base implementation returns False.
        """
        return False

    # --------------------------------------------------------------- lifecycle
    def close(self) -> None:
        """Release OS resources. Safe to call more than once."""

    # ----------------------------------------------------------------- helpers
    def virtual_rect(self) -> Rect:
        mons = self.monitors()
        left = min(m.rect.left for m in mons)
        top = min(m.rect.top for m in mons)
        right = max(m.rect.right for m in mons)
        bottom = max(m.rect.bottom for m in mons)
        return Rect(left, top, right - left, bottom - top)

    def monitor_at(self, x: int, y: int) -> Monitor:
        mons = self.monitors()
        for m in mons:
            if m.rect.contains(x, y):
                return m
        for m in mons:
            if m.primary:
                return m
        return mons[0]

    def primary_monitor(self) -> Monitor:
        mons = self.monitors()
        for m in mons:
            if m.primary:
                return m
        return mons[0]
