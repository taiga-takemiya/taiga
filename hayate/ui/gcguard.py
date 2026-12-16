"""Python's cyclic garbage collector, run on the GUI thread only.

Left to itself the collector runs on whichever thread happens to allocate when a threshold
is crossed: the desktop worker, the agent's thread, the voice decoder. A Qt object it frees
there is destroyed off the GUI thread, and with PySide that can deadlock the app: the worker
holds a Qt lock inside ``QObject::~QObject`` and waits for the GIL, while the GUI thread holds
the GIL and waits for that lock (seen as a frozen panel, and as a test run that never ends).

``collect_on_gui_thread`` switches automatic collection off for the rest of the process and
checks CPython's own thresholds on a timer of the GUI thread instead, so the same collections
still happen, always there. Objects freed by reference counting are not affected.
"""

from __future__ import annotations

import gc
import logging
from typing import Any

log = logging.getLogger(__name__)

CHECK_MS = 250  # how often the GUI thread looks at the collector's counters

_timer: Any = None  # the QTimer of collect_on_gui_thread, once started


def collect_if_due() -> int | None:
    """Run the collection CPython would run now, on the calling thread.

    The generation collected, or None when no threshold is crossed (or collection is off
    through a threshold of 0).
    """
    t0, t1, t2 = gc.get_threshold()
    c0, c1, c2 = gc.get_count()
    if t0 <= 0 or c0 <= t0:
        return None
    generation = 0
    if c1 > t1:
        generation = 1
        if c2 > t2:
            generation = 2
    gc.collect(generation)
    return generation


def collect_on_gui_thread(app: Any) -> None:
    """From now on collect garbage only on the GUI thread (call it there; safe to call again)."""
    global _timer
    from PySide6.QtCore import QTimer
    from shiboken6 import isValid

    gc.disable()
    if _timer is not None and isValid(_timer) and _timer.isActive():
        return
    _timer = QTimer(app)  # lives as long as the application
    _timer.setObjectName("hayate-gc")
    _timer.setInterval(CHECK_MS)
    _timer.timeout.connect(collect_if_due)
    _timer.start()
    log.debug("garbage is collected on the GUI thread")
