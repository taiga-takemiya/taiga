"""Logging for the desktop app: a small rotating file, and no way for a stray print to crash.

The app normally runs without a console (``pythonw`` / the GUI launcher), where
``sys.stdout`` and ``sys.stderr`` are ``None``: any ``print`` in a library would raise.
Both are replaced by a writer that feeds the log file, and uncaught exceptions of every
thread are logged instead of vanishing.

A crash inside a native library (Qt, PortAudio, sherpa-onnx) ends the process without a
Python exception. ``faulthandler`` writes the stacks of such a crash to ``crash.log`` next
to the log (a file of its own, kept open for the whole run: the rotating log's stream is
replaced at every rollover), and the next start copies that trace into the log.

Privacy: the log holds ids, counts, timings and error messages only. Nothing in the app
may log screenshots, typed or clipboard text, or the text of a request.
"""

from __future__ import annotations

import faulthandler
import io
import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO, Any

from . import __version__
from .config import app_dir

LOG_NAME = "hayate.log"
CRASH_NAME = "crash.log"
MAX_BYTES = 1_000_000
BACKUPS = 3
MAX_LINE = 500  # characters kept of one printed line (prints come from libraries, not from us)
MAX_CRASH_TRACE = 64_000  # characters of an earlier crash trace copied into the log
_FORMAT = "%(asctime)s %(levelname)-7s %(name)s [%(threadName)s] %(message)s"

_installed: list[logging.Handler] = []
_saved: dict[str, object] = {}
_crash: dict[str, Any] = {}  # "file": the open crash file; "was_enabled": faulthandler's state before


class _LogWriter(io.TextIOBase):
    """A stand-in for a missing stdout/stderr: complete lines go to the log."""

    def __init__(self, logger: logging.Logger, level: int):
        super().__init__()
        self._logger = logger
        self._level = level
        self._pending = ""
        self._busy = threading.local()

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self._pending += text
        while "\n" in self._pending:
            line, self._pending = self._pending.split("\n", 1)
            self._emit(line)
        return len(text)

    def flush(self) -> None:
        line, self._pending = self._pending, ""
        self._emit(line)

    def _emit(self, line: str) -> None:
        # A log handler that fails reports the failure on stderr, which is this writer:
        # without the guard a full disk would recurse until the stack overflows.
        if not line.strip() or getattr(self._busy, "active", False):
            return
        self._busy.active = True
        try:
            self._logger.log(self._level, "%s", line.rstrip()[:MAX_LINE])
        finally:
            self._busy.active = False


def log_path() -> Path:
    return app_dir() / "logs" / LOG_NAME


def setup_logging() -> Path:
    """Configure logging for this run and return the log file's path.

    Safe to call again (a second ``main()`` in the same process): the previous setup is
    undone first.
    """
    close_logging()
    path = log_path()
    root = logging.getLogger()
    _saved.update(
        stdout=sys.stdout, stderr=sys.stderr, excepthook=sys.excepthook, thread_hook=threading.excepthook,
        root_level=root.level,
    )
    # Debug output is for this app's own loggers only: libraries (the Agent SDK) put
    # message contents into their debug logs, which must never reach the file.
    root.setLevel(logging.INFO)
    logging.getLogger("hayate").setLevel(logging.DEBUG if os.environ.get("HAYATE_DEBUG") == "1" else logging.NOTSET)
    formatter = logging.Formatter(_FORMAT)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
    except OSError:
        handler = logging.NullHandler()  # a read-only profile must not stop the app
    for candidate in (handler, logging.StreamHandler(sys.stderr) if sys.stderr is not None else None):
        if candidate is not None:
            candidate.setFormatter(formatter)
            root.addHandler(candidate)
            _installed.append(candidate)

    if sys.stdout is None:
        sys.stdout = _LogWriter(logging.getLogger("hayate.stdout"), logging.INFO)
    if sys.stderr is None:
        sys.stderr = _LogWriter(logging.getLogger("hayate.stderr"), logging.WARNING)
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_thread_exception
    _start_crash_trace(path.parent / CRASH_NAME)
    return path


def close_logging() -> None:
    """Undo ``setup_logging``: release the log file and restore the hooks and streams."""
    _stop_crash_trace()
    root = logging.getLogger()
    for handler in _installed:
        root.removeHandler(handler)
        handler.close()
    _installed.clear()
    logging.getLogger("hayate").setLevel(logging.NOTSET)
    if _saved:
        sys.stdout, sys.stderr = _saved["stdout"], _saved["stderr"]  # type: ignore[assignment]
        sys.excepthook = _saved["excepthook"]  # type: ignore[assignment]
        threading.excepthook = _saved["thread_hook"]  # type: ignore[assignment]
        root.setLevel(_saved["root_level"])  # type: ignore[arg-type]
        _saved.clear()


def _start_crash_trace(path: Path) -> None:
    """Report the crash of the previous run, if any, then arm ``faulthandler`` for this one.

    The file starts with one line naming the run; anything after it was written by
    ``faulthandler`` when that run crashed.
    """
    _report_earlier_crash(path)
    try:
        crash: IO[str] = open(path, "w", encoding="utf-8")
        crash.write(f"Hayate {__version__} pid {os.getpid()} started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        crash.flush()
    except OSError:
        return  # a read-only or full disk: run without it
    _crash["was_enabled"] = faulthandler.is_enabled()
    _crash["file"] = crash
    faulthandler.enable(file=crash, all_threads=True)


def _report_earlier_crash(path: Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return  # no earlier run
    trace = "\n".join(lines[1:]).strip()
    if not trace:
        return  # only the header: that run ended normally (or was ended from outside)
    logging.getLogger("hayate").error(
        "the previous run stopped with a crash (%s):\n%s", lines[0], trace[-MAX_CRASH_TRACE:],
    )
    try:
        os.replace(path, path.with_name(CRASH_NAME + ".1"))  # the last crash stays on disk as well
    except OSError:
        pass


def _stop_crash_trace() -> None:
    crash = _crash.pop("file", None)
    was_enabled = _crash.pop("was_enabled", False)
    if crash is None:
        return
    faulthandler.disable()
    stderr = sys.__stderr__
    if was_enabled and stderr is not None:
        try:
            faulthandler.enable(file=stderr, all_threads=True)  # e.g. a test runner's own crash reports
        except (OSError, ValueError, AttributeError):
            pass
    try:
        crash.close()
    except OSError:
        pass


def _log_uncaught(exc_type, exc, traceback) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, traceback)
        return
    logging.getLogger("hayate").critical("uncaught exception", exc_info=(exc_type, exc, traceback))


def _log_thread_exception(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread is not None else "?"
    logging.getLogger("hayate").critical(
        "uncaught exception in thread %s", name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )
