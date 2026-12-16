"""Everything that crosses between the agent's threads and the Qt GUI thread.

* ``EventBridge``: agent -> UI events, always delivered on the GUI thread.
* ``GuiCalls``: run a function on the GUI thread from a worker thread and wait for the
  result, with a timeout, so a busy or closing GUI can never hang the agent.
* ``OwnWindows``: keeps track of the app's own top-level windows (where they are, and
  that each one is excluded from screen capture).
* ``QtUiBridge``: what the action executor asks of the UI before a click and before a
  screenshot.
* ``ExclusionProbe``: proves once, on the real machine, that excluded windows really
  are missing from screenshots.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Protocol

from PySide6.QtCore import QEvent, QObject, QRect, Qt, Signal, Slot
from PySide6.QtGui import QColor, QGuiApplication, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from ..desktop.base import Rect
from . import native

if TYPE_CHECKING:
    from PIL import Image

log = logging.getLogger("hayate.bridge")

FRAME_WAIT = 0.03  # s; one composition where the compositor cannot be asked
MARKER = (255, 0, 255)  # a colour no desktop shows by accident
PROBE_SIZE = 24  # logical px, each probe window
PROBE_GUI_START_TIMEOUT = 2.0  # the first GUI call may have to wait for the event loop to start


def wait_frame() -> None:
    """Give the screen one composition to catch up with a window that moved or hid."""
    if native.is_windows():
        native.dwm_flush()
    else:
        time.sleep(FRAME_WAIT)


# ====================================================================== events
class EventBridge(QObject):
    """The ``emit`` callable handed to the agent: call it from any thread.

    ``event`` is always emitted on the GUI thread (the bridge lives there), whatever
    kind of receiver is connected to it.
    """

    event = Signal(object)
    _posted = Signal(object)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._closed = False
        self._posted.connect(self._deliver)  # queued when emitted from another thread

    def __call__(self, event: object) -> None:
        if self._closed:
            return
        try:
            self._posted.emit(event)
        except RuntimeError:  # the Qt object is already gone (late event at shutdown)
            pass

    @Slot(object)
    def _deliver(self, event: object) -> None:
        if not self._closed:
            self.event.emit(event)

    def close(self) -> None:
        """Drop every event from now on (the UI is being torn down)."""
        self._closed = True


# =================================================================== GUI calls
class _Job:
    __slots__ = ("fn", "result", "done", "cancelled", "finished")

    def __init__(self, fn: Callable[[], Any], default: Any):
        self.fn = fn
        self.result = default
        self.done = threading.Event()
        self.cancelled = False
        self.finished = False


class GuiCalls(QObject):
    """Blocking calls into the GUI thread that always come back.

    At shutdown the GUI thread waits for the agent threads to finish; a worker that
    waited for the GUI without a limit at that moment would deadlock the app.
    """

    _post = Signal(object)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._gui_thread = threading.get_ident()
        self._lock = threading.Lock()
        self._pending: set[_Job] = set()
        self._closed = False
        self._post.connect(self._run, Qt.ConnectionType.QueuedConnection)

    def call(self, fn: Callable[[], Any], *, timeout: float = 0.5, default: Any = None) -> Any:
        """Run ``fn()`` on the GUI thread and return its result.

        Returns ``default`` when the GUI does not get to it within ``timeout`` seconds,
        when ``fn`` raises, and after ``close()``. A call that timed out before it
        started is never run late.
        """
        if self._closed:
            return default
        if threading.get_ident() == self._gui_thread:
            return self._invoke(fn, default)
        job = _Job(fn, default)
        with self._lock:
            if self._closed:
                return default
            self._pending.add(job)
        try:
            self._post.emit(job)
        except RuntimeError:  # the Qt object is already gone
            job.done.set()
        job.done.wait(timeout)
        with self._lock:
            self._pending.discard(job)
            if not job.finished:
                job.cancelled = True
                return default
            return job.result

    def close(self) -> None:
        """Make every waiting and future call return its default at once."""
        with self._lock:
            self._closed = True
            waiting = list(self._pending)
        for job in waiting:
            job.done.set()

    @Slot(object)
    def _run(self, job: _Job) -> None:
        with self._lock:
            if job.cancelled or self._closed:
                return
        result = self._invoke(job.fn, job.result)
        with self._lock:
            if not job.cancelled:
                job.result = result
                job.finished = True
        job.done.set()

    @staticmethod
    def _invoke(fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception:
            log.exception("call into the GUI thread failed")
            return default


# ================================================================= own windows
def _blocks_input(widget: QWidget) -> bool:
    """False for click-through windows (pointer effects), which cannot be in the way of a click."""
    return not (widget.windowFlags() & Qt.WindowType.WindowTransparentForInput)


def _panel_like(widget: QWidget) -> bool:
    """Frameless windows that should get rounded corners (not pop-ups, tool tips or effects)."""
    flags = widget.windowFlags()
    if not (flags & Qt.WindowType.FramelessWindowHint) or not _blocks_input(widget):
        return False
    return widget.windowType() in (Qt.WindowType.Window, Qt.WindowType.Dialog, Qt.WindowType.Tool)


def _native_rect(widget: QWidget) -> Rect | None:
    """Physical-pixel bounds of a top-level widget."""
    handle = int(widget.internalWinId() or 0)
    rect = native.window_rect(handle) if handle else None
    if rect is None:
        from .coords import widget_native_rect

        rect = widget_native_rect(widget)
    return rect


class OwnWindows(QObject):
    """Application-wide event filter that knows every visible top-level window of the app.

    On Windows each window is excluded from screen capture the moment it is created or
    shown (menus, tool tips, combo pop-ups and dialogs are separate windows and need it
    too). ``own_rects`` is what the agent side reads, from its own threads.
    """

    exclusion_failed = Signal()  # emitted once, the first time Windows refuses an exclusion

    _WATCHED = frozenset({
        QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.WinIdChange,
    })
    _NEW_HANDLE = frozenset({QEvent.Type.Show, QEvent.Type.WinIdChange})

    def __init__(self, parent: QObject | None = None, *, rect_of: Callable[[QWidget], Rect | None] | None = None):
        super().__init__(parent)
        self._rect_of = rect_of or _native_rect
        self._lock = threading.Lock()
        self._rects: list[Rect] = []
        self._entries: list[tuple[QWidget, Rect]] = []  # GUI thread only
        self._rect_error_logged = False
        self._app: QApplication | None = None
        self.excluded_ok = True

    def install(self, app: QApplication) -> None:
        """Start watching. Call before the first window is shown."""
        self._app = app
        app.installEventFilter(self)
        self.refresh()

    def uninstall(self) -> None:
        if self._app is not None:
            self._app.removeEventFilter(self)
            self._app = None

    # ---------------------------------------------------------------- reading
    def own_rects(self) -> list[Rect]:
        """Physical-pixel rectangles of the app's visible windows that can take a click.

        Thread-safe. Click-through effect windows are left out: they cannot be in the
        way of a click, and they are hidden before a screenshot when they would show.
        """
        with self._lock:
            return list(self._rects)

    def covering(self, points: list[tuple[int, int]]) -> list[QWidget]:
        """Visible own windows under any of the physical points (GUI thread only)."""
        return [widget for widget, rect in self._entries if any(rect.contains(x, y) for x, y in points)]

    # --------------------------------------------------------------- tracking
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if kind in self._WATCHED and watched.isWidgetType():
            try:
                self._on_widget_event(watched, kind)
            except Exception:
                log.exception("window tracking failed")
        return False

    def _on_widget_event(self, watched: QObject, kind: QEvent.Type) -> None:
        if isinstance(watched, QWidget):
            if not watched.isWindow():
                return
            if kind in self._NEW_HANDLE:
                self._prepare_native(watched)
        # A widget that is being destroyed no longer looks like a QWidget from here;
        # refresh anyway so that its rectangle goes away.
        self.refresh()

    def _prepare_native(self, widget: QWidget) -> None:
        if not native.is_windows():
            return
        handle = int(widget.internalWinId() or 0)
        if not handle:
            return
        if not native.exclude_from_capture(handle) and self.excluded_ok:
            self.excluded_ok = False
            log.warning("a window could not be excluded from screen capture")
            self.exclusion_failed.emit()
        if _panel_like(widget):
            native.round_corners(handle)

    def refresh(self) -> None:
        """Recompute the rectangles of the visible top-level windows (GUI thread)."""
        entries: list[tuple[QWidget, Rect]] = []
        for widget in QApplication.topLevelWidgets():
            if not widget.isVisible() or not _blocks_input(widget):
                continue
            rect = self._measure(widget)
            if rect is not None and rect.area > 0:
                entries.append((widget, rect))
        self._entries = entries
        with self._lock:
            self._rects = [rect for _, rect in entries]

    def _measure(self, widget: QWidget) -> Rect | None:
        try:
            return self._rect_of(widget)
        except Exception:
            if not self._rect_error_logged:
                self._rect_error_logged = True
                log.exception("could not measure a window")
            return None


# ========================================================= executor -> UI bridge
class _Panel(Protocol):
    def avoid(self, points: list[tuple[int, int]]) -> bool: ...


class _Effects(Protocol):
    def hide_now(self) -> bool: ...


class QtUiBridge:
    """The executor's ``UiBridge``. Called on the desktop worker thread; never blocks for long."""

    CLEAR_TIMEOUT = 0.4
    HIDE_TIMEOUT = 0.25

    def __init__(self, calls: GuiCalls, panel: _Panel, effects: _Effects, own: OwnWindows, *, capture_excluded: bool = False):
        self._calls = calls
        self._panel = panel
        self._effects = effects
        self._own = own
        #: True once it is proven that the app's windows never appear in screenshots.
        self.capture_excluded = capture_excluded

    def clear_points(self, points: list[tuple[int, int]]) -> None:
        """Get the app's own windows out from under the points the agent is about to use."""
        if not points:
            return
        targets = [(int(x), int(y)) for x, y in points]
        if self._calls.call(lambda: self._make_way(targets), timeout=self.CLEAR_TIMEOUT, default=False):
            wait_frame()

    def before_capture(self) -> None:
        """Hide the click ripple when it would otherwise end up in the screenshot."""
        if self.capture_excluded:
            return
        if self._calls.call(self._effects.hide_now, timeout=self.HIDE_TIMEOUT, default=False):
            wait_frame()

    def _make_way(self, points: list[tuple[int, int]]) -> bool:
        changed = bool(self._panel.avoid(points))
        if changed:
            self._own.refresh()
        for widget in self._own.covering(points):
            if widget is not self._panel:  # settings window, menu, tool tip
                widget.hide()
                changed = True
        return changed


# ============================================================= exclusion probe
class _ProbeWindow(QWidget):
    def __init__(self, flags: Qt.WindowType):
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt name)
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(*MARKER))
        painter.end()


def _fraction(image: "Image.Image", wanted: Callable[[int, int, int], bool]) -> float:
    """Share of pixels for which ``wanted(r, g, b)`` holds."""
    rgb = image.convert("RGB")
    total = rgb.width * rgb.height
    if not total:
        return 0.0
    colours = rgb.getcolors(maxcolors=total) or []  # probe images are tiny: count per colour
    return sum(count for count, (r, g, b) in colours if wanted(r, g, b)) / total


def marker_fraction(image: "Image.Image") -> float:
    """Share of pixels that have the probe's marker colour (allowing for colour management)."""
    return _fraction(image, lambda r, g, b: r >= 200 and g <= 80 and b >= 200)


def black_fraction(image: "Image.Image") -> float:
    return _fraction(image, lambda r, g, b: r < 16 and g < 16 and b < 16)


def probe_verdict(before: "Image.Image", after: "Image.Image") -> bool:
    """True when the probe windows left no trace in the screenshot.

    Two ways to fail: the marker colour is visible (not excluded at all), or the area
    turned black although it was not black before (Windows blanked the windows instead
    of removing them, which would show the model a black box).
    """
    if marker_fraction(after) > 0.02:
        return False
    return not (black_fraction(after) > 0.9 and black_fraction(before) < 0.5)


class ExclusionProbe:
    """Shows two tiny excluded windows for a moment and checks a screenshot of that spot.

    One window has the panel's window flags, the other the click-through flags of the
    pointer effects, because Windows treats layered windows differently.
    """

    PANEL_FLAGS = (
        Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.WindowDoesNotAcceptFocus
    )
    EFFECT_FLAGS = PANEL_FLAGS | Qt.WindowType.WindowTransparentForInput
    SHOW_TIMEOUT = 1.0  # a GUI thread that is busy starting up must not switch exclusion off for the whole run
    CLOSE_TIMEOUT = 0.2
    SETTLE = 0.05  # s after two compositions before the screenshot

    def __init__(
        self,
        calls: GuiCalls,
        *,
        near: Callable[[], QRect | None] | None = None,
        exclude: Callable[[int], bool] = native.exclude_from_capture,
        rect_of: Callable[[QWidget], Rect | None] | None = None,
    ):
        self._calls = calls
        self._near = near
        self._exclude = exclude
        self._rect_of = rect_of or _native_rect
        self._windows: list[_ProbeWindow] = []

    def run(self, capture: Callable[[Rect], "Image.Image"]) -> bool:
        """Call on the thread that owns the desktop backend. True = exclusion works."""
        started = time.monotonic()
        try:
            area = self._calls.call(self._create, timeout=PROBE_GUI_START_TIMEOUT)
            if area is None:
                log.warning("capture exclusion probe: the probe windows could not be prepared")
                return False
            before = capture(area)
            if not self._calls.call(self._show, timeout=self.SHOW_TIMEOUT, default=False):
                log.warning("capture exclusion probe: the probe windows could not be shown")
                return False
            wait_frame()
            wait_frame()
            time.sleep(self.SETTLE)
            after = capture(area)
        except Exception:
            log.exception("capture exclusion probe failed")
            return False
        finally:
            self._remove()
        passed = probe_verdict(before, after)
        log.info(
            "capture exclusion probe: %s in %.0f ms (marker %.0f%%, black %.0f%% -> %.0f%%)",
            "passed" if passed else "FAILED", (time.monotonic() - started) * 1000,
            marker_fraction(after) * 100, black_fraction(before) * 100, black_fraction(after) * 100,
        )
        return passed

    # ------------------------------------------------------- GUI thread parts
    def _create(self) -> Rect | None:
        origin = self._origin()
        rects: list[Rect] = []
        for index, flags in enumerate((self.PANEL_FLAGS, self.EFFECT_FLAGS)):
            window = _ProbeWindow(flags)
            self._windows.append(window)
            window.setGeometry(origin.x() + index * PROBE_SIZE, origin.y(), PROBE_SIZE, PROBE_SIZE)
            if not self._exclude(int(window.winId())):  # winId() creates the native window, still hidden
                return None
            rect = self._rect_of(window)
            if rect is None:
                return None
            rects.append(rect)
        left, top = min(r.left for r in rects), min(r.top for r in rects)
        right, bottom = max(r.right for r in rects), max(r.bottom for r in rects)
        return Rect(left, top, right - left, bottom - top)

    def _origin(self):
        """Top-left (logical px) for the probe pair: just above the panel, else a screen corner."""
        width, height = 2 * PROBE_SIZE, PROBE_SIZE
        near = self._near() if self._near is not None else None
        if near is not None and near.isValid():
            screen = QGuiApplication.screenAt(near.center()) or QGuiApplication.primaryScreen()
            available = screen.availableGeometry()
            for top in (near.top() - height - 2, near.bottom() + 3):
                spot = QRect(near.left(), top, width, height)
                if available.contains(spot):
                    return spot.topLeft()
        available = QGuiApplication.primaryScreen().availableGeometry()
        return QRect(available.right() - width - 16, available.bottom() - height - 16, width, height).topLeft()

    def _show(self) -> bool:
        for window in self._windows:
            window.show()
            # Shown windows are what gets captured: make sure the exclusion survived the show.
            if not self._exclude(int(window.winId())):
                return False
        return True

    def _remove(self) -> None:
        """Take the probe windows off the screen, whatever state the GUI thread is in."""
        if self._calls.call(self._close, timeout=self.CLOSE_TIMEOUT, default=False):
            return
        # The GUI thread was too busy (or is closing) and that call will never run. The
        # marker squares must not stay on the user's screen: deleteLater() is safe from
        # any thread and takes effect as soon as the GUI thread is free again.
        for window in list(self._windows):
            try:
                window.deleteLater()
            except RuntimeError:  # already gone
                pass

    def _close(self) -> bool:
        windows, self._windows = self._windows, []
        for window in windows:
            window.hide()
            window.deleteLater()
        return True
