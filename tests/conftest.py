"""Shared test setup."""

import gc
import os
import sys
from pathlib import Path

import pytest

from hayate.ui.gcguard import collect_if_due

# Garbage is collected on the main thread only, as in the app (hayate/ui/gcguard.py): a Qt object
# that the collector frees on a worker thread can deadlock the whole run. While Qt runs, the
# app's timer collects; after each test it is done here.
gc.disable()

# Qt widgets are tested without a display server; on Windows the real platform is used
# so that window styles, hot keys and capture exclusion can be exercised.
if sys.platform != "win32":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# The X11 checks use modules that do not exist on Windows; they have nothing to check there.
collect_ignore = ["test_x11.py"] if sys.platform == "win32" else []

_REAL_DESKTOP_MARKS = ("desktop", "windows", "x11")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Keep a picture of the screen when a check on the real desktop fails."""
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.failed or not any(item.get_closest_marker(mark) for mark in _REAL_DESKTOP_MARKS):
        return
    try:
        import mss
        from PIL import Image

        folder = Path(os.environ.get("HAYATE_FAILURE_SHOTS", "desktop-failures"))
        folder.mkdir(parents=True, exist_ok=True)
        with (getattr(mss, "MSS", None) or mss.mss)() as grabber:
            shot = grabber.grab(grabber.monitors[1])
        index = len(list(folder.glob("*.png"))) + 1
        Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX").save(folder / f"{index:02d}_{item.name[:60]}.png")
    except Exception:  # a missing picture must never hide the real failure
        pass


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    yield
    collect_if_due()
