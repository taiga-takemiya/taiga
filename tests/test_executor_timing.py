"""How long the executor waits, and what its closing screenshot shows (round 2B, latency).

The closing screenshot waits for a late reaction to a click or Enter, motion elsewhere on the
screen (a video) does not hold every wait up, the tooltip wait after mouse_move is only paid
where a tooltip can matter, protected windows and our own panel are blanked wherever they were
around the capture, and a black screen is never sent as a screenshot.
"""

import io
import random
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

import hayate.agent.executor as executor_module
import hayate.agent.observe as observe_module
from hayate import strings as S
from hayate.agent.executor import ActionExecutor, Timing
from hayate.agent.observe import ScreenObserver
from hayate.desktop.base import Rect
from hayate.desktop.fake import FakeBackend
from hayate.events import EventLog, Notice
from hayate.safety.guard import RunGuard
from hayate.safety.policy import Policy

MASK = (38, 38, 42)  # observe._MASK_COLOR
OWN = (120, 124, 132)  # observe._OWN_COLOR
BG = (236, 238, 242)  # FakeBackend's background
PANEL = (200, 30, 200)  # what our panel looks like when a capture catches it
DIALOG = (20, 60, 160)  # far from the background in grey, as a real dialog with text and borders is
#: captures happen back to back, so these tests count captures instead of timing them
FAST = replace(Timing.instant(), settle_poll=0.002, settle_max=1.0)
#: the real delays, for tests on a virtual clock (no human pointer to wait for)
REAL = Timing(idle_needed=0)


class Clock:
    """Virtual time for the executor and the observer: their sleeps and captures move it on,
    nothing waits for real, so what a test sees never depends on thread scheduling or on how busy
    the machine is. ``after(delay, fn)`` runs ``fn(fb)`` at the first capture at or after that
    time: an application that repaints a moment later."""

    CAPTURE = 0.01  # what one capture costs

    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.now = 1000.0
        self.due = []
        self.waits = []  # (start, end) of every _settle

    def attach(self, fb, ex):
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=lambda seconds: None)
        self.monkeypatch.setattr(executor_module, "time", clock)
        self.monkeypatch.setattr(observe_module, "time", clock)

        def sleep(seconds):
            ex.guard.check()
            self.now += max(0.0, seconds)

        self.monkeypatch.setattr(ex.guard, "sleep", sleep)
        real_capture = fb.capture

        def capture(rect):
            self.now += self.CAPTURE
            due = [item for item in self.due if item[0] <= self.now]
            self.due = [item for item in self.due if item[0] > self.now]
            for _, fn in sorted(due, key=lambda item: item[0]):
                fn(fb)
            return real_capture(rect)

        fb.capture = capture
        real_settle = ex._settle

        def settle(**kwargs):
            start = self.now
            try:
                return real_settle(**kwargs)
            finally:
                self.waits.append((start, self.now))

        self.monkeypatch.setattr(ex, "_settle", settle)

    def after(self, delay, fn):
        self.due.append((self.now + delay, fn))

    @property
    def closing_wait(self):
        start, end = self.waits[-1]
        return end - start


def make(fb=None, *, timing=None, blocked=None, own=None, quality="max", clock=None):
    fb = fb or FakeBackend(800, 600)
    policy = Policy(blocked or [])
    log = EventLog()
    guard = RunGuard(fb, interval=0.005, escape_grace=0.05)
    observer = ScreenObserver(fb, policy, quality=quality, own_pid=4242, own_rects=own)
    asked = []
    ex = ActionExecutor(
        fb, observer, policy, guard, log, confirm=lambda *a: asked.append(a) or True, timing=timing or Timing.instant()
    )
    if clock is not None:
        clock.attach(fb, ex)
    guard.begin_task()
    ex.begin_task(1)
    ex.look()
    return fb, ex, log, asked


def count_full_captures(fb):
    """A list that grows by one at every capture of the whole screen."""
    full = fb.monitors()[0].rect
    seen = []
    real = fb.capture

    def capture(rect):
        if rect == full:
            seen.append(rect)
        return real(rect)

    fb.capture = capture
    return seen


def before_capture(fb, n, change):
    """Run ``change(fb)`` right before the n-th capture of the whole screen from now: an
    application that repaints a moment after it was clicked."""
    full = fb.monitors()[0].rect
    left = [n]
    real = fb.capture

    def capture(rect):
        if rect == full and left[0] > 0:
            left[0] -= 1
            if left[0] == 0:
                change(fb)
        return real(rect)

    fb.capture = capture


def dialog(fb):
    fb.fill(Rect(150, 300, 500, 250), DIALOG)


def colors(image):
    """Every colour in a picture."""
    return {color for _, color in image.convert("RGB").getcolors(1 << 24)}


def shows_dialog(result):
    return result.observation is not None and result.observation.frame.getpixel((400, 450)) == DIALOG


# ---- C2: a late reaction to a click or Enter ---------------------------------------------------
def test_a_click_on_a_button_waits_for_a_late_reaction():
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "検索", lambda b: before_capture(b, 5, dialog))
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert result.executed == 1 and shows_dialog(result)


@pytest.mark.parametrize("role", ["Hyperlink", "MenuItem", "TabItem", "Text"])
def test_controls_that_usually_react_elsewhere_are_waited_for(role):
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "次へ", lambda b: before_capture(b, 4, dialog), role=role)
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [360, 120]}]))


def test_a_double_click_on_a_list_item_waits_for_what_it_opens():
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 200, 24), "報告書.docx", lambda b: before_capture(b, 4, dialog), role="ListItem")
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    assert shows_dialog(ex.run([{"action": "double_click", "coordinate": [360, 112]}]))


def test_a_right_click_waits_for_its_menu():
    fb, ex, log, asked = make(timing=replace(FAST, react_wait=2.0))
    real_up = fb.mouse_up

    def mouse_up(button="left"):
        real_up(button)
        if button == "right":
            before_capture(fb, 4, dialog)

    fb.mouse_up = mouse_up
    assert shows_dialog(ex.run([{"action": "right_click", "coordinate": [100, 100]}]))


def test_the_buttons_own_feedback_does_not_end_the_wait():
    """Pressed look and focus ring are drawn at once; the dialog comes later."""
    fb = FakeBackend(800, 600)

    def pressed(b):
        b.fill(Rect(297, 97, 126, 46), (0, 60, 140))  # focus ring just outside the button, darker face
        before_capture(b, 5, dialog)

    fb.add_button(Rect(300, 100, 120, 40), "保存", pressed)
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [360, 120]}]))


def test_an_immediate_reaction_is_not_held_up():
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "OK", dialog)
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    full = count_full_captures(fb)
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert shows_dialog(result) and len(full) == 2


@pytest.mark.parametrize("where", ["nothing", "Edit", "CheckBox", "Pane"])
def test_a_click_where_no_reaction_is_likely_takes_two_captures(where, monkeypatch):
    """The latency budget: a click on a still screen is not slower than before."""
    fb = FakeBackend(800, 600)
    if where != "nothing":
        fb.add_button(Rect(300, 100, 120, 40), "名前", lambda b: None, role=where, color=(255, 255, 255))
    clock = Clock(monkeypatch)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    full = count_full_captures(fb)
    ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert len(full) == 2 and clock.closing_wait < REAL.settle_min + REAL.settle_poll + 0.05


def test_the_wait_for_a_reaction_that_never_comes_is_bounded(monkeypatch):
    """A click on a button that ends up not reacting costs at most react_wait (0.8 s, the lead's
    decision) and one more look."""
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "何もしないボタン", lambda b: None)
    clock = Clock(monkeypatch)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert REAL.react_wait == 0.8
    assert result.observation is not None and 0.8 <= clock.closing_wait <= 0.8 + REAL.settle_poll + 0.05


def test_no_reaction_is_waited_for_after_a_batch_that_did_not_finish():
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "検索", lambda b: before_capture(b, 4, dialog))
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    full = count_full_captures(fb)
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}, {"action": "left_click", "coordinate": [900, 10]}])
    assert result.failed and len(full) == 2


def search_box(fb):
    """A focused one-line field; typing draws text into it and a list of suggestions below it."""
    fb.focused = fb.add_button(Rect(100, 40, 400, 30), "検索", role="Edit", color=(255, 255, 255))
    real_type, real_down = fb.type_text, fb.key_down

    def results(b):
        b.fill(Rect(50, 90, 700, 500), DIALOG)

    def type_text(text):
        real_type(text)
        fb.fill(Rect(104, 44, 8 * len(text.rstrip("\n")), 20), (20, 20, 20))
        fb.fill(Rect(100, 70, 400, 120), (235, 235, 255))  # suggestions drop down while typing
        if text.endswith("\n"):
            before_capture(fb, 5, results)

    def key_down(key):
        real_down(key)
        if key == "enter":
            before_capture(fb, 5, results)

    fb.type_text, fb.key_down = type_text, key_down


@pytest.mark.parametrize(
    "actions",
    [
        [{"action": "type", "text": "hayate\n"}],
        [{"action": "type", "text": "hayate"}, {"action": "key", "text": "Return"}],
        [{"action": "type", "text": "hayate"}, {"action": "key", "text": "Return"}, {"action": "screenshot"}],
    ],
)
def test_enter_in_a_search_field_waits_for_the_results(actions):
    fb = FakeBackend(800, 600)
    search_box(fb)
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    result = ex.run(actions)
    assert result.observation.frame.getpixel((400, 500)) == DIALOG


def test_enter_in_a_multi_line_document_does_not_wait():
    fb = FakeBackend(800, 600)
    fb.focused = fb.add_button(Rect(0, 0, 800, 600), "テキスト エディター", role="Document", color=(255, 255, 255))
    fb, ex, log, asked = make(fb, timing=replace(FAST, react_wait=2.0))
    full = count_full_captures(fb)
    ex.run([{"action": "key", "text": "Return"}])
    assert len(full) == 2


@pytest.mark.parametrize("delay", [0.3, 0.5, 0.7])
def test_with_default_timing_a_click_reacting_late_is_shown(delay, monkeypatch):
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "検索", lambda b: clock.after(delay, dialog))
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert shows_dialog(result)


# ---- C2: a late reaction that comes after an immediate change (the verifier's F1) ----------
MENU = Rect(20, 30, 260, 300)


def open_menu(fb):
    """A menu that the model's screenshot shows open, with "Save As..." in it."""
    fb.fill(MENU, (90, 90, 90))
    fb.fill(Rect(MENU.left + 1, MENU.top + 1, MENU.width - 2, MENU.height - 2), (255, 255, 255))
    draw = fb.draw()
    for n, label in enumerate(["New", "Open...", "Save As...", "Print...", "Exit"]):
        draw.text((MENU.left + 12, MENU.top + 10 + n * 56), label, fill=(0, 0, 0))


def test_a_menu_that_closes_at_the_click_does_not_end_the_wait_for_the_dialog(monkeypatch):
    """File > Save As...: the menu closes at the click, the dialog opens half a second later."""
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    open_menu(fb)

    def save_as(b):
        b.fill(MENU, BG)
        clock.after(0.5, dialog)

    fb.add_button(Rect(24, 142, 252, 24), "Save As...", save_as, role="MenuItem", color=(204, 232, 255))
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [150, 154]}]))


def test_ok_that_closes_a_dialog_at_once_does_not_end_the_wait_for_the_window_behind(monkeypatch):
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    box = Rect(250, 150, 300, 200)
    fb.fill(box, (90, 90, 90))
    fb.fill(Rect(251, 151, 298, 198), (250, 250, 250))
    fb.fill(Rect(251, 151, 298, 24), (32, 32, 32))  # title bar
    draw = fb.draw()
    for n in range(4):
        draw.text((262, 190 + n * 24), "Option %d is set to its default value" % n, fill=(0, 0, 0))

    def ok(b):
        b.fill(box, BG)  # the dialog closes at the click
        clock.after(0.5, dialog)  # the window behind repaints when the setting is applied

    fb.add_button(Rect(440, 310, 90, 28), "OK", ok)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [485, 324]}]))


def hover_looks(fb, rect, normal=(0, 103, 192), hovered=(90, 160, 230)):
    """``rect`` is drawn lighter while the pointer is on it."""
    real_move = fb.move

    def move(x, y):
        real_move(x, y)
        fb.fill(rect, hovered if rect.contains(*fb.cursor_pos()) else normal)

    fb.move = move


def test_the_hover_look_the_previous_click_left_is_no_answer_to_the_next(monkeypatch):
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    a = Rect(600, 40, 120, 40)
    fb.add_button(a, "前のボタン", lambda b: None)
    fb.add_button(Rect(300, 100, 120, 40), "検索", lambda b: clock.after(0.5, dialog))
    hover_looks(fb, a)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    ex.run([{"action": "left_click", "coordinate": [660, 60]}])  # the model's screenshot shows A hovered
    assert ex.last_observation.frame.getpixel((610, 50)) == (90, 160, 230)
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [360, 120]}]))


def test_a_control_that_cannot_be_read_where_the_pointer_was_does_not_end_the_wait(monkeypatch):
    """UI Automation failing on the control the pointer left costs only that control's box."""
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    a = Rect(600, 40, 120, 40)
    fb.add_button(a, "前のボタン", lambda b: None)
    fb.add_button(Rect(300, 100, 120, 40), "検索", lambda b: clock.after(0.5, dialog))
    hover_looks(fb, a)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    ex.run([{"action": "left_click", "coordinate": [660, 60]}])
    real_element_at = fb.element_at

    def element_at(x, y):
        if a.contains(x, y):
            raise OSError("UI Automation did not answer")
        return real_element_at(x, y)

    fb.element_at = element_at
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [360, 120]}]))


def test_a_tooltip_that_goes_away_at_the_click_is_no_answer(monkeypatch):
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    tip = Rect(520, 60, 160, 24)
    fb.fill(tip, (90, 90, 90))
    fb.fill(Rect(521, 61, 158, 22), (255, 255, 225))
    fb.draw().text((526, 66), "Copy to clipboard", fill=(0, 0, 0))
    fb.add_button(Rect(300, 100, 120, 40), "検索", lambda b: clock.after(0.5, dialog))
    real_move = fb.move

    def move(x, y):
        real_move(x, y)
        fb.fill(tip, BG)

    fb.move = move
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [360, 120]}]))


def test_an_immediate_answer_waits_only_a_moment_for_more(monkeypatch):
    """The cost of the above: an answer already there at the first look waits react_quiet more,
    not the whole react_wait."""
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "OK", dialog)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [360, 120]}]))
    first_look = REAL.settle_min + Clock.CAPTURE
    assert first_look + REAL.react_quiet <= clock.closing_wait <= first_look + REAL.react_quiet + REAL.settle_poll + 0.03


# ---- C2: what does not count as the answer (the verifier's F4, F5) ------------------------------
def seeded_frames(seed, size, count=6):
    rng = random.Random(seed)
    return [Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3)) for _ in range(count)]


def playing(fb, clock, rect, frames, fps):
    """A video or an animation in ``rect`` that shows the frame of the moment at every capture."""
    real = fb.capture

    def capture(r):
        with fb._lock:
            fb._screen.paste(frames[int(clock.now * fps) % len(frames)], (rect.left, rect.top))
        return real(r)

    fb.capture = capture


def test_a_video_that_has_not_been_seen_before_does_not_end_the_wait_for_a_late_answer(monkeypatch):
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(100, 100, 120, 40), "検索", lambda b: clock.after(0.7, dialog))
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    playing(fb, clock, Rect(560, 60, 200, 120), seeded_frames(1, (200, 120)), fps=30)  # started after the screenshot
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [160, 120]}]))


def spinner_frames(size):
    frames = []
    for n in range(12):
        image = Image.new("RGB", (size, size), BG)
        ImageDraw.Draw(image).pieslice((2, 2, size - 3, size - 3), n * 30, n * 30 + 90, fill=(0, 103, 192))
        frames.append(image)
    return frames


@pytest.mark.parametrize("size", [32, 48, 64])
def test_a_small_animation_elsewhere_does_not_end_the_wait_for_a_late_answer(size, monkeypatch):
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(100, 100, 120, 40), "検索", lambda b: clock.after(0.5, dialog))
    playing(fb, clock, Rect(700, 520, size, size), spinner_frames(size), fps=12)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    ex.run([{"action": "screenshot"}])
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [160, 120]}]))


@pytest.mark.parametrize("action", ["double_click", "triple_click"])
def test_selecting_text_with_a_double_or_triple_click_does_not_wait_for_a_reaction(action, monkeypatch):
    """A double click selects a word on a page (UI Automation: Text), a triple click the line."""
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    line = Rect(100, 300, 600, 20)
    fb.add_button(line, "本文の段落", role="Text", color=(250, 250, 250))
    real_up = fb.mouse_up

    def mouse_up(button="left"):
        real_up(button)
        fb.fill(Rect(300, 302, 60, 16), (51, 153, 255))  # the selection

    fb.mouse_up = mouse_up
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    full = count_full_captures(fb)
    ex.run([{"action": action, "coordinate": [330, 310]}])
    assert len(full) == 2


# ---- C3: motion elsewhere ---------------------------------------------------------------------
_NOISE = seeded_frames(20261216, (200, 120))


def play_video(fb, rect=Rect(560, 440, 200, 120), frames=_NOISE):
    """A video that shows a new frame at every capture of the whole screen, until
    ``video["playing"]`` is set to False."""
    full = fb.monitors()[0].rect
    video = {"frame": 0, "playing": True}
    real = fb.capture

    def capture(r):
        if r == full and video["playing"]:
            video["frame"] += 1
            with fb._lock:
                fb._screen.paste(frames[video["frame"] % len(frames)], (rect.left, rect.top))
        return real(r)

    fb.capture = capture
    return video


def test_a_video_elsewhere_does_not_hold_up_every_wait(monkeypatch):
    fb = FakeBackend(800, 600)
    play_video(fb)
    clock = Clock(monkeypatch)
    fb, ex, log, asked = make(fb, timing=replace(FAST, settle_max=1.5), clock=clock)
    full = count_full_captures(fb)
    first = ex.run([{"action": "screenshot"}])
    assert first.observation is not None and len(full) <= 7
    del full[:]
    ex.run([{"action": "screenshot"}])
    assert len(full) == 2  # the moving area is remembered
    del full[:]
    ex.run([{"action": "left_click", "coordinate": [100, 100]}, {"action": "left_click", "coordinate": [200, 100]}])
    assert len(full) == 4  # the settle before the second click and the closing one


def test_a_change_elsewhere_is_still_waited_for_while_a_video_plays():
    fb = FakeBackend(800, 600)
    play_video(fb)
    fb, ex, log, asked = make(fb, timing=replace(FAST, settle_max=1.5))
    ex.run([{"action": "screenshot"}])  # the video is known now
    steps = [0]
    real = fb.capture

    def loading(rect):
        if rect.width == 800 and steps[0] < 3:  # a progress bar fills in three steps
            steps[0] += 1
            fb.fill(Rect(50, 50, 100 * steps[0], 40), (0, 160, 0))
        return real(rect)

    fb.capture = loading
    result = ex.run([{"action": "screenshot"}])
    assert result.observation.frame.getpixel((320, 70)) == (0, 160, 0)


def test_a_video_that_shows_another_frame_is_not_taken_for_the_answer_to_a_click(monkeypatch):
    """Deterministic: the frames are fixed, they change only at captures, and all waiting runs
    on the virtual clock (this test was flaky with random frames and wall-clock deadlines)."""
    fb = FakeBackend(800, 600)
    video = play_video(fb)
    fb.add_button(Rect(100, 100, 120, 40), "検索", lambda b: before_capture(b, 3, dialog))
    clock = Clock(monkeypatch)
    fb, ex, log, asked = make(fb, timing=replace(FAST, settle_max=1.5, react_wait=2.0), clock=clock)
    ex.run([{"action": "screenshot"}])  # the video is known now
    video["playing"] = False  # paused on a frame the last screenshot did not show
    with fb._lock:
        fb._screen.paste(_NOISE[(video["frame"] + 1) % len(_NOISE)], (560, 440))
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [160, 120]}]))


@pytest.mark.parametrize("rect", [Rect(100, 100, 560, 340), Rect(0, 0, 800, 600)])
def test_a_large_video_holds_up_only_its_first_wait(rect, monkeypatch):
    """A player in a maximised browser (more than MOTION_SHARE of the screen) is a video once it
    has kept changing for MOTION_BIG_PAIRS pairs of looks: that first wait is shorter than the
    whole settle_max, and later waits leave it out from the start."""
    fb = FakeBackend(800, 600)
    play_video(fb, rect, seeded_frames(7, (rect.width, rect.height), count=4))
    clock = Clock(monkeypatch)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    full = count_full_captures(fb)
    ex.run([{"action": "screenshot"}])
    assert len(full) <= executor_module.MOTION_BIG_PAIRS + 2 and clock.closing_wait < REAL.settle_max
    del full[:]
    ex.run([{"action": "left_click", "coordinate": [780, 590]}])
    assert len(full) == 2


def test_a_large_change_that_stops_is_still_waited_for(monkeypatch):
    """A page loading over half of the screen (shorter than MOTION_BIG_PAIRS pairs of looks) is
    a transition: the screenshot shows it finished."""
    fb = FakeBackend(800, 600)
    clock = Clock(monkeypatch)
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    frames = seeded_frames(3, (600, 400), count=6)
    steps = [0]
    real = fb.capture

    def loading(rect):
        if rect.width == 800 and steps[0] < 6:
            steps[0] += 1
            with fb._lock:
                fb._screen.paste(frames[steps[0] - 1] if steps[0] < 6 else (0, 160, 0), (100, 100, 700, 500))
        return real(rect)

    fb.capture = loading
    result = ex.run([{"action": "screenshot"}])
    assert result.observation.frame.getpixel((400, 300)) == (0, 160, 0)


def test_the_edge_of_a_video_is_left_out_with_it():
    """The edge of a video may cover only a few pixels of a cell of the motion grid, and those
    need not change between every pair of looks: the edge is left out with the moving cells next
    to it, and its next frame is no answer to a click."""
    fb = FakeBackend(800, 600)
    body, edge = Rect(544, 448, 192, 96), Rect(544, 444, 192, 4)  # the edge: one signature row of the cells above
    full = fb.monitors()[0].rect
    video = {"frame": 0, "playing": True}
    real = fb.capture

    def shade(dark):
        return (0, 0, 0) if dark else (255, 255, 255)

    def capture(rect):
        if rect == full and video["playing"]:
            video["frame"] += 1
            fb.fill(body, shade(video["frame"] % 2))
            fb.fill(edge, shade(video["frame"] // 2 % 2))  # changes between every other pair of looks only
        return real(rect)

    fb.capture = capture
    fb.add_button(Rect(100, 100, 120, 40), "検索", lambda b: before_capture(b, 3, dialog))
    fb, ex, log, asked = make(fb, timing=replace(FAST, settle_max=1.5, react_wait=2.0))
    ex.run([{"action": "screenshot"}])  # the video is known now
    video["playing"] = False
    fb.fill(edge, shade(not video["frame"] // 2 % 2))  # paused on an edge the last screenshot did not show
    assert shows_dialog(ex.run([{"action": "left_click", "coordinate": [160, 120]}]))


def test_our_own_panel_animating_does_not_hold_up_the_wait():
    """Without capture exclusion our panel is in every capture; its spinner is no change of the screen."""
    fb = FakeBackend(800, 600)
    fb.supports_capture_exclusion = False
    full_rect = fb.monitors()[0].rect
    spin = [0]
    real = fb.capture

    def capture(rect):
        if rect == full_rect:
            spin[0] += 1
            with fb._lock:
                fb._screen.paste(_NOISE[spin[0] % len(_NOISE)].crop((0, 0, 100, 100)), (600, 100))
        return real(rect)

    fb.capture = capture
    fb, ex, log, asked = make(fb, own=lambda: [Rect(560, 20, 220, 300)], timing=replace(FAST, settle_max=1.0))
    full = count_full_captures(fb)
    result = ex.run([{"action": "screenshot"}])
    assert len(full) == 2 and result.observation.image.getpixel((650, 150)) == OWN


def test_a_moving_area_that_stops_is_forgotten():
    fb = FakeBackend(800, 600)
    video = play_video(fb)
    fb, ex, log, asked = make(fb, timing=replace(FAST, settle_max=1.5))
    ex.run([{"action": "screenshot"}])
    video["playing"] = False
    for _ in range(4):  # still waits: the area is forgotten
        ex.run([{"action": "screenshot"}])
    steps = [0]
    inner = fb.capture

    def change_in_the_old_video_area(rect):
        if rect.width == 800 and steps[0] < 3:
            steps[0] += 1
            fb.fill(Rect(560, 440, 60 * steps[0], 60), (0, 0, 200))
        return inner(rect)

    fb.capture = change_in_the_old_video_area
    result = ex.run([{"action": "screenshot"}])
    assert result.observation.frame.getpixel((730, 460)) == (0, 0, 200)  # the last step


# ---- C10: the tooltip wait --------------------------------------------------------------------
def sleeps(ex):
    taken = []
    real = ex.guard.sleep

    def sleep(seconds):
        taken.append(seconds)
        return real(seconds)

    ex.guard.sleep = sleep
    return taken


HOVER = replace(Timing.instant(), hover_wait=0.45)


@pytest.mark.parametrize(
    "actions",
    [
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "left_click", "coordinate": [100, 100]}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "left_mouse_down"},
         {"action": "mouse_move", "coordinate": [150, 120]}, {"action": "mouse_move", "coordinate": [200, 140]},
         {"action": "mouse_move", "coordinate": [250, 160]}, {"action": "left_mouse_up"}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "left_mouse_down"},
         {"action": "mouse_move", "coordinate": [200, 140]}, {"action": "wait", "duration": 0.01}, {"action": "left_mouse_up"}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "scroll", "scroll_direction": "down"}],
    ],
)
def test_no_tooltip_wait_mid_drag_or_right_before_another_pointer_action(actions):
    fb, ex, log, asked = make(timing=HOVER)
    taken = sleeps(ex)
    result = ex.run(actions)
    assert result.executed == len(actions) and 0.45 not in taken


@pytest.mark.parametrize(
    "actions",
    [
        [{"action": "mouse_move", "coordinate": [100, 100]}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "screenshot"}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "zoom", "region": [50, 50, 200, 200]}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "key", "text": "Down"}],
        # a menu that opens on hover, then an entry of it somewhere else (the verifier's F6)
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "left_click", "coordinate": [150, 160]}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "mouse_move", "coordinate": [300, 100]},
         {"action": "left_click", "coordinate": [300, 100]}],
        [{"action": "mouse_move", "coordinate": [100, 100]}, {"action": "scroll", "coordinate": [400, 300],
                                                              "scroll_direction": "down"}],
    ],
)
def test_the_tooltip_wait_stays_where_a_tooltip_or_menu_can_matter(actions):
    fb, ex, log, asked = make(timing=HOVER)
    taken = sleeps(ex)
    ex.run(actions)
    assert taken.count(0.45) == 1


def test_a_click_after_moving_onto_a_menu_that_opens_on_hover_is_not_sent_to_what_was_under_it(monkeypatch):
    """[mouse_move onto a menu title, left_click where its entry will be]: the menu opens 0.3 s
    after the pointer arrives. The tooltip wait lets it open, so the click finds the screen
    changed and is refused, instead of pressing the link the model's screenshot showed there."""
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    title = Rect(100, 20, 80, 24)
    fb.add_button(title, "ファイル", role="MenuItem", color=(230, 230, 230))
    pressed = []
    fb.add_button(Rect(90, 45, 300, 40), "ページのリンク", lambda b: pressed.append("link"), role="Hyperlink")

    def show_menu(b):
        b.fill(Rect(96, 46, 220, 80), (250, 250, 250))
        b.add_button(Rect(100, 50, 200, 24), "上書き保存", lambda b: pressed.append("menu"), role="MenuItem", color=(250, 250, 250))

    real_move = fb.move

    def move(x, y):
        real_move(x, y)
        if title.contains(x, y):
            clock.after(0.3, show_menu)

    fb.move = move
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    result = ex.run([{"action": "mouse_move", "coordinate": [140, 32]}, {"action": "left_click", "coordinate": [200, 62]}])
    assert pressed == [] and "NOT DONE" in result.lines[1]


# ---- S16: protected windows listed right before the capture -----------------------------------
def test_a_protected_window_that_closes_right_after_the_closing_capture_stays_hidden():
    fb = FakeBackend(800, 600)
    vault = fb.add_window("1Password", Rect(100, 100, 200, 200), "1Password.exe", color=(255, 0, 0))
    fb, ex, log, asked = make(fb, blocked=["1Password"])
    full = fb.monitors()[0].rect
    fb.on_capture(lambda b: b.remove_window(vault.handle), after=True, region=full)
    result = ex.run([{"action": "left_click", "coordinate": [600, 500]}])
    assert result.observation.image.getpixel((200, 200)) == MASK


def test_a_protected_window_that_moves_during_a_wait_is_hidden_where_it_was_captured():
    fb = FakeBackend(800, 600)
    vault = fb.add_window("1Password", Rect(100, 100, 200, 200), "1Password.exe", color=(255, 0, 0))
    fb, ex, log, asked = make(fb, blocked=["1Password"], timing=replace(FAST, settle_max=0.5))
    full = fb.monitors()[0].rect

    def move(b):
        b.move_window(vault.handle, Rect(450, 300, 200, 200), color=(255, 0, 0))

    fb.on_capture(lambda b: b.on_capture(move, after=True, region=full), after=True, region=full)
    result = ex.run([{"action": "left_click", "coordinate": [700, 50]}])
    image = result.observation.image
    assert image.getpixel((550, 400)) == MASK and (255, 0, 0) not in colors(image)


# ---- item 7: our own panel moving during a capture --------------------------------------------
def moving_panel(fb):
    """Our panel at A until a capture of the whole screen catches it there, then at B."""
    a, b = Rect(20, 20, 160, 100), Rect(500, 400, 160, 100)
    fb.supports_capture_exclusion = False
    fb.fill(a, PANEL)
    where = [a]

    def moved(backend):
        backend.fill(a, (236, 238, 242))
        backend.fill(b, PANEL)
        where[0] = b

    def arm():
        fb.on_capture(moved, after=True, region=fb.monitors()[0].rect)

    return where, arm


def no_panel(image):
    return PANEL not in colors(image)


def test_observe_blanks_our_panel_where_it_was_before_and_after_the_capture():
    fb = FakeBackend(800, 600)
    where, arm = moving_panel(fb)
    observer = ScreenObserver(fb, Policy([]), quality="max", own_pid=4242, own_rects=lambda: [where[0]])
    arm()
    obs = observer.observe()
    assert no_panel(obs.image) and obs.image.getpixel((100, 70)) == OWN and obs.image.getpixel((580, 450)) == OWN


def test_zoom_blanks_our_panel_where_it_was_before_and_after_the_capture():
    fb = FakeBackend(800, 600)
    where, arm = moving_panel(fb)
    observer = ScreenObserver(fb, Policy([]), quality="max", own_pid=4242, own_rects=lambda: [where[0]])
    obs = observer.observe()
    arm()
    jpeg, size = observer.zoom(obs, 0, 0, 800, 600)
    shot = Image.open(io.BytesIO(jpeg)).convert("RGB")
    sx, sy = shot.size[0] / 800, shot.size[1] / 600
    for x, y in ((100, 70), (580, 450)):  # where the panel was during the capture, and after it
        pixel = shot.getpixel((int(x * sx), int(y * sy)))
        assert all(abs(got - want) < 12 for got, want in zip(pixel, OWN)), (x, y, pixel)


def test_the_closing_screenshot_blanks_our_panel_where_it_was_during_the_capture():
    fb = FakeBackend(800, 600)
    where, arm = moving_panel(fb)
    fb, ex, log, asked = make(fb, own=lambda: [where[0]])
    arm()
    result = ex.run([{"action": "left_click", "coordinate": [400, 300]}])
    assert no_panel(result.observation.image)


# ---- item 8: a black screen -------------------------------------------------------------------
def black(fb):
    fb.fill(fb.monitors()[0].rect, (0, 0, 0))


def test_observe_marks_a_black_screen_and_describe_says_it_cannot_be_seen():
    fb = FakeBackend(800, 600)
    observer = ScreenObserver(fb, Policy([]), quality="max", own_pid=4242)
    assert not observer.observe().blank
    black(fb)
    obs = observer.observe()
    assert obs.blank
    text = observer.describe(obs)
    assert "cannot be seen" in text and "Open windows" not in text


@pytest.mark.parametrize("color", [(18, 18, 18), (0, 0, 40)])
def test_a_dark_screen_is_not_blank(color):
    fb = FakeBackend(800, 600)
    fb.fill(fb.monitors()[0].rect, color)
    assert not ScreenObserver(fb, Policy([]), quality="max").observe().blank


def test_a_black_screen_with_a_blanked_protected_window_is_still_blank():
    fb = FakeBackend(800, 600)
    black(fb)
    fb.add_window("1Password", Rect(100, 100, 200, 200), "1Password.exe", color=(0, 0, 0))
    assert ScreenObserver(fb, Policy(["1Password"]), quality="max").observe().blank


def test_a_screen_that_turns_black_after_a_click_is_not_sent_as_a_screenshot():
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "ロック", black)
    fb, ex, log, asked = make(fb)
    before = ex.last_observation
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert result.failed and result.observation is None and result.stopped is None
    assert "cannot be seen" in result.text and "The image is the screen now" not in result.text
    assert ex.last_observation is before
    assert [n.message for n in log.of(Notice)] == [S.SCREEN_NOT_VISIBLE]
    # Still black on the next call: the model is told again, the user is not notified twice.
    again = ex.run([{"action": "screenshot"}])
    assert again.observation is None and "cannot be seen" in again.text
    assert len(log.of(Notice)) == 1


def test_a_screen_that_turns_black_mid_batch_stops_the_batch():
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "ロック", black)
    fb, ex, log, asked = make(fb)
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}, {"action": "left_click", "coordinate": [600, 400]}])
    assert fb.clicks() == [(360, 120, "left")]
    assert result.lines[0].endswith("→ OK") and "NOT DONE" in result.lines[1] and "cannot be seen" in result.lines[1]
    assert result.observation is None and len(log.of(Notice)) == 1


def test_a_fade_through_black_is_not_taken_for_a_hidden_screen(monkeypatch):
    """A video or a slide show that fades through black at the closing look: looked at again a
    moment later, the screen is back, and that screenshot is sent."""
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)

    def fade(b):
        black(b)
        clock.after(0.4, lambda b: b.fill(b.monitors()[0].rect, (200, 120, 40)))

    fb.add_button(Rect(300, 100, 120, 40), "次のスライド", fade, role="Pane")
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert not result.failed and result.observation is not None and not result.observation.blank
    assert result.observation.frame.getpixel((10, 10)) == (200, 120, 40) and log.of(Notice) == []


def test_a_screen_that_stays_black_is_looked_at_again_before_the_batch_stops(monkeypatch):
    clock = Clock(monkeypatch)
    fb = FakeBackend(800, 600)
    fb.add_button(Rect(300, 100, 120, 40), "ロック", black, role="Pane")
    fb, ex, log, asked = make(fb, timing=REAL, clock=clock)
    result = ex.run([{"action": "left_click", "coordinate": [360, 120]}])
    assert result.observation is None and "cannot be seen" in result.text
    assert len(clock.waits) == 1 and clock.closing_wait >= REAL.blank_recheck


def test_the_screen_seen_again_after_a_black_one_is_sent_normally():
    fb = FakeBackend(800, 600)
    fb, ex, log, asked = make(fb)
    black(fb)
    assert ex.run([{"action": "screenshot"}]).observation is None
    fb.fill(fb.monitors()[0].rect, (236, 238, 242))
    result = ex.run([{"action": "screenshot"}])
    assert result.observation is not None and not result.failed


# ---- C12 and parser leftovers, end to end ---------------------------------------------------
def test_a_key_sequence_is_pressed_key_by_key_and_listed_on_the_batch_card():
    fb, ex, log, asked = make()
    result = ex.run([{"action": "key", "text": "Tab Tab Return"}], confirm="フォームを送信します")
    assert [e for e in fb.events if e[0] == "key_down"] == [("key_down", "tab"), ("key_down", "tab"), ("key_down", "enter")]
    assert result.lines == [
        '1. key tab (1/3 of "Tab Tab Return") → OK',
        '2. key tab (2/3 of "Tab Tab Return") → OK',
        '3. key enter (3/3 of "Tab Tab Return") → OK',
    ]
    (title, detail, source), = asked
    assert detail.count("\n") == 2  # one line per key on the card


def test_scroll_clicks_scroll_that_many_wheel_clicks():
    fb, ex, log, asked = make()
    ex.run([{"action": "scroll", "coordinate": [100, 100], "scroll_direction": "down", "clicks": 5}])
    assert len(fb.events_of("scroll")) == 5
