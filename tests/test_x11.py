"""The X11 backend against a real X server.

These checks take over the pointer, the keyboard and the clipboard of the display in
``DISPLAY``. They therefore run on a virtual server (Xvfb) only; on any other display they
are skipped unless ``HAYATE_DESKTOP_TESTS=1`` says that taking it over is fine.

The windows being operated belong to a helper process: this file, run as a script, shows
two practice windows and reports over a pipe what reaches them. They cannot live in the
test process, where Qt already runs without a display for the other tests, and a process
of their own also reads its input while the backend is still sending, like a real
application does.

Checks that change server-wide settings (keyboard layout, Caps Lock, a left-handed mouse)
or need a display without a window manager start a private Xvfb for it.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import ctypes
import fcntl
import json
import os
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TITLE_A = "Hayate X11 練習窓 A"
TITLE_B = "Hayate X11 練習窓 B"
PATCH_COLOUR = (200, 30, 90)


def _show_practice_windows() -> int:
    """Body of the helper process: JSON commands on stdin, one JSON answer per command on stdout."""
    from PySide6.QtCore import QAbstractNativeEventFilter, QByteArray, QMimeData, QPoint, QSocketNotifier, Qt
    from PySide6.QtWidgets import (
        QApplication, QDialog, QFrame, QLineEdit, QListWidget, QMenu, QPlainTextEdit, QPushButton, QWidget,
    )

    buttons = {Qt.MouseButton.LeftButton: "left", Qt.MouseButton.RightButton: "right", Qt.MouseButton.MiddleButton: "middle"}
    modifiers = (
        (Qt.KeyboardModifier.ControlModifier, "ctrl"), (Qt.KeyboardModifier.ShiftModifier, "shift"),
        (Qt.KeyboardModifier.AltModifier, "alt"), (Qt.KeyboardModifier.MetaModifier, "win"),
    )

    def held(event) -> list[str]:
        return [name for flag, name in modifiers if event.modifiers() & flag]

    class Pad(QWidget):
        """Records every mouse and key event it receives."""

        def __init__(self, parent: QWidget) -> None:
            super().__init__(parent)
            self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            self.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
            self.mouse: list[dict] = []
            self.wheel: list[list[int]] = []
            self.keys: list[dict] = []

        def _mouse(self, kind: str, event) -> None:
            at = event.globalPosition().toPoint()
            button = buttons.get(event.button(), "other")
            self.mouse.append({"type": kind, "button": button, "at": [at.x(), at.y()], "mods": held(event)})

        def mousePressEvent(self, event) -> None:
            self._mouse("press", event)

        def mouseReleaseEvent(self, event) -> None:
            self._mouse("release", event)

        def mouseDoubleClickEvent(self, event) -> None:
            self._mouse("double", event)

        def mouseMoveEvent(self, event) -> None:  # only delivered while a button is held
            self._mouse("drag", event)

        def wheelEvent(self, event) -> None:
            self.wheel.append([event.angleDelta().x(), event.angleDelta().y()])
            event.accept()

        def _key(self, kind: str, event) -> None:
            try:
                name = Qt.Key(event.key()).name
            except ValueError:
                name = hex(event.key())
            repeat = event.isAutoRepeat()
            self.keys.append({"type": kind, "key": name, "text": event.text(), "mods": held(event), "repeat": repeat})

        def keyPressEvent(self, event) -> None:
            self._key("press", event)

        def keyReleaseEvent(self, event) -> None:
            self._key("release", event)

        def focusNextPrevChild(self, _forward: bool) -> bool:
            return False  # Tab is a key like any other here

    class Deaf(QAbstractNativeEventFilter):
        """Drops ``_NET_WM_PING``, like a client that advertises it but never answers."""

        def __init__(self, ping: int) -> None:
            super().__init__()
            self.ping = ping

        def nativeEventFilter(self, kind, message):
            if bytes(kind) == b"xcb_generic_event_t":
                event = ctypes.string_at(int(message), 16)  # an X event up to a client message's first data word
                if event[0] & 0x7F == 33 and struct.unpack_from("=I", event, 12)[0] == self.ping:  # 33: ClientMessage
                    return True, 0
            return False, 0

    app = QApplication(sys.argv[:1])
    deaf: list[Deaf] = []
    first = QWidget()
    first.setWindowTitle(TITLE_A)
    patch = QFrame(first)
    patch.setStyleSheet("background: rgb(%d, %d, %d); border: none;" % PATCH_COLOUR)
    patch.setGeometry(20, 20, 80, 60)
    clicks = [0]
    button = QPushButton("押す", first)
    button.setGeometry(120, 20, 120, 40)
    button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    button.clicked.connect(lambda: clicks.__setitem__(0, clicks[0] + 1))
    pad = Pad(first)
    pad.setGeometry(260, 20, 360, 150)
    line = QLineEdit(first)
    line.setGeometry(20, 190, 600, 34)
    text = QPlainTextEdit(first)
    text.setGeometry(20, 240, 300, 180)
    rows = QListWidget(first)
    rows.setGeometry(340, 240, 280, 180)
    rows.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    rows.addItems([f"{number:02d} " + "横に長い行 " * 20 for number in range(1, 61)])
    second = QWidget()
    second.setWindowTitle(TITLE_B)
    other = QLineEdit(second)
    other.setGeometry(20, 20, 280, 34)
    widgets = {"patch": patch, "button": button, "pad": pad, "line": line, "text": text, "rows": rows, "other": other}
    windows = {"a": first, "b": second}
    extras: dict[str, QWidget] = {}  # windows that belong to window A: "dialog", "tool", "menu"
    for name, widget in widgets.items():
        widget.setObjectName(name)
    first.resize(640, 440)
    first.move(80, 60)
    second.resize(320, 140)
    second.move(800, 80)
    first.show()
    second.show()

    def state() -> dict:
        focus = QApplication.focusWidget()
        geometry = {}
        for name, widget in widgets.items():
            origin = widget.mapToGlobal(QPoint(0, 0))
            geometry[name] = [origin.x(), origin.y(), widget.width(), widget.height()]
        described = {}
        for name, window in windows.items():
            frame, inner = window.frameGeometry(), window.geometry()
            described[name] = {
                "id": int(window.winId()), "title": window.windowTitle(),
                "frame": [frame.x(), frame.y(), frame.width(), frame.height()],
                "inner": [inner.x(), inner.y(), inner.width(), inner.height()],
                "shown": window.windowHandle().isExposed(), "active": window.isActiveWindow(),
                "minimized": window.isMinimized(), "maximized": window.isMaximized(),
            }
        shown = {}
        for name, window in extras.items():
            inner = window.geometry()
            shown[name] = {"id": int(window.winId()), "rect": [inner.x(), inner.y(), inner.width(), inner.height()]}
        return {
            "pid": os.getpid(), "windows": described, "geometry": geometry, "extras": shown,
            "focus": focus.objectName() if focus is not None else "",
            "clicks": clicks[0], "mouse": pad.mouse, "wheel": pad.wheel, "keys": pad.keys,
            "line": line.text(), "text": text.toPlainText(), "other": other.text(),
            "scroll": [rows.horizontalScrollBar().value(), rows.verticalScrollBar().value()],
        }

    def close_extras() -> None:
        for window in extras.values():
            window.close()
            window.deleteLater()
        extras.clear()

    def reset() -> None:
        close_extras()
        for field in (line, text, other):
            field.clear()
        clicks[0] = 0
        pad.mouse, pad.wheel, pad.keys = [], [], []
        rows.horizontalScrollBar().setValue(0)
        rows.verticalScrollBar().setValue(0)

    def obey(command: dict) -> dict:
        do = command["do"]
        if do == "reset":
            reset()
        elif do == "copy":
            QApplication.clipboard().setText(command["text"])
        elif do == "copy_secret":  # the way KeePassXC copies a password on Linux (src/gui/Clipboard.cpp)
            secret = QMimeData()
            secret.setText(command["text"])
            secret.setData("x-kde-passwordManagerHint", QByteArray(b"secret"))
            QApplication.clipboard().setMimeData(secret)
        elif do == "dialog":  # a dialog of window A that keeps A from being used while it is open
            dialog = QDialog(first)
            dialog.setWindowTitle(TITLE_A + " の確認")
            dialog.setWindowModality(Qt.WindowModality.WindowModal)
            dialog.resize(260, 120)
            dialog.show()
            extras["dialog"] = dialog
        elif do == "tool":  # a tool window of window A
            tool = QWidget(first, Qt.WindowType.Tool)
            tool.setWindowTitle(TITLE_A + " の道具")
            tool.setGeometry(*command["rect"])
            tool.show()
            extras["tool"] = tool
        elif do == "popup":  # a menu of window A, open at a point of the screen
            menu = QMenu(first)
            for name in ("切り取り", "コピー", "貼り付け", "すべて選択"):
                menu.addAction(name)
            menu.popup(QPoint(*command["at"]))
            extras["menu"] = menu
        elif do == "close_extras":
            close_extras()
        elif do == "clear_clipboard":
            QApplication.clipboard().clear()
        elif do == "clipboard":  # also what a clipboard manager looks at before it records the text
            mime = QApplication.clipboard().mimeData()
            hint = bytes(mime.data("x-kde-passwordManagerHint").data()).decode("latin-1") if mime is not None else ""
            return {"text": QApplication.clipboard().text(), "hint": hint}
        elif do == "window":
            getattr(windows[command["name"]], command["call"])()  # showMinimized, showMaximized, showNormal
        elif do == "deaf":  # stop answering pings, whose atom the command carries
            deaf.append(Deaf(command["ping"]))
            app.installNativeEventFilter(deaf[-1])
        elif do == "hear":
            while deaf:
                app.removeNativeEventFilter(deaf.pop())
        elif do != "state":  # "sleep" is handled after answering
            raise ValueError(do)
        return state()

    pending = bytearray()

    def read_commands() -> None:
        chunk = os.read(0, 1 << 16)
        if not chunk:  # the tests are gone
            app.quit()
            return
        pending.extend(chunk)
        while (end := pending.find(b"\n")) >= 0:
            command = json.loads(bytes(pending[:end]))
            del pending[: end + 1]
            answer = {} if command["do"] == "sleep" else obey(command)
            sys.stdout.write(json.dumps(answer) + "\n")
            sys.stdout.flush()
            if command["do"] == "sleep":
                time.sleep(command["seconds"])  # a busy application: nothing is read meanwhile

    notifier = QSocketNotifier(0, QSocketNotifier.Type.Read)
    notifier.activated.connect(read_commands)
    return app.exec()


if __name__ == "__main__":  # the tests below start this file as the helper process
    sys.exit(_show_practice_windows())

import pytest  # noqa: E402

pytest.importorskip("Xlib", reason="the X11 backend needs python-xlib")
if not os.environ.get("DISPLAY"):
    pytest.skip("needs an X display (DISPLAY is not set)", allow_module_level=True)

from Xlib import XK, X, Xatom, Xutil  # noqa: E402
from Xlib import display as xdisplay  # noqa: E402
from Xlib import error as xerror  # noqa: E402
from Xlib.protocol import event as xevent  # noqa: E402
from Xlib.ext import xinput  # noqa: E402

from hayate.desktop import x11  # noqa: E402
from hayate.desktop.base import BackendError, Rect, UserInput  # noqa: E402
from hayate.desktop.keys import NAMED_KEYS  # noqa: E402
from hayate.desktop.x11 import X11Backend  # noqa: E402

pytestmark = pytest.mark.x11

ROOT = Path(__file__).resolve().parents[1]
JOURNAL = "_HAYATE_SPARE_KEYCODES"
IROHA = "いろはにほへとちりぬるをわかよたれそつねならむうゐのおくやまけふこえてあさきゆめみしゑひもせす"


# ------------------------------------------------------------------------------ helpers
def wait_until(condition, timeout: float = 2.0, what: str = "the condition"):
    """Poll ``condition`` until it returns something true and return that."""
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


def wait_for_event(d, wanted, timeout: float):
    """The first event on the connection ``d`` that ``wanted`` accepts."""
    deadline = time.monotonic() + timeout
    while True:
        while d.pending_events():
            event = d.next_event()
            if wanted(event):
                return event
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError("timed out waiting for an X event")
        select.select([d.fileno()], [], [], remaining)


@contextlib.contextmanager
def time_limit(seconds: float):
    """Fail instead of hanging the whole run when an X connection never answers."""

    def expired(*_):
        raise TimeoutError("the call did not return")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class Server:
    """A connection of our own, to see the server's state without asking the backend."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.d = xdisplay.Display(name)
        self.d.display.error_classes = dict(xerror.xerror_class)  # python-xlib 0.33 hangs on some errors otherwise
        self.root = self.d.screen().root
        setup = self.d.display.info
        self.first, self.count = setup.min_keycode, setup.max_keycode - setup.min_keycode + 1

    def keymap(self) -> list[tuple[int, ...]]:
        return [tuple(row) for row in self.d.get_keyboard_mapping(self.first, self.count)]

    def keys_down(self) -> list[int]:
        return [index * 8 + bit for index, bits in enumerate(self.d.query_keymap()) for bit in range(8) if bits >> bit & 1]

    def mask(self) -> int:
        return self.root.query_pointer().mask

    def size(self) -> tuple[int, int]:
        geometry = self.root.get_geometry()
        return (geometry.width, geometry.height)

    def journal(self) -> list[int] | None:
        found = self.root.get_full_property(self.d.get_atom(JOURNAL), X.AnyPropertyType)
        return None if found is None else list(found.value)

    def has_window_manager(self) -> bool:
        check = self.d.get_atom("_NET_SUPPORTING_WM_CHECK")
        try:
            named = self.root.get_full_property(check, X.AnyPropertyType)
            if named is None:
                return False
            window = self.d.create_resource_object("window", named.value[0])
            return window.get_full_property(check, X.AnyPropertyType) is not None
        except xerror.XError:
            return False  # the window it names is gone, and the window manager with it

    def is_virtual(self) -> bool:
        if not self.d.has_extension("XInputExtension"):
            return False
        return any(device.name.startswith("Xvfb") for device in self.d.xinput_query_device(xinput.AllDevices).devices)

    def close(self) -> None:
        self.d.close()


class Bench:
    """The practice windows, running in their own process on ``display``."""

    def __init__(self, display: str) -> None:
        unwanted = ("QT_SCALE_FACTOR", "QT_SCREEN_SCALE_FACTORS", "QT_IM_MODULE", "XMODIFIERS")
        env = {key: value for key, value in os.environ.items() if key not in unwanted}
        env.update(DISPLAY=display, QT_QPA_PLATFORM="xcb", QT_ENABLE_HIGHDPI_SCALING="0")
        self.process = subprocess.Popen([sys.executable, __file__], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.wait(lambda s: all(window["shown"] for window in s["windows"].values()), "the practice windows", timeout=30)
            settled = self.state()
            for _ in range(100):  # until the window manager has finished placing them
                time.sleep(0.05)
                settled, before = self.state(), settled
                if settled["windows"] == before["windows"]:
                    break
        except BaseException:
            self.close()
            raise

    def ask(self, do: str, **details) -> dict:
        assert self.process.stdin is not None and self.process.stdout is not None
        try:
            self.process.stdin.write((json.dumps({"do": do, **details}) + "\n").encode())
            self.process.stdin.flush()
        except OSError:
            raise AssertionError("the practice windows are gone") from None
        if not select.select([self.process.stdout], [], [], 20)[0]:
            raise AssertionError(f"the practice windows did not answer '{do}'")
        answer = self.process.stdout.readline()
        assert answer, "the practice windows are gone"
        return json.loads(answer)

    def state(self) -> dict:
        return self.ask("state")

    def wait(self, condition, what: str = "the practice windows to react", timeout: float = 2.0) -> dict:
        seen: dict = {}

        def check():
            seen.update(self.state())
            return seen if condition(seen) else None

        try:
            return wait_until(check, timeout, what)
        except AssertionError:
            got = {key: value for key, value in seen.items() if key != "geometry"}
            raise AssertionError(f"timed out waiting for {what}; got {json.dumps(got, ensure_ascii=False)[:3000]}") from None

    def expect(self, field: str, value) -> dict:
        """Wait until ``field`` of the state equals ``value``; show the difference if it never does."""
        seen: dict = {}

        def check():
            seen.update(self.state())
            return seen[field] == value

        try:
            wait_until(check)
        except AssertionError:
            assert seen[field] == value
        return seen

    def rect(self, name: str) -> Rect:
        return Rect(*self.state()["geometry"][name])

    def center(self, name: str) -> tuple[int, int]:
        return self.rect(name).center

    def window(self, name: str) -> dict:
        return self.state()["windows"][name]

    def close(self) -> None:
        for pipe in (self.process.stdin, self.process.stdout):
            with contextlib.suppress(OSError):
                pipe.close()  # the helper leaves when its command pipe closes
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def click(backend: X11Backend, point: tuple[int, int], button: str = "left") -> None:
    backend.move(*point)
    backend.mouse_down(button)
    backend.mouse_up(button)


def focus(backend: X11Backend, bench: Bench, name: str) -> None:
    """Give a field of the practice windows the keyboard, by a click if it does not have it yet."""
    window = "b" if name == "other" else "a"

    def focused(state: dict) -> bool:
        return state["focus"] == name and state["windows"][window]["active"]

    if not backend.focus_window(bench.window(window)["id"]):
        raise AssertionError(f"window {window} could not be brought to the front")
    if not focused(bench.state()):
        click(backend, bench.center(name))
        bench.wait(focused, f"'{name}' to take the keyboard focus")


def find_window(backend: X11Backend, handle: int):
    """The window as ``list_windows`` reports it, or None."""
    return next((window for window in backend.list_windows() if window.handle == handle), None)


def find_all(backend: X11Backend, handle: int):
    """The window as ``all_windows`` reports it, or None."""
    return next((window for window in backend.all_windows() if window.handle == handle), None)


def press(backend: X11Backend, *keys: str) -> None:
    """Press a combination the way the executor does: down in order, up in reverse."""
    try:
        for key in keys:
            backend.key_down(key)
    finally:
        for key in reversed(keys):
            backend.key_up(key)


def on_worker(call, *args, timeout: float = 30.0):
    """Run ``call`` on a thread of its own, as the application runs its backend, and return its result."""
    outcome: concurrent.futures.Future = concurrent.futures.Future()

    def run() -> None:
        try:
            outcome.set_result(call(*args))
        except BaseException as exc:  # noqa: BLE001 (raised again by result())
            outcome.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()  # a daemon: a call that hangs fails the check, not the run
    return outcome.result(timeout)


def run_python(code: str, display: str, **kwargs) -> subprocess.Popen:
    env = {key: value for key, value in os.environ.items() if key not in ("QT_IM_MODULE", "XMODIFIERS")}
    env.update(DISPLAY=display, QT_QPA_PLATFORM="xcb", QT_ENABLE_HIGHDPI_SCALING="0")
    return subprocess.Popen([sys.executable, "-c", code], env=env, cwd=ROOT, **kwargs)


# ----------------------------------------------------------------------------- fixtures
@pytest.fixture(scope="module")
def server():
    """The display under test, reserved for this run and checked to be left as it was found."""
    name = os.environ["DISPLAY"]
    connection = Server(name)
    if not connection.is_virtual() and os.environ.get("HAYATE_DESKTOP_TESTS") != "1":
        connection.close()
        pytest.skip("takes over pointer, keyboard and clipboard: runs on Xvfb, elsewhere only with HAYATE_DESKTOP_TESTS=1")
    # Two runs on one display would fight over the pointer and the keyboard focus.
    lock = open(Path(tempfile.gettempdir()) / f"hayate-x11-tests-{name.replace('/', '_')}.lock", "w")
    try:
        wait_until(lambda: _try_lock(lock), timeout=120, what="another run of these checks on the same display to finish")
        keymap, journal = connection.keymap(), connection.journal()
        yield connection
        assert connection.keys_down() == [], "keys were left pressed"
        assert connection.keymap() == keymap, "the keyboard map was not restored"
        assert connection.journal() == journal, "the record of borrowed key codes was not cleaned up"
    finally:
        lock.close()
        connection.close()


def _try_lock(file) -> bool:
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@pytest.fixture(scope="module")
def bench(server):
    practice = Bench(server.name)
    yield practice
    practice.close()


@pytest.fixture(scope="module")
def backend(server):
    """One long-lived backend, like the application has."""
    desktop = X11Backend()
    yield desktop
    desktop.close()


@pytest.fixture(autouse=True)
def tidy(request, server):
    """Every check starts on empty practice windows and must leave no key or button pressed."""
    if "bench" in request.fixturenames:
        request.getfixturevalue("bench").ask("reset")
    yield
    assert server.keys_down() == [], "keys were left pressed"
    assert not server.mask() & 0x1F00, "mouse buttons were left pressed"


# ------------------------------------------------------------------------------- screen
def test_monitors_describe_the_screen(backend, server):
    monitors = backend.monitors()
    width, height = server.size()
    assert [m.index for m in monitors] == list(range(len(monitors)))
    assert [m.primary for m in monitors] == [True] + [False] * (len(monitors) - 1)
    assert all(m.scale == 1.0 and m.rect.width > 0 and m.rect.height > 0 for m in monitors)
    assert all(Rect(0, 0, width, height).intersection(m.rect) == m.rect for m in monitors)
    assert backend.monitors() == monitors  # the numbering is stable
    virtual = backend.virtual_rect()
    assert virtual.right <= width and virtual.bottom <= height
    assert backend.primary_monitor() == monitors[0]
    if len(monitors) == 1:  # Xvfb: one screen that is the whole root window
        assert virtual == Rect(0, 0, width, height)


def test_monitors_without_randr_are_the_root_window(backend, server, monkeypatch):
    monkeypatch.setattr(backend._display, "has_extension", lambda name: name != "RANDR")
    width, height = server.size()
    (monitor,) = backend.monitors()
    assert (monitor.index, monitor.rect, monitor.primary, monitor.scale) == (0, Rect(0, 0, width, height), True, 1.0)


def test_monitors_with_an_old_randr_come_from_the_crtcs(backend, monkeypatch):
    expected = [(m.rect, m.primary) for m in backend.monitors()]
    window_class = type(backend._root)
    if not hasattr(window_class, "xrandr_get_monitors"):
        pytest.skip("this server's RANDR has no monitor list anyway")
    monkeypatch.delattr(window_class, "xrandr_get_monitors")  # what python-xlib offers for RANDR < 1.5
    assert [(m.rect, m.primary) for m in backend.monitors()] == expected


def test_capture_shows_what_is_on_the_screen(backend, bench):
    focus(backend, bench, "line")  # brings the window to the front
    patch = bench.rect("patch")
    backend.move(patch.right + 200, patch.bottom + 300)  # the pointer is not part of a capture, but keep it away
    image = backend.capture(patch)
    assert image.mode == "RGB" and image.size == (patch.width, patch.height)
    points = ((0, 0), (patch.width // 2, patch.height // 2), (patch.width - 1, patch.height - 1))
    assert {image.getpixel(point) for point in points} == {PATCH_COLOUR}
    around = backend.capture(patch.inflated(3))
    assert around.size == (patch.width + 6, patch.height + 6)
    assert around.getpixel((3, 3)) == PATCH_COLOUR and around.getpixel((1, 1)) != PATCH_COLOUR


def test_capture_pads_what_lies_off_screen(backend, server):
    width, height = server.size()
    whole = backend.capture(Rect(0, 0, width, height))
    assert whole.size == (width, height)
    corner = backend.capture(Rect(-10, -20, 50, 60))
    assert corner.size == (50, 60)
    assert corner.getpixel((0, 0)) == (0, 0, 0) and corner.getpixel((9, 59)) == (0, 0, 0)
    assert corner.crop((10, 20, 50, 60)).tobytes() == whole.crop((0, 0, 40, 40)).tobytes()
    edge = backend.capture(Rect(width - 5, height - 5, 30, 30))
    assert edge.size == (30, 30) and edge.getpixel((29, 29)) == (0, 0, 0)


@pytest.mark.parametrize("rect", [Rect(10, 10, 0, 5), Rect(10, 10, 5, -1), Rect(-500, 0, 100, 100), Rect(0, 100000, 10, 10)])
def test_capture_refuses_an_area_without_pixels(backend, rect):
    with pytest.raises(BackendError):
        backend.capture(rect)


# ------------------------------------------------------------------------------ pointer
def test_move_puts_the_pointer_where_asked(backend, server):
    width, height = server.size()
    for point in ((0, 0), (width - 1, height - 1), (width // 2, height // 3), (17, 301)):
        backend.move(*point)
        assert backend.cursor_pos() == point
        pointer = server.root.query_pointer()
        assert (pointer.root_x, pointer.root_y) == point
    backend.move(-50, 10**6)  # outside: the server keeps the pointer on the screen
    assert backend.cursor_pos() == (0, height - 1)


def test_left_click_presses_a_button(backend, bench):
    focus(backend, bench, "line")
    click(backend, bench.center("button"))
    bench.expect("clicks", 1)
    click(backend, bench.center("button"))
    bench.expect("clicks", 2)


def test_each_mouse_button_arrives_as_itself(backend, bench):
    focus(backend, bench, "line")
    point = bench.center("pad")
    for button in ("left", "right", "middle"):
        click(backend, point, button)
    state = bench.wait(lambda s: len(s["mouse"]) == 6, "three clicks")
    assert [(e["type"], e["button"]) for e in state["mouse"]] == [
        ("press", "left"), ("release", "left"),
        ("press", "right"), ("release", "right"),
        ("press", "middle"), ("release", "middle"),
    ]
    assert all(e["at"] == list(point) and e["mods"] == [] for e in state["mouse"])


def test_two_quick_clicks_are_a_double_click(backend, bench):
    focus(backend, bench, "line")
    backend.move(*bench.center("pad"))
    for _ in range(2):
        backend.mouse_down("left")
        backend.mouse_up("left")
    state = bench.wait(lambda s: len(s["mouse"]) == 4, "a double click")
    assert [e["type"] for e in state["mouse"]] == ["press", "release", "double", "release"]


def xsettings_blob(settings: dict, order: str = "<") -> bytes:
    """An _XSETTINGS_SETTINGS property as a settings manager writes it (XSETTINGS 0.5)."""
    body = b""
    for name, value in settings.items():
        encoded = name.encode()
        kind = 0 if isinstance(value, int) else 1
        body += struct.pack(order + "BxH", kind, len(encoded)) + encoded + b"\0" * (-len(encoded) % 4) + struct.pack(order + "I", 3)
        if kind == 0:
            body += struct.pack(order + "i", value)
        else:
            data = value.encode()
            body += struct.pack(order + "I", len(data)) + data + b"\0" * (-len(data) % 4)
    return bytes([0 if order == "<" else 1, 0, 0, 0]) + struct.pack(order + "II", 7, len(settings)) + body


def test_xsettings_are_read_in_either_byte_order_and_as_far_as_they_go():
    settings = {"Net/DoubleClickTime": 250, "Net/ThemeName": "Adwaita-dark", "Xft/DPI": -1}
    for order in "<>":
        blob = xsettings_blob(settings, order)
        assert x11._xsettings(blob) == settings
        assert x11._xsettings(blob[:-2]) == {"Net/DoubleClickTime": 250, "Net/ThemeName": "Adwaita-dark"}  # cut short
    colour = struct.pack("<BxH", 2, 9) + b"Net/Color\0\0\0" + struct.pack("<I4H", 0, 1, 2, 3, 4)
    distance = struct.pack("<BxH", 0, 23) + b"Net/DoubleClickDistance\0" + struct.pack("<Ii", 0, 8)
    unknown = struct.pack("<BxH", 9, 1) + b"x\0\0\0" + struct.pack("<Ii", 0, 1)
    long_text = struct.pack("<BxH", 1, 4) + b"Name" + struct.pack("<II", 0, 1000) + b"short"  # longer than what follows
    head = bytes([0, 0, 0, 0]) + struct.pack("<I", 1)
    # Nothing after a setting of an unknown type is read: its size is unknown, so what looks like a setting there is none.
    later = struct.pack("<BxH", 0, 23) + b"Net/DoubleClickDistance\0" + struct.pack("<Ii", 0, 99)
    assert x11._xsettings(head + struct.pack("<I", 4) + colour + distance + unknown + later) == {"Net/DoubleClickDistance": 8}
    assert x11._xsettings(head + struct.pack("<I", 2) + distance + long_text) == {"Net/DoubleClickDistance": 8}
    assert x11._xsettings(head + struct.pack("<I", 0xFFFFFFFF) + distance) == {"Net/DoubleClickDistance": 8}
    assert x11._xsettings(b"") == {} and x11._xsettings(head) == {}


def test_double_click_limits_follow_the_settings_manager(backend, server, monkeypatch):
    """GTK and Qt applications take their double click from XSETTINGS; this display has no manager of its own."""
    d = server.d
    selection, settings = d.get_atom("_XSETTINGS_S0"), d.get_atom("_XSETTINGS_SETTINGS")
    assert d.get_selection_owner(selection) == X.NONE
    monkeypatch.setattr(x11, "_XSETTINGS_KEEP", 0.0)
    backend._double_click = None  # whatever an earlier check left behind
    assert backend.double_click_limits() == (0.5, 10, 10)
    manager = server.root.create_window(-10, -10, 1, 1, 0, X.CopyFromParent)
    try:
        values = {"Net/ThemeName": "Adwaita", "Net/DoubleClickTime": 250, "Gtk/CursorThemeSize": 24, "Net/DoubleClickDistance": 3}
        manager.change_property(settings, settings, 8, xsettings_blob(values))
        manager.set_selection_owner(selection, X.CurrentTime)
        d.sync()
        assert backend.double_click_limits() == (0.25, 6, 6)
        manager.change_property(settings, settings, 8, xsettings_blob({"Net/DoubleClickTime": 0}))
        d.sync()
        assert backend.double_click_limits() == (0.5, 10, 10)  # an interval of nothing is none: the fallback's
        manager.change_property(settings, settings, 8, xsettings_blob({"Net/DoubleClickTime": 600}, order=">"))
        d.sync()
        assert backend.double_click_limits() == (0.6, 10, 10)  # what the manager leaves out keeps the fallback
        monkeypatch.setattr(x11, "_XSETTINGS_KEEP", 60.0)
        backend.double_click_limits()
        manager.change_property(settings, settings, 8, xsettings_blob({"Net/DoubleClickTime": 900}))
        d.sync()
        assert backend.double_click_limits() == (0.6, 10, 10)  # kept for a while: three round trips saved per click
        monkeypatch.setattr(x11, "_XSETTINGS_KEEP", 0.0)
        backend._double_click = None
    finally:
        manager.destroy()
        d.sync()
    assert backend.double_click_limits() == (0.5, 10, 10)  # the manager is gone


def test_a_held_button_drags(backend, bench):
    focus(backend, bench, "line")
    pad = bench.rect("pad")
    start, end = (pad.left + 20, pad.top + 20), (pad.left + 120, pad.top + 70)
    backend.move(*start)
    backend.mouse_down("left")
    try:
        for step in range(1, 6):
            backend.move(start[0] + step * 20, start[1] + step * 10)
    finally:
        backend.mouse_up("left")
    state = bench.wait(lambda s: s["mouse"] and s["mouse"][-1]["type"] == "release", "the end of the drag")
    kinds = [e["type"] for e in state["mouse"]]
    assert kinds[0] == "press" and kinds[-1] == "release" and set(kinds[1:-1]) == {"drag"}
    assert state["mouse"][0]["at"] == list(start) and state["mouse"][-1]["at"] == list(end)


def test_modifiers_held_by_key_down_apply_to_clicks(backend, bench):
    focus(backend, bench, "line")
    backend.key_down("ctrl")
    try:
        click(backend, bench.center("pad"))
    finally:
        backend.key_up("ctrl")
    state = bench.wait(lambda s: len(s["mouse"]) == 2, "a click")
    assert state["mouse"][0]["mods"] == ["ctrl"]


def test_scroll_turns_the_wheel_the_right_way(backend, bench):
    focus(backend, bench, "line")
    backend.move(*bench.center("pad"))
    backend.scroll(0, 2)  # down
    backend.scroll(0, -1)  # up
    backend.scroll(1, 0)  # right
    backend.scroll(-2, 0)  # left
    backend.scroll(0, 0)
    state = bench.wait(lambda s: len(s["wheel"]) >= 6, "six wheel notches")
    assert state["wheel"] == [[0, -120], [0, -120], [0, 120], [-120, 0], [120, 0], [120, 0]]


def test_scroll_moves_the_content(backend, bench):
    focus(backend, bench, "line")
    backend.move(*bench.center("rows"))
    backend.scroll(0, 1)
    step = bench.wait(lambda s: s["scroll"][1] > 0, "the list to scroll down")["scroll"][1]
    backend.scroll(0, 2)
    bench.expect("scroll", [0, 3 * step])
    backend.scroll(1, 0)
    bench.wait(lambda s: s["scroll"][0] > 0 and s["scroll"][1] == 3 * step, "the list to scroll right")
    backend.scroll(-1, -3)
    bench.expect("scroll", [0, 0])


def test_an_unknown_mouse_button_is_refused(backend):
    with pytest.raises(BackendError, match="Unknown mouse button"):
        backend.mouse_down("fourth")
    with pytest.raises(BackendError, match="Unknown mouse button"):
        backend.mouse_up("fourth")
    backend.mouse_up("left")  # releasing what is not held is harmless


# ----------------------------------------------------------------------------- keyboard
def test_typing_ascii(backend, bench):
    focus(backend, bench, "line")
    text = "Hello, World! 0123456789 ~`!@#$%^&*()_+-={}[]|\\:;\"'<>,.?/ aAzZ"
    backend.type_text(text)
    bench.expect("line", text)


def test_typing_japanese_symbols_and_emoji(backend, bench):
    focus(backend, bench, "line")
    text = "日本語のテキスト、ｶﾅ、「全角」！ café ½ € → ✓ 🎉👍🏽 終わり。"
    backend.type_text(text)
    bench.expect("line", text)


def test_typing_newlines_and_tabs(backend, bench):
    focus(backend, bench, "text")
    backend.type_text("一行目\n\t二行目\r\nthird line\n")
    bench.expect("text", "一行目\n\t二行目\nthird line\n")


def test_typing_goes_on_where_the_last_call_stopped(backend, bench):
    focus(backend, bench, "line")
    for piece in ("あい", "いう", "う", "", "abc", "cあ"):
        backend.type_text(piece)
    bench.expect("line", "あいいううabccあ")


def test_typing_more_different_characters_than_there_are_spare_key_codes(backend, bench):
    focus(backend, bench, "line")
    text = IROHA + "、" + IROHA[::-1]
    backend.type_text(text)
    bench.expect("line", text)


def test_typing_into_a_busy_application(backend, bench):
    """Borrowed key codes must not get new symbols before the application has read the old keys."""
    focus(backend, bench, "line")
    bench.ask("sleep", seconds=1.5)  # over a second behind, as applications on a loaded machine can be
    backend.type_text(IROHA)
    bench.expect("line", IROHA)


def test_an_application_that_never_answers_pings_gets_its_text_all_the_same(backend, bench, server, monkeypatch):
    """A client that takes _NET_WM_PING but never answers is deaf, not hung: rests stand in for its answers."""
    focus(backend, bench, "line")
    window = bench.window("a")["id"]
    keyboard = backend._keyboard
    keyboard._answered.pop(window, None)  # as if the backend met the window for the first time
    keyboard._deaf.discard(window)
    monkeypatch.setattr(x11, "_PING_TIMEOUT", 0.5)  # how long the first ping waits for an answer
    bench.ask("deaf", ping=server.d.get_atom("_NET_WM_PING"))
    try:
        backend.type_text(IROHA)  # more different characters than borrowed key codes: they are rebound
        bench.expect("line", IROHA)
        assert window in keyboard._deaf
    finally:
        bench.ask("hear")
    # It is asked again while a rest lasts anyway, and trusted once it answers.
    backend.type_text(IROHA[::-1])
    bench.expect("line", IROHA + IROHA[::-1])
    assert window not in keyboard._deaf and window in keyboard._answered


def test_typing_stops_when_the_application_stops_answering(backend, bench, server, monkeypatch):
    """Rebinding the key codes whose keys a hung application has not read yet would change what they type."""
    focus(backend, bench, "line")
    window = bench.window("a")["id"]
    backend.type_text(IROHA)  # every borrowed key code holds a character typed into this window
    bench.expect("line", IROHA)
    assert window in backend._keyboard._answered
    monkeypatch.setattr(x11, "_PING_TIMEOUT", 0.5)
    bench.ask("deaf", ping=server.d.get_atom("_NET_WM_PING"))
    try:
        started = time.monotonic()
        with pytest.raises(BackendError, match="not responding"):
            backend.type_text("アイウエオカキクケコサシスセソタチツテト")  # needs every borrowed key code anew
        assert time.monotonic() - started < 2.0
        assert bench.state()["line"] == IROHA  # stopped before the first key
        # Another window is not held up by it: the keys still waiting there get a rest instead.
        focus(backend, bench, "other")
        backend.type_text("ナニヌネノ")
        bench.expect("other", "ナニヌネノ")
    finally:
        bench.ask("hear")
    focus(backend, bench, "line")
    backend.type_text("アイウ")  # answering again, it gets its keys again
    bench.expect("line", IROHA + "アイウ")


def test_keys_are_not_held_up_by_an_application_that_has_read_the_earlier_ones(backend, bench):
    """No ping, and so no wait for a busy application, when it confirmed reading a key code's last keys before."""
    focus(backend, bench, "pad")
    backend.type_text(IROHA)  # the window confirms in between that it has read the batches before
    bench.wait(lambda s: len(s["keys"]) == 2 * len(IROHA), "the typed keys")
    bench.ask("sleep", seconds=1.0)  # busy from now on
    started = time.monotonic()
    press(backend, "鍵")  # rebinds the key code used longest ago
    took = time.monotonic() - started
    state = bench.wait(lambda s: len(s["keys"]) == 2 * len(IROHA) + 2, "the key", timeout=5)
    assert [k["type"] for k in state["keys"][-2:]] == ["press", "release"] and state["keys"][-2]["text"] == "鍵"
    assert took < 0.5


def test_repeated_characters_are_separate_key_presses(backend, bench):
    focus(backend, bench, "pad")
    backend.type_text("aaa")
    backend.type_text("a")
    backend.type_text("ああ")
    state = bench.wait(lambda s: len(s["keys"]) == 12, "six key presses and releases")
    assert [k["type"] for k in state["keys"]] == ["press", "release"] * 6
    assert "".join(k["text"] for k in state["keys"] if k["type"] == "press") == "aaaaああ"
    assert not any(k["repeat"] for k in state["keys"])


def test_typing_skips_what_is_not_text(backend, bench):
    focus(backend, bench, "line")
    backend.type_text("")
    backend.type_text("a\x00b\x07c\x7f\u0085d")
    bench.expect("line", "abcd")


def test_shortcut_then_typing_replaces_the_selection(backend, bench):
    focus(backend, bench, "line")
    backend.type_text("old text")
    bench.expect("line", "old text")
    press(backend, "ctrl", "a")
    backend.type_text("新")
    bench.expect("line", "新")


def test_shift_and_a_letter_types_the_capital(backend, bench):
    focus(backend, bench, "line")
    press(backend, "shift", "a")
    press(backend, "b")
    press(backend, "shift", "1")
    bench.expect("line", "Ab!")


def test_keys_that_need_shift_get_it_by_themselves(backend, bench):
    focus(backend, bench, "line")
    for key in ("?", "A", "+", "a", "/"):
        press(backend, key)
    press(backend, "shift", "?")  # already held: must not be released by the key
    press(backend, "A", "B")  # two at once share the Shift
    bench.expect("line", "?A+a/?AB")


def test_shortcuts_arrive_with_their_modifiers(backend, bench):
    focus(backend, bench, "pad")
    press(backend, "ctrl", "shift", "t")
    press(backend, "alt", "enter")
    press(backend, "ctrl", "+")
    press(backend, "f5")
    state = bench.wait(lambda s: sum(k["type"] == "release" for k in s["keys"]) == 9, "four shortcuts")
    pressed = [(k["key"], k["mods"]) for k in state["keys"] if k["type"] == "press"]
    assert pressed == [
        ("Key_Control", ["ctrl"]), ("Key_Shift", ["ctrl", "shift"]), ("Key_T", ["ctrl", "shift"]),
        ("Key_Alt", ["alt"]), ("Key_Return", ["alt"]),
        ("Key_Control", ["ctrl"]), ("Key_Shift", ["ctrl", "shift"]), ("Key_Plus", ["ctrl", "shift"]),
        ("Key_F5", []),
    ]


QT_NAMES = {
    "enter": "Key_Return", "esc": "Key_Escape", "tab": "Key_Tab", "space": "Key_Space", "backspace": "Key_Backspace",
    "delete": "Key_Delete", "insert": "Key_Insert", "home": "Key_Home", "end": "Key_End", "pageup": "Key_PageUp",
    "pagedown": "Key_PageDown", "up": "Key_Up", "down": "Key_Down", "left": "Key_Left", "right": "Key_Right",
    "ctrl": "Key_Control", "shift": "Key_Shift", "alt": "Key_Alt", "win": "Key_Meta",
    "printscreen": "Key_Print", "capslock": "Key_CapsLock", "numlock": "Key_NumLock", "scrolllock": "Key_ScrollLock",
    "pause": "Key_Pause", "menu": "Key_Menu",
    "volumeup": "Key_VolumeUp", "volumedown": "Key_VolumeDown", "volumemute": "Key_VolumeMute",
    "medianext": "Key_MediaNext", "mediaprev": "Key_MediaPrevious", "mediaplaypause": "Key_MediaPlay",
    "hankaku_zenkaku": "Key_Zenkaku_Hankaku", "henkan": "Key_Henkan", "muhenkan": "Key_Muhenkan",
    "kana": "Key_Hiragana_Katakana",
    **{f"f{number}": f"Key_F{number}" for number in range(1, 25)},
}
# Keys a window manager or desktop acts on itself (openbox answers Print with a dialog that takes the focus).
TAKEN_BY_DESKTOPS = {"win", "printscreen", "volumeup", "volumedown", "volumemute", "medianext", "mediaprev", "mediaplaypause"}


def press_named_keys(backend, bench, server, names) -> None:
    """Press each key once (lock keys twice, to leave them as they were) and check which key arrives."""

    def presses(state: dict) -> list[str]:
        return [k["key"] for k in state["keys"] if k["type"] == "press"]

    locks = server.mask() & (X.LockMask | X.Mod2Mask)
    arrived, expected = {}, {}
    for name in names:
        taps = 2 if name.endswith("lock") else 1
        expected[name] = [QT_NAMES[name]] * taps
        before = len(presses(bench.state()))
        for _ in range(taps):
            backend.key_down(name)
            backend.key_up(name)
        try:
            arrived[name] = presses(bench.wait(lambda s: len(presses(s)) >= before + taps, timeout=1.0))[before:]
        except AssertionError:
            arrived[name] = presses(bench.state())[before:]
    assert arrived == expected
    assert server.mask() & (X.LockMask | X.Mod2Mask) == locks


def test_the_named_keys_arrive_as_themselves(backend, bench, server):
    assert set(QT_NAMES) == set(NAMED_KEYS)
    focus(backend, bench, "pad")
    press_named_keys(backend, bench, server, sorted(set(NAMED_KEYS) - TAKEN_BY_DESKTOPS))


def test_an_unknown_key_is_refused(backend, bench):
    focus(backend, bench, "line")
    for key in ("nonsense", "", "ab", "\x01"):
        with pytest.raises(BackendError, match="Unknown key"):
            backend.key_down(key)
        with pytest.raises(BackendError, match="Unknown key"):
            backend.key_up(key)
    backend.key_up("a")  # releasing what is not held is harmless
    backend.type_text("ok")
    bench.expect("line", "ok")


def test_a_key_pressed_twice_goes_down_once(backend, bench):
    focus(backend, bench, "pad")
    backend.key_down("x")
    backend.key_down("x")
    backend.key_up("x")
    backend.key_up("x")
    state = bench.wait(lambda s: any(k["type"] == "release" for k in s["keys"]), "the key to come up")
    assert [(k["type"], k["key"], k["repeat"]) for k in state["keys"]] == [("press", "Key_X", False), ("release", "Key_X", False)]


# ------------------------------------------------------------------------ input methods
# Stand-ins for the input methods' command-line tools: they log their arguments and keep their state in a file.
FCITX5_REMOTE = """#!{python}
import sys
from pathlib import Path
state = Path({state!r})
with open({log!r}, "a") as out:
    out.write(" ".join(sys.argv[1:]) + "\\n")
if not sys.argv[1:]:
    print(state.read_text())  # 0: closed, 1: inactive, 2: active
elif sys.argv[1:] in (["-c"], ["-o"]):
    state.write_text("1" if sys.argv[1] == "-c" else "2")
else:
    sys.exit(1)
"""

IBUS = """#!{python}
import sys
from pathlib import Path
engine, arguments = Path({state!r}), sys.argv[1:]
with open({log!r}, "a") as out:
    out.write(" ".join(arguments) + "\\n")
if arguments == ["engine"]:
    print(engine.read_text())
elif arguments[:1] == ["engine"] and len(arguments) == 2:
    engine.write_text(arguments[1])
elif arguments == ["read-config"]:  # the layout of ibus 1.5's output
    print("SCHEMA: org.freedesktop.ibus.general")
    print("  embed-preedit-text: true")
    print("  preload-engines: ['mozc-jp', 'xkb:jp::jpn']")
    print("SCHEMA: org.freedesktop.ibus.general.hotkey")
    print("  triggers: ['<Control>space']")
else:
    sys.exit(1)
"""

HANGS = """#!{python}
import sys, time
with open({log!r}, "a") as out:
    out.write(" ".join(sys.argv[1:]) + "\\n")
time.sleep(30)
"""


def fake_tool(folder: Path, name: str, program: str, state: str = "") -> tuple[Path, Path]:
    """Install a stand-in tool; returns the files of its log and its state."""
    log, kept = folder / f"{name}.log", folder / f"{name}.state"
    kept.write_text(state)
    script = folder / name
    script.write_text(program.format(python=sys.executable, log=str(log), state=str(kept)))
    script.chmod(0o755)
    return log, kept


def calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_without_an_input_method_preparing_the_input_does_nothing(backend, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # neither fcitx5-remote nor ibus
    started = time.monotonic()
    for _ in range(3):
        backend.prepare_input()
    backend.restore_input()
    assert time.monotonic() - started < 0.5


def test_fcitx_is_switched_off_for_the_keys_and_on_again(server, tmp_path, monkeypatch):
    log, state = fake_tool(tmp_path, "fcitx5-remote", FCITX5_REMOTE, state="2")
    monkeypatch.setenv("PATH", str(tmp_path))
    desktop = X11Backend()
    try:
        desktop.prepare_input()
        desktop.prepare_input()  # before the next keys: already off
        assert state.read_text() == "1"
        desktop.restore_input()
        assert state.read_text() == "2" and calls(log) == ["", "-c", "", "-o"]
        log.unlink()
        state.write_text("1")  # switched off by the user: stays off
        desktop.prepare_input()
        desktop.restore_input()
        assert state.read_text() == "1" and calls(log) == [""]
        state.write_text("2")
        desktop.prepare_input()
        assert state.read_text() == "1"
    finally:
        desktop.close()
    assert state.read_text() == "2"  # close() switches it back on


def test_ibus_is_switched_to_a_keyboard_layout_engine_and_back(server, tmp_path, monkeypatch):
    log, engine = fake_tool(tmp_path, "ibus", IBUS, state="mozc-jp")
    monkeypatch.setenv("PATH", str(tmp_path))  # no fcitx5-remote: IBus is the input method
    methods = x11._InputMethods(server.name)
    methods.switch_off()
    assert engine.read_text() == "xkb:jp::jpn"  # the layout engine the user set up next to Mozc
    methods.switch_off()  # already a layout engine; the one to restore stays Mozc
    methods.restore()
    assert engine.read_text() == "mozc-jp"
    methods.restore()  # nothing left to restore
    assert calls(log) == ["engine", "read-config", "engine xkb:jp::jpn", "engine", "engine mozc-jp"]
    engine.write_text("xkb:us::eng")  # an engine that leaves keys alone is left alone
    log.unlink()
    methods.switch_off()
    methods.restore()
    assert engine.read_text() == "xkb:us::eng" and calls(log) == ["engine"]


def test_an_input_method_tool_that_hangs_is_given_up_on(server, tmp_path, monkeypatch):
    hung, _ = fake_tool(tmp_path, "fcitx5-remote", HANGS)
    _, engine = fake_tool(tmp_path, "ibus", IBUS, state="mozc-jp")
    monkeypatch.setenv("PATH", str(tmp_path))
    methods = x11._InputMethods(server.name)
    started = time.monotonic()
    methods.switch_off()
    assert time.monotonic() - started < x11._IME_TIMEOUT + 1.5
    assert engine.read_text() == "xkb:jp::jpn"  # the next input method is still looked at
    methods.restore()
    methods.switch_off()
    methods.restore()
    assert engine.read_text() == "mozc-jp"
    assert calls(hung) == [""]  # started once: a tool that hung is not asked again


# ---------------------------------------------------------------------------- clipboard
def test_clipboard_text_comes_back(backend):
    for text in ("plain", "日本語のテキスト ✓ 🎉\n二行目\tタブ", ""):
        backend.set_clipboard_text(text)
        assert backend.get_clipboard_text() == text


def test_an_application_pastes_what_was_set(backend, bench):
    text = "貼り付けるテキスト 🎉 with ASCII"
    backend.set_clipboard_text(text)
    assert bench.ask("clipboard")["text"] == text
    focus(backend, bench, "line")
    press(backend, "ctrl", "v")
    bench.expect("line", text)


def test_text_copied_by_an_application_is_read(backend, bench):
    bench.ask("copy", text="アプリがコピーした text ✓")
    assert backend.get_clipboard_text() == "アプリがコピーした text ✓"
    focus(backend, bench, "line")
    backend.type_text("選んでコピー")
    bench.expect("line", "選んでコピー")
    press(backend, "ctrl", "a")
    press(backend, "ctrl", "c")
    wait_until(lambda: backend.get_clipboard_text() == "選んでコピー", what="the copy to reach the clipboard")
    backend.set_clipboard_text("ours again")
    assert bench.ask("clipboard")["text"] == "ours again"


def test_a_clipboard_without_text_reads_as_none(backend, bench):
    bench.ask("copy", text="something")
    bench.ask("clear_clipboard")
    assert backend.get_clipboard_text() is None


def test_a_secret_or_text_from_a_protected_application_on_the_clipboard_is_private(backend, bench):
    pid = bench.state()["pid"]
    bench.ask("copy_secret", text="hunter2 の合言葉")  # marked the way KeePassXC marks a password
    assert backend.clipboard_is_private() is True
    assert backend.clipboard_is_private(lambda window: False) is True
    bench.ask("copy", text="ふつうのテキスト")
    assert backend.clipboard_is_private() is False
    seen: list = []
    assert backend.clipboard_is_private(lambda window: seen.append(window) or False) is False
    owner = seen[0]  # Qt's invisible clipboard window, which X-Resource ties to its process
    assert (owner.pid, owner.app) == (pid, os.path.basename(os.path.realpath(sys.executable)))
    assert {window.title for window in seen} >= {TITLE_A, TITLE_B}  # and the windows of that process
    assert backend.clipboard_is_private(lambda window: window.title == TITLE_A) is True
    backend.set_clipboard_text("Hayate が置いたテキスト")
    assert backend.clipboard_is_private(lambda window: True) is False  # never our own text
    bench.ask("copy", text="消すテキスト")
    bench.ask("clear_clipboard")
    assert backend.clipboard_is_private(lambda window: True) is False  # nothing is on the clipboard
    bench.ask("copy", text="忙しいアプリのテキスト")
    bench.ask("sleep", seconds=1.0)  # an owner that does not answer cannot show that its text is no secret
    started = time.monotonic()
    assert backend.clipboard_is_private() is True
    assert time.monotonic() - started < 1.5
    bench.state()  # awake again


def test_the_assistants_clipboard_text_is_kept_out_of_clipboard_managers_history(backend, bench):
    """Klipper and CopyQ do not record text marked the way KeePassXC marks a password; Windows
    keeps the same text out of clipboard history. The mark does not make it private for the model."""
    backend.set_clipboard_text("住所: 東京都千代田区 1-1\n口座 1234567")
    assert bench.ask("clipboard") == {"text": "住所: 東京都千代田区 1-1\n口座 1234567", "hint": "secret"}
    assert backend.clipboard_is_private() is False
    assert backend.clipboard_is_private(lambda window: True) is False
    bench.ask("copy", text="アプリのテキスト")
    assert bench.ask("clipboard")["hint"] == ""  # another program's text is left as it is


def test_several_targets_are_delivered_at_once(backend, server):
    """ICCCM MULTIPLE, the way clipboard managers fetch everything when they take the text over."""
    backend.set_clipboard_text("まとめて渡す ✓")
    d = xdisplay.Display(server.name)
    atom = d.get_atom
    window = d.screen().root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
    try:
        wanted = [("UTF8_STRING", "_TEST_A"), (x11._SECRET_HINT, "_TEST_B"), ("image/png", "_TEST_C")]
        pairs = [value for target, into in wanted for value in (atom(target), atom(into))]
        window.change_property(atom("_TEST_PAIRS"), atom("ATOM_PAIR"), 32, pairs)
        window.convert_selection(atom("CLIPBOARD"), atom("MULTIPLE"), atom("_TEST_PAIRS"), X.CurrentTime)
        d.flush()
        notice = wait_for_event(d, lambda event: event.type == X.SelectionNotify, timeout=5)
        assert notice.property == atom("_TEST_PAIRS")
        answered = window.get_property(atom("_TEST_PAIRS"), X.AnyPropertyType, 0, 100).value
        assert list(answered) == [*pairs[:4], atom("image/png"), X.NONE]  # a target it cannot deliver gets no property
        assert window.get_property(atom("_TEST_A"), X.AnyPropertyType, 0, 100).value.decode() == "まとめて渡す ✓"
        assert window.get_property(atom("_TEST_B"), X.AnyPropertyType, 0, 100).value == b"secret"
    finally:
        d.close()


def test_a_text_put_back_after_a_paste_is_as_private_as_it_was(backend, bench, monkeypatch):
    """The executor's paste reads the user's text, puts its own on the clipboard and writes the
    user's back: a password stays a secret, text of a protected program stays protected, and an
    ordinary text stays ordinary. A new copy of the same text decides afresh."""

    def paste_and_put_back(own: str) -> str:
        saved = backend.get_clipboard_text()
        backend.set_clipboard_text(own)
        assert backend.clipboard_is_private(lambda window: True) is False  # the assistant's own text
        backend.set_clipboard_text(saved)
        assert backend.get_clipboard_text() == saved
        return saved

    def protected(window) -> bool:
        return window.title == TITLE_A

    bench.ask("copy_secret", text="PW-SECRET-777")
    paste_and_put_back("Hayate の下書き\n二行目")
    assert backend.clipboard_is_private() is True
    paste_and_put_back("もう一度の下書き")  # put back from our own text: still the user's secret
    assert backend.clipboard_is_private() is True
    assert bench.ask("clipboard") == {"text": "PW-SECRET-777", "hint": "secret"}

    bench.ask("copy", text="保護されたアプリの文")
    paste_and_put_back("貼り付ける文")
    assert backend.clipboard_is_private(protected) is True
    assert backend.clipboard_is_private() is False  # not marked: private where its program is protected

    bench.ask("copy", text="PW-SECRET-777")  # the same text copied again, now unmarked
    paste_and_put_back("別の下書き")
    assert backend.clipboard_is_private() is False

    monkeypatch.setattr(x11, "_REPLACED_KEEP", 2)  # only the latest ones are remembered
    for number in range(3):
        bench.ask("copy_secret", text=f"秘密 {number}")
        backend.set_clipboard_text("下書き")
    backend.set_clipboard_text("秘密 0")  # forgotten: nothing tells that it was a secret
    assert backend.clipboard_is_private() is False
    backend.set_clipboard_text("秘密 2")
    assert backend.clipboard_is_private() is True


class ClipboardManager:
    """A clipboard manager as those of MATE, Cinnamon and Xfce (and GNOME's before mutter) take
    over the text of a program that quits: it owns CLIPBOARD_MANAGER, and on a SAVE_TARGETS
    request fetches the targets listed there with MULTIPLE, owns CLIPBOARD and replies."""

    def __init__(self, name: str, answers: bool = True, patience: float = 10.0) -> None:
        self.d = xdisplay.Display(name)
        self.atom = self.d.get_atom
        self.window = self.d.screen().root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        self.window.set_selection_owner(self.atom("CLIPBOARD_MANAGER"), X.CurrentTime)
        self.d.sync()
        self.saved: dict[str, bytes] = {}
        self.asked = threading.Event()
        self.thread = threading.Thread(target=self._serve, args=(answers, patience), daemon=True)
        self.thread.start()

    def _serve(self, answers: bool, patience: float) -> None:
        save = self.atom("SAVE_TARGETS")
        try:
            request = wait_for_event(self.d, lambda event: event.type == X.SelectionRequest and event.target == save, timeout=patience)
        except AssertionError:  # nobody asked
            return
        self.asked.set()
        if not answers:
            return
        listed = request.requestor.get_property(request.property, Xatom.ATOM, 0, 100)
        targets = list(listed.value) if listed is not None else []
        multiple = self.atom("MULTIPLE")
        self.window.change_property(multiple, self.atom("ATOM_PAIR"), 32, [atom for target in targets for atom in (target, target)])
        self.window.convert_selection(self.atom("CLIPBOARD"), multiple, multiple, request.time)
        self.d.flush()
        notice = wait_for_event(self.d, lambda event: event.type == X.SelectionNotify and event.target == multiple, timeout=5)
        if notice.property != X.NONE:
            answered = list(self.window.get_property(multiple, X.AnyPropertyType, 0, 100).value)
            for target, where in zip(answered[::2], answered[1::2]):
                if where != X.NONE:
                    self.saved[self.d.get_atom_name(target)] = bytes(self.window.get_property(where, X.AnyPropertyType, 0, 100000).value)
        self.window.set_selection_owner(self.atom("CLIPBOARD"), request.time)  # the text is the manager's now
        request.requestor.send_event(
            xevent.SelectionNotify(
                time=request.time, requestor=request.requestor, selection=request.selection,
                target=request.target, property=request.property,
            )
        )  # fmt: skip
        self.d.flush()

    def close(self) -> None:
        self.thread.join(5)
        self.d.close()


def test_the_clipboard_helper_hands_its_text_to_a_clipboard_manager_as_it_leaves(server):
    """Otherwise the text, also the user's text put back after a paste, goes with Hayate."""
    manager = ClipboardManager(server.name)
    try:
        helper = x11._ClipboardProcess(server.name)
        helper.set_text("https://example.com/report?id=42 ✓")
        started = time.monotonic()
        helper.close()
        took = time.monotonic() - started
        manager.thread.join(5)
        text = "https://example.com/report?id=42 ✓".encode()
        assert manager.saved == {
            "UTF8_STRING": text, "text/plain;charset=utf-8": text, "STRING": "https://example.com/report?id=42 ?".encode(),
            x11._SECRET_HINT: b"secret",  # it keeps the mark that keeps the text out of histories
        }  # fmt: skip
        assert server.d.get_selection_owner(server.d.get_atom("CLIPBOARD")).id == manager.window.id
        assert helper._process.returncode == 0 and took < 1.5  # it left by itself, once the manager had the text
    finally:
        manager.close()


def test_the_clipboard_helper_leaves_without_a_manager_or_its_answer(server, bench):
    """No manager: the helper leaves at once. A manager that never answers is not waited for
    longer than _HAND_OVER_TIMEOUT. A text that is no longer ours is not handed over at all."""
    for answers, limit in ((None, 0.5), (False, x11._HAND_OVER_TIMEOUT + 0.8)):
        manager = ClipboardManager(server.name, answers=False) if answers is False else None
        try:
            helper = x11._ClipboardProcess(server.name)
            helper.set_text("置いていくテキスト")
            started = time.monotonic()
            helper.close()
            took = time.monotonic() - started
            assert helper._process.returncode == 0 and took < limit, (answers, took)
            assert manager is None or manager.asked.is_set()
        finally:
            if manager is not None:
                manager.close()
    manager = ClipboardManager(server.name, patience=1.0)
    try:
        helper = x11._ClipboardProcess(server.name)
        helper.set_text("すぐに置き換わるテキスト")
        bench.ask("copy", text="アプリのテキスト")  # another program owns the clipboard now
        helper.close()
    finally:
        manager.close()
    assert not manager.asked.is_set() and manager.saved == {}
    assert bench.ask("clipboard")["text"] == "アプリのテキスト"


def test_long_clipboard_text_is_transferred_in_pieces(backend, bench):
    text = "".join(f"{number:06d} 長いテキスト\n" for number in range(60000))  # larger than one X request
    backend.set_clipboard_text(text)
    assert bench.ask("clipboard")["text"] == text
    bench.ask("copy", text=text[::-1])
    assert backend.get_clipboard_text() == text[::-1]


def test_clipboard_sequence_counts_every_copy(backend, bench, server):
    """For telling whether a copy key really copied: every copy counts, also of the same text again."""
    first = backend.clipboard_sequence()
    assert isinstance(first, int) and first >= 1
    assert backend.clipboard_sequence() == first  # nothing changed
    backend.get_clipboard_text()
    assert backend.clipboard_sequence() == first  # reading is no change
    # The server tells every client of a new keyboard mapping, even one that asked for nothing:
    # typing with borrowed key codes and a switch of layout make one, and copy nothing.
    other = xdisplay.Display(server.name)
    try:
        code = other.display.info.max_keycode
        other.change_keyboard_mapping(code, other.get_keyboard_mapping(code, 1))  # the same symbols: only the notice
        other.sync()
    finally:
        other.close()
    assert backend.clipboard_sequence() == first
    backend.set_clipboard_text("一回目")
    second = backend.clipboard_sequence()
    assert second > first
    backend.set_clipboard_text("一回目")
    third = backend.clipboard_sequence()
    assert third > second
    bench.ask("copy", text="アプリのコピー")
    fourth = wait_until(lambda: (counted := backend.clipboard_sequence()) > third and counted, what="the copy to be counted")
    other = xdisplay.Display(server.name)  # a program that copies and then quits
    try:
        window = other.screen().root.create_window(-10, -10, 1, 1, 0, X.CopyFromParent)
        window.set_selection_owner(other.get_atom("CLIPBOARD"), X.CurrentTime)
        other.sync()
        fifth = backend.clipboard_sequence()
        assert fifth > fourth
    finally:
        other.close()
    wait_until(lambda: backend.clipboard_sequence() > fifth, what="the owner's departure to be counted")


def test_clipboard_sequence_is_unknown_without_xfixes(server, monkeypatch):
    desktop = X11Backend()
    try:
        monkeypatch.setattr(xdisplay.Display, "has_extension", lambda self, name: name != "XFIXES")
        assert desktop.clipboard_sequence() is None
        assert desktop.clipboard_sequence() is None  # and not tried again
        monkeypatch.undo()
        assert desktop.clipboard_sequence() is None
    finally:
        desktop.close()
    desktop = X11Backend()
    try:
        assert desktop.clipboard_sequence() == 1
        desktop._selection_watch._display.display.socket.close()  # the connection that counts fails
        assert desktop.clipboard_sequence() is None
        assert desktop.clipboard_sequence() is None
    finally:
        desktop.close()


SAME_PROCESS = """
import json, threading, time
from PySide6.QtWidgets import QApplication
from hayate.desktop.x11 import X11Backend

app = QApplication([])
backend = X11Backend()
backend.set_clipboard_text("同じプロセス ✓")
started = time.monotonic()
seen = QApplication.clipboard().text()
took = time.monotonic() - started
QApplication.clipboard().setText("Qt から")
read = []
worker = threading.Thread(target=lambda: read.append(backend.get_clipboard_text()))
worker.start()
while worker.is_alive():  # the worker thread reads while the interface thread runs its event loop
    app.processEvents()
    time.sleep(0.005)
backend.close()
print(json.dumps({"seen": seen, "took": took, "read": read[0]}))
"""


def test_the_clipboard_works_inside_a_qt_application(server):
    """Hayate's own windows live in the backend's process; a paste there must not wait for the backend."""
    process = run_python(SAME_PROCESS, server.name, stdout=subprocess.PIPE)
    out, _ = process.communicate(timeout=60)
    assert process.returncode == 0
    result = json.loads(out)
    assert result["seen"] == "同じプロセス ✓" and result["read"] == "Qt から"
    assert result["took"] < 1.0


# ------------------------------------------------------------------------------ windows
@pytest.fixture
def managed(server):
    if not server.has_window_manager():
        pytest.skip("needs a window manager")


def test_windows_are_listed_with_what_they_are(backend, bench, server, managed):
    state = bench.state()
    listed = {window.handle: window for window in backend.list_windows()}
    for name, title in (("a", TITLE_A), ("b", TITLE_B)):
        shown = state["windows"][name]
        window = listed[shown["id"]]
        assert window.title == title
        assert window.pid == state["pid"]
        assert window.app == os.path.basename(os.path.realpath(sys.executable))
        assert window.class_name == "\0".join(server.d.create_resource_object("window", shown["id"]).get_wm_class())
        assert window.rect == Rect(*shown["frame"])
        assert window.rect.intersection(Rect(*shown["inner"])) == Rect(*shown["inner"])
        assert not window.minimized and not window.maximized


def test_windows_without_ewmh_names_are_listed_but_docks_and_desktops_are_not(backend, server, managed, monkeypatch):
    """Panels and desktop backgrounds are no place to work; clients older than EWMH still get named."""
    d = server.d

    def show(properties: dict[int, tuple[int, int, object]]):
        window = server.root.create_window(300, 300, 240, 120, 0, X.CopyFromParent)
        for atom, (kind, form, value) in properties.items():
            window.change_property(atom, kind, form, value)
        window.map()
        return window

    kinds = d.get_atom("_NET_WM_WINDOW_TYPE")
    dock = show({kinds: (Xatom.ATOM, 32, [d.get_atom("_NET_WM_WINDOW_TYPE_DOCK")])})
    background = show({kinds: (Xatom.ATOM, 32, [d.get_atom("_NET_WM_WINDOW_TYPE_DESKTOP")])})
    old = show({Xatom.WM_NAME: (Xatom.STRING, 8, b"Old-style caf\xe9"), Xatom.WM_CLASS: (Xatom.STRING, 8, b"old-app\0OldApp\0")})
    clients = d.get_atom("_NET_CLIENT_LIST")
    try:
        wait_until(
            lambda: {dock.id, background.id, old.id} <= set(server.root.get_full_property(clients, X.AnyPropertyType).value),
            what="the window manager to take the windows on",
        )
        listed = {window.handle: window for window in backend.list_windows()}
        assert dock.id not in listed and background.id not in listed
        assert {dock.id, background.id, old.id} <= {window.handle for window in backend.all_windows()}
        described = listed[old.id]
        # Without _NET_WM_PID the process comes from X-Resource: here the one that made the window, this one.
        me = os.path.basename(os.readlink("/proc/self/exe"))
        assert (described.title, described.app, described.pid, described.class_name) == ("Old-style café", me, os.getpid(), "old-app\0OldApp")
        monkeypatch.setattr(backend._display, "has_extension", lambda name: name != "X-Resource")
        described = find_window(backend, old.id)
        assert (described.app, described.pid) == ("old-app", 0)  # named after its class then
    finally:
        for window in (dock, background, old):
            window.destroy()
        d.sync()


def test_translucent_windows_are_reported_as_such(backend, server, managed):
    """A compositor lets what is behind show through these, so they hide no protected window."""
    d = server.d
    opacity = d.get_atom("_NET_WM_WINDOW_OPACITY")
    visual = next(depth for depth in d.screen().allowed_depths if depth.depth == 32).visuals[0].visual_id
    colormap = server.root.create_colormap(visual, X.AllocNone)
    windows = {
        "plain": server.root.create_window(300, 300, 200, 100, 0, X.CopyFromParent),
        "half": server.root.create_window(320, 320, 200, 100, 0, X.CopyFromParent),
        "opaque": server.root.create_window(340, 340, 200, 100, 0, X.CopyFromParent),
        "argb": server.root.create_window(
            360, 360, 200, 100, 0, 32, X.InputOutput, visual, colormap=colormap, border_pixel=0, background_pixel=0
        ),
        # A menu bypasses the window manager: it has no frame, only its own opacity counts.
        "menu": server.root.create_window(380, 380, 200, 100, 0, X.CopyFromParent, override_redirect=True),
    }
    for name in ("half", "menu"):
        windows[name].change_property(opacity, Xatom.CARDINAL, 32, [0x7FFFFFFF])
    windows["opaque"].change_property(opacity, Xatom.CARDINAL, 32, [0xFFFFFFFF])
    for window in windows.values():
        window.map()
    clients = d.get_atom("_NET_CLIENT_LIST")
    try:
        wait_until(
            lambda: {window.id for name, window in windows.items() if name != "menu"}
            <= set(server.root.get_full_property(clients, X.AnyPropertyType).value),
            what="the window manager to take the windows on",
        )
        seen = {name: find_all(backend, window.id).translucent for name, window in windows.items()}
        assert seen == {"plain": False, "half": True, "opaque": False, "argb": True, "menu": True}
        windows["opaque"].change_property(opacity, Xatom.CARDINAL, 32, [0xFFFFFFFE])  # just short of opaque
        d.sync()
        assert find_all(backend, windows["opaque"].id).translucent is True
    finally:
        for window in windows.values():
            window.destroy()
        colormap.free()
        d.sync()


def test_opacity_on_the_frame_around_a_window_counts_too(backend, server, managed):
    """transset and compositor tools put the opacity on the window manager's frame, where
    compositors read it, rather than on the application's window."""
    d = server.d
    opacity = d.get_atom("_NET_WM_WINDOW_OPACITY")
    window = server.root.create_window(300, 300, 200, 100, 0, X.CopyFromParent)
    window.change_property(Xatom.WM_NAME, Xatom.STRING, 8, b"framed")
    window.change_property(Xatom.WM_CLASS, Xatom.STRING, 8, b"framed\0Framed\0")
    window.map()
    clients = d.get_atom("_NET_CLIENT_LIST")
    try:
        wait_until(
            lambda: window.id in set(server.root.get_full_property(clients, X.AnyPropertyType).value)
            and window.query_tree().parent != server.root,
            what="the window manager to frame the window",
        )
        frame = window.query_tree().parent
        while frame.query_tree().parent != server.root:  # the frame is the root window's child
            frame = frame.query_tree().parent
        assert (find_window(backend, window.id).translucent, find_all(backend, window.id).translucent) == (False, False)
        frame.change_property(opacity, Xatom.CARDINAL, 32, [0x80000000])
        d.sync()
        assert (find_window(backend, window.id).translucent, find_all(backend, window.id).translucent) == (True, True)
        frame.change_property(opacity, Xatom.CARDINAL, 32, [0xFFFFFFFF])
        d.sync()
        assert find_all(backend, window.id).translucent is False
    finally:
        window.destroy()
        d.sync()


def test_the_frame_around_a_window_is_looked_for_a_few_levels_up(backend, server):
    """Some window managers put a window of their own between the frame and the client (KWin and
    Compiz a wrapper): the frame is the ancestor that is a child of the root window."""
    chain = [server.root.create_window(300, 300, 200, 100, 0, X.CopyFromParent, override_redirect=True)]
    for _ in range(x11._FRAME_DEPTH):
        chain.append(chain[-1].create_window(0, 0, 200, 100, 0, X.CopyFromParent))
    server.d.sync()
    try:
        with backend._lock:
            found = [backend._frame(backend._display.create_resource_object("window", window.id)) for window in chain]
        assert [None if frame is None else frame.id for frame in found] == [None] + [chain[0].id] * (x11._FRAME_DEPTH - 1) + [None]
    finally:
        chain[0].destroy()
        server.d.sync()
    with backend._lock:
        assert backend._frame(backend._display.create_resource_object("window", chain[-1].id)) is None  # gone


def test_focus_window_brings_a_window_to_the_front(backend, bench, managed):
    a, b = bench.window("a")["id"], bench.window("b")["id"]
    for wanted, other, name in ((b, a, "b"), (a, b, "a")):
        assert backend.focus_window(wanted) is True
        bench.wait(lambda s: s["windows"][name]["active"], f"window {name} to become active")
        handles = [window.handle for window in backend.list_windows()]
        assert handles.index(wanted) < handles.index(other)
        foreground = backend.foreground_window()
        assert foreground is not None and foreground.handle == wanted and foreground.foreground
        assert [window.handle for window in backend.list_windows() if window.foreground] == [wanted]


def test_typing_goes_to_the_focused_window(backend, bench, managed):
    focus(backend, bench, "other")
    backend.type_text("二番目")
    focus(backend, bench, "line")
    backend.type_text("一番目")
    state = bench.expect("line", "一番目")
    assert state["other"] == "二番目"


def test_a_click_right_after_long_typing_is_not_overtaken(backend, bench, managed):
    """Every borrowed key code keeps the window manager busy for a while; what follows has to wait for it."""
    focus(backend, bench, "line")
    backend.type_text(IROHA)
    assert backend.focus_window(bench.window("b")["id"]) is True
    click(backend, bench.center("other"))
    backend.type_text("次")
    state = bench.expect("other", "次")
    assert state["line"] == IROHA


def test_focus_window_restores_a_minimized_window(backend, bench, managed):
    b = bench.window("b")["id"]
    bench.ask("window", name="b", call="showMinimized")
    wait_until(lambda: find_window(backend, b).minimized, what="the window to be minimized")
    bench.wait(lambda s: not s["windows"]["b"]["shown"], "the application to learn that it is minimized")
    assert backend.foreground_window() is None or backend.foreground_window().handle != b
    assert backend.focus_window(b) is True
    bench.wait(lambda s: s["windows"]["b"]["active"] and not s["windows"]["b"]["minimized"], "the window to come back")
    assert not find_window(backend, b).minimized


def test_a_maximized_window_is_reported_as_such(backend, bench, server, managed):
    a = bench.window("a")["id"]
    bench.ask("window", name="a", call="showMaximized")
    try:
        wait_until(lambda: find_window(backend, a).maximized, what="the window to be maximized")
        assert find_window(backend, a).rect.width == server.size()[0]
    finally:
        bench.ask("window", name="a", call="showNormal")
    wait_until(lambda: not find_window(backend, a).maximized, what="the window to be normal again")


def test_focus_window_reports_a_window_that_does_not_exist(backend):
    assert backend.focus_window(0x7FFFFFF) is False


def foreground_handle(backend: X11Backend) -> int:
    window = backend.foreground_window()
    return window.handle if window is not None else 0


def test_dialogs_tool_windows_and_menus_are_on_the_screen_but_not_in_the_window_list(backend, bench, managed):
    """``list_windows`` holds what a taskbar shows; ``all_windows`` also what belongs to those windows."""
    a, b = bench.window("a")["id"], bench.window("b")["id"]
    assert backend.focus_window(a) is True
    dialog = bench.ask("dialog")["extras"]["dialog"]["id"]  # modal: window A takes no input while it is open
    wait_until(lambda: foreground_handle(backend) == dialog, what="the dialog to take the keyboard")
    assert [window.handle for window in backend.list_windows() if window.foreground] == [a]
    assert backend.focus_window(a) is True  # as far in front as it gets: its dialog keeps the keyboard
    assert foreground_handle(backend) == dialog
    frame = Rect(*bench.window("a")["frame"])
    tool = bench.ask("tool", rect=[frame.right + 20, frame.top + 280, 160, 80])["extras"]["tool"]["id"]
    menu = bench.ask("popup", at=[frame.right + 20, frame.top + 400])["extras"]["menu"]["id"]

    def everything() -> list[int] | None:
        handles = [window.handle for window in backend.all_windows()]
        return handles if {a, b, dialog, tool, menu} <= set(handles) else None

    handles = wait_until(everything, what="the tool window and the menu")
    listed = [window.handle for window in backend.list_windows()]
    assert {a, b} <= set(listed) and not {dialog, tool, menu} & set(listed)
    # The menu bypasses the window manager and is put in front; owned windows are stacked above their owner.
    assert handles.index(menu) < min(handles.index(handle) for handle in (a, b, dialog, tool))
    assert handles.index(dialog) < handles.index(a) and handles.index(tool) < handles.index(a)
    pid = bench.state()["pid"]
    assert {window.pid for window in backend.all_windows() if window.handle in (dialog, tool, menu)} == {pid}


def test_a_protected_application_is_blanked_out_in_its_menus_and_under_tool_windows(backend, bench, server, managed):
    from hayate.agent.observe import ScreenObserver
    from hayate.safety.policy import Policy

    state = bench.state()

    class ByProcess(Policy):
        """Protects every window of the practice windows' process."""

        def is_blocked_window(self, window) -> bool:
            return window is not None and window.pid == state["pid"]

    observer = ScreenObserver(backend, ByProcess(), own_pid=-1)  # -1: no window is Hayate's own
    a = find_window(backend, state["windows"]["a"]["id"]).rect
    # A tool window of another application across the edge of window A, like an on-screen marker: it may be
    # transparent, so it covers nothing of window A in the screenshot.
    d = server.d
    overlay = server.root.create_window(a.right - 100, a.top + 300, 200, 60, 0, X.CopyFromParent)
    overlay.change_property(d.get_atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM, 32, [d.get_atom("_NET_WM_WINDOW_TYPE_UTILITY")])
    overlay.set_wm_normal_hints(flags=Xutil.USPosition)
    overlay.set_wm_hints(flags=Xutil.InputHint, input=0)  # leaves the keyboard where it is
    overlay.map()
    d.sync()
    try:
        shown = wait_until(lambda: find_all(backend, overlay.id), what="the overlay").rect
        menu = bench.ask("popup", at=[a.right + 20, a.top + 400])["extras"]["menu"]["id"]
        popup = wait_until(lambda: find_all(backend, menu), what="the menu").rect
        assert all(window.handle != overlay.id for window in backend.list_windows())
        inside, beside = a.intersection(shown), Rect(a.right, shown.top, shown.right - a.right, shown.height)
        assert inside is not None and beside.width > 0
        assert observer.protected_at(*inside.center)
        assert not observer.protected_at(*beside.center)
        assert popup.left >= a.right and observer.protected_at(*popup.center)
    finally:
        overlay.destroy()
        d.sync()


# ------------------------------------------------------------------- the takeover watch
def test_poll_user_input_follows_the_pointer_from_another_thread(backend):
    path = [(100 + step * 7, 200 + step * 3) for step in range(60)]
    seen: list[UserInput] = []
    failures: list[BaseException] = []
    stop = threading.Event()

    def watch():
        try:
            while not stop.is_set():
                seen.append(backend.poll_user_input())
                time.sleep(0.002)
        except BaseException as exc:  # noqa: BLE001 (reported by the assertion below)
            failures.append(exc)

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        for point in path:
            backend.move(*point)
            time.sleep(0.004)
    finally:
        stop.set()
        watcher.join()
    assert not failures
    assert {sample.cursor for sample in seen} <= set(path) | {seen[0].cursor}
    assert len({sample.cursor for sample in seen}) > 10
    assert not any(sample.escape_down for sample in seen)
    assert backend.poll_user_input() == UserInput(path[-1], False)


def test_poll_user_input_sees_escape_held(backend, bench):
    focus(backend, bench, "pad")
    backend.key_down("esc")
    try:
        assert backend.poll_user_input().escape_down is True
    finally:
        backend.key_up("esc")
    assert backend.poll_user_input().escape_down is False
    bench.wait(lambda s: [k["type"] for k in s["keys"]] == ["press", "release"], "the key to arrive")


def test_poll_user_input_survives_losing_its_connection(backend):
    backend.move(40, 50)
    assert backend.poll_user_input().cursor == (40, 50)
    backend._poll_display.display.socket.close()  # what a restarted or dying server looks like
    backend.move(60, 70)
    assert backend.poll_user_input().cursor == (40, 50)  # the last known value, without raising
    assert backend.poll_user_input().cursor == (60, 70)  # reconnected


# -------------------------------------------------------------------------- open_target
PROGRAM = """#!{python}
import json, os, sys
with open({report!r} + ".tmp", "w") as out:
    leader = os.getsid(0) == os.getpid()
    json.dump({{"args": sys.argv[1:], "leader": leader, "display": os.environ.get("DISPLAY"), "cwd": os.getcwd()}}, out)
os.replace({report!r} + ".tmp", {report!r})
sys.exit({status})
"""


def install(folder: Path, name: str, report: Path, status: int = 0) -> None:
    script = folder / name
    script.write_text(PROGRAM.format(python=sys.executable, report=str(report), status=status))
    script.chmod(0o755)


def read_report(report: Path) -> dict:
    wait_until(report.exists, timeout=10, what="the started program to report")
    return json.loads(report.read_text())


def test_open_target_starts_a_program_by_name(backend, server, tmp_path, monkeypatch):
    install(tmp_path, "hayate-practice-app", tmp_path / "report.json")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    backend.open_target("  hayate-practice-app ")
    report = read_report(tmp_path / "report.json")
    assert report == {"args": [], "leader": True, "display": server.name, "cwd": os.path.expanduser("~")}


def test_open_target_opens_a_real_application(backend, bench, managed):
    if shutil.which("xterm") is None:
        pytest.skip("needs xterm")
    before = {window.handle for window in backend.list_windows()}
    backend.open_target("xterm")
    (terminal,) = wait_until(
        lambda: [window for window in backend.list_windows() if window.handle not in before and window.app == "xterm"],
        timeout=10, what="the terminal window",
    )
    try:
        assert terminal.pid > 0
        assert terminal.class_name == "xterm\0XTerm"  # what the safety policy recognises terminals by
    finally:
        os.kill(terminal.pid, signal.SIGTERM)
    wait_until(lambda: find_window(backend, terminal.handle) is None, timeout=10, what="the terminal to close")


def test_open_target_hands_files_and_links_to_xdg_open(backend, tmp_path, monkeypatch):
    report = tmp_path / "report.json"
    install(tmp_path, "xdg-open", report)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    document, dated = tmp_path / "報告 書.txt", tmp_path / "memo:12月.txt"
    document.write_text("x")
    dated.write_text("x")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    document, dated, folder = (os.path.realpath(path) for path in (document, dated, tmp_path))
    for target, handed in (
        ("https://example.com/a b?q=1&r=日本", "https://example.com/a b?q=1&r=日本"),
        ("mailto:someone@example.com", "mailto:someone@example.com"),
        ("s" + "x" * 31 + ":thing", "s" + "x" * 31 + ":thing"),  # the longest scheme the safety policy knows
        (str(document), document),
        ("報告 書.txt", document),
        ("~/報告 書.txt", document),
        ("memo:12月.txt", "memo:12月.txt"),  # a link, as the safety policy reads it, although such a file exists
        ("./memo:12月.txt", dated),  # written as a path, it is the file
        (str(tmp_path), folder),
    ):
        report.unlink(missing_ok=True)
        backend.open_target(target)
        assert read_report(report)["args"] == [handed]


def test_open_target_never_splits_or_interprets_the_target(backend, tmp_path, monkeypatch):
    install(tmp_path, "xdg-open", tmp_path / "opened.json")
    install(tmp_path, "hayate-practice-app", tmp_path / "started.json")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    not_programs = (
        "hayate-practice-app --flag", "hayate-practice-app; touch pwned", "$(hayate-practice-app)", "no-such-program",
        "s" + "x" * 32 + ":thing",  # no scheme for the safety policy, so no link here either
    )  # fmt: skip
    for target in not_programs:
        with pytest.raises(BackendError, match="Could not find"):
            backend.open_target(target)
    for target, reason in (("", "the target is empty"), ("  ", "the target is empty"), ("hayate-practice-app\0 x", "NUL character")):
        with pytest.raises(BackendError, match=reason):
            backend.open_target(target)
    script = tmp_path / "hayate-practice-app"
    backend.open_target(str(script))  # written as a path it is a file to open, not a program to run
    assert read_report(tmp_path / "opened.json")["args"] == [os.path.realpath(script)]
    assert not (tmp_path / "started.json").exists()


def test_open_target_opens_what_exists_at_a_path_and_never_a_program_of_its_name(backend, tmp_path, monkeypatch):
    """The X11 side of the contract in ``DesktopBackend.open_target``."""
    report = tmp_path / "opened.json"
    install(tmp_path, "xdg-open", report)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    real = Path(os.path.realpath(tmp_path))
    (tmp_path / "setup").mkdir()
    for script in ("setup.sh", "setup.py", "tool.sh"):  # each would leave a report if it ran
        install(tmp_path, script, tmp_path / "ran.json")
    (tmp_path / "deep" / "inner").mkdir(parents=True)
    (tmp_path / "deep" / "target.txt").write_text("the one the kernel finds")
    (tmp_path / "target.txt").write_text("the one the spelling suggests")
    (tmp_path / "link").symlink_to(tmp_path / "deep" / "inner")
    for target, handed in (
        (str(tmp_path / "setup"), real / "setup"),
        (str(tmp_path / "setup") + "/", real / "setup"),
        (str(tmp_path / "setup") + "/.", real / "setup"),
        ("~/setup", real / "setup"),
        ("~", real),
        ("./setup", real / "setup"),
        ("link/../target.txt", real / "deep" / "target.txt"),
    ):
        report.unlink(missing_ok=True)
        backend.open_target(target)
        assert read_report(report)["args"] == [str(handed)], target
    report.unlink()
    for target in (
        str(tmp_path / "tool"), "./tool", "~/tool", "tool/", str(tmp_path / "setup.sh") + "/", "setup/missing", "link/../setup",
        "~no-such-user-of-hayate",
    ):
        with pytest.raises(BackendError) as error:
            backend.open_target(target)
        assert str(error.value) == f"Nothing exists at {target!r}.", target
    time.sleep(0.3)  # what xdg-open or a script would have written by now
    assert not report.exists() and not (tmp_path / "ran.json").exists()


def test_open_target_reads_quotes_as_the_safety_policy_does(backend, tmp_path, monkeypatch):
    """The policy judges a target without the quotes around it and without any inside it. The
    same target is opened; one that a quote inside could make another file is refused."""
    report, started = tmp_path / "opened.json", tmp_path / "started.json"
    install(tmp_path, "xdg-open", report)
    install(tmp_path, "hayate-practice-app", started)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    document = tmp_path / "報告 書.txt"
    document.write_text("x")
    quoted = tmp_path / 'inv"oice'
    quoted.write_text("the policy judged 'invoice', which is not there")
    for target in ('inv"oice', str(quoted), f'"{quoted}"', f'"{tmp_path}"/inv"oice', 'hayate-practice-app"', '"hayate-practice-app" x'):
        with pytest.raises(BackendError, match="has quotes inside it"):
            backend.open_target(target)
    for target in ('" "', "''", "\"' '\""):
        with pytest.raises(BackendError, match="the target is empty"):
            backend.open_target(target)
    time.sleep(0.3)  # what xdg-open or the program would have written by now
    assert not report.exists() and not started.exists()
    real = os.path.realpath(document)
    for target, handed in (
        (f'"{document}"', real), (f"'{document}'", real), (f" \" '{document}' \" ", real), ('"報告 書.txt"', real),
        ('"https://example.com/?q="x""', 'https://example.com/?q="x"'),  # a link keeps what is inside
    ):
        report.unlink(missing_ok=True)
        backend.open_target(target)
        assert read_report(report)["args"] == [handed], target
    backend.open_target('"hayate-practice-app"')
    assert read_report(started)["args"] == []


def test_open_target_reports_what_xdg_open_cannot_do(backend, tmp_path, monkeypatch):
    document = tmp_path / "file.txt"
    document.write_text("x")
    monkeypatch.setenv("PATH", str(tmp_path))  # no xdg-open here
    with pytest.raises(BackendError, match="xdg-open is not installed"):
        backend.open_target(str(document))
    with pytest.raises(BackendError, match="xdg-open is not installed"):
        backend.open_target("https://example.com/")
    install(tmp_path, "xdg-open", tmp_path / "report.json", status=3)
    with pytest.raises(BackendError, match="could not open"):
        backend.open_target(str(document))


# ---------------------------------------------------------------------------- lifecycle
def test_close_is_final_and_can_be_repeated(server):
    desktop = X11Backend()
    assert desktop.name == "x11" and desktop.supports_capture_exclusion is False
    assert desktop.element_at(10, 10) is None and desktop.focused_element() is None
    assert desktop.access_key_controls() == []  # no accessibility interface on X11
    desktop.set_clipboard_text("kept by the helper")
    helper = desktop._clipboard._process
    assert desktop.clipboard_sequence() is not None  # opens the connection that counts clipboard changes
    watch = desktop._selection_watch._display.display.socket
    last = desktop.poll_user_input()
    desktop.close()
    desktop.close()
    assert helper.poll() is not None  # the clipboard helper has left
    assert desktop._selection_watch is None and watch.fileno() == -1  # and so has that connection
    assert desktop.poll_user_input() == last
    calls = (desktop.monitors, desktop.cursor_pos, desktop.list_windows, lambda: desktop.type_text("x"), lambda: desktop.move(1, 1))
    for call in calls:
        with pytest.raises(BackendError, match="closed"):
            call()


def test_close_gives_the_keyboard_back(server, backend, bench):
    focus(backend, bench, "line")
    keymap, journal = server.keymap(), server.journal()
    desktop = X11Backend()
    desktop.type_text("かきくけこ")
    assert server.keymap() != keymap and server.journal() != journal  # key codes are borrowed
    desktop.key_down("shift")
    desktop.key_down("henkan")
    desktop.move(*bench.center("patch"))  # where a stray button press does nothing
    desktop.mouse_down("right")
    assert server.keys_down() and server.mask() & X.Button3Mask
    desktop.close()
    assert server.keys_down() == [] and not server.mask() & X.Button3Mask
    assert server.keymap() == keymap and server.journal() == journal
    bench.expect("line", "かきくけこ")


def test_close_waits_until_the_application_has_read_the_last_keys(server, backend, bench):
    """Emptying a borrowed key code before the application has read its keys would lose what they type."""
    focus(backend, bench, "line")
    desktop = X11Backend()
    try:
        desktop.type_text("α")  # the window answers the backend's first ping
        bench.expect("line", "α")
        bench.ask("sleep", seconds=0.6)  # behind, as an application on a loaded machine can be
        desktop.type_text("Σ")
    finally:
        started = time.monotonic()
        desktop.close()
        took = time.monotonic() - started
    bench.expect("line", "αΣ")
    assert took < 2.0  # the application gives close() 3 s in all


def test_close_rests_for_an_application_that_cannot_confirm(server, backend, bench, monkeypatch):
    focus(backend, bench, "line")
    desktop = X11Backend()
    monkeypatch.setattr(desktop._keyboard, "_reader", lambda: 0)  # as if the window took no pings
    try:
        bench.ask("sleep", seconds=0.6)
        desktop.type_text("β")
    finally:
        desktop.close()
    bench.expect("line", "β")


def test_close_works_after_an_interrupted_call(server, backend, bench):
    focus(backend, bench, "line")
    keymap, journal = server.keymap(), server.journal()
    desktop = X11Backend()
    desktop.type_text("さしすせそ")
    desktop.key_down("shift")
    desktop._display.display.recv_active = 1  # what Ctrl+C in the middle of a reply leaves behind in python-xlib
    with time_limit(10):
        desktop.close()
    assert server.keys_down() == []
    assert server.keymap() == keymap and server.journal() == journal
    bench.expect("line", "さしすせそ")


KILLED = """
import time
from hayate.desktop.x11 import X11Backend

backend = X11Backend()
backend.type_text("たちつ")
backend.key_down("shift")
backend.mouse_down("left")
print("ready", flush=True)
time.sleep(60)
"""


def test_what_a_killed_instance_left_behind_is_cleaned_up(server, backend, bench):
    focus(backend, bench, "line")
    backend.move(*bench.center("patch"))  # where a stray button press does nothing
    keymap, journal = server.keymap(), server.journal()
    process = run_python(KILLED, server.name, stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline().strip() == b"ready"
    finally:
        process.kill()
        process.wait()
    assert server.keymap() != keymap and server.keys_down() and server.mask() & X.Button1Mask
    desktop = X11Backend()
    try:
        assert server.keys_down() == [] and not server.mask() & X.Button1Mask  # let go when the next one starts
        desktop.type_text("てと")  # borrowing key codes gives back the dead instance's first
    finally:
        desktop.close()
    assert server.keymap() == keymap and server.journal() == journal
    bench.expect("line", "たちつてと")


def test_two_backends_do_not_take_each_others_key_codes(server, backend, bench):
    focus(backend, bench, "line")
    keymap = server.keymap()
    backend.type_text("あ")
    desktop = X11Backend()
    try:
        desktop.type_text("い")
        backend.type_text("あう")
        desktop.type_text("いえ")
    finally:
        desktop.close()
    backend.type_text("あお")
    bench.expect("line", "あいあういえあお")
    mine = server.keymap()
    assert mine != keymap or backend._keyboard._spares  # the long-lived backend still holds its key codes


def test_backends_follow_one_another_on_worker_threads(server, backend, bench):
    """The application makes a backend on its desktop worker thread each time it starts, and tests
    start it several times in one process: backends before, closed or not, must not hold up the next."""
    focus(backend, bench, "line")
    keymap, journal = server.keymap(), server.journal()
    still_open: list[X11Backend] = []

    def lifetime(number: int) -> None:
        desktop = X11Backend()
        desktop.type_text(f"{number}✓")
        desktop.set_clipboard_text(f"{number} 番目")
        assert desktop.get_clipboard_text() == f"{number} 番目"
        assert desktop.capture(Rect(0, 0, 8, 8)).size == (8, 8)
        assert desktop.poll_user_input().cursor == desktop.cursor_pos()
        if number == 1:
            still_open.append(desktop)  # like an application whose shutdown gave up waiting for its worker
        else:
            desktop.close()

    try:
        for number in range(4):
            on_worker(lifetime, number)
        bench.expect("line", "0✓1✓2✓3✓")
    finally:
        for desktop in still_open:
            desktop.close()
    assert server.keymap() == keymap and server.journal() == journal


def test_a_refused_request_is_an_error_not_a_hang(backend):
    """python-xlib 0.33 cannot decode BadValue once RANDR is loaded and then spins forever."""
    with time_limit(10):
        with pytest.raises(xerror.BadValue):
            backend._display.get_keyboard_mapping(1, 1)  # key code 1 never exists
        assert backend.cursor_pos() == backend.cursor_pos()


def test_a_missing_display_is_reported(monkeypatch):
    with pytest.raises(BackendError, match="Could not connect"):
        X11Backend(":4711")


# ------------------------------------------------- a private server without window manager
@pytest.fixture(scope="module")
def bare():
    """A private Xvfb without a window manager: (server, practice windows, backend)."""
    xvfb = shutil.which("Xvfb")
    if xvfb is None:
        pytest.skip("needs Xvfb")
    read_end, write_end = os.pipe()
    process = subprocess.Popen(
        [xvfb, "-displayfd", str(write_end), "-screen", "0", "1280x800x24", "-nolisten", "tcp", "-noreset"],
        pass_fds=[write_end], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    os.close(write_end)
    try:
        if not select.select([read_end], [], [], 20)[0]:
            pytest.skip("Xvfb did not start")
        name = ":" + os.read(read_end, 64).decode().strip()
        connection = Server(name)
        practice = Bench(name)
        desktop = X11Backend(name)
        try:
            yield connection, practice, desktop
        finally:
            desktop.close()
            practice.close()
            connection.close()
    finally:
        os.close(read_end)
        process.terminate()
        process.wait()


def test_without_a_window_manager_windows_are_still_found_and_focused(bare):
    _, bench, backend = bare
    state = bench.state()
    a, b = state["windows"]["a"], state["windows"]["b"]
    listed = {window.handle: window for window in backend.list_windows()}
    assert set(listed) == {a["id"], b["id"]}
    assert listed[a["id"]].title == TITLE_A and listed[a["id"]].pid == state["pid"]
    assert listed[a["id"]].rect == Rect(*a["inner"]) and listed[b["id"]].rect == Rect(*b["inner"])
    for wanted, other, field in ((b, a, "other"), (a, b, "line")):
        assert backend.focus_window(wanted["id"]) is True
        assert [window.handle for window in backend.list_windows()] == [wanted["id"], other["id"]]
        foreground = backend.foreground_window()
        assert foreground is not None and foreground.handle == wanted["id"] and foreground.foreground
        click(backend, bench.center(field))
        bench.wait(lambda s: s["focus"] == field, "the field to take the focus")
        backend.type_text(f"窓 {field}")
        bench.expect(field, f"窓 {field}")
    assert backend.focus_window(0x7FFFFFF) is False


def bare_focus(bare, name: str = "line"):
    server, bench, backend = bare
    bench.ask("reset")
    assert backend.focus_window(bench.window("a")["id"])
    click(backend, bench.center(name))
    bench.wait(lambda s: s["focus"] == name, "the field to take the focus")
    return server, bench, backend


def test_without_a_window_manager_menus_and_panels_are_on_the_screen_but_not_listed(bare):
    server, bench, backend = bare_focus(bare)
    d, state = server.d, bench.state()
    a, b = state["windows"]["a"], state["windows"]["b"]
    panel = server.root.create_window(0, 770, 1280, 30, 0, X.CopyFromParent)
    panel.change_property(d.get_atom("_NET_WM_WINDOW_TYPE"), Xatom.ATOM, 32, [d.get_atom("_NET_WM_WINDOW_TYPE_DOCK")])
    panel.map()
    d.sync()
    try:
        wait_until(lambda: panel.get_attributes().map_state == X.IsViewable, what="the panel")
        panel.set_input_focus(X.RevertToPointerRoot, X.CurrentTime)
        d.sync()
        assert backend.foreground_window() is None  # a panel has the keyboard, no application
        menu = bench.ask("popup", at=[a["inner"][0] + 700, a["inner"][1] + 300])["extras"]["menu"]["id"]

        def everything() -> list[int] | None:
            handles = [window.handle for window in backend.all_windows()]
            return handles if {menu, panel.id, a["id"], b["id"]} <= set(handles) else None

        handles = wait_until(everything, what="the menu")
        assert handles.index(menu) < handles.index(panel.id) < handles.index(a["id"])  # the stacking order, top first
        assert {window.handle for window in backend.list_windows()} == {a["id"], b["id"]}
    finally:
        bench.ask("close_extras")
        panel.destroy()
        d.sync()


def test_every_named_key_can_be_pressed(bare):
    server, bench, backend = bare_focus(bare, "pad")
    press_named_keys(backend, bench, server, sorted(NAMED_KEYS))


def test_a_left_handed_mouse_still_clicks_left(bare):
    server, bench, backend = bare_focus(bare)
    mapping = list(server.d.get_pointer_mapping())
    swapped = [3, 2, 1] + mapping[3:]
    server.d.set_pointer_mapping(swapped)
    server.d.sync()
    try:
        point = bench.center("pad")
        for button in ("left", "right"):
            click(backend, point, button)
        backend.scroll(0, 1)
        state = bench.wait(lambda s: len(s["mouse"]) == 4 and s["wheel"], "two clicks and a wheel notch")
        assert [(e["type"], e["button"]) for e in state["mouse"]] == [
            ("press", "left"), ("release", "left"), ("press", "right"), ("release", "right"),
        ]
        assert state["wheel"] == [[0, -120]]
    finally:
        server.d.set_pointer_mapping(mapping)
        server.d.sync()


def test_typing_with_caps_lock_on_keeps_the_case(bare):
    server, bench, backend = bare_focus(bare)
    press(backend, "capslock")
    assert server.mask() & X.LockMask
    try:
        backend.type_text("Hello World, é É あ ab")
        bench.expect("line", "Hello World, é É あ ab")
        assert server.mask() & X.LockMask  # still on for the user
    finally:
        press(backend, "capslock")
    assert not server.mask() & X.LockMask


def test_without_free_key_codes_typing_stops_with_an_error_and_no_key_down(bare):
    server, bench, _ = bare_focus(bare)
    taken = set((server.journal() or [])[1::2])  # the bare backend's borrowed key codes stay its own
    filled = [code for code, row in enumerate(server.keymap(), server.first) if not any(row) and code not in taken]
    for code in filled:
        server.d.change_keyboard_mapping(code, [(XK.XK_F35, XK.XK_F35)])  # a key nobody presses here
    server.d.sync()
    desktop = X11Backend(server.name)
    try:
        with pytest.raises(BackendError, match="no free key codes"):
            desktop.type_text("ab日本")
        with pytest.raises(BackendError, match="no free key codes"):
            desktop.key_down("鍵")  # not even on a key code the bare backend borrowed
        assert server.keys_down() == []
        bench.expect("line", "ab")  # what the layout has is typed up to the first character it lacks
    finally:
        desktop.close()
        for code in filled:
            server.d.change_keyboard_mapping(code, [(X.NoSymbol, X.NoSymbol)])
        server.d.sync()


def set_layout(server: Server, *arguments: str) -> None:
    setxkbmap = shutil.which("setxkbmap")
    if setxkbmap is None:
        pytest.skip("needs setxkbmap")
    done = subprocess.run([setxkbmap, "-display", server.name, *arguments], capture_output=True, timeout=30, check=False)
    if done.returncode != 0:
        pytest.skip(f"setxkbmap cannot load this layout: {done.stderr.decode(errors='replace').strip()}")


@pytest.mark.parametrize("layout", ["jp", "de", "fr"])
def test_typing_does_not_depend_on_the_keyboard_layout(bare, layout):
    server, bench, backend = bare_focus(bare)
    text = "Hello, World! @[]{}:;^~\\|_\"'#&*()+-=<>?/ yzYZ äöüß éàç 日本語 🎉"
    try:
        backend.type_text("あ")  # borrow key codes on the old layout first
        bench.expect("line", "あ")  # a new layout would change what keys still on their way mean
        set_layout(server, "-layout", layout)
        backend.type_text(text)
        bench.expect("line", "あ" + text)
        press(backend, "ctrl", "a")
        press(backend, "shift", "a")
        press(backend, "?")
        bench.expect("line", "A?")
    finally:
        set_layout(server, "-layout", "us")


def test_typing_while_the_second_layout_group_is_active(bare):
    server, bench, backend = bare_focus(bare)
    try:
        set_layout(server, "-layout", "us,ru")
        spare = next(code for code, row in enumerate(server.keymap(), server.first) if not any(row))
        server.d.change_keyboard_mapping(spare, [(0xFE08, 0xFE08)])  # ISO_Next_group
        server.d.sync()
        server.d.xtest_fake_input(X.KeyPress, spare)
        server.d.xtest_fake_input(X.KeyRelease, spare)
        server.d.sync()
        if server.mask() >> 13 & 3 != 1:
            pytest.skip("could not switch to the second layout group")
        backend.type_text("Hello привет, Мир! 123 日本")
        bench.expect("line", "Hello привет, Мир! 123 日本")
        press(backend, "ctrl", "a")
        press(backend, "shift", "a")
        bench.expect("line", "A")
    finally:
        set_layout(server, "-layout", "us")


def test_several_monitors_are_numbered_primary_first(bare):
    """Last here: the practice windows' toolkit sees its screens come and go."""
    server, _, backend = bare
    xrandr = shutil.which("xrandr")
    if xrandr is None:
        pytest.skip("needs xrandr")
    (whole,) = backend.monitors()
    half, height = whole.rect.width // 2, whole.rect.height
    wanted = {  # name -> (place, what xrandr calls it, the outputs it shows)
        "main": (Rect(half, 0, half, 500), "*main", whole.name),  # the star makes it the primary one
        "west": (Rect(0, 0, half, height), "west", "none"),
        "copy": (Rect(0, 0, half, height), "copy", "none"),  # shows the same pixels as "west"
        "south": (Rect(half, 500, half, height - 500), "south", "none"),
    }
    added = []
    try:
        for name, (rect, spelled, outputs) in wanted.items():
            size = f"{rect.width}/{rect.width // 4}x{rect.height}/{rect.height // 4}+{rect.left}+{rect.top}"
            command = [xrandr, "-d", server.name, "--setmonitor", spelled, size, outputs]
            if subprocess.run(command, capture_output=True, timeout=30, check=False).returncode != 0:
                pytest.skip("this server cannot be given several monitors")
            added.append(name)
        monitors = backend.monitors()
        assert [(m.index, m.rect, m.primary, m.scale) for m in monitors] == [
            (0, wanted["main"][0], True, 1.0), (1, wanted["west"][0], False, 1.0), (2, wanted["south"][0], False, 1.0),
        ]
        assert [m.name for m in monitors if m.index != 1] == ["main", "south"]
        assert backend.primary_monitor().name == "main" and backend.virtual_rect() == whole.rect
        assert backend.capture(monitors[2].rect).size == (half, height - 500)
    finally:
        for name in added:
            subprocess.run([xrandr, "-d", server.name, "--delmonitor", name], capture_output=True, timeout=30, check=False)
    assert backend.monitors() == [whole]
