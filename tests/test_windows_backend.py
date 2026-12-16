"""The Windows backend on a real Windows desktop.

Windows only and, like the other desktop checks, only with ``HAYATE_DESKTOP_TESTS=1``: the
checks use the real pointer, keyboard and clipboard (GitHub's Windows machines run them; on
a PC, keep your hands off meanwhile). Targets are Qt widgets in small always-on-top windows
of this process, so a check can compare what a widget received with what the backend sent.

The backend lives on one worker thread, as in the app, while the test thread keeps Qt's
event loop turning: a widget only receives input while events are processed.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterator

import pytest
from PySide6.QtCore import QByteArray, QMimeData, QPoint, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from hayate.desktop import win32
from hayate.desktop.base import BackendError, Rect, UserInput, WindowInfo
from hayate.desktop.keys import NAMED_KEYS
from hayate.desktop.windows import WindowsBackend

pytestmark = [
    pytest.mark.windows,
    pytest.mark.desktop,
    pytest.mark.skipif(sys.platform != "win32", reason="needs a Windows desktop"),
    pytest.mark.skipif(os.environ.get("HAYATE_DESKTOP_TESTS") != "1", reason="moves the real pointer; set HAYATE_DESKTOP_TESTS=1"),
]

ROOT = Path(__file__).resolve().parents[1]
WM_CLOSE = 0x0010
BUTTONS = {Qt.MouseButton.LeftButton: "left", Qt.MouseButton.RightButton: "right", Qt.MouseButton.MiddleButton: "middle"}
PRIVACY_FORMATS = ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard")

#: Named keys that do nothing in an empty widget, with the key Qt must report for each.
HARMLESS_KEYS = {
    "enter": Qt.Key.Key_Return, "esc": Qt.Key.Key_Escape, "space": Qt.Key.Key_Space, "backspace": Qt.Key.Key_Backspace,
    "delete": Qt.Key.Key_Delete, "insert": Qt.Key.Key_Insert, "home": Qt.Key.Key_Home, "end": Qt.Key.Key_End,
    "pageup": Qt.Key.Key_PageUp, "pagedown": Qt.Key.Key_PageDown, "up": Qt.Key.Key_Up, "down": Qt.Key.Key_Down,
    "left": Qt.Key.Key_Left, "right": Qt.Key.Key_Right, "f2": Qt.Key.Key_F2, "f9": Qt.Key.Key_F9,
}  # fmt: skip


# ----------------------------------------------------------------------------- helpers
def pump(seconds: float = 0.0) -> None:
    """Let Qt process events for ``seconds`` (at least once)."""
    deadline = time.monotonic() + seconds
    while True:
        QApplication.processEvents()
        if time.monotonic() >= deadline:
            return
        time.sleep(0.005)


def wait_until(condition: Callable[[], Any], what: str, timeout: float = 3.0, got: Callable[[], Any] | None = None) -> Any:
    """Process Qt events until ``condition`` holds; returns its value. ``got`` describes a failure."""
    deadline = time.monotonic() + timeout
    while True:
        QApplication.processEvents()
        value = condition()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}" + (f"; got {got()!r}" if got else ""))
        time.sleep(0.01)


class Worker:
    """The backend's thread. ``call`` keeps Qt alive while the backend works."""

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="backend")

    def call(self, function: Callable[..., Any], *args: Any, timeout: float = 40.0) -> Any:
        future = self._pool.submit(function, *args)
        deadline = time.monotonic() + timeout
        while not future.done():
            QApplication.processEvents()
            if time.monotonic() > deadline:
                raise AssertionError(f"{getattr(function, '__name__', function)} did not return")
            time.sleep(0.002)
        return future.result()

    def close(self) -> None:
        self._pool.shutdown(wait=True)


def to_physical(screen: Any, x: float, y: float) -> tuple[int, int]:
    """Qt's device-independent position on ``screen`` -> the physical pixel the backend calls it."""
    origin, ratio = screen.geometry().topLeft(), screen.devicePixelRatio()
    return (round((x - origin.x()) * ratio) + origin.x(), round((y - origin.y()) * ratio) + origin.y())


def screen_rect(widget: QWidget) -> Rect:
    """Where a widget is on the screen, in physical pixels."""
    screen = widget.screen()
    top_left = widget.mapToGlobal(QPoint(0, 0))
    bottom_right = widget.mapToGlobal(QPoint(widget.width(), widget.height()))
    left, top = to_physical(screen, top_left.x(), top_left.y())
    right, bottom = to_physical(screen, bottom_right.x(), bottom_right.y())
    return Rect(left, top, right - left, bottom - top)


def near(point: tuple[int, int], wanted: tuple[int, int], slack: int = 1) -> bool:
    """Equal up to the rounding between Qt's scaled coordinates and physical pixels."""
    return abs(point[0] - wanted[0]) <= slack and abs(point[1] - wanted[1]) <= slack


def note(text: str) -> None:
    """Record a fact about this desktop for whoever reads the run (CI shows these with the results)."""
    with Path(os.environ.get("HAYATE_DESKTOP_NOTES", "desktop-notes.txt")).open("a", encoding="utf-8") as notes:
        notes.write(text.rstrip() + "\n")


class Recorder(QWidget):
    """Remembers the mouse and key events it receives."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple] = []
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(240, 140)

    def _mouse(self, kind: str, event: Any) -> None:
        position = event.globalPosition()
        self.events.append((kind, BUTTONS.get(event.button(), ""), to_physical(self.screen(), position.x(), position.y())))

    def mousePressEvent(self, event: Any) -> None:
        self._mouse("press", event)

    def mouseReleaseEvent(self, event: Any) -> None:
        self._mouse("release", event)

    def mouseDoubleClickEvent(self, event: Any) -> None:
        self._mouse("double", event)

    def mouseMoveEvent(self, event: Any) -> None:
        self._mouse("move", event)

    def enterEvent(self, event: Any) -> None:
        self._mouse("enter", event)

    def contextMenuEvent(self, event: Any) -> None:
        event.accept()  # a right click must not open anything

    def keyPressEvent(self, event: Any) -> None:
        if not event.isAutoRepeat():
            keypad = bool(event.modifiers() & Qt.KeyboardModifier.KeypadModifier)
            self.events.append(("key", event.key(), keypad))

    def of(self, *kinds: str) -> list[tuple]:
        return [event for event in self.events if event[0] in kinds]


class Colour(QWidget):
    """A flat block of one colour to look for in a screen capture."""

    def __init__(self, rgb: tuple[int, int, int]) -> None:
        super().__init__()
        self._colour = QColor(*rgb)
        self.setMinimumSize(200, 120)

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), self._colour)
        painter.end()


def give_focus(widget: QWidget) -> None:
    widget.setFocus()
    wait_until(widget.hasFocus, "the widget to get the keyboard focus")


def click(backend: Any, worker: Worker, point: tuple[int, int], button: str = "left", times: int = 1) -> None:
    worker.call(backend.move, *point)
    for _ in range(times):
        worker.call(backend.mouse_down, button)
        try:
            pump(0.02)
        finally:
            worker.call(backend.mouse_up, button)
        pump(0.02)


def tap(backend: Any, worker: Worker, *keys: str) -> None:
    """Press ``keys`` together, modifiers first, and release them in reverse order."""
    held: list[str] = []
    try:
        for key in keys:
            worker.call(backend.key_down, key)
            held.append(key)
        pump(0.02)
    finally:
        for key in reversed(held):
            worker.call(backend.key_up, key)


def poll_from_another_thread(backend: Any) -> UserInput:
    """What the takeover watchdog would see: it does not run on the backend's thread."""
    seen: list[UserInput] = []
    thread = threading.Thread(target=lambda: seen.append(backend.poll_user_input()))
    thread.start()
    thread.join(5)
    assert seen, "poll_user_input did not return"
    return seen[0]


def close_window(handle: int) -> None:
    """Ask a window of another program to close, as its close button would."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
    user32.PostMessageW.restype = ctypes.c_int
    user32.PostMessageW(handle, WM_CLOSE, 0, 0)


def top_level_windows() -> set[int]:
    """Every top-level window there is, shown or not, on another virtual desktop or not."""
    handles: set[int] = set()

    @win32.WNDENUMPROC
    def collect(window: int, _data: int) -> int:
        handles.add(window)
        return 1

    win32.user32().EnumWindows(collect, 0)
    return handles


def create_shortcut(path: Path, target: str) -> bool:
    """Write a .lnk file the way installers do (through the Windows Script Host)."""
    script = "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:HAYATE_LNK); $s.TargetPath = $env:HAYATE_LNK_TARGET; $s.Save()"
    environment = dict(os.environ, HAYATE_LNK=str(path), HAYATE_LNK_TARGET=target)
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return False
    return path.exists()


# ---------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="module")
def app() -> QApplication:
    return QApplication.instance() or QApplication(sys.argv[:1])


@pytest.fixture(scope="module")
def worker(app: QApplication) -> Iterator[Worker]:
    worker = Worker()
    yield worker
    worker.close()


@pytest.fixture(scope="module")
def backend(worker: Worker) -> Iterator[Any]:
    backend = worker.call(WindowsBackend)
    yield backend
    worker.call(backend.close)


@pytest.fixture(autouse=True)
def nothing_stays_pressed(backend: Any, worker: Worker) -> Iterator[None]:
    """Whatever a check does, it must not leave a key down on the machine."""
    yield
    for key in list(backend._held):
        try:
            worker.call(backend.key_up, key)
        except BackendError:
            pass


@pytest.fixture
def make_window(app: QApplication, backend: Any, worker: Worker) -> Iterator[Callable[..., QWidget]]:
    """Shows small always-on-top windows in front of everything; closes them afterwards."""
    windows: list[QWidget] = []

    def make(*widgets: QWidget, title: str = "", position: tuple[int, int] = (40, 40)) -> QWidget:
        window = QWidget()
        window.setWindowTitle(title or f"hayate-check-{uuid.uuid4().hex[:8]}")
        window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        layout = QVBoxLayout(window)
        for widget in widgets:
            layout.addWidget(widget)
        window.move(*position)
        window.resize(420, 300)
        window.show()
        windows.append(window)
        wait_until(lambda: window.windowHandle() is not None and window.windowHandle().isExposed(), "the window to appear")
        assert worker.call(backend.focus_window, int(window.winId())), "the window did not come to the front"
        wait_until(window.isActiveWindow, "the window to become active")
        pump(0.3)  # the opening animation still blends the window with what is behind it
        return window

    yield make
    for window in windows:
        window.close()
        window.deleteLater()
    pump(0.05)


@pytest.fixture
def keep_clipboard(backend: Any, worker: Worker) -> Iterator[None]:
    """Put back what was on the clipboard, pictures included: on a PC its owner may still want it."""
    try:
        before = worker.call(backend.save_clipboard)
    except BackendError:
        before = None
    yield
    if before is not None:
        try:
            worker.call(backend.restore_clipboard, before)
        except BackendError:
            pass


@pytest.fixture
def new_notepads(backend: Any, worker: Worker) -> Iterator[Callable[[], list[WindowInfo]]]:
    """A function listing the Notepad windows opened since; they are closed afterwards."""
    before = {window.handle for window in worker.call(backend.list_windows)}

    def opened() -> list[WindowInfo]:
        listed = worker.call(backend.list_windows)
        return [window for window in listed if window.handle not in before and window.app.lower() == "notepad.exe"]

    yield opened
    for window in opened():
        close_window(window.handle)
    try:
        wait_until(lambda: not opened(), "Notepad to close", timeout=15)
    except AssertionError:
        pass  # leaving a window behind is not worth failing a check that passed


# ------------------------------------------------------------------------------ screen
def test_the_process_is_per_monitor_dpi_aware(backend, worker):
    assert backend.dpi_awareness in ("per_monitor_v2", "per_monitor")
    assert backend.process_dpi_awareness == backend.dpi_awareness  # no compatibility setting: nothing to correct
    assert worker.call(win32.ensure_dpi_awareness) == backend.dpi_awareness  # asking again changes nothing
    assert backend.name == "windows"


#: A process of its own whose DPI awareness is set below per-monitor before anything else, as
#: the high-DPI compatibility setting of python(w).exe does. Reports what its backend sees as JSON.
DPI_CHILD = """
import ctypes
import json
import os
import threading

check = json.loads(os.environ["HAYATE_DPI_CHECK"])
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SetProcessDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
user32.SetProcessDpiAwarenessContext.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetSystemMetrics.restype = ctypes.c_int
locked = bool(user32.SetProcessDpiAwarenessContext(check["context"]))  # before any window exists
report = {"locked": locked, "error": ctypes.get_last_error(), "scaled": [user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)]}

from hayate.desktop.base import Rect
from hayate.desktop.windows import WindowsBackend


def box(rect):
    return None if rect is None else [rect.left, rect.top, rect.width, rect.height]


backend = WindowsBackend()
try:
    report["awareness"] = [backend.process_dpi_awareness, backend.dpi_awareness]
    report["monitors"] = [[box(monitor.rect), monitor.scale] for monitor in backend.monitors()]
    report["virtual"] = box(backend.virtual_rect())
    report["cursor"] = list(backend.cursor_pos())
    seen = []
    watchdog = threading.Thread(target=lambda: seen.append(backend.poll_user_input()))  # the process's awareness
    watchdog.start()
    watchdog.join(10)
    report["polled"] = list(seen[0].cursor) if seen else None
    element = backend.element_at(*check["button"])
    report["element"] = None if element is None else [element.role, element.name, box(element.rect)]
    x, y = check["block"]
    report["colour"] = list(backend.capture(Rect(x - 4, y - 4, 8, 8)).getpixel((4, 4)))
    backend.move(*check["target"])
    report["moved"] = list(backend.cursor_pos())
finally:
    backend.close()
print(json.dumps(report))
"""


@pytest.mark.parametrize("context, locked_as", [(-1, "unaware"), (-2, "system")])
def test_a_process_below_per_monitor_dpi_awareness_still_works_in_physical_pixels(backend, worker, make_window, tmp_path, context, locked_as):
    """The backend of a process held below per-monitor awareness makes its own thread per-monitor
    aware: monitors, pointer, the takeover watchdog's look at it, UI Automation and capture all in
    the physical pixels of this (per-monitor aware) process. On a scaled monitor every one of
    them would be off without that; at 100 % the check only shows that the correction works."""
    button, block = QPushButton("拡大率の確認"), Colour((255, 0, 128))
    make_window(button, block, position=(500, 300))  # far enough from (0, 0) that scaled points miss it
    area = worker.call(backend.primary_monitor).rect
    spot = (area.left + area.width * 3 // 4, area.top + area.height * 3 // 4)  # beyond a scaled-down screen
    target = (area.left + area.width // 4 + 7, area.top + area.height * 3 // 4 - 5)
    before = worker.call(backend.cursor_pos)
    worker.call(backend.move, *spot)
    check = {"context": context, "button": screen_rect(button).center, "block": screen_rect(block).center, "target": target}
    output, errors = tmp_path / "report.json", tmp_path / "errors.txt"
    environment = dict(os.environ, HAYATE_DPI_CHECK=json.dumps(check), PYTHONPATH=os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])))
    script = tmp_path / "dpi_child.py"
    script.write_text(DPI_CHILD, encoding="utf-8")
    try:
        with output.open("w", encoding="utf-8") as out, errors.open("w", encoding="utf-8") as err:
            child = subprocess.Popen([sys.executable, str(script)], cwd=ROOT, env=environment, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            deadline = time.monotonic() + 60
            while child.poll() is None:  # this process answers the child's UI Automation questions meanwhile
                if time.monotonic() > deadline:
                    child.kill()
                    pytest.fail("the process with a lower DPI awareness did not finish")
                pump(0.05)
        assert child.returncode == 0, errors.read_text(encoding="utf-8")
        report = json.loads(output.read_text(encoding="utf-8").strip().splitlines()[-1])  # comtypes may print before it
        moved_to = worker.call(backend.cursor_pos)
    finally:
        worker.call(backend.move, *before)
    if not report["locked"] or report["awareness"][0] in win32.PER_MONITOR_AWARENESS:
        pytest.skip(f"the DPI awareness of a new process could not be set to {locked_as} (error {report['error']}): {report['awareness']}")
    note(
        f"A process locked to DPI {locked_as} sees a primary screen of {report['scaled'][0]}x{report['scaled'][1]} "
        f"(physically {area.width}x{area.height}); its backend reports {report['awareness']} (process, thread)"
    )
    assert report["awareness"][1] in win32.PER_MONITOR_AWARENESS
    monitors = worker.call(backend.monitors)
    assert report["monitors"] == [[[m.rect.left, m.rect.top, m.rect.width, m.rect.height], m.scale] for m in monitors]
    whole = worker.call(backend.virtual_rect)
    assert report["virtual"] == [whole.left, whole.top, whole.width, whole.height]
    assert tuple(report["cursor"]) == spot
    assert report["polled"] is not None and tuple(report["polled"]) == spot  # no false takeover from a scaled look
    assert all(abs(channel - wanted) <= 2 for channel, wanted in zip(report["colour"], (255, 0, 128))), report["colour"]
    assert tuple(report["moved"]) == target and moved_to == target
    # What the safety checks see before a click: the control under the very point that is clicked.
    if report["element"] is None and worker.call(backend.element_at, *screen_rect(button).center) is None:
        pytest.skip("UI Automation gave no answer on this machine")
    assert report["element"] is not None, "UI Automation gave no answer in the process with a lower DPI awareness"
    role, name, rect = report["element"]
    assert (role, name) == ("Button", "拡大率の確認"), report["element"]
    assert rect is not None and Rect(*rect).contains(*screen_rect(button).center), (rect, screen_rect(button))


def test_monitors_match_the_screens_qt_reports(backend, worker, app):
    monitors = worker.call(backend.monitors)
    assert len(monitors) == len(QGuiApplication.screens())
    assert [monitor.index for monitor in monitors] == list(range(len(monitors)))
    assert [monitor.primary for monitor in monitors] == [True] + [False] * (len(monitors) - 1)
    assert all(monitor.name and monitor.rect.area > 0 for monitor in monitors)
    primary, screen = monitors[0], QGuiApplication.primaryScreen()
    ratio = screen.devicePixelRatio()
    assert (primary.rect.left, primary.rect.top) == (0, 0)
    assert abs(primary.rect.width - screen.geometry().width() * ratio) <= 2
    assert abs(primary.rect.height - screen.geometry().height() * ratio) <= 2
    assert primary.scale == pytest.approx(ratio, abs=0.01)
    whole = worker.call(backend.virtual_rect)
    assert all(whole.intersection(monitor.rect) == monitor.rect for monitor in monitors)


def test_capture_returns_the_pixels_of_the_requested_area(backend, worker, make_window):
    colour = (255, 0, 128)
    block = Colour(colour)
    make_window(block)
    area = screen_rect(block)
    inner = Rect(area.left + 4, area.top + 4, area.width - 8, area.height - 8)

    def is_block(image: Any) -> bool:
        return all(abs(low - wanted) <= 2 and abs(high - wanted) <= 2 for (low, high), wanted in zip(image.getextrema(), colour))

    def captured() -> Any:
        image = worker.call(backend.capture, inner)
        return image if is_block(image) else None

    image = wait_until(captured, "the colour block to show in the capture")
    assert (image.mode, image.size) == ("RGB", (inner.width, inner.height))

    monitor = worker.call(backend.monitor_at, *area.center)
    screen = worker.call(backend.capture, monitor.rect)
    assert (screen.mode, screen.size) == ("RGB", (monitor.rect.width, monitor.rect.height))
    inside = Rect(inner.left - monitor.rect.left, inner.top - monitor.rect.top, inner.width, inner.height)
    assert is_block(screen.crop((inside.left, inside.top, inside.right, inside.bottom)))
    above = screen.getpixel((inside.center[0], inside.top - 10))  # in the window's margin, 6 px above the block
    assert max(abs(channel - wanted) for channel, wanted in zip(above, colour)) > 40, above

    with pytest.raises(BackendError):
        worker.call(backend.capture, Rect(0, 0, 0, 10))


# ----------------------------------------------------------------------------- pointer
def test_the_pointer_lands_exactly_where_it_is_sent(backend, worker):
    area = worker.call(backend.primary_monitor).rect
    before = worker.call(backend.cursor_pos)
    points = [(area.left, area.top), (area.right - 1, area.bottom - 1), (area.left, area.bottom - 1), area.center]
    points += [(area.left + x, area.top + y) for y in (1, area.height // 3, area.height - 2) for x in range(3, area.width, 97)]
    points += [(area.left + x, area.top + area.height // 2) for x in range(area.width // 2, area.width // 2 + 48)]
    try:
        for point in points:
            worker.call(backend.move, *point)
            assert worker.call(backend.cursor_pos) == point
            assert poll_from_another_thread(backend).cursor == point
    finally:
        worker.call(backend.move, *before)


def test_moving_the_pointer_is_real_mouse_input(backend, worker, make_window):
    recorder = Recorder()
    window = make_window(recorder)
    area = screen_rect(recorder)
    # The pointer starts below the window, wherever an earlier check left it: a window that
    # appears under a resting pointer is told so without any input.
    outside = (area.left + 12, screen_rect(window).bottom + 30)
    worker.call(backend.move, *outside)
    wait_until(lambda: worker.call(backend.cursor_pos) == outside, "the pointer to wait below the window")
    pump(0.1)
    recorder.events.clear()
    arrival = (area.left + 12, area.top + 12)
    worker.call(backend.move, *arrival)
    # Qt on Windows reports the move that brings the pointer into its window as "entered" only.
    wait_until(
        lambda: any(near(event[2], arrival) for event in recorder.of("enter", "move")),
        "the pointer to arrive in the window",
        got=lambda: recorder.of("enter", "move")[-3:],
    )
    for point in (area.center, (area.right - 12, area.bottom - 12)):
        worker.call(backend.move, *point)
        wait_until(
            lambda point=point: any(near(event[2], point) for event in recorder.of("move")),
            f"a mouse-move event at {point}",
            got=lambda: recorder.of("enter", "move")[-3:],
        )


def test_left_right_middle_and_double_clicks(backend, worker, make_window, app):
    recorder = Recorder()
    make_window(recorder)
    point = screen_rect(recorder).center
    apart = app.doubleClickInterval() / 1000 + 0.15  # longer than this and two clicks are not a double click

    def clicks() -> list[tuple[str, str]]:
        return [(kind, button) for kind, button, _position in recorder.of("press", "release", "double")]

    for button in ("left", "right", "middle"):
        recorder.events.clear()
        click(backend, worker, point, button)
        wait_until(lambda: clicks() == [("press", button), ("release", button)], f"a {button} click", got=clicks)
        assert all(near(position, point) for _kind, _button, position in recorder.of("press", "release"))
        pump(apart)

    recorder.events.clear()
    click(backend, worker, point, times=2)
    wanted = [("press", "left"), ("release", "left"), ("double", "left"), ("release", "left")]
    wait_until(lambda: clicks() == wanted, "a double click", got=clicks)

    with pytest.raises(BackendError):
        worker.call(backend.mouse_down, "side")


def test_double_click_limits_are_the_systems(backend, worker, app):
    seconds, width, height = worker.call(backend.double_click_limits)
    assert seconds == app.doubleClickInterval() / 1000  # Qt asks GetDoubleClickTime too
    box = worker.call(lambda: (win32.user32().GetSystemMetrics(36), win32.user32().GetSystemMetrics(37)))
    assert (width, height) == box and 0.1 <= seconds <= 5 and 1 <= width <= 64 and 1 <= height <= 64
    system_dpi = ctypes.WinDLL("user32").GetDpiForSystem()
    note(f"Double click: {seconds} s, {width} x {height} px at the system DPI {system_dpi}")


def test_the_wheel_scrolls_content_in_the_documented_directions(backend, worker, make_window):
    edit = QPlainTextEdit()
    edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    edit.setPlainText("\n".join(f"{row:03d} " + "wide " * 80 for row in range(200)))
    make_window(edit)
    vertical, horizontal = edit.verticalScrollBar(), edit.horizontalScrollBar()
    assert vertical.maximum() > 0 and horizontal.maximum() > 0 and (vertical.value(), horizontal.value()) == (0, 0)
    worker.call(backend.move, *screen_rect(edit.viewport()).center)

    worker.call(backend.scroll, 0, 1)
    wait_until(lambda: vertical.value() > 0, "the text to scroll down")
    down = vertical.value()
    worker.call(backend.scroll, 0, -1)
    wait_until(lambda: vertical.value() < down, "the text to scroll back up")
    assert horizontal.value() == 0

    worker.call(backend.scroll, 1, 0)
    wait_until(lambda: horizontal.value() > 0, "the text to scroll right")
    right = horizontal.value()
    worker.call(backend.scroll, -1, 0)
    wait_until(lambda: horizontal.value() < right, "the text to scroll back left")


# ---------------------------------------------------------------------------- keyboard
@pytest.mark.parametrize(
    "text, shown",
    [
        ("Hello, World! (1+1=2) #@~^`|\\", "Hello, World! (1+1=2) #@~^`|\\"),
        ("日本語のテキスト、全角　スペース。ｶﾀｶﾅ①", "日本語のテキスト、全角　スペース。ｶﾀｶﾅ①"),
        ("one\ntwo\r\nthree\tend\r", "one\ntwo\nthree\tend"),
        ("".join(chr(0x3042 + index % 80) for index in range(330)), "".join(chr(0x3042 + index % 80) for index in range(330))),
    ],
    ids=["ascii", "japanese", "newlines-and-tabs", "longer-than-one-batch"],
)
def test_text_is_typed_exactly_as_given(backend, worker, make_window, text, shown):
    edit = QPlainTextEdit()
    make_window(edit)
    give_focus(edit)
    worker.call(backend.type_text, text)
    wait_until(lambda: edit.toPlainText() == shown, "the typed text to arrive", timeout=10, got=edit.toPlainText)


@pytest.mark.parametrize(
    "text",
    [
        "😀👍 𠮷野家",  # arrived as "😀👍𠮷 野家" before the backend waited for the keys in front
        "a😀b👍c 𠮷x😀",
        "家族👨‍👩‍👧 旗🇯🇵 心❤️ 終わり",  # joined emoji, a flag, a variation selector
        "x" * 150 + "😀 tail\n𩸽",  # right after a full SendInput call, and after Enter
    ],
    ids=["after-a-space", "between-letters", "sequences", "after-a-full-batch"],
)
def test_characters_outside_the_basic_plane_arrive_whole_and_in_order(backend, worker, make_window, text):
    edit = QPlainTextEdit()
    make_window(edit)
    give_focus(edit)
    worker.call(backend.type_text, text)
    wait_until(lambda: edit.toPlainText() == text, "the text with emoji to arrive", timeout=10, got=edit.toPlainText)


def test_shortcuts_select_and_copy(backend, worker, make_window, keep_clipboard):
    text = "copy me 複写"
    edit = QPlainTextEdit(text)
    make_window(edit)
    give_focus(edit)
    worker.call(backend.set_clipboard_text, "")
    tap(backend, worker, "ctrl", "a")
    wait_until(lambda: edit.textCursor().selectedText() == text, "Ctrl+A to select everything", got=edit.toPlainText)
    tap(backend, worker, "ctrl", "c")
    wait_until(lambda: worker.call(backend.get_clipboard_text) == text, "Ctrl+C to copy the selection")
    assert edit.toPlainText() == text  # nothing was typed into the field


def test_printable_keys_follow_the_keyboard_layout(backend, worker, make_window):
    field = QLineEdit()
    make_window(field)
    give_focus(field)
    for key in ("a", "7", "?", "!", "/", "-", "~", "{", "space", "z"):
        tap(backend, worker, key)
    # Caps Lock may be on: only the case of the letters depends on it
    wait_until(lambda: field.text().lower() == "a7?!/-~{ z", "the keys to arrive", got=field.text)
    field.clear()
    tap(backend, worker, "shift", "?")  # Shift is already held by the assistant: no second one
    tap(backend, worker, "shift", "a")
    wait_until(lambda: field.text().lower() == "?a", "the shifted keys to arrive", got=field.text)

    for unknown in ("nosuchkey", "", "あ"):
        with pytest.raises(BackendError):
            worker.call(backend.key_down, unknown)
    pump(0.1)
    assert field.text().lower() == "?a"


def test_every_named_key_resolves_to_its_virtual_key(backend, worker):
    for name in sorted(NAMED_KEYS):
        press = worker.call(backend._plan_press, name)
        virtual_key, extended = win32.KEY_TABLE[name]
        assert press.shift is None, name
        assert (press.down.ki.wVk, press.up.ki.wVk) == (virtual_key, virtual_key), name
        assert bool(press.down.ki.dwFlags & win32.KEYEVENTF_EXTENDEDKEY) == extended, name
        assert press.up.ki.dwFlags == press.down.ki.dwFlags | win32.KEYEVENTF_KEYUP, name
    scan_codes = {name: worker.call(backend._plan_press, name).down.ki.wScan for name in ("enter", "esc", "left", "f1", "printscreen")}
    assert scan_codes == {"enter": 0x1C, "esc": 0x01, "left": 0x4B, "f1": 0x3B, "printscreen": 0x37}


def test_harmless_named_keys_arrive_as_the_right_keys(backend, worker, make_window):
    recorder = Recorder()
    make_window(recorder)
    give_focus(recorder)
    for name, qt_key in HARMLESS_KEYS.items():
        recorder.events.clear()
        tap(backend, worker, name)
        # the keypad flag would mean that an arrow or editing key went out without its extended bit
        wait_until(lambda: recorder.of("key") == [("key", qt_key, False)], f"the {name} key", got=lambda: recorder.of("key"))


class Imm:
    """The open status of an input method, through the classic IMM interface, from the thread that owns it."""

    WM_IME_CONTROL, IMC_GETOPENSTATUS, IMC_SETOPENSTATUS = 0x0283, 0x0005, 0x0006

    def __init__(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.imm32 = ctypes.WinDLL("imm32", use_last_error=True)
        self.user32.LoadKeyboardLayoutW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint)
        self.user32.LoadKeyboardLayoutW.restype = ctypes.c_void_p
        self.user32.ActivateKeyboardLayout.argtypes = (ctypes.c_void_p, ctypes.c_uint)
        self.user32.ActivateKeyboardLayout.restype = ctypes.c_void_p
        self.user32.GetKeyboardLayout.argtypes = (ctypes.c_uint32,)
        self.user32.GetKeyboardLayout.restype = ctypes.c_void_p
        self.user32.SendMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
        self.user32.SendMessageW.restype = ctypes.c_ssize_t
        self.imm32.ImmGetDefaultIMEWnd.argtypes = (ctypes.c_void_p,)
        self.imm32.ImmGetDefaultIMEWnd.restype = ctypes.c_void_p

    def is_open(self, ime: int) -> bool:
        return bool(self.user32.SendMessageW(ime, self.WM_IME_CONTROL, self.IMC_GETOPENSTATUS, 0))

    def set_open(self, ime: int, on: bool) -> None:
        self.user32.SendMessageW(ime, self.WM_IME_CONTROL, self.IMC_SETOPENSTATUS, int(on))


def test_an_input_method_that_is_on_is_off_while_the_assistant_types_and_on_again_afterwards(backend, worker, make_window):
    field = QLineEdit()
    window = make_window(field)
    give_focus(field)
    imm = Imm()
    previous = imm.user32.GetKeyboardLayout(0)
    japanese = imm.user32.LoadKeyboardLayoutW("00000411", 1)  # KLF_ACTIVATE: for this thread, which owns the window
    ime = imm.imm32.ImmGetDefaultIMEWnd(int(window.winId())) if japanese else None
    if not ime:
        imm.user32.ActivateKeyboardLayout(previous, 0)
        pytest.skip("no Japanese keyboard layout or input method window on this machine")
    was_open = imm.is_open(ime)
    try:
        imm.set_open(ime, False)
        could_close = not imm.is_open(ime)
        imm.set_open(ime, True)
        if not (could_close and imm.is_open(ime)):
            pytest.skip("the input method here does not keep an open status")
        worker.call(backend.prepare_input)
        assert not imm.is_open(ime), "prepare_input left the input method on"
        worker.call(backend.type_text, "abc")
        wait_until(lambda: field.text() == "abc", "the typed text to arrive", got=field.text)
        with pytest.raises(BackendError):
            worker.call(backend.key_down, "nosuchkey")  # the request ends with an error
        assert not imm.is_open(ime)  # off until the request is over
        worker.call(backend.restore_input)  # what the app does when a request ends, however it ends
        assert imm.is_open(ime), "restore_input did not switch the input method on again"
        worker.call(backend.restore_input)
        assert imm.is_open(ime)
    finally:
        imm.set_open(ime, was_open)
        imm.user32.ActivateKeyboardLayout(previous, 0)


# -------------------------------------------------------------------------- user input
def test_poll_user_input_from_a_second_thread(backend, worker, make_window):
    recorder = Recorder()
    make_window(recorder)
    give_focus(recorder)  # the Esc below goes to this window and nowhere else
    point = screen_rect(recorder).center
    worker.call(backend.move, *point)
    assert poll_from_another_thread(backend) == UserInput(point, False)
    worker.call(backend.key_down, "esc")
    try:
        wait_until(lambda: poll_from_another_thread(backend).escape_down, "the held Esc key to be seen")
    finally:
        worker.call(backend.key_up, "esc")
    wait_until(lambda: not poll_from_another_thread(backend).escape_down, "the released Esc key to be seen")


# --------------------------------------------------------------------------- clipboard
def test_clipboard_round_trip_with_other_programs(backend, worker, app, keep_clipboard):
    for text in ("plain", "日本語のテキスト 😀", "two\r\nlines", ""):
        worker.call(backend.set_clipboard_text, text)
        assert worker.call(backend.get_clipboard_text) == text
    worker.call(backend.set_clipboard_text, "Qtが読む文")
    wait_until(lambda: app.clipboard().text() == "Qtが読む文", "Qt to see the text the backend set")
    app.clipboard().setText("Qtが書いた文")
    wait_until(lambda: worker.call(backend.get_clipboard_text) == "Qtが書いた文", "the backend to see the text Qt set")

    picture = QImage(4, 4, QImage.Format.Format_RGB32)
    picture.fill(QColor(10, 20, 30))
    app.clipboard().setImage(picture)
    wait_until(lambda: worker.call(backend.get_clipboard_text) is None, "a clipboard without text to read as None")


def test_clipboard_text_is_marked_as_not_for_history_or_cloud(backend, worker, keep_clipboard):
    worker.call(backend.set_clipboard_text, "hayate check")
    user32 = win32.user32()
    for name in PRIVACY_FORMATS:
        assert user32.IsClipboardFormatAvailable(user32.RegisterClipboardFormatW(name)), name
    assert user32.IsClipboardFormatAvailable(win32.CF_UNICODETEXT)


def test_a_picture_on_the_clipboard_survives_a_paste_of_the_assistants_text(backend, worker, app, keep_clipboard):
    colour = QColor(200, 30, 90)
    picture = QImage(64, 48, QImage.Format.Format_RGB32)
    picture.fill(colour)
    copied = QMimeData()
    copied.setImageData(picture)
    copied.setHtml("<b>太字</b>の説明")
    copied.setText("絵の説明")
    app.clipboard().setMimeData(copied)
    wait_until(lambda: worker.call(backend.get_clipboard_text) == "絵の説明", "Qt's picture and text on the clipboard")

    saved = worker.call(backend.save_clipboard)
    assert saved is not None and "説明" not in repr(saved)
    worker.call(backend.set_clipboard_text, "the assistant's text, pasted")
    wait_until(lambda: app.clipboard().image().isNull(), "the text to take the picture's place")
    worker.call(backend.restore_clipboard, saved)

    def picture_back() -> bool:
        image = app.clipboard().image()
        return not image.isNull() and image.size() == picture.size() and image.pixelColor(10, 10) == colour

    wait_until(picture_back, "the picture to come back", got=lambda: app.clipboard().image().size())
    assert worker.call(backend.get_clipboard_text) == "絵の説明"
    assert "太字" in app.clipboard().mimeData().html()
    user32 = win32.user32()
    for name in PRIVACY_FORMATS:  # put back, it must not show up in the clipboard history a second time
        assert user32.IsClipboardFormatAvailable(user32.RegisterClipboardFormatW(name)), name


def test_the_clipboard_tells_protected_content_from_the_assistants_own(backend, worker, app, keep_clipboard):
    worker.call(backend.set_clipboard_text, "the assistant's text")
    assert worker.call(backend.clipboard_is_private) is False  # although it carries the markers of private content
    assert worker.call(backend.clipboard_is_private, lambda window: True) is False

    app.clipboard().setText("copied in this process")
    wait_until(lambda: worker.call(backend.get_clipboard_text) == "copied in this process", "Qt's copy on the clipboard")
    owners: list[WindowInfo] = []

    def ours(window: WindowInfo) -> bool:
        owners.append(window)
        return window.pid == os.getpid()

    assert worker.call(backend.clipboard_is_private) is False
    assert worker.call(backend.clipboard_is_private, ours) is True
    note(f"Clipboard owner after a copy in Qt: class {owners[0].class_name!r} of {owners[0].app!r}")

    def paste_and_put_back() -> None:  # the executor around a Ctrl+V: its text, then the user's text again
        before = worker.call(backend.get_clipboard_text)
        worker.call(backend.set_clipboard_text, "pasted by the assistant\n")
        worker.call(backend.set_clipboard_text, before)

    paste_and_put_back()
    assert worker.call(backend.get_clipboard_text) == "copied in this process"
    assert worker.call(backend.clipboard_is_private, ours) is True  # still the protected window's text

    def copy_marked() -> None:  # as a password manager copies
        marked = QMimeData()
        marked.setText("hunter2")
        marked.setData('application/x-qt-windows-mime;value="ExcludeClipboardContentFromMonitorProcessing"', QByteArray(b"\0\0\0\0"))
        app.clipboard().setMimeData(marked)
        user32 = win32.user32()
        token = user32.RegisterClipboardFormatW("HayateClipboardContent")  # on whatever the backend put there

        def copied() -> bool:
            return worker.call(backend.get_clipboard_text) == "hunter2" and not user32.IsClipboardFormatAvailable(token)

        wait_until(copied, "the marked copy on the clipboard")

    copy_marked()
    assert worker.call(backend.clipboard_is_private) is True
    paste_and_put_back()
    assert worker.call(backend.get_clipboard_text) == "hunter2"
    assert worker.call(backend.clipboard_is_private) is True  # put back as private as it was

    copy_marked()
    saved = worker.call(backend.save_clipboard)
    worker.call(backend.set_clipboard_text, "pasted by the assistant")
    assert worker.call(backend.clipboard_is_private) is False
    worker.call(backend.restore_clipboard, saved)
    assert worker.call(backend.get_clipboard_text) == "hunter2"
    assert worker.call(backend.clipboard_is_private) is True  # put back exactly as private as it was


def test_clipboard_sequence_changes_with_every_copy_and_only_then(backend, worker, app, keep_clipboard):
    """For telling whether a copy key really copied."""
    worker.call(backend.set_clipboard_text, "一回目")
    first = worker.call(backend.clipboard_sequence)
    assert isinstance(first, int) and first > 0
    assert worker.call(backend.get_clipboard_text) == "一回目"
    assert worker.call(backend.clipboard_sequence) == first  # reading is no change
    worker.call(backend.set_clipboard_text, "一回目")
    second = worker.call(backend.clipboard_sequence)
    assert second != first  # the same text copied again is a copy too
    app.clipboard().setText("Qtのコピー")
    wait_until(lambda: worker.call(backend.clipboard_sequence) != second, "Qt's copy to change the number")
    note(f"Clipboard sequence numbers: {first}, then {second} after the backend copied again")


# ----------------------------------------------------------------------------- windows
def test_windows_are_listed_described_and_brought_to_the_front(backend, worker, make_window):
    tag = uuid.uuid4().hex[:8]
    first = make_window(Recorder(), title=f"hayate-check 一番 {tag}")
    second = make_window(Recorder(), title=f"hayate-check 二番 {tag}", position=(150, 130))
    first_handle, second_handle = int(first.winId()), int(second.winId())
    own_names = {PureWindowsPath(path).name.lower() for path in (sys.executable, getattr(sys, "_base_executable", sys.executable))}

    def ours() -> list[WindowInfo]:
        return [window for window in worker.call(backend.list_windows) if window.handle in (first_handle, second_handle)]

    listed = ours()
    assert [window.handle for window in listed] == [second_handle, first_handle]  # front-most first
    assert [window.foreground for window in listed] == [True, False]
    for info, window in zip(listed, (second, first)):
        assert info.title == window.windowTitle() and "QWindow" in info.class_name
        assert info.pid == os.getpid() and info.app.lower() in own_names
        assert not info.minimized and not info.maximized
        client, ratio = screen_rect(window), window.screen().devicePixelRatio()
        assert info.rect.intersection(client) == client  # the frame surrounds the client area ...
        assert info.rect.width <= client.width + 40 * ratio and info.rect.height <= client.height + 80 * ratio  # ... closely

    front = worker.call(backend.foreground_window)
    assert (front.handle, front.title, front.foreground, front.pid) == (second_handle, second.windowTitle(), True, os.getpid())

    assert worker.call(backend.focus_window, first_handle) is True
    wait_until(first.isActiveWindow, "the first window to become active")
    assert worker.call(backend.foreground_window).handle == first_handle
    assert [window.handle for window in ours()] == [first_handle, second_handle]

    second.showMinimized()
    wait_until(lambda: [window.minimized for window in ours() if window.handle == second_handle] == [True], "the minimised window")
    assert worker.call(backend.focus_window, second_handle) is True
    wait_until(lambda: second.isActiveWindow() and not second.isMinimized(), "the minimised window to come back")
    assert [(window.handle, window.minimized) for window in ours()] == [(second_handle, False), (first_handle, False)]

    second.showMaximized()
    wait_until(lambda: [window.maximized for window in ours() if window.handle == second_handle] == [True], "the maximised window")
    second.showNormal()

    assert worker.call(backend.focus_window, 0) is False
    assert worker.call(backend.focus_window, 0x7FFFFFF0) is False  # no such window


def test_all_windows_also_lists_dialogs_and_tool_windows(backend, worker, make_window):
    main = make_window(Recorder())
    dialog = QDialog(main)  # owned by the main window
    dialog.setWindowTitle(f"hayate-check dialog {uuid.uuid4().hex[:8]}")
    tool = QWidget(None, Qt.WindowType.Tool)
    tool.setWindowTitle(f"hayate-check tool {uuid.uuid4().hex[:8]}")
    try:
        for window, position in ((dialog, (80, 80)), (tool, (520, 80))):
            window.resize(240, 120)
            window.move(*position)
            window.show()
            wait_until(lambda: window.windowHandle() is not None and window.windowHandle().isExposed(), "a window to appear")
        handles = {int(main.winId()), int(dialog.winId()), int(tool.winId())}
        assert [w.handle for w in worker.call(backend.list_windows) if w.handle in handles] == [int(main.winId())]
        everything = [w for w in worker.call(backend.all_windows) if w.handle in handles]
        assert {w.handle for w in everything} == handles
        for info in everything:
            assert info.pid == os.getpid() and info.app and "QWindow" in info.class_name and info.rect.area, info
        assert {w.title for w in everything} == {main.windowTitle(), dialog.windowTitle(), tool.windowTitle()}
        note("all_windows: " + ", ".join(f"{w.title!r} ({w.class_name})" for w in everything))
    finally:
        dialog.close()
        tool.close()
        tool.deleteLater()


def set_layered(handle: int, alpha: int, flags: int) -> None:
    """Make a window layered with SetLayeredWindowAttributes, as a program that fades its window does."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowLongW.argtypes, user32.GetWindowLongW.restype = (ctypes.c_void_p, ctypes.c_int), ctypes.c_long
    user32.SetWindowLongW.argtypes, user32.SetWindowLongW.restype = (ctypes.c_void_p, ctypes.c_int, ctypes.c_long), ctypes.c_long
    user32.SetLayeredWindowAttributes.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ubyte, ctypes.c_uint32)
    user32.SetLayeredWindowAttributes.restype = ctypes.c_int
    user32.SetWindowLongW(handle, win32.GWL_EXSTYLE, user32.GetWindowLongW(handle, win32.GWL_EXSTYLE) | win32.WS_EX_LAYERED)
    assert user32.SetLayeredWindowAttributes(handle, 0x00FF00FF, alpha, flags), ctypes.get_last_error()


def test_translucent_windows_are_reported_as_such(backend, worker, make_window):
    """A window that lets what is behind it show through hides no protected window behind it."""
    faded, plain, opaque, keyed = (make_window(Recorder(), position=(40 + 60 * i, 40 + 40 * i)) for i in range(4))
    faded.setWindowOpacity(0.5)  # Qt makes the window layered with an alpha of 128
    set_layered(int(opaque.winId()), 255, win32.LWA_ALPHA)  # layered, but fully opaque
    set_layered(int(keyed.winId()), 255, win32.LWA_ALPHA | win32.LWA_COLORKEY)  # magenta shows what is behind
    # Frameless with a transparent background: Qt draws it with UpdateLayeredWindow, and then
    # GetLayeredWindowAttributes cannot tell anything.
    drawn = QWidget(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
    drawn.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    drawn.resize(200, 120)
    drawn.move(400, 300)
    drawn.show()
    try:
        wait_until(lambda: drawn.windowHandle() is not None and drawn.windowHandle().isExposed(), "the frameless window to appear")
        windows = {"faded": faded, "plain": plain, "opaque": opaque, "keyed": keyed, "drawn": drawn}

        def translucency() -> dict[str, bool | None]:
            seen = {window.handle: window.translucent for window in worker.call(backend.all_windows)}
            return {name: seen.get(int(window.winId())) for name, window in windows.items()}

        wanted = {"faded": True, "plain": False, "opaque": False, "keyed": True, "drawn": True}
        wait_until(lambda: translucency() == wanted, "the windows to be described as layered as they are", got=translucency)
        faded.setWindowOpacity(1.0)  # Qt drops the layered style again
        wait_until(lambda: translucency()["faded"] is False, "the faded window to count as opaque again", got=translucency)
    finally:
        drawn.close()
        drawn.deleteLater()
        pump(0.05)


# ------------------------------------------------------------------------------- shell
def test_open_target_starts_notepad(backend, worker, new_notepads):
    worker.call(backend.open_target, "notepad")
    opened = wait_until(new_notepads, "a Notepad window", timeout=30)
    assert opened[0].title and opened[0].pid != os.getpid()


def test_open_target_rejects_what_does_not_exist(backend, worker):
    name = f"hayate-no-such-thing-{uuid.uuid4().hex[:8]}"
    with pytest.raises(BackendError, match="Could not find anything named"):
        worker.call(backend.open_target, name)
    with pytest.raises(BackendError, match="Nothing exists at"):
        worker.call(backend.open_target, f"C:\\{name}\\missing.txt")
    with pytest.raises(BackendError, match="Nothing exists at"):  # the quotes around it go, as the safety policy drops them
        worker.call(backend.open_target, f'"C:\\{name}\\missing.txt"')
    with pytest.raises(BackendError, match="has quotes inside it"):  # the policy judged it without them
        worker.call(backend.open_target, f'"C:\\{name}"\\missing.txt')
    for blank in ("   ", '" "'):
        with pytest.raises(BackendError, match="the target is empty"):
            worker.call(backend.open_target, blank)


def close_explorer_view(backend: Any, worker: Worker, window: WindowInfo, existing: set[int], showing: Callable[[Any], bool]) -> None:
    """Close what Explorer opened: a window of its own, or the tab it added to a window that was open already."""
    if window.handle not in existing:
        close_window(window.handle)
    elif worker.call(backend.focus_window, window.handle):  # the user's window: only the folder's tab goes
        front = worker.call(backend.foreground_window)
        if front is not None and front.handle == window.handle and showing(front):
            tap(backend, worker, "ctrl", "w")


def test_open_target_opens_a_folder_and_never_the_program_named_like_it(backend, worker, tmp_path):
    """BYP-01 and V3-02 on a real shell: for C:\\x\\setup it would run C:\\x\\setup.bat, which lies next to the folder."""
    name = f"hayate-setup-{uuid.uuid4().hex[:8]}"
    trap = '@echo ran > "%~dp0the-batch-file-ran.txt"\r\n'
    markers = [tmp_path / "the-batch-file-ran.txt", tmp_path / "lonely" / "the-batch-file-ran.txt"]
    (tmp_path / "lonely").mkdir()
    (tmp_path / "lonely" / f"{name}.bat").write_text(trap, encoding="ascii")
    for target in (str(tmp_path / "lonely" / name), str(tmp_path / "lonely" / name) + "\\", str(tmp_path / "lonely" / name) + "\\."):
        with pytest.raises(BackendError, match="Nothing exists at"):  # only the batch file is there
            worker.call(backend.open_target, target)

    for index, suffix in enumerate(("", "\\")):
        # A folder of its own each time, with the batch file next to it: the window of the first
        # one may still be closing, and on Windows 2022 the second open probably went to it once.
        shown = f"{name}-{index}"
        (tmp_path / shown).mkdir()
        (tmp_path / f"{shown}.bat").write_text(trap, encoding="ascii")
        target = str(tmp_path / shown) + suffix

        def showing(found: Any, shown: str = shown) -> bool:  # Windows 11 adds " - File Explorer" to the folder name
            return found is not None and (found.title == shown or found.title.startswith(shown + " - "))

        def explorer(showing: Callable[[Any], bool] = showing) -> WindowInfo | None:
            return next((window for window in worker.call(backend.list_windows) if showing(window)), None)

        existing = top_level_windows()
        worker.call(backend.open_target, target)
        window = wait_until(explorer, f"the Explorer window of {target}", timeout=30)
        try:
            pump(2.0)  # what the batch file would have written by now
            assert not any(marker.exists() for marker in markers), f"{target} ran the batch file next to the folder"
            note(f"open_target({target!r}) showed the folder as {window.title!r}" + (" in a new tab" if window.handle in existing else ""))
        finally:
            close_explorer_view(backend, worker, window, existing, showing)
        try:
            wait_until(lambda: explorer() is None, "the folder's window to close", timeout=10)
        except AssertionError:
            pass  # leaving a window behind is not worth failing a check that passed
    assert not any(marker.exists() for marker in markers)


def test_open_target_finds_a_start_menu_shortcut_by_its_japanese_name(backend, worker, new_notepads, tmp_path, monkeypatch):
    programs = tmp_path / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "ハヤテ"
    programs.mkdir(parents=True)
    notepad = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "notepad.exe")
    plain = tmp_path / "shortcut.lnk"  # the Script Host did not write the Japanese name on an English Windows
    if not create_shortcut(plain, notepad):
        pytest.skip("could not create a shortcut file on this machine")
    plain.rename(programs / "ハヤテ試験用メモ帳.lnk")
    monkeypatch.setenv("AppData", str(tmp_path))  # the per-user Start menu, for this check only
    worker.call(backend.open_target, "ハヤテ試験用メモ帳")
    wait_until(new_notepads, "Notepad, opened through the shortcut", timeout=30)


def test_start_menu_applications_are_listed_and_open_through_the_apps_folder(backend, worker, new_notepads):
    backend._start_apps_until = 0.0  # ask now: an earlier check may have got no answer, and that is kept for a while
    entries = worker.call(backend._start_app_entries)
    assert entries, "PowerShell's Get-StartApps returned nothing usable; the captured log says why"
    assert all(name and target.startswith("shell:AppsFolder\\") for name, target in entries)
    notepad = [target for _name, target in entries if target.lower().endswith(("\\notepad.exe", "microsoft.windowsnotepad_8wekyb3d8bbwe!app"))]
    if not notepad:
        pytest.skip("Notepad is not among the Start-menu applications here")
    assert worker.call(backend._shell_execute, notepad[0]) == 0
    wait_until(new_notepads, "Notepad, opened through the apps folder", timeout=30)


# ----------------------------------------------------------------------- accessibility
def test_ui_automation_names_the_button_under_a_point(backend, worker, make_window):
    button = QPushButton("保存する")
    make_window(button)
    area = screen_rect(button)
    element = worker.call(backend.element_at, *area.center)
    if element is None:
        pytest.skip("UI Automation gave no answer on this machine")
    assert (element.role, element.name) == ("Button", "保存する")
    assert element.enabled and not element.is_password and element.value is None
    assert element.rect is not None and element.rect.contains(*area.center)


def test_ui_automation_reads_a_field_but_never_a_password(backend, worker, make_window):
    field, secret = QLineEdit("見える値"), QLineEdit("hunter2")
    field.setAccessibleName("宛先")
    secret.setAccessibleName("暗証")
    secret.setEchoMode(QLineEdit.EchoMode.Password)
    make_window(field, secret)
    shown = worker.call(backend.element_at, *screen_rect(field).center)
    hidden = worker.call(backend.element_at, *screen_rect(secret).center)
    if shown is None or hidden is None:
        pytest.skip("UI Automation gave no answer on this machine")
    assert (shown.role, shown.name, shown.value, shown.is_password) == ("Edit", "宛先", "見える値", False)
    assert (hidden.role, hidden.is_password, hidden.value) == ("Edit", True, None)

    give_focus(field)
    focused = worker.call(backend.focused_element)
    if focused is None:
        pytest.skip("UI Automation did not report the focused control")
    assert (focused.role, focused.name) == ("Edit", "宛先")


def timed_access_key_search(backend: Any, worker: Worker, took: list[float]) -> list[tuple[str, str, str]] | None:
    """(role, name, access key) of what ``access_key_controls`` reports, None for "not known"; the
    time it took goes to ``took``."""
    started = time.monotonic()
    found = worker.call(backend.access_key_controls)
    took.append(round(time.monotonic() - started, 3))
    return None if found is None else [(control.role, control.name, control.access_key) for control in found]


def let_access_key_searches_finish() -> None:
    for thread in threading.enumerate():
        if thread.name == "hayate-access-keys":
            thread.join(10)


MESSAGE_BOX = "import ctypes, sys; ctypes.windll.user32.MessageBoxW(None, '変更を保存しますか?', sys.argv[1], 0x3 | 0x10000 | 0x40000)"


def test_access_key_controls_of_a_dialog_come_in_time(backend, worker):
    """The buttons that Alt+Y or Alt+N would press in a message box of another program (Yes, No, Cancel)."""
    if worker.call(backend._uia_client) is None:
        pytest.skip("UI Automation is unavailable on this machine")
    title = f"hayate-keys-{uuid.uuid4().hex[:8]}"
    child = subprocess.Popen([sys.executable, "-c", MESSAGE_BOX, title])  # MB_YESNOCANCEL, in front of everything
    took: list[float] = []
    box: WindowInfo | None = None
    try:

        def shown() -> WindowInfo | None:
            return next((window for window in worker.call(backend.all_windows) if window.title == title), None)

        box = wait_until(shown, "the message box", timeout=30)
        assert worker.call(backend.focus_window, box.handle), "the message box did not come to the front"
        controls: list[tuple[str, str, str]] = []
        deadline = time.monotonic() + 10
        while not any(key for _role, _name, key in controls) and time.monotonic() < deadline:
            controls = timed_access_key_search(backend, worker, took) or []  # None: not known yet, ask again
            pump(0.2)
        note(f"Access keys of a message box: {controls}; the searches took {took} s")
        keys = {key[-1:].casefold() for role, _name, key in controls if role == "Button" and key}
        assert {"y", "n"} <= keys, controls  # "&Yes" and "&No", or はい(&Y) and いいえ(&N)
        assert max(took) < 1.0  # the budget holds, whatever UI Automation does
    finally:
        if box is not None:
            close_window(box.handle)  # the message box answers Cancel
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        let_access_key_searches_finish()


BROWSERS = {"chrome": r"Google\Chrome\Application\chrome.exe", "edge": r"Microsoft\Edge\Application\msedge.exe"}
BROWSER_FLAGS = (
    "--no-first-run", "--no-default-browser-check", "--disable-search-engine-choice-screen",
    "--disable-features=Translate,TranslateUI,PrivacySandboxSettings4,msEdgeWelcomePage", "--hide-crash-restore-bubble",
    "--new-window", "--window-position=80,60", "--window-size=820,620",
)  # fmt: skip


def installed_browser(browser: str) -> str | None:
    installed = [os.path.join(base, BROWSERS[browser]) for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")) if base]
    return next((path for path in installed if os.path.exists(path)), None)


ACCESS_KEY_PAGE = (
    '<!doctype html><html lang="ja" translate="no"><head><meta charset="utf-8"><meta name="google" content="notranslate">'
    "<title>{title}</title></head><body>"
    '<button accesskey="s">保存</button> <button accesskey="n">保存しない</button> <button>キャンセル</button>'
    '<label><input type="checkbox" accesskey="a">次回から確認しない</label><div>{filler}</div></body></html>'
)


@pytest.mark.parametrize("browser", sorted(BROWSERS))
def test_access_key_controls_of_a_browser_page_come_in_time(backend, worker, tmp_path, browser):
    """A page with a few buttons is searched within the budget; a page with thousands is given up on in time."""
    if worker.call(backend._uia_client) is None:
        pytest.skip("UI Automation is unavailable on this machine")
    executable = installed_browser(browser)
    if executable is None:
        pytest.skip(f"{browser} is not installed")
    tag = f"hayate-keys-{uuid.uuid4().hex[:8]}"
    small, large = tmp_path / "small.html", tmp_path / "large.html"
    small.write_text(ACCESS_KEY_PAGE.format(title=f"{tag}-small", filler=""), encoding="utf-8")
    large.write_text(ACCESS_KEY_PAGE.format(title=f"{tag}-large", filler=" ".join(f"<button>ボタン {i}</button>" for i in range(3000))), encoding="utf-8")
    flags = [f"--user-data-dir={tmp_path / 'profile'}", *BROWSER_FLAGS]
    process = subprocess.Popen([executable, *flags, small.as_uri()])
    second: subprocess.Popen | None = None
    try:

        def shown(prefix: str) -> WindowInfo | None:
            return next((window for window in worker.call(backend.list_windows) if window.title.startswith(prefix)), None)

        window = wait_until(lambda: shown(f"{tag}-small"), f"{browser} to show the small page", timeout=60)
        worker.call(backend.focus_window, window.handle)
        took: list[float] = []
        controls: list[tuple[str, str, str]] = []
        deadline = time.monotonic() + 20
        while not any(name == "保存しない" for _role, name, _key in controls) and time.monotonic() < deadline:
            controls = timed_access_key_search(backend, worker, took) or []  # the first look makes Chromium build its tree
            pump(0.3)
        note(f"{browser}, access keys of a small page: {controls}; the searches took {took} s")
        assert {("Button", "保存"), ("Button", "保存しない"), ("Button", "キャンセル")} <= {(role, name) for role, name, _key in controls}
        assert max(took) < 1.0

        second = subprocess.Popen([executable, *flags, large.as_uri()])  # another window of the running browser
        window = wait_until(lambda: shown(f"{tag}-large"), f"{browser} to show the large page", timeout=60)
        worker.call(backend.focus_window, window.handle)
        pump(1.0)
        took, counts = [], []
        for _ in range(8):
            found = timed_access_key_search(backend, worker, took)
            counts.append(None if found is None else len(found))
            pump(0.5)
        note(f"{browser}, a page with 3000 buttons: {counts} controls reported (None: not known) by searches that took {took} s")
        assert max(took) < 1.0  # given up on after the budget, never waited for
    finally:
        for started in (process, second):
            if started is not None:
                subprocess.run(["taskkill", "/PID", str(started.pid), "/T", "/F"], capture_output=True)
        let_access_key_searches_finish()


BUTTON_PAGE = (
    '<!doctype html><html lang="ja" translate="no"><head><meta charset="utf-8"><meta name="google" content="notranslate">'
    "<title>{title}</title><style>html, body {{ margin: 0; height: 100%; }} "
    "button {{ position: fixed; left: 0; top: 0; width: 100vw; height: 100vh; font-size: 40px; }}</style></head>"
    "<body><button>送信する</button></body></html>"
)


@pytest.mark.parametrize("browser", sorted(BROWSERS))
def test_the_first_look_at_a_freshly_opened_browser_page_finds_its_button(backend, worker, tmp_path, caplog, browser):
    """Chromium builds its accessibility tree only once asked; the first look-up must find the button all the same.

    Before a click the app looks up the control under the pointer, and asks before pressing
    a button called 送信する. A browser that has only just opened is the hard case.
    """
    if worker.call(backend._uia_client) is None:
        pytest.skip("UI Automation is unavailable on this machine")
    executable = installed_browser(browser)
    if executable is None:
        pytest.skip(f"{browser} is not installed")
    title = f"hayate-uia-{uuid.uuid4().hex[:8]}"
    page = tmp_path / "page.html"
    page.write_text(BUTTON_PAGE.format(title=title), encoding="utf-8")
    process = subprocess.Popen([executable, f"--user-data-dir={tmp_path / 'profile'}", *BROWSER_FLAGS, page.as_uri()])
    try:

        def shown() -> WindowInfo | None:
            return next((window for window in worker.call(backend.list_windows) if window.title.startswith(title)), None)

        window = wait_until(shown, f"{browser} to show the page", timeout=60)
        worker.call(backend.focus_window, window.handle)
        window = shown() or window
        spot = (window.rect.left + window.rect.width * 2 // 5, window.rect.top + window.rect.height * 7 // 10)
        caplog.set_level(logging.DEBUG, logger="hayate.desktop.win_uia")
        started = time.monotonic()
        element = worker.call(backend.element_at, *spot)
        took = time.monotonic() - started
        story = "; ".join(record.getMessage() for record in caplog.records if record.name == "hayate.desktop.win_uia")
        found = (element.role, element.name) if element else None
        hit = worker.call(lambda: backend._user32.WindowFromPoint(win32.POINT(*spot)))
        hit_class, hit_rect = worker.call(backend._class_name, hit), worker.call(backend._chromium_rect, hit)
        note(
            f"{browser}: the first look-up at a page that just opened (window class {hit_class!r} at the spot, {hit_rect}) "
            f"found {found} {element.rect if element else ''} in {took:.2f} s ({story or 'no second look'})"
        )
        if found != ("Button", "送信する"):
            later = None
            deadline = time.monotonic() + 15
            while later is None and time.monotonic() < deadline:
                pump(0.25)
                again = worker.call(backend.element_at, *spot)
                if again is not None and (again.role, again.name) == ("Button", "送信する"):
                    later = time.monotonic() - started
            note(f"{browser}: asked again and again, the button was found after {later if later is None else round(later, 2)} s")
            pytest.fail(f"{browser}: the first look-up found {found}; asked again, the button was there after {later} s")
    finally:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)


def test_explorer_entries_report_what_kind_of_item_they_are(backend, worker, tmp_path):
    folder = tmp_path / f"hayate-check-{uuid.uuid4().hex[:8]}"
    folder.mkdir()
    (folder / "tool.bat").write_text("@echo off\r\n", encoding="ascii")
    (folder / "notes.txt").write_text("notes\r\n", encoding="ascii")
    existing = top_level_windows()
    launcher = subprocess.Popen(["explorer.exe", str(folder)])  # hands the folder to the running Explorer

    def showing(found: WindowInfo | None) -> bool:
        # The folder name is unique; Windows 11 adds " - File Explorer" to it, and may open it
        # as a tab of an Explorer window that was open already: the title is that of the tab in front.
        return found is not None and (found.title == folder.name or found.title.startswith(folder.name + " - "))

    def explorer() -> WindowInfo | None:
        return next((w for w in worker.call(backend.list_windows) if showing(w)), None)

    window = wait_until(explorer, "the Explorer window", timeout=30)
    shown_in = "a tab of a window that was open already" if window.handle in existing else "a window of its own"
    note(f"Explorer showed the folder in {shown_in}")
    try:
        worker.call(backend.focus_window, window.handle)

        def find(name: str) -> tuple[tuple[int, int, int, int], list[str]] | None:
            """The box of the list entry called ``name`` and what its children say, through the backend's own UI Automation client."""
            automation = backend._uia_client()._automation
            try:
                condition = automation.CreateAndCondition(
                    automation.CreatePropertyCondition(30003, 50007),  # UIA_ControlTypePropertyId: ListItem
                    automation.CreatePropertyCondition(30005, name),  # UIA_NamePropertyId
                )
                element = automation.ElementFromHandle(window.handle).FindFirst(4, condition)  # TreeScope_Descendants
                if not element:
                    return None
                box = element.CurrentBoundingRectangle
                if box.right <= box.left:
                    return None
                children: list[str] = []
                walker = automation.ControlViewWalker
                child = walker.GetFirstChildElement(element)
                while child and len(children) < 8:
                    value = child.GetCurrentPropertyValue(30045)  # UIA_ValueValuePropertyId
                    children.append(f"{child.CurrentControlType} {child.CurrentName!r} id {child.CurrentAutomationId!r} value {value!r}")
                    child = walker.GetNextSiblingElement(child)
                return (box.left, box.top, box.right, box.bottom), children
            except Exception:  # Explorer is still filling the folder
                return None

        def entry() -> tuple[tuple[int, int, int, int], list[str]] | None:
            return worker.call(find, "tool") or worker.call(find, "tool.bat")  # extensions hidden or shown

        (left, top, right, bottom), children = wait_until(entry, "the entry of tool.bat", timeout=20)
        middle = (top + bottom) // 2
        spots = {"icon": left + 8, "name": left + 40, "middle": (left + right) // 2}
        answers = {spot: worker.call(backend.element_at, x, middle) for spot, x in spots.items()}
        note("Explorer, entry of tool.bat: " + "; ".join(
            f"{spot}: {found.role if found else None} {found.name if found else ''!r} type {found.item_type if found else ''!r}"
            for spot, found in answers.items()
        ) + "; its children: " + " | ".join(children))  # fmt: skip

        def batch(found: Any) -> bool:  # "Windows Batch File", "Windows バッチ ファイル"
            return "batch" in found.item_type.casefold() or "バッチ" in found.item_type

        for spot, found in answers.items():
            assert found is not None and found.role == "ListItem" and found.name in ("tool", "tool.bat"), (spot, found)
            assert batch(found), (spot, found)

        click(backend, worker, (spots["icon"], middle))  # selects the entry: Enter would now open it

        def focused_entry() -> Any:
            found = worker.call(backend.focused_element)
            return found if found is not None and found.role == "ListItem" else None

        focused = wait_until(focused_entry, "the entry to have the keyboard focus", timeout=5)
        assert focused.name in ("tool", "tool.bat") and batch(focused), focused
    finally:
        if window.handle not in existing:
            close_window(window.handle)
        elif worker.call(backend.focus_window, window.handle):  # the user's window: only the folder's tab goes
            front = worker.call(backend.foreground_window)
            if front is not None and front.handle == window.handle and showing(front):
                tap(backend, worker, "ctrl", "w")  # closes the tab in front
        try:
            launcher.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


# -------------------------------------------------------------------------- privileges
def test_the_backend_knows_its_privileges_and_its_desktop(backend, worker):
    is_admin = bool(ctypes.WinDLL("shell32").IsUserAnAdmin())
    assert backend._elevated is is_admin
    assert backend.is_elevated() is is_admin  # from this thread, not the backend's: what the UI asks
    assert worker.call(backend.is_elevated) is is_admin
    assert worker.call(backend._process_elevated, os.getpid()) is is_admin
    assert worker.call(backend._process_name, os.getpid()).lower().endswith(".exe")
    assert worker.call(backend._on_default_desktop) is True  # not the lock screen, not a UAC prompt


# --------------------------------------------------------------------------- lifecycle
def test_close_releases_held_keys_and_can_be_repeated(app, make_window):
    own_worker = Worker()
    try:
        backend = own_worker.call(WindowsBackend)
        make_window(Recorder())  # the Shift below goes to a window of ours
        assert own_worker.call(backend.capture, Rect(0, 0, 16, 16)).size == (16, 16)
        own_worker.call(backend.key_down, "shift")

        def shift_down() -> bool:
            return bool(win32.user32().GetAsyncKeyState(win32.VK_SHIFT) & 0x8000)

        try:
            wait_until(shift_down, "the held Shift key")
        finally:
            own_worker.call(backend.close)
        wait_until(lambda: not shift_down(), "Shift to be released by close()")
        own_worker.call(backend.close)
        assert own_worker.call(backend.element_at, 10, 10) is None
        assert own_worker.call(backend.access_key_controls) is None  # not known: no accessibility layer any more
    finally:
        own_worker.close()
