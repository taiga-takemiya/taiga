"""Logging for the desktop app: a small rotating file, and no way for a stray print to crash.

The app normally runs without a console (``pythonw`` / the GUI launcher), where
``sys.stdout`` and ``sys.stderr`` are ``None``: any ``print`` in a library would raise.
Both are replaced by a writer that feeds the log file, and uncaught exceptions of every
thread are logged instead of vanishing.

Privacy: the log holds ids, counts, timings and error messages only. Nothing in the app
may log screenshots, typed or clipboard text, or the text of a request.
"""

from __future__ import annotations

import io
import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import app_dir

LOG_NAME = "hayate.log"
MAX_BYTES = 1_000_000
BACKUPS = 3
MAX_LINE = 500  # characters kept of one printed line (prints come from libraries, not from us)
_FORMAT = "%(asctime)s %(levelname)-7s %(name)s [%(threadName)s] %(message)s"

_installed: list[logging.Handler] = []
_saved: dict[str, object] = {}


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
    return path


def close_logging() -> None:
    """Undo ``setup_logging``: release the log file and restore the hooks and streams."""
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
