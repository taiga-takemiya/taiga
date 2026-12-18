import itertools
import threading
import time

import pytest

from hayate.desktop.base import UserKeyHeld
from hayate.desktop.fake import FakeBackend
from hayate.safety.guard import RunGuard, RunStopped


def wait_until(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


@pytest.fixture
def setup():
    fb = FakeBackend(1000, 800)
    fb.user_moves_mouse(100, 100)
    reasons = []
    guard = RunGuard(fb, interval=0.005, tolerance=20, escape_grace=0.05, on_stop=reasons.append)
    guard.start()
    yield fb, guard, reasons
    guard.close()


def test_cancel_wakes_sleep_and_first_reason_wins(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    threading.Timer(0.05, guard.cancel).start()
    started = time.monotonic()
    with pytest.raises(RunStopped) as e:
        guard.sleep(5)
    assert time.monotonic() - started < 1
    assert e.value.reason == "stopped"
    guard.cancel("mouse")
    assert guard.reason == "stopped"
    assert reasons == ["stopped"]


def test_begin_task_clears_previous_stop(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.cancel()
    assert guard.stopped
    guard.begin_task()
    assert not guard.stopped
    guard.check()
    guard.sleep(0.01)


def test_user_moving_mouse_while_armed_stops_the_run(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.arm(fb.cursor_pos())
    time.sleep(0.03)
    assert not guard.stopped
    fb.user_moves_mouse(400, 400)
    assert wait_until(lambda: guard.stopped)
    assert guard.reason == "mouse"
    assert reasons == ["mouse"]


def test_small_jitter_is_tolerated(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.arm(fb.cursor_pos())
    fb.user_moves_mouse(110, 95)
    time.sleep(0.06)
    assert not guard.stopped


def test_not_armed_means_mouse_is_free(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    fb.user_moves_mouse(700, 700)
    time.sleep(0.05)
    assert not guard.stopped
    guard.arm(fb.cursor_pos())
    guard.disarm()
    fb.user_moves_mouse(10, 10)
    time.sleep(0.05)
    assert not guard.stopped


def test_own_motion_is_not_a_takeover(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.arm(fb.cursor_pos())
    for step in range(40):
        with guard.own_motion():
            fb.move(100 + step * 20, 100 + step * 10)
        time.sleep(0.002)
    time.sleep(0.05)
    assert not guard.stopped
    fb.user_moves_mouse(0, 0)
    assert wait_until(lambda: guard.stopped)
    assert guard.reason == "mouse"


def test_own_motion_notices_the_user_fighting_for_the_mouse(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.arm(fb.cursor_pos())
    with guard.own_motion():
        fb.move(200, 200)
    fb.user_moves_mouse(600, 600)  # human yanks it before the next step of a drag
    with pytest.raises(RunStopped):
        with guard.own_motion():
            fb.move(210, 210)
    assert guard.reason == "mouse"


def test_with_the_mouse_stop_off_the_user_moving_the_pointer_stops_nothing_but_esc_still_does(setup):
    fb, guard, reasons = setup
    guard.stop_on_mouse = False
    guard.begin_task()
    guard.arm(fb.cursor_pos())
    fb.user_moves_mouse(600, 600)
    time.sleep(0.08)
    with guard.own_motion():
        fb.move(210, 210)
    assert not guard.stopped
    fb.user_holds_escape()
    assert wait_until(lambda: guard.stopped)
    assert guard.reason == "escape"


def test_escape_stops_during_the_whole_task_even_when_not_armed(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    time.sleep(0.08)  # past the grace period that follows begin_task
    fb.user_holds_escape()
    assert wait_until(lambda: guard.stopped)
    assert guard.reason == "escape"


def test_escape_outside_a_task_is_ignored(setup):
    fb, guard, reasons = setup
    fb.user_holds_escape()
    time.sleep(0.05)
    assert not guard.stopped
    guard.begin_task()
    guard.end_task()
    time.sleep(0.08)
    assert not guard.stopped


def test_nothing_runs_for_a_request_that_is_over(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    assert guard.end_task() is None  # the request was not stopped by the user
    assert guard.ended and not guard.stopped
    with pytest.raises(RunStopped):
        guard.check()
    started = time.monotonic()
    with pytest.raises(RunStopped):
        guard.sleep(5)
    assert time.monotonic() - started < 1
    guard.arm(fb.cursor_pos())
    assert not guard.armed
    guard.begin_task()
    assert not guard.ended
    guard.check()


def test_end_task_reports_the_stop_of_that_request_only(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.cancel("escape")
    assert guard.end_task() == "escape"
    guard.begin_task()
    assert guard.end_task() is None
    guard.cancel("mouse")  # after the request: not its stop
    assert reasons == ["escape", "mouse"]


def test_a_waiting_request_is_stopped_by_escape_and_starts_stopped(setup):
    fb, guard, reasons = setup
    guard.stand_by()
    with pytest.raises(RunStopped):
        guard.check()  # nothing runs while it waits
    time.sleep(0.08)  # past the grace period
    fb.user_holds_escape()
    assert wait_until(lambda: guard.stopped)
    assert reasons == ["escape"]
    guard.begin_task(keep_stop=True)
    with pytest.raises(RunStopped) as e:
        guard.check()
    assert e.value.reason == "escape"


def test_a_waiting_request_that_was_not_stopped_starts_normally(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.cancel()
    guard.end_task()
    guard.stand_by()  # the stop of the previous request does not carry over
    assert not guard.stopped
    guard.begin_task(keep_stop=True)
    guard.check()
    guard.cancel()
    guard.end_task()
    guard.begin_task(keep_stop=True)  # it did not wait: an ordinary new start
    assert not guard.stopped


def test_own_escape_press_is_ignored_for_a_moment(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    time.sleep(0.08)
    guard.note_escape()
    fb.user_holds_escape()
    time.sleep(0.02)
    assert not guard.stopped
    fb.user_holds_escape(False)
    time.sleep(0.08)
    assert not guard.stopped


# ---- own_escape: the agent's Esc may be held back for long before it goes out (the desktop waits for the user's
# modifier keys first), and is never taken for the user's emergency Esc meanwhile


@pytest.fixture
def long_grace():
    """A guard whose grace is long enough that a test thread under load is not late for it; ``stops`` has the time of each stop."""
    fb = FakeBackend(1000, 800)
    stops = []
    guard = RunGuard(fb, interval=0.005, escape_grace=0.3, on_stop=lambda reason: stops.append((reason, time.monotonic())))
    guard.start()
    guard.begin_task()
    time.sleep(0.35)  # past the grace that follows begin_task
    yield fb, guard, stops
    guard.close()


def test_an_esc_seen_inside_own_escape_is_not_the_users_however_long_it_is_held_back(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    time.sleep(0.08)  # past the grace that follows begin_task
    with guard.own_escape():
        time.sleep(0.15)  # held back three times the grace (0.05 s) ...
        fb.user_holds_escape()  # ... then it goes down, as the guard sees it
        time.sleep(0.15)
        assert not guard.stopped
        fb.user_holds_escape(False)
    time.sleep(0.1)
    assert not guard.stopped and reasons == []


def test_an_esc_seen_within_the_grace_after_own_escape_is_not_a_stop_and_one_seen_after_it_is(long_grace):
    fb, guard, stops = long_grace
    with guard.own_escape():
        fb.user_holds_escape()  # its release does not show yet when the block ends
    left = time.monotonic()
    time.sleep(0.1)
    assert not guard.stopped  # within the grace (0.3 s): still the agent's Esc
    assert wait_until(lambda: guard.stopped, 2.0)  # still down after the grace: the user's
    ((reason, when),) = stops
    assert reason == "escape" and when - left >= 0.2  # not before the grace was over (with room for a late thread)


def test_own_escape_is_counted_so_blocks_nest_and_overlap_on_other_threads(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    time.sleep(0.08)
    entered, leave = threading.Event(), threading.Event()

    def other_thread():
        with guard.own_escape():
            entered.set()
            leave.wait(5)

    other = threading.Thread(target=other_thread, daemon=True)
    other.start()
    assert entered.wait(5)
    with guard.own_escape():
        with guard.own_escape():
            fb.user_holds_escape()
        time.sleep(0.15)  # the inner block ended three graces ago: the outer one still counts
        assert not guard.stopped
    time.sleep(0.15)  # this thread's blocks are over, the other thread's is not
    assert not guard.stopped
    leave.set()
    other.join(5)
    assert wait_until(lambda: guard.stopped)  # none left: the Esc still down is the user's once the grace is over
    assert reasons == ["escape"]


def test_own_escape_gives_its_count_back_when_the_press_fails(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    with pytest.raises(UserKeyHeld):
        with guard.own_escape():
            raise UserKeyHeld("The user is holding a modifier key; nothing was typed.")
    time.sleep(0.08)  # past its grace
    fb.user_holds_escape()
    assert wait_until(lambda: guard.stopped)
    assert reasons == ["escape"]


def test_an_esc_still_under_way_for_the_last_request_is_not_the_users_in_the_next(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    with guard.own_escape():
        guard.end_task()  # the request ends while the worker still waits to press its Esc ...
        guard.stand_by()
        guard.begin_task()  # ... and the next one begins
        time.sleep(0.08)  # past the grace that follows begin_task
        fb.user_holds_escape()  # the Esc goes out now
        time.sleep(0.1)
        assert not guard.stopped
        fb.user_holds_escape(False)
    time.sleep(0.1)
    assert not guard.stopped and reasons == []


def test_wait_idle_returns_when_pointer_rests(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    stop = threading.Event()

    def wiggle():
        n = 0
        while not stop.is_set() and n < 20:
            fb.user_moves_mouse(300 + n * 15, 300)
            n += 1
            time.sleep(0.01)

    t = threading.Thread(target=wiggle)
    t.start()
    time.sleep(0.05)
    started = time.monotonic()
    assert guard.wait_idle(0.08, 2.0) is True
    waited = time.monotonic() - started
    stop.set()
    t.join(5)
    assert not t.is_alive()
    assert 0.05 < waited < 1.0
    assert not guard.stopped  # not armed, so wiggling is not a takeover


def test_wait_idle_times_out_when_the_user_keeps_moving(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    # The pointer has moved whenever the guard looks, however late its thread gets to run (a
    # thread of our own moving it every few ms can stall under load for longer than the idle time).
    look = fb.poll_user_input
    moves = itertools.count()

    def moving():
        fb.user_moves_mouse(300 + next(moves) % 50 * 5, 300)
        return look()

    fb.poll_user_input = moving
    assert wait_until(lambda: time.monotonic() - guard._last_user_motion < 0.05), "the guard noticed the movement"
    assert guard.wait_idle(0.3, 0.6) is False
    assert not guard.stopped  # not armed, so moving is not a takeover


def test_wait_idle_is_immediate_when_nothing_moved(setup):
    fb, guard, reasons = setup
    time.sleep(0.03)
    started = time.monotonic()
    assert guard.wait_idle(0.02, 1.0) is True
    assert time.monotonic() - started < 0.2


def test_wait_idle_counts_the_quiet_time_from_since_at_the_earliest(setup):
    # After an answer given with the mouse the pointer must rest from the answer on, however long
    # it rested on the card before the click.
    fb, guard, reasons = setup
    guard.begin_task()
    time.sleep(0.1)
    answered = time.monotonic()
    assert guard.wait_idle(0.15, 2.0, since=answered) is True
    assert time.monotonic() - answered >= 0.15
    assert guard.wait_idle(0.15, 2.0, since=answered - 1.0) is True  # an older moment changes nothing


def test_wait_idle_since_still_waits_for_a_move_after_it(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    look = fb.poll_user_input
    moves = iter([(300, 300), (340, 300), (380, 300)])

    def moving():  # the hand moves on right after the answer, one step a look
        step = next(moves, None)
        if step is not None:
            fb.user_moves_mouse(*step)
        return look()

    answered = time.monotonic()
    fb.poll_user_input = moving
    assert guard.wait_idle(0.15, 2.0, since=answered) is True
    assert time.monotonic() - guard._last_user_motion >= 0.15 and guard._last_user_motion > answered
    assert not guard.stopped


def test_wait_idle_ends_at_once_on_a_stop(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    look = fb.poll_user_input
    moves = itertools.count()

    def moving():
        fb.user_moves_mouse(300 + next(moves) % 2 * 40, 300)
        return look()

    fb.poll_user_input = moving
    threading.Timer(0.05, guard.cancel).start()
    started = time.monotonic()
    with pytest.raises(RunStopped):
        guard.wait_idle(0.3, 5.0, since=time.monotonic())
    assert time.monotonic() - started < 1.0


# ---- the user holds the talk key: the agent's input waits


class Checker:
    """Calls ``guard.check()`` on a thread of its own, as the desktop worker does before each input."""

    def __init__(self, guard):
        self.passed = threading.Event()
        self.raised = None
        self.thread = threading.Thread(target=self._run, args=(guard,), daemon=True)
        self.thread.start()

    def _run(self, guard):
        try:
            guard.check()
            self.passed.set()
        except RunStopped as stop:
            self.raised = stop.reason

    def finished(self, timeout=2.0):
        self.thread.join(timeout)
        return not self.thread.is_alive()


def test_the_agent_waits_while_the_user_holds_the_talk_key(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.hold_for_user()
    assert guard.user_hold
    waiting = Checker(guard)
    time.sleep(0.1)
    assert not waiting.passed.is_set() and waiting.thread.is_alive()  # no input while the key is held
    released = time.monotonic()
    guard.release_user_hold()
    assert waiting.finished() and waiting.passed.is_set()
    assert time.monotonic() - released < 0.5  # and it goes on at once when it comes up
    assert not guard.user_hold and not guard.stopped and reasons == []
    guard.check()  # no hold, nothing waits


@pytest.mark.parametrize("ending", ["cancel", "end_task", "stand_by"])
def test_a_stop_or_the_end_of_the_request_ends_the_wait(setup, ending):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.hold_for_user()
    waiting = Checker(guard)
    time.sleep(0.05)
    getattr(guard, ending)()
    assert waiting.finished(1.0) and waiting.raised == "stopped" and not waiting.passed.is_set()


def test_escape_still_stops_the_request_during_the_hold(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    time.sleep(0.08)  # past the grace period that follows begin_task
    guard.hold_for_user()
    waiting = Checker(guard)
    fb.user_holds_escape()
    assert waiting.finished() and waiting.raised == "escape"
    assert reasons == ["escape"]


def test_the_hold_belongs_to_the_key_not_to_a_request(setup):
    fb, guard, reasons = setup
    guard.hold_for_user()  # down before the request starts (a request spoken just now, say)
    guard.begin_task()
    waiting = Checker(guard)
    time.sleep(0.05)
    assert waiting.thread.is_alive()
    guard.release_user_hold()
    assert waiting.finished() and waiting.passed.is_set()


def test_a_hold_whose_release_was_missed_ends_by_itself(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.hold_for_user(longest=0.15)
    started = time.monotonic()
    waiting = Checker(guard)  # on a thread of its own: a hold that never lapsed must not hang the suite
    assert waiting.finished(1.0) and waiting.passed.is_set()
    assert 0.1 <= time.monotonic() - started < 1.0
    assert not guard.user_hold


@pytest.mark.parametrize("longest", [float("nan"), float("inf"), 1e9, 2**80, 10**400, "soon", None])
def test_a_hold_length_that_is_no_number_or_too_long_means_the_longest(setup, monkeypatch, longest):
    from hayate.safety import guard as guard_module

    fb, guard, reasons = setup
    monkeypatch.setattr(guard_module, "USER_HOLD_LONGEST", 0.2)
    guard.begin_task()
    guard.hold_for_user(longest)
    assert guard.user_hold  # it is on, and says so
    started = time.monotonic()
    waiting = Checker(guard)
    assert waiting.finished(2.0) and waiting.passed.is_set() and waiting.raised is None
    assert 0.15 <= time.monotonic() - started < 1.5  # and it ends after the longest hold, at the latest
    assert not guard.user_hold


def test_a_hold_with_no_length_left_does_not_wait(setup):
    fb, guard, reasons = setup
    guard.begin_task()
    guard.hold_for_user(-5)
    started = time.monotonic()
    guard.check()
    assert time.monotonic() - started < 0.5 and not guard.user_hold


def test_what_the_agent_is_in_the_middle_of_is_finished_before_the_hold_pauses_it(setup):
    fb, guard, reasons = setup
    held = []  # what the agent holds, as the executor would report it
    guard.pressing = lambda: bool(held)
    guard.begin_task()
    guard.hold_for_user(longest=2.0)  # a check() that waited would wait this long and fail below (not a minute)
    held.append("left")  # the button of a drag is down
    started = time.monotonic()
    guard.check()  # the next move of the drag does not wait
    assert time.monotonic() - started < 0.5
    held.clear()  # the drag is over: the next input waits for the key to come up
    waiting = Checker(guard)
    time.sleep(0.05)
    assert waiting.thread.is_alive() and not waiting.passed.is_set()
    guard.release_user_hold()
    assert waiting.finished() and waiting.passed.is_set()
    guard.hold_for_user()
    held.append("ctrl")
    guard.cancel()  # a stop still ends what it was in the middle of
    with pytest.raises(RunStopped):
        guard.check()


def test_a_press_under_way_is_not_lengthened_by_the_hold(setup):
    # guard.sleep() runs inside a press (between button down and up): it must end on time,
    # so nothing stays pressed while the user talks; the next input waits instead.
    fb, guard, reasons = setup
    guard.begin_task()
    guard.hold_for_user(longest=3.0)  # a sleep that waited for the hold would end with it, failing below
    started = time.monotonic()
    guard.sleep(0.01)
    assert time.monotonic() - started < 0.5
    guard.release_user_hold()


def test_a_click_waits_for_the_talk_key_to_come_up():
    from hayate.agent.executor import ActionExecutor, Timing
    from hayate.agent.observe import ScreenObserver
    from hayate.events import EventLog
    from hayate.safety.policy import Policy

    fb = FakeBackend(1000, 800)
    policy = Policy([])
    guard = RunGuard(fb, interval=0.005, escape_grace=0.05)
    ex = ActionExecutor(fb, ScreenObserver(fb, policy, quality="max", own_pid=4242), policy, guard, EventLog(), timing=Timing.instant())
    guard.begin_task()
    ex.begin_task(1)
    ex.look()
    guard.hold_for_user()
    results = []
    worker = threading.Thread(target=lambda: results.append(ex.run([{"action": "left_click", "coordinate": [300, 200]}])), daemon=True)
    worker.start()
    time.sleep(0.15)
    assert fb.clicks() == [] and fb.held_buttons == []  # no Ctrl+Alt+click while the talk key is down
    guard.release_user_hold()
    worker.join(5)
    assert not worker.is_alive()
    assert fb.clicks() == [(300, 200, "left")]
    assert results[0].stopped is None and not results[0].failed


def test_a_drag_under_way_ends_where_it_was_meant_to_and_the_next_action_waits():
    """The talk key goes down while the button of a drag is held: the drag is finished at its
    drop point (not held down for the whole hold, to be let go wherever the user's pointer
    is), and the action after it waits for the key to come up."""
    from hayate.agent.executor import ActionExecutor, Timing
    from hayate.agent.observe import ScreenObserver
    from hayate.events import EventLog
    from hayate.safety.policy import Policy

    fb = FakeBackend(1000, 800)
    policy = Policy([])
    guard = RunGuard(fb, interval=0.005, escape_grace=0.05)
    ex = ActionExecutor(fb, ScreenObserver(fb, policy, quality="max", own_pid=4242), policy, guard, EventLog(), timing=Timing.instant())
    if getattr(guard, "pressing", None) is None:  # until the executor tells the guard itself
        guard.pressing = lambda: bool(ex._held_keys or ex._held_buttons)
    guard.begin_task()
    ex.begin_task(1)
    ex.look()
    mouse_down = fb.mouse_down
    talked = []

    def press_then_talk(button="left"):
        mouse_down(button)
        if not talked:
            talked.append(True)
            guard.hold_for_user()  # the user presses the talk key right after the button went down

    fb.mouse_down = press_then_talk
    results = []
    actions = [
        {"action": "left_click_drag", "start_coordinate": [100, 100], "coordinate": [400, 300]},
        {"action": "left_click", "coordinate": [600, 500]},
    ]
    worker = threading.Thread(target=lambda: results.append(ex.run(actions)), daemon=True)
    worker.start()
    assert wait_until(lambda: fb.events_of("up"), 2.0)
    time.sleep(0.15)
    assert fb.events_of("up") == [("up", "left", 400, 300)]  # let go at the drop point, at once
    assert fb.events_of("down") == [("down", "left", 100, 100)] and fb.held_buttons == []  # the click waits
    guard.release_user_hold()
    worker.join(5)
    assert not worker.is_alive()
    assert fb.events_of("down")[-1] == ("down", "left", 600, 500)
    assert results[0].stopped is None and not results[0].failed and results[0].executed == 2
