"""Chooses the desktop backend for the current platform."""

from __future__ import annotations

import os
import sys

from .base import BackendError, DesktopBackend


def create_backend() -> DesktopBackend:
    """Create the backend. Call it on the thread that will use it (the desktop worker)."""
    choice = os.environ.get("HAYATE_BACKEND", "").strip().lower()
    if choice == "fake":  # UI development without touching the real desktop
        from .fake import demo_desktop

        return demo_desktop()
    if sys.platform == "win32":
        from .windows import WindowsBackend

        return WindowsBackend()
    if os.environ.get("DISPLAY"):
        from .x11 import X11Backend

        return X11Backend()
    raise BackendError("No supported desktop found (Windows, or Linux with an X11 display).")
