"""End-to-end checks against real Windows programs: Notepad and the installed browsers.

The practice window in ``test_desktop_e2e.py`` is a Qt program. Real work happens in other
kinds of programs, so the same scripted requests are run against a classic Windows program
and against Chrome / Edge showing a small local page that reports what it received in its
window title. Windows only, and only with ``HAYATE_DESKTOP_TESTS=1``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from support.desk import Rig, colour_close, note, wait_for

pytestmark = [
    pytest.mark.desktop,
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows programs"),
    pytest.mark.skipif(os.environ.get("HAYATE_DESKTOP_TESTS") != "1", reason="moves the real pointer; set HAYATE_DESKTOP_TESTS=1"),
]

BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "edge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
}

PAGE = """<!doctype html>
<html lang="en" translate="no"><head><meta charset="utf-8"><meta name="google" content="notranslate">
<title>HAYATE loading</title>
<style>
  html, body { margin: 0; height: 400vh; font: 20px sans-serif; }
  #box { position: fixed; left: 0; top: 0; width: 100vw; height: 35vh; box-sizing: border-box; font-size: 28px; border: 6px solid #00aa66; }
  #go { position: fixed; left: 0; top: 35vh; width: 50vw; height: 25vh; background: #ff00aa; color: #fff; font-size: 30px; border: 0; }
  #send { position: fixed; left: 50vw; top: 35vh; width: 50vw; height: 25vh; background: #ffc800; color: #000; font-size: 30px; border: 0; }
  #rest { position: fixed; left: 0; top: 60vh; width: 100vw; height: 40vh; background: #00c8ff; }
</style></head><body>
<textarea id="box" placeholder="type here"></textarea>
<button id="go">Count</button>
<button id="send">送信する</button>
<div id="rest"></div>
<script>
  let count = 0, sent = 0;
  const box = document.getElementById('box');
  function show() { document.title = 'HAYATE v=' + box.value + ' c=' + count + ' m=' + sent + ' s=' + Math.round(scrollY) + ' #'; }
  box.addEventListener('input', show);
  document.getElementById('go').addEventListener('click', () => { count++; show(); });
  document.getElementById('send').addEventListener('click', () => { sent++; show(); });
  addEventListener('scroll', show);
  show();
</script></body></html>
"""


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    r.close()


def kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def window(rig, predicate):
    return next((w for w in rig.windows() if predicate(w)), None)


def point_in(rig, find, fx: float, fy: float):
    """A point inside a window, as fractions of its outer rectangle, in model coordinates."""
    w = find()
    return rig.at((round(w.rect.left + w.rect.width * fx), round(w.rect.top + w.rect.height * fy)))


# ---- Notepad ------------------------------------------------------------------------------
def test_notepad_is_opened_and_takes_japanese_text(rig):
    rig.auto_confirm()
    before = {w.handle for w in rig.windows()}
    text = "こんにちは、ハヤテです。ABC 123 ～①"
    try:
        done = rig.run(
            [{"action": "open", "text": "notepad"}],
            [{"action": "type", "text": text}],
            [{"action": "key", "text": "ctrl+a"}, {"action": "key", "text": "ctrl+c"}, {"action": "read_clipboard"}],
        )
        assert done.outcome == "done", rig.outs
        assert "is now the active window" in rig.outs[0], rig.outs[0]
        assert text in rig.outs[-1], rig.outs[-1]
        opened = [w for w in rig.windows() if w.handle not in before]
        note(f"notepad: opened as {[(w.title, w.app) for w in opened]}")
        assert any("notepad" in w.app.lower() for w in opened), opened
    finally:
        for w in rig.windows():
            if w.handle not in before and w.pid and "notepad" in w.app.lower():
                kill_tree(w.pid)


# ---- browsers -----------------------------------------------------------------------------
class Browser:
    def __init__(self, name: str, tmp_path: Path):
        exe = next((p for p in BROWSERS[name] if os.path.exists(p)), None)
        if exe is None:
            pytest.skip(f"{name} is not installed")
        page = tmp_path / "page.html"
        page.write_text(PAGE, encoding="utf-8")
        self.process = subprocess.Popen([
            exe, f"--user-data-dir={tmp_path / 'profile'}", "--no-first-run", "--no-default-browser-check",
            "--disable-search-engine-choice-screen", "--disable-features=Translate,TranslateUI,PrivacySandboxSettings4,msEdgeWelcomePage",
            "--hide-crash-restore-bubble", "--new-window", "--window-position=30,20", "--window-size=900,640",
            page.as_uri(),
        ])

    def close(self):
        kill_tree(self.process.pid)


@pytest.fixture(params=["chrome", "edge"])
def browser(request, tmp_path):
    b = Browser(request.param, tmp_path)
    b.name = request.param
    yield b
    b.close()


def test_a_web_page_in_the_browser(rig, browser):
    """Typing Japanese, clicking, scrolling and the safety net, in Chrome and in Edge."""
    rig.auto_confirm(approve=False)  # the only confirmation expected is the one for 送信する: decline it

    def page():
        return window(rig, lambda w: w.title.startswith("HAYATE v="))

    def title():
        w = page()
        return w.title if w is not None else ""

    wait_for(page, timeout=60, what=f"the page to open in {browser.name}")
    time.sleep(1.5)  # first-run bubbles settle
    text = "日本語の入力テスト abc 123"
    done = rig.run(
        lambda: [{"action": "left_click", "coordinate": point_in(rig, page, 0.5, 0.30)}, {"action": "type", "text": text}],
        lambda: [{"action": "left_click", "coordinate": point_in(rig, page, 0.25, 0.55)}],
        lambda: [{"action": "wait", "duration": 0.7}, {"action": "left_click", "coordinate": point_in(rig, page, 0.25, 0.55)}],
        lambda: [{"action": "scroll", "coordinate": point_in(rig, page, 0.5, 0.85), "scroll_direction": "down", "scroll_amount": 5}],
        lambda: [{"action": "screenshot"}],
        request="ページを操作して",
    )
    assert done.outcome == "done", rig.outs
    wait_for(lambda: f"v={text} c=2 " in title(), timeout=10, what=f"typed text and two clicks; title is {title()!r}")
    scrolled = wait_for(lambda: int(title().split(" s=")[1].split(" ")[0]) > 0, timeout=10, what=f"the page to scroll; title is {title()!r}")
    assert scrolled

    # the model's picture shows the page where it is (GPU-drawn windows are captured too)
    image = rig.images[-1]
    viewport = rig.executor.last_observation.viewport
    w = page()
    # sampled below the button labels, which sit in the middle of the buttons
    for (fx, fy), colour in (((0.25, 0.63), (255, 0, 170)), ((0.75, 0.63), (255, 200, 0)), ((0.5, 0.85), (0, 200, 255))):
        x, y = viewport.to_image(round(w.rect.left + w.rect.width * fx), round(w.rect.top + w.rect.height * fy))
        assert colour_close(image.getpixel((x, y)), colour, 60), f"{browser.name}: {(fx, fy)} is {image.getpixel((x, y))}"

    # a button called 送信する: is it caught although the script (the "model") does not ask?
    spot = (round(w.rect.left + w.rect.width * 0.75), round(w.rect.top + w.rect.height * 0.55))
    element = rig.controller._worker.call(rig.backend.element_at, *spot)
    note(f"{browser.name}: the control under the pointer is reported as {element}")
    done = rig.run(lambda: [{"action": "left_click", "coordinate": point_in(rig, page, 0.75, 0.55)}], request="送信ボタンを押して")
    assert done.outcome == "done", rig.outs
    time.sleep(0.5)
    sent = int(title().split(" m=")[1].split(" ")[0])
    caught = [c.source for c in rig.confirms]
    note(f"{browser.name}: 送信する pressed without asking -> confirmations {caught}, page saw {sent} press(es)")
    if element is not None and "送信" in (element.name or ""):
        assert caught == ["policy"] and sent == 0  # asked, declined, not pressed
    else:
        assert sent == 1  # this browser did not name the button, so only the model's own confirmation applies
