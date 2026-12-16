"""Keep console windows from popping up on Windows.

The app runs without a console (``pythonw`` / GUI launcher). A console program started
from such a process gets a brand-new visible console window unless it is created with
``CREATE_NO_WINDOW``. The Agent SDK starts ``claude.exe`` through ``anyio.open_process``
without that flag, so we add it there. Everything is a no-op on other platforms.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

_PATCHED_ATTR = "_hayate_no_window"


def no_window_kwargs() -> dict[str, Any]:
    """Extra ``subprocess`` keyword arguments that suppress the console window."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def hide_child_consoles() -> bool:
    """Make every process the Agent SDK spawns start without a console window.

    Returns True when the patch is (already) in place. Call before the first connect.
    """
    if sys.platform != "win32":
        return False
    import anyio

    original = anyio.open_process
    if getattr(original, _PATCHED_ATTR, False):
        return True

    async def open_process(*args: Any, **kwargs: Any) -> Any:
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | subprocess.CREATE_NO_WINDOW
        return await original(*args, **kwargs)

    setattr(open_process, _PATCHED_ATTR, True)
    anyio.open_process = open_process  # the SDK calls it through the module attribute
    return True


def console_patch_active() -> bool:
    """For the self-test: is the SDK going to start claude.exe hidden?"""
    if sys.platform != "win32":
        return True
    import anyio

    return bool(getattr(anyio.open_process, _PATCHED_ATTR, False))
