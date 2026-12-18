"""Stop control for a run: the Stop button, the Esc key and "the human grabbed the mouse".

``RunGuard`` is shared by three threads:

* the desktop worker, which executes actions and calls ``check()`` between every
  primitive step (and ``sleep()`` instead of ``time.sleep``);
* the watchdog (owned by the guard), which polls the real pointer and the Esc key;
* the UI / agent threads, which call ``cancel()``.

Esc is watched for the whole task. The pointer is watched while the agent is acting
(``arm`` .. ``disarm``): the guard knows where the agent last put the pointer, so any
position farther than ``tolerance`` from that spot can only be the human, and the run
stops (unless ``stop_on_mouse`` is off: then only the Stop button and Esc stop it). The agent's own pointer moves are bracketed by ``own_motion()`` so they are never
mistaken for the user, and its own Esc presses by ``own_escape()``.

Between ``end_task()`` and the next ``begin_task()`` the guard is *ended*: ``check()``
raises, so work that is still on the worker thread for a request that is already over
(the session died under it, say) stops at its next step instead of carrying on unwatched.
A request that has to wait before it can run (for the session to connect, say) is watched
with ``stand_by()``: Esc already stops it, and still nothing runs.

While the user holds the talk key (``hold_for_user()`` .. ``release_user_hold()``) the
agent's input waits: ``check()``, which the worker calls before every key and button press
and every pointer move, blocks until the key comes up, so no agent click arrives together
with the held Ctrl+Alt. A stop or the end of the request still ends the wait at once, and
Esc and the pointer stay watched; a release that was never reported ends the hold after
``USER_HOLD_LONGEST``. What the agent is in the middle of is finished first: whoever injects
the input sets ``pressing``, true while it holds a key or a button or is between the presses
of a double click, and ``check()`` does not wait then (a drag ends where it was meant to,
not with the button held for the whole hold). ``sleep()`` never waits for the hold. Without
``pressing`` the guard cannot tell, and every ``check()`` waits, inside a gesture too.
"""

from __future__ import annotations

import math
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Literal

from ..desktop.base import DesktopBackend

StopReason = Literal["stopped", "mouse", "escape"]

#: A hold for the talk key ends by itself after this long, in case its release was never
#: reported (a recording is at most 30 s; the agent must not stay paused for good).
USER_HOLD_LONGEST = 60.0


class RunStopped(Exception):
    """Raised inside the worker when the current run must end."""

    def __init__(self, reason: StopReason):
        super().__init__(reason)
        self.reason: StopReason = reason


class RunGuard:
    def __init__(
        self,
        backend: DesktopBackend,
        *,
        tolerance: int = 20,
        interval: float = 0.025,
        escape_grace: float = 0.35,
        on_stop: Callable[[StopReason], None] | None = None,
    ):
        self._backend = backend
        self._tolerance = tolerance
        self._interval = interval
        self._escape_grace = escape_grace
        self.on_stop = on_stop
        #: Set by whoever injects the input (called on its thread, from ``check()``): true while
        #: the agent holds a key or a button, or is between the presses of a double click.
        #: The talk-key hold lets it finish that before it waits.
        self.pressing: Callable[[], bool] | None = None
        #: Whether the human moving the pointer while the agent acts stops the run. When off, only the
        #: Stop button and Esc stop it, and whoever injects the input puts the pointer back before a press.
        self.stop_on_mouse = True

        self._lock = threading.Lock()
        self._wake = threading.Event()  # set when a stop was requested (wakes sleepers)
        self._changed = threading.Condition(self._lock)  # wakes check() during a hold: released, stopped or ended
        self._reason: StopReason | None = None
        self._ended = False  # the last request is over: nothing may run for it any more
        self._held_until: float | None = None  # the user holds the talk key: input waits until then at most

        self._active = False  # a task is running: Esc stops it
        self._armed = False  # the agent is acting: pointer movement by the human stops it
        self._busy = 0  # depth of own_motion()
        self._gen = 0  # bumped whenever pointer expectations change
        self._expected: tuple[int, int] | None = None
        self._ignore_escape_until = 0.0
        self._own_escapes = 0  # depth of own_escape(), on all threads together
        self._last_user_motion = 0.0  # monotonic time the human last moved the pointer

        self._thread: threading.Thread | None = None
        self._quit = threading.Event()

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._thread is None:
            self._quit.clear()
            self._thread = threading.Thread(target=self._watch, name="hayate-guard", daemon=True)
            self._thread.start()

    def close(self, timeout: float = 1.0) -> None:
        self._quit.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    # ---------------------------------------------------------------- state
    @property
    def reason(self) -> StopReason | None:
        return self._reason

    @property
    def stopped(self) -> bool:
        return self._reason is not None

    @property
    def ended(self) -> bool:
        """No request is running: the last one is over and the next has not begun to run."""
        return self._ended

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def watching(self) -> bool:
        """The Esc key is watched: a request runs, or waits for its turn."""
        return self._active

    @property
    def user_hold(self) -> bool:
        """The user holds the talk key: the agent's input waits."""
        until = self._held_until
        return until is not None and time.monotonic() < until

    def hold_for_user(self, longest: float = USER_HOLD_LONGEST) -> None:
        """The user pressed the talk key: the agent's next input waits until it comes up.

        Belongs to the key, not to a request: it lasts across the start and end of
        requests, until ``release_user_hold()`` or, if that never comes, ``longest`` seconds
        (never more than ``USER_HOLD_LONGEST``; a length that is no number means that).
        """
        try:
            seconds = float(longest)
        except (TypeError, ValueError, OverflowError):  # OverflowError: an int beyond the float range
            seconds = USER_HOLD_LONGEST
        if not math.isfinite(seconds):
            seconds = USER_HOLD_LONGEST
        with self._lock:
            self._held_until = time.monotonic() + min(max(seconds, 0.0), USER_HOLD_LONGEST)

    def release_user_hold(self) -> None:
        """The talk key came up: the agent's input goes on."""
        with self._lock:
            self._held_until = None
            self._changed.notify_all()

    def stand_by(self, *, grace: bool = True) -> None:
        """A request waits for its turn: watch the Esc key for it, but let nothing run yet.

        Forgets the previous stop. ``check()`` keeps raising until ``begin_task()``, so
        this never revives work an earlier request left behind. Without ``grace`` the Esc
        grace is left as it was: the request was submitted a while ago (it is run again
        after a reconnect), so an Esc now is meant for it.
        """
        with self._lock:
            self._reason = None
            self._ended = True
            self._wake.set()
            self._changed.notify_all()
            self._active = True
            self._armed = False
            self._busy = 0
            self._gen += 1
            self._expected = None
            if grace:
                # An Esc that closed our own panel just now must not stop the new task.
                self._ignore_escape_until = time.monotonic() + self._escape_grace

    def begin_task(self, *, keep_stop: bool = False) -> None:
        """A request starts to run: watch the Esc key and let ``check()`` pass.

        Any previous stop is forgotten. With ``keep_stop`` a request that was standing by
        keeps a stop that arrived while it waited: it then starts as stopped.
        """
        with self._lock:
            if not (keep_stop and self._active):
                self._reason = None
                # An Esc that closed our own panel just now must not stop the new task.
                self._ignore_escape_until = time.monotonic() + self._escape_grace
            self._ended = False
            if self._reason is None:
                self._wake.clear()
            self._active = True
            self._armed = False
            self._busy = 0
            self._gen += 1
            self._expected = None

    def end_task(self) -> StopReason | None:
        """The request is over: Esc and the pointer are no longer watched.

        Whatever still runs for it on the worker thread must not go on without that
        watch, so from here on ``check()`` raises (and sleepers wake) until the next
        ``begin_task()``. ``stopped`` and ``reason`` keep describing how the request
        was stopped by the user, if it was; the reason at this moment is returned, so a
        stop that comes later cannot be mistaken for this request's.
        """
        with self._lock:
            self._active = False
            self._armed = False
            self._gen += 1
            self._ended = True
            self._wake.set()
            self._changed.notify_all()
            return self._reason

    def cancel(self, reason: StopReason = "stopped") -> None:
        """Request the run to stop. Thread-safe; the first reason wins."""
        with self._lock:
            if self._reason is not None:
                return
            self._reason = reason
            self._armed = False
            self._wake.set()
            self._changed.notify_all()
        callback = self.on_stop
        if callback is not None:
            try:
                callback(reason)
            except Exception:  # a UI callback must never break the stop path
                pass

    def check(self) -> None:
        """Raise ``RunStopped`` if the run was stopped, or is over.

        While the user holds the talk key, wait for it to come up first, unless the agent is
        in the middle of a press (``pressing``); see the module notes.
        """
        self._raise_if_over()
        if self._held_until is not None and not self._mid_press():
            self._wait_for_user()

    def _mid_press(self) -> bool:
        pressing = self.pressing
        return pressing is not None and bool(pressing())

    def sleep(self, seconds: float) -> None:
        """Sleep that ends at once (raising) when the run is stopped.

        Not lengthened by the user's hold: a press under way (button down, pause, button up)
        finishes, and the next input waits in ``check()`` instead.
        """
        if seconds > 0:
            self._wake.wait(seconds)
        self._raise_if_over()

    def _raise_if_over(self) -> None:
        reason = self._reason
        if reason is not None:
            raise RunStopped(reason)
        if self._ended:
            raise RunStopped("stopped")

    def _wait_for_user(self) -> None:
        with self._lock:
            while self._reason is None and not self._ended and self._held_until is not None:
                left = self._held_until - time.monotonic()
                if left <= 0:
                    self._held_until = None  # its release was never reported
                    break
                self._changed.wait(left)
        self._raise_if_over()

    # ------------------------------------------------------------- takeover
    def arm(self, cursor: tuple[int, int]) -> None:
        """Start watching the pointer. ``cursor`` is where the pointer is now."""
        with self._lock:
            if self._reason is not None or self._ended:
                return
            self._expected = cursor
            self._gen += 1
            self._armed = True

    def disarm(self) -> None:
        """Stop watching the pointer (between batches, and while the user answers)."""
        with self._lock:
            self._armed = False
            self._gen += 1

    def wait_idle(self, idle: float, timeout: float, *, since: float = 0.0) -> bool:
        """Wait until the human has not moved the pointer for ``idle`` seconds.

        Returns False if they were still moving after ``timeout``. Used before a batch
        so the agent does not yank the pointer out of the user's hand. The quiet time is
        counted from ``since`` (a ``time.monotonic()`` value) at the earliest: after the
        user answered a question with the mouse, the hand may still be on its way back.
        Ends at once (raising) when the run is stopped.
        """
        if idle <= 0 or self._thread is None:
            return True
        deadline = time.monotonic() + timeout
        while True:
            quiet_for = time.monotonic() - max(self._last_user_motion, since)
            if quiet_for >= idle:
                return True
            if time.monotonic() >= deadline:
                return False
            self.sleep(min(idle - quiet_for, 0.05))

    @contextmanager
    def own_motion(self) -> Iterator[None]:
        """Bracket pointer moves made by the agent.

        Before moving, verifies the pointer is still where the agent left it (the human
        may be fighting for the mouse during a long drag). Afterwards the new position
        becomes the expected one.
        """
        with self._lock:
            armed = self._armed
            expected = self._expected
            self._busy += 1
            self._gen += 1
        try:
            if armed and expected is not None:
                now = self._backend.cursor_pos()
                if self.stop_on_mouse and self._far(now, expected):
                    self.cancel("mouse")
                    raise RunStopped("mouse")
            yield
        finally:
            try:
                pos = self._backend.cursor_pos()
            except Exception:
                pos = None
            with self._lock:
                self._busy = max(self._busy - 1, 0)
                self._gen += 1
                if pos is not None:
                    self._expected = pos

    def note_escape(self) -> None:
        """The agent is about to press Esc itself, or has just let go of it; do not treat it as the
        user's (for ``escape_grace`` from now: an Esc that the desktop may hold back long before it goes
        out, or that stays down longer than that, is bracketed with ``own_escape`` instead)."""
        with self._lock:
            self._ignore_escape_until = time.monotonic() + self._escape_grace

    @contextmanager
    def own_escape(self) -> Iterator[None]:
        """Bracket an Esc the agent presses itself, from before its key-down to after its key-up.

        No Esc seen down meanwhile is taken for the user's, however long the key-down takes (the
        desktop holds an Esc back while the user holds Ctrl, Alt, Shift or Win: the one that cancels
        the agent's drag for a long while) or the key stays down, and none within ``escape_grace``
        after the block either, so that its release is covered too. Only for such an Esc: an Esc of
        the user's is lost meanwhile. Counted, so blocks may nest and run on several threads at
        once. Not reset by ``begin_task`` or ``stand_by``: an Esc the worker is still pressing for
        an earlier request is not the user's either.
        """
        with self._lock:
            self._own_escapes += 1
        try:
            yield
        finally:
            with self._lock:
                self._own_escapes = max(self._own_escapes - 1, 0)
                self._ignore_escape_until = max(self._ignore_escape_until, time.monotonic() + self._escape_grace)

    # ------------------------------------------------------------- internals
    def _far(self, a: tuple[int, int], b: tuple[int, int]) -> bool:
        return abs(a[0] - b[0]) > self._tolerance or abs(a[1] - b[1]) > self._tolerance

    def _watch(self) -> None:
        last_seen: tuple[int, int] | None = None
        last_gen = -1
        while not self._quit.wait(self._interval):
            with self._lock:
                busy, gen, escaping = self._busy, self._gen, self._own_escapes
            try:
                snap = self._backend.poll_user_input()
            except Exception:
                continue
            now = time.monotonic()
            reason: StopReason | None = None
            with self._lock:
                # A pointer change is the human's unless the agent moved in between.
                ours = bool(busy or self._busy or self._gen != gen or gen != last_gen)
                if last_seen is not None and snap.cursor != last_seen and not ours:
                    self._last_user_motion = now
                last_seen, last_gen = snap.cursor, self._gen
                if self._reason is None and self._active:
                    # Likewise an Esc, while the agent presses one (before the look or after it) and for a grace after.
                    agents_escape = bool(escaping or self._own_escapes) or now < self._ignore_escape_until
                    if snap.escape_down and not agents_escape:
                        reason = "escape"
                    elif self.stop_on_mouse and self._armed and not ours and self._expected is not None and self._far(snap.cursor, self._expected):
                        reason = "mouse"
            if reason is not None:
                self.cancel(reason)
