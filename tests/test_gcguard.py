"""Garbage is collected on the GUI thread only (hayate/ui/gcguard.py)."""

from __future__ import annotations

import gc
import threading

import pytest
from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication

from hayate.ui import gcguard


@pytest.fixture
def thresholds():
    saved = gc.get_threshold()
    yield
    gc.set_threshold(*saved)


def test_nothing_is_collected_below_the_threshold(thresholds):
    gc.collect()
    gc.set_threshold(10_000, 10, 10)
    assert gcguard.collect_if_due() is None


def test_a_crossed_threshold_collects_like_cpython_would(thresholds):
    gc.collect()
    gc.set_threshold(5, 1000, 1000)
    keep = [[] for _ in range(50)]  # allocations push the youngest generation past its threshold
    assert gcguard.collect_if_due() == 0
    assert gc.get_count()[0] < 5
    del keep


def test_a_threshold_of_zero_keeps_collection_off(thresholds):
    gc.set_threshold(0)
    keep = [[] for _ in range(50)]
    assert gcguard.collect_if_due() is None
    del keep


def test_the_app_collects_on_its_own_thread_only(qapp):
    gcguard.collect_on_gui_thread(qapp)
    gcguard.collect_on_gui_thread(qapp)  # a second app in the same process (tests): still one timer
    timers = [t for t in qapp.findChildren(QTimer) if t.objectName() == "hayate-gc"]
    assert len(timers) == 1 and timers[0].isActive()
    assert not gc.isenabled()


def test_a_qt_object_in_a_cycle_is_destroyed_on_the_gui_thread(qapp, thresholds):
    gcguard.collect_on_gui_thread(qapp)
    gc.collect()
    gc.set_threshold(10, 1, 1)  # a worker that allocates would cross it at once
    destroyed_on: list[int] = []

    def made_garbage() -> None:
        thing = QObject()
        thing.me = thing  # only the collector can free it
        thing.destroyed.connect(lambda: destroyed_on.append(threading.get_ident()), Qt.ConnectionType.DirectConnection)

    made_garbage()

    kept: list[list] = []  # alive after the worker: it crossed the threshold, and the GUI thread sees it

    def allocate() -> None:
        for _ in range(2_000):
            kept.append([])

    worker = threading.Thread(target=allocate)
    worker.start()
    worker.join(30)
    assert not worker.is_alive()
    assert destroyed_on == []  # the worker crossed the threshold many times and collected nothing
    deadline = 0
    while not destroyed_on and deadline < 200:  # the GUI thread's timer collects
        QApplication.processEvents()
        threading.Event().wait(0.01)
        deadline += 1
    assert destroyed_on == [threading.get_ident()]
