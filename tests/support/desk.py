"""Helpers for checks that operate a real desktop (see ``test_desktop_e2e.py``)."""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from PIL import Image

from hayate.agent.session import AgentController
from hayate.config import SettingsStore
from hayate.events import ConfirmRequested, EventLog, Phase, TaskFinished

from .scripted import PLAN_AUTH, Hub, assistant, tool_use

TARGET = Path(__file__).parent / "target_app.py"
STALE = "no longer looks like your last screenshot"


def wait_for(condition, timeout=10.0, what="condition", interval=0.03):
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(interval)


class Target:
    """The practice window, running in its own process."""

    def __init__(self, tmp_path: Path, pos=(60, 50), ime: bool = False):
        self.path = tmp_path / "target.json"
        env = dict(os.environ)
        env.pop("QT_QPA_PLATFORM", None)  # the window has to be on the real display
        command = [sys.executable, str(TARGET), str(self.path), "--pos", f"{pos[0]},{pos[1]}"]
        self.process = subprocess.Popen(command + (["--ime"] if ime else []), env=env)
        self.wait(lambda s: s["active"] and "name" in s["geometry"], what="the practice window", timeout=30)
        time.sleep(0.4)  # let the window manager finish placing it

    def state(self) -> dict:
        for _ in range(100):
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.02)
        raise AssertionError("the practice window wrote no state")

    def wait(self, condition, what="the practice window to change", timeout=8.0) -> dict:
        def check():
            if not self.path.exists():
                assert self.process.poll() is None, "the practice window exited"
                return None
            state = self.state()
            return state if condition(state) else None

        try:
            return wait_for(check, timeout=timeout, what=what)
        except AssertionError:
            shown = {k: v for k, v in (self.state() if self.path.exists() else {}).items() if k != "geometry"}
            raise AssertionError(f"timed out waiting for {what}; state: {json.dumps(shown, ensure_ascii=False)[:1500]}") from None

    def rect(self, name: str) -> tuple[int, int, int, int]:
        return tuple(self.state()["geometry"][name])

    def center(self, name: str, dx: float = 0.5, dy: float = 0.5) -> tuple[int, int]:
        x, y, w, h = self.rect(name)
        return (round(x + w * dx), round(y + h * dy))

    def close(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Rig:
    """An AgentController on the real desktop with a scripted Claude."""

    def __init__(self, tmp_path: Path, target: "Target | None" = None, **settings):
        self.target = target
        self.confirms: list[ConfirmRequested] = []
        self.store = SettingsStore(tmp_path / "settings.json")
        if settings:
            self.store.update(**settings)
        self.log = EventLog()
        self.hub = Hub()
        self.controller = AgentController(
            self.store, self.log, client_factory=self.hub.factory, auth_check=lambda: PLAN_AUTH, work_dir=tmp_path / "work",
        )
        self.hub.controller = self.controller
        self.outs: list[str] = []
        self.images: list[Image.Image] = []
        self._closed = False
        self.controller.start()
        wait_for(lambda: self.controller.phase == Phase.IDLE, timeout=30, what="the controller to be ready")

    # ---- inside a script
    @property
    def executor(self):
        return self.controller._executor

    @property
    def backend(self):
        return self.controller._backend

    def at(self, point) -> list[int]:
        """Screen point (physical px) -> the coordinate the model would send for it."""
        return list(self.executor.last_observation.viewport.to_image(*point))

    def click(self, name, action="left_click", dx=0.5, dy=0.5, **extra) -> dict:
        return {"action": action, "coordinate": self.at(self.target.center(name, dx, dy)), **extra}

    def windows(self) -> list:
        return self.on_desktop(self.backend.list_windows)

    def on_desktop(self, fn, *args, timeout: float = 30.0):
        """Run ``fn`` on the app's desktop thread, as the app does, and return its result.

        The wait keeps this thread's window messages flowing. A UI Automation look-up that
        lands on a window of this process (a panel, or one left over from an earlier test) is
        answered by the thread that owns that window, which is this one, so a plain blocking
        wait deadlocks; on Windows CI one did, until the job's time limit. A call that hangs
        fails the check instead.
        """
        future = self.controller._worker.submit(fn, *args)
        deadline = time.monotonic() + timeout
        while not future.done():
            if time.monotonic() > deadline:
                raise AssertionError(f"the desktop thread did not finish {getattr(fn, '__qualname__', fn)!r} within {timeout:g} s")
            _pump_window_messages()
            concurrent.futures.wait([future], timeout=0.02)
        return future.result()

    def auto_confirm(self, approve: bool = True) -> None:
        """Answer every confirmation the way a user who always agrees (or never does) would."""

        def answer():
            seen = 0
            while not self._closed:
                requests = self.log.of(ConfirmRequested)
                for request in requests[seen:]:
                    self.confirms.append(request)
                    self.controller.answer_confirm(request.request_id, approve)
                seen = len(requests)
                time.sleep(0.05)

        threading.Thread(target=answer, daemon=True).start()

    async def do(self, make_actions, confirm=None) -> str:
        """Send one batch the way the model does, looking again when the screen had changed."""
        text = ""
        for _attempt in range(4):
            actions = make_actions() if callable(make_actions) else make_actions
            args = {"actions": actions}
            if confirm:
                args["confirm"] = confirm
            await _pause(0.3)  # the tool refuses calls that follow each other too fast
            out = await self.hub.runtime.computer(args)
            text = out["content"][0]["text"]
            self.outs.append(text)
            for part in out["content"][1:]:
                if part.get("type") == "image":
                    self.images.append(Image.open(io.BytesIO(base64.b64decode(part["data"]))).convert("RGB"))
            if STALE not in text:
                break
        return text

    def run(self, *batches, request="練習帳を操作して", timeout=90.0) -> TaskFinished:
        """One request whose script sends the given batches in order."""
        count = len(self.log.of(TaskFinished))

        async def script(client):
            yield tool_use()
            for batch in batches:
                if isinstance(batch, tuple):
                    await self.do(batch[0], confirm=batch[1])
                else:
                    await self.do(batch)
            yield assistant("終わりました")

        self.hub.scripts.append(script)
        self.controller.submit(request)
        wait_for(lambda: len(self.log.of(TaskFinished)) > count, timeout=timeout, what="the request to finish")
        return self.log.of(TaskFinished)[count]

    def close(self):
        self._closed = True
        self.controller.shutdown()


async def _pause(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


def _pump_window_messages() -> None:
    """Let Qt handle what is waiting for this thread, if this is the GUI thread of a Qt app."""
    qt = sys.modules.get("PySide6.QtCore")
    app = qt.QCoreApplication.instance() if qt is not None else None
    if app is not None and app.thread() is qt.QThread.currentThread():
        app.processEvents()


def close_to(a, b, tolerance=1) -> bool:
    return abs(a[0] - b[0]) <= tolerance and abs(a[1] - b[1]) <= tolerance


def colour_close(a, b, tolerance=40) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a[:3], b[:3]))


def nudge_pointer(steps: int = 8) -> None:
    """Move the pointer the way a person's hand would: from outside the app, bit by bit."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        point = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(point))
        for step in range(1, steps + 1):
            user32.SetCursorPos(point.x + step * 25, point.y + step * 12)
            time.sleep(0.03)
    else:
        from Xlib import display

        d = display.Display()
        root = d.screen().root
        pointer = root.query_pointer()
        for step in range(1, steps + 1):
            root.warp_pointer(pointer.root_x + step * 25, pointer.root_y + step * 12)
            d.sync()
            time.sleep(0.03)
        d.close()



def user_click(x: int, y: int, pause=time.sleep) -> None:
    """A click from the user's own hand: the real pointer goes to the physical point and presses the left button."""
    if sys.platform == "win32":
        import ctypes

        user32 = ctypes.WinDLL("user32")
        user32.SetCursorPos(int(x), int(y))
        pause(0.08)
        for flags in (0x0002, 0x0004):  # left button down, up
            user32.mouse_event(flags, 0, 0, 0, 0)
            pause(0.04)
    else:
        from Xlib import X, display
        from Xlib.ext import xtest

        d = display.Display()
        xtest.fake_input(d, X.MotionNotify, x=int(x), y=int(y))
        d.sync()
        pause(0.08)
        for kind in (X.ButtonPress, X.ButtonRelease):
            xtest.fake_input(d, kind, 1)
            d.sync()
            pause(0.04)
        d.close()


def user_keys(*codes: int, pause=time.sleep, hold: float = 0.0, late: float = 0.0) -> None:
    """The user presses the given virtual keys together (Windows only), and keeps them down ``hold`` s longer.

    They come up in the reverse order, the last one first; the others ``late`` s after it (Ctrl+Alt let
    go of at leisure after Space)."""
    import ctypes

    user32 = ctypes.WinDLL("user32")
    for code in codes:
        user32.keybd_event(code, 0, 0, 0)
        pause(0.03)
    if hold > 0:
        pause(hold)
    for index, code in enumerate(reversed(codes)):
        user32.keybd_event(code, 0, 0x0002, 0)  # key up
        pause(0.03 + (late if index == 0 else 0.0))


def note(text: str) -> None:
    """Record a fact about this desktop for whoever reads the run (shown with the results in CI)."""
    path = Path(os.environ.get("HAYATE_DESKTOP_NOTES", "desktop-notes.txt"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text.rstrip() + "\n")


def shot(name: str, rect: tuple[int, int, int, int] | None = None) -> None:
    """Keep a picture of the screen (or of ``rect``: x, y, width, height) for the reader of the run."""
    try:
        import mss

        folder = Path(os.environ.get("HAYATE_DESKTOP_SHOTS", "desktop-shots"))
        folder.mkdir(parents=True, exist_ok=True)
        with (getattr(mss, "MSS", None) or mss.mss)() as grabber:
            screen = grabber.monitors[1]
            area = screen
            if rect is not None:
                left, top = max(rect[0], screen["left"]), max(rect[1], screen["top"])
                right = min(rect[0] + rect[2], screen["left"] + screen["width"])
                bottom = min(rect[1] + rect[3], screen["top"] + screen["height"])
                area = {"left": left, "top": top, "width": max(right - left, 1), "height": max(bottom - top, 1)}
            grabbed = grabber.grab(area)
        index = len(list(folder.glob("*.png"))) + 1
        Image.frombytes("RGB", grabbed.size, grabbed.bgra, "raw", "BGRX").save(folder / f"{index:02d}_{name[:60]}.png")
    except Exception as e:  # a missing picture must never fail a check
        note(f"shot {name}: not taken ({e})")
