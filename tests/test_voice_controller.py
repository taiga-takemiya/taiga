"""Voice input: the ``VoiceInput`` state machine, the microphone wrapper and the recogniser.

The state machine runs with a fake microphone, a fake recogniser and a fake model store;
the microphone wrapper with a fake ``sounddevice``. Only the last section touches the real
speech model, and only when ``HAYATE_VOICE_TEST_MODEL`` points at it.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
import threading
import time
import unicodedata
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")

from hayate.config import SettingsStore  # noqa: E402
from hayate.voice import controller, endpoint, engine, models, recorder  # noqa: E402
from hayate.voice.controller import VoiceInput, create_voice  # noqa: E402

SR = 16000
WAIT = 5000  # ms; generous, the suite shares the machine with other work


def room(seconds: float, rms: float = 0.001) -> np.ndarray:
    return np.random.default_rng(0).normal(0.0, rms, int(seconds * SR)).astype(np.float32)


def speech(seconds: float, rms: float = 0.1) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return (rms * np.sqrt(2.0) * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)


# ============================================================================ fakes
class FakeRecorder:
    """A microphone whose sound is put in by the test (``feed``)."""

    def __init__(self, device: str, fail: Exception | None = None):
        self.device = device
        self.fail = fail
        self.audio = np.zeros(0, dtype=np.float32)
        self.level = 0.25
        self.opened = False
        self.closed = 0

    def feed(self, *parts: np.ndarray) -> None:
        self.audio = np.concatenate([self.audio, *parts])

    def start(self) -> None:
        if self.fail is not None:
            raise self.fail
        self.opened = True

    def snapshot(self):
        return self.audio.copy(), SR

    def stop(self):
        self.close()
        return self.snapshot()

    def close(self) -> None:
        self.closed += 1
        self.opened = False


class Microphones:
    """The recorder factory: remembers every recorder it handed out."""

    def __init__(self) -> None:
        self.made: list[FakeRecorder] = []
        self.fail: Exception | None = None
        self.prefill: list[np.ndarray] = []

    def __call__(self, device: str) -> FakeRecorder:
        mic = FakeRecorder(device, self.fail)
        mic.feed(*self.prefill)
        self.made.append(mic)
        return mic

    @property
    def last(self) -> FakeRecorder:
        return self.made[-1]


class FakeRecognizer:
    """Says how many tenths of a second it was given, or whatever ``reply`` returns."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int, str]] = []  # (samples, rate, thread name)
        self.reply = lambda samples, rate: f"{len(samples) / rate:.1f}秒"
        self.gate = threading.Event()  # cleared: transcribe() blocks until it is set
        self.gate.set()
        self.entered = threading.Event()
        self.fail: Exception | None = None

    def transcribe(self, samples, rate) -> str:
        self.calls.append((len(samples), rate, threading.current_thread().name))
        self.entered.set()
        assert self.gate.wait(10)
        if self.fail is not None:
            raise self.fail
        return self.reply(samples, rate)


class FakeModels:
    """Stands in for ``hayate.voice.models``."""

    ModelError = models.ModelError

    def __init__(self, installed: bool = True) -> None:
        self.installed = installed
        self.steps = [0.25, 0.5, 0.75, 1.0]
        self.fail: Exception | None = None
        self.gate = threading.Event()  # cleared: download() waits for it after the first step
        self.gate.set()
        self.runs: list[str] = []  # how each download ended
        self.running = 0
        self.most_running = 0
        self.retry_pauses: list[float] = []  # network failures before the attempt that works

    def is_installed(self) -> bool:
        return self.installed

    def download(self, progress, cancelled, retrying=None) -> None:
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            for pause in self.retry_pauses:  # as models.download does before each retry
                progress(0.0)
                retrying(pause)
            for index, step in enumerate(self.steps):
                if cancelled():
                    self.runs.append("cancelled")
                    raise models.ModelError("cancelled", models.MSG_CANCELLED)
                progress(step)
                if index == 0:
                    while not self.gate.wait(0.01):
                        if cancelled():
                            self.runs.append("cancelled")
                            raise models.ModelError("cancelled", models.MSG_CANCELLED)
            if self.fail is not None:
                self.runs.append("failed")
                raise self.fail
            self.installed = True
            self.runs.append("done")
        finally:
            self.running -= 1


class Seen:
    """Everything a ``VoiceInput`` emitted, in order (levels counted, not listed)."""

    def __init__(self, voice: VoiceInput) -> None:
        self.events: list[tuple[str, object]] = []
        self.levels: list[float] = []
        for name in ("state_changed", "partial", "final", "error", "progress"):
            getattr(voice, name).connect(lambda value, name=name: self.events.append((name, value)))
        voice.level.connect(self.levels.append)

    def of(self, name: str) -> list:
        return [value for kind, value in self.events if kind == name]

    @property
    def states(self) -> list[str]:
        return self.of("state_changed")


class Rig:
    def __init__(self, voice: VoiceInput, mics: Microphones, recognizer: FakeRecognizer, files: FakeModels, store, qtbot):
        self.voice, self.mics, self.recognizer, self.files, self.store, self.qtbot = voice, mics, recognizer, files, store, qtbot
        self.seen = Seen(voice)
        self.loads: list[str] = []  # thread names the recogniser was created on
        self.load_failure: Exception | None = None

    def wait_state(self, state: str) -> None:
        self.qtbot.waitUntil(lambda: self.voice.state == state, timeout=WAIT)

    def ready(self) -> "Rig":
        self.voice.prepare()
        self.wait_state("ready")
        return self

    def listen(self, *audio: np.ndarray, auto_stop: bool = False) -> FakeRecorder:
        self.mics.prefill = list(audio)
        self.voice.start(auto_stop=auto_stop)
        assert self.voice.state == "listening"
        return self.mics.last

    def final(self) -> str:
        """Wait for the next ``final`` and return its text."""
        before = len(self.seen.of("final"))
        self.qtbot.waitUntil(lambda: len(self.seen.of("final")) > before, timeout=WAIT)
        return self.seen.of("final")[-1]


@pytest.fixture
def make(qtbot, tmp_path):
    rigs: list[Rig] = []

    def build(*, installed: bool = True, tail_ms: int = 0, **settings) -> Rig:
        store = SettingsStore(tmp_path / f"settings{len(rigs)}.json")
        if settings:
            store.update(**settings)
        mics, recognizer, files = Microphones(), FakeRecognizer(), FakeModels(installed)

        def load():
            rig.loads.append(threading.current_thread().name)
            if rig.load_failure is not None:
                raise rig.load_failure
            return recognizer

        voice = VoiceInput(store, recorder_factory=mics, recognizer_factory=load, model_files=files)
        voice.TAIL_MS = tail_ms
        rig = Rig(voice, mics, recognizer, files, store, qtbot)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.recognizer.gate.set()
        rig.files.gate.set()
        rig.voice.shutdown()


# ====================================================================== the model
def test_starts_off_and_asks_for_the_model_when_it_is_absent(make):
    rig = make(installed=False)
    assert rig.voice.state == "off"
    rig.voice.prepare()
    assert rig.voice.state == "needs_model"
    assert rig.seen.events == [("state_changed", "needs_model")]
    assert rig.loads == []


def test_prepare_loads_the_model_in_the_background(make, qtbot):
    rig = make()
    with qtbot.waitSignal(rig.voice.state_changed, timeout=WAIT, check_params_cb=lambda state: state == "ready"):
        rig.voice.prepare()
        assert rig.voice.state == "loading"  # at once; the loading itself is elsewhere
        rig.voice.prepare()  # asking again while it loads changes nothing
    assert rig.seen.states == ["loading", "ready"]
    assert rig.loads == ["hayate-voice"]
    rig.voice.prepare()  # already loaded: nothing happens
    assert rig.seen.states == ["loading", "ready"] and len(rig.loads) == 1


def test_load_failure_is_an_error_and_a_later_prepare_recovers(make, qtbot):
    rig = make()
    rig.load_failure = RuntimeError("Protobuf parsing failed")
    with qtbot.waitSignal(rig.voice.error, timeout=WAIT) as failed:
        rig.voice.prepare()
    assert failed.args == [controller.MSG_LOAD_FAILED]
    assert rig.voice.state == "error"
    assert rig.seen.events == [("state_changed", "loading"), ("state_changed", "error"), ("error", controller.MSG_LOAD_FAILED)]
    rig.load_failure = None
    rig.voice.prepare()
    rig.wait_state("ready")


def test_load_failure_does_not_log_the_path_of_the_model(make, qtbot, caplog, tmp_path):
    """sherpa-onnx names the file it failed on, and the model folder holds the Windows account name."""
    rig = make()
    rig.load_failure = RuntimeError(f"Load model from {tmp_path}/encoder.int8.onnx failed:Protobuf parsing failed.")
    with caplog.at_level("INFO", logger="hayate.voice"), qtbot.waitSignal(rig.voice.error, timeout=WAIT):
        rig.voice.prepare()
    assert "RuntimeError" in caplog.text
    assert str(tmp_path) not in caplog.text and "Protobuf" not in caplog.text


def test_download_then_load(make, qtbot):
    rig = make(installed=False)
    rig.voice.prepare()
    with qtbot.waitSignal(rig.voice.state_changed, timeout=WAIT, check_params_cb=lambda state: state == "ready"):
        rig.voice.download_model()
        assert rig.voice.state == "downloading"
        rig.voice.download_model()  # a second click while it runs
    assert rig.seen.states == ["needs_model", "downloading", "loading", "ready"]
    assert rig.seen.of("progress") == [0.0, 0.25, 0.5, 0.75, 1.0]
    assert rig.files.runs == ["done"] and rig.files.most_running == 1
    # progress belongs to the download: all of it arrived before the loading began
    kinds = [kind for kind, value in rig.seen.events if kind == "progress" or value == "loading"]
    assert kinds == ["progress"] * 5 + ["state_changed"]


def test_download_failure_shows_the_reason_and_can_be_retried(make, qtbot):
    rig = make(installed=False)
    rig.voice.prepare()
    rig.files.fail = models.ModelError("network", models.MSG_INTERRUPTED)
    with qtbot.waitSignal(rig.voice.error, timeout=WAIT) as failed:
        rig.voice.download_model()
    assert failed.args == [models.MSG_INTERRUPTED]
    assert rig.voice.state == "error"

    rig.files.fail = OSError("something unexpected")
    with qtbot.waitSignal(rig.voice.error, timeout=WAIT) as failed:
        rig.voice.download_model()
    assert failed.args == [controller.MSG_DOWNLOAD_FAILED] and rig.voice.state == "error"

    rig.files.fail = None
    rig.voice.download_model()
    rig.wait_state("ready")
    assert rig.files.runs == ["failed", "failed", "done"]


def test_a_download_that_starts_over_says_so(make, qtbot):
    """V-DL-PAUSE: before a retry the bar would stand still for up to 20 s with nothing to explain it."""
    rig = make(installed=False)
    rig.voice.prepare()
    rig.files.retry_pauses = [5.0, 20.0]
    rig.voice.download_model()
    rig.wait_state("ready")
    told = [models.MSG_RETRY, models.MSG_RETRY]  # the same text each time: the panel shows it once
    assert rig.seen.of("error") == told
    # Told while it is still downloading (the cancel button stays), each time after the bar went back to 0.
    events = [(kind, value) for kind, value in rig.seen.events if kind in ("error", "progress", "state_changed")]
    start = events.index(("state_changed", "downloading"))
    assert events[start:start + 6] == [
        ("state_changed", "downloading"), ("progress", 0.0),
        ("progress", 0.0), ("error", told[0]), ("progress", 0.0), ("error", told[1]),
    ]
    assert rig.seen.states == ["needs_model", "downloading", "loading", "ready"]


def test_cancel_download(make, qtbot):
    rig = make(installed=False)
    rig.voice.prepare()
    rig.files.gate.clear()
    rig.voice.download_model()
    qtbot.waitUntil(lambda: rig.seen.of("progress") == [0.0, 0.25], timeout=WAIT)
    rig.voice.cancel_download()
    assert rig.voice.state == "needs_model"  # at once, whatever the network does
    qtbot.waitUntil(lambda: rig.files.runs == ["cancelled"], timeout=WAIT)
    qtbot.wait(50)
    assert rig.voice.state == "needs_model" and rig.seen.of("error") == []
    assert rig.seen.of("progress") == [0.0, 0.25]
    rig.voice.cancel_download()  # nothing to cancel: nothing happens
    assert rig.seen.states == ["needs_model", "downloading", "needs_model"]


def test_a_new_download_waits_for_the_cancelled_one_to_clean_up(make, qtbot):
    rig = make(installed=False)
    rig.voice.prepare()
    rig.files.gate.clear()
    rig.voice.download_model()
    qtbot.waitUntil(lambda: rig.files.running == 1, timeout=WAIT)
    rig.voice.cancel_download()
    rig.voice.download_model()  # immediately, while the first thread still runs
    assert rig.voice.state == "downloading"
    rig.files.gate.set()
    rig.wait_state("ready")
    assert rig.files.runs == ["cancelled", "done"]
    assert rig.files.most_running == 1  # never two at the same files


def test_download_that_finishes_in_the_moment_of_the_cancel_still_counts(make, qtbot):
    rig = make(installed=False)
    rig.voice.prepare()
    rig.files.gate.clear()
    rig.voice.download_model()
    qtbot.waitUntil(lambda: rig.files.running == 1, timeout=WAIT)
    real_download = rig.files.download
    rig.files.steps = []  # nothing left to do: it completes without looking at the cancel flag again
    rig.files.gate.set()
    qtbot.waitUntil(lambda: rig.files.runs == ["done"], timeout=WAIT)
    rig.voice.cancel_download()  # the result is already on its way to the GUI thread
    assert real_download is not None
    rig.wait_state("ready")


def test_download_when_the_model_is_already_there_just_loads(make):
    rig = make()
    rig.voice.download_model()
    rig.wait_state("ready")
    assert rig.files.runs == [] and "downloading" not in rig.seen.states


def test_model_deleted_in_the_settings_is_noticed_by_prepare(make):
    rig = make().ready()
    rig.files.installed = False
    rig.voice.prepare()
    assert rig.voice.state == "needs_model"
    rig.voice.start()
    assert rig.voice.state == "needs_model" and rig.mics.made == []
    rig.files.installed = True
    rig.voice.prepare()
    rig.wait_state("ready")
    assert len(rig.loads) == 2  # loaded afresh


# ====================================================================== listening
def test_hold_to_talk(make, qtbot):
    rig = make(voice_device="USB マイク").ready()
    mic = rig.listen(room(0.2), speech(1.0))
    assert mic.device == "USB マイク" and mic.opened
    qtbot.waitUntil(lambda: len(rig.seen.levels) >= 3, timeout=WAIT)
    assert set(rig.seen.levels) == {0.25}
    with qtbot.waitSignal(rig.voice.final, timeout=WAIT) as heard:
        rig.voice.stop()
        assert rig.voice.state == "transcribing"
    assert heard.args == ["1.2秒"]
    assert rig.voice.state == "ready"
    assert not mic.opened and mic.closed >= 1
    assert rig.recognizer.calls[-1] == (int(1.2 * SR), SR, "hayate-voice")
    # final comes while the state still says "transcribing"; "ready" follows
    tail = [event for event in rig.seen.events if event[0] in ("state_changed", "final")][-3:]
    assert tail == [("state_changed", "transcribing"), ("final", "1.2秒"), ("state_changed", "ready")]
    levels = len(rig.seen.levels)
    qtbot.wait(150)
    assert len(rig.seen.levels) == levels  # no level once the microphone is closed


def test_level_is_reported_about_fifteen_times_a_second(make, qtbot):
    rig = make().ready()
    rig.listen()
    qtbot.wait(1000)
    rig.voice.cancel()
    assert 10 <= len(rig.seen.levels) <= 17


def test_the_microphone_stays_open_for_the_block_in_progress(make, qtbot):
    rig = make(tail_ms=VoiceInput.TAIL_MS).ready()
    mic = rig.listen(speech(0.5))
    rig.voice.stop()
    assert rig.voice.state == "transcribing" and mic.opened  # the last block is still to come
    mic.feed(speech(0.1))
    assert rig.final() == "0.6秒"
    assert not mic.opened


def test_device_setting_is_read_at_every_start(make):
    rig = make().ready()
    assert rig.listen().device == ""
    rig.voice.cancel()
    rig.store.update(voice_device="ヘッドセット")
    assert rig.listen().device == "ヘッドセット"


def test_nothing_said_gives_an_empty_final_without_decoding(make):
    rig = make().ready()
    rig.listen(room(2.0))
    rig.voice.stop()
    assert rig.final() == ""
    assert rig.voice.state == "ready" and rig.recognizer.calls == [] and rig.seen.of("error") == []


def test_a_slip_of_the_finger_is_dropped(make):
    rig = make().ready()
    rig.listen(speech(0.2))
    rig.voice.stop()
    assert rig.final() == "" and rig.recognizer.calls == []


def test_recogniser_that_hears_nothing_gives_an_empty_final(make):
    rig = make().ready()
    rig.recognizer.reply = lambda samples, rate: ""
    rig.listen(speech(1.0))
    rig.voice.stop()
    assert rig.final() == "" and len(rig.recognizer.calls) == 1


def test_dead_microphone_is_explained(make, qtbot):
    rig = make().ready()
    rig.listen(np.zeros(SR, dtype=np.float32))  # digital silence: muted, or blocked by the privacy setting
    qtbot.wait(int(controller.SILENT_SECONDS * 1000) + 50)
    rig.voice.stop()
    assert rig.final() == ""
    assert rig.seen.of("error") == [controller.MSG_SILENT] and rig.voice.state == "ready"
    assert "プライバシーとセキュリティ" in controller.MSG_SILENT and "プライバシー → マイク" in controller.MSG_SILENT  # Windows 11 and 10


def test_a_quick_tap_is_not_mistaken_for_a_dead_microphone(make):
    rig = make().ready()
    rig.listen()  # nothing arrived yet
    rig.voice.stop()
    assert rig.final() == "" and rig.seen.of("error") == []


def test_cancel_discards(make, qtbot):
    rig = make().ready()
    mic = rig.listen(speech(1.0))
    rig.voice.cancel()
    assert rig.voice.state == "ready" and not mic.opened
    qtbot.wait(150)
    assert rig.seen.of("final") == [] and rig.recognizer.calls == []
    rig.voice.cancel()  # not listening: nothing happens
    assert rig.seen.states[-2:] == ["listening", "ready"]


def test_cancel_while_transcribing_drops_the_result(make, qtbot):
    rig = make().ready()
    rig.recognizer.gate.clear()
    rig.listen(speech(1.0))
    rig.voice.stop()
    qtbot.waitUntil(rig.recognizer.entered.is_set, timeout=WAIT)
    rig.voice.cancel()
    assert rig.voice.state == "ready"
    rig.recognizer.gate.set()
    qtbot.wait(150)
    assert rig.seen.of("final") == []
    # and the next recording is not confused with the dropped one
    rig.listen(speech(0.5))
    rig.voice.stop()
    assert rig.final() == "0.5秒"


def test_cancel_during_the_tail(make, qtbot):
    rig = make(tail_ms=80).ready()
    mic = rig.listen(speech(1.0))
    rig.voice.stop()
    rig.voice.cancel()
    assert rig.voice.state == "ready" and not mic.opened
    qtbot.wait(200)
    assert rig.seen.of("final") == [] and rig.recognizer.calls == []


def test_stop_when_not_listening_does_nothing(make):
    rig = make().ready()
    rig.voice.stop()
    assert rig.voice.state == "ready" and rig.seen.states == ["loading", "ready"]


def test_decode_failure_is_reported_and_voice_stays_usable(make, qtbot):
    rig = make().ready()
    rig.recognizer.fail = RuntimeError("onnxruntime")
    rig.listen(speech(1.0))
    with qtbot.waitSignal(rig.voice.error, timeout=WAIT) as failed:
        rig.voice.stop()
    assert failed.args == [controller.MSG_DECODE_FAILED]
    assert rig.voice.state == "ready" and rig.seen.of("final") == []
    rig.recognizer.fail = None
    rig.listen(speech(0.5))
    rig.voice.stop()
    assert rig.final() == "0.5秒"


def test_slot_that_calls_back_during_final(make, qtbot):
    rig = make().ready()
    rig.voice.final.connect(lambda _text: rig.voice.shutdown())
    rig.listen(speech(1.0))
    rig.voice.stop()
    qtbot.waitUntil(lambda: rig.seen.of("final") == ["1.0秒"], timeout=WAIT)
    assert rig.voice.state == "off" and rig.seen.states[-1] == "off"  # not pulled back to "ready"


# ======================================================================= partials
@pytest.fixture
def quick_partials(monkeypatch):
    monkeypatch.setattr(controller, "PARTIAL_SECONDS", 0.1)


def test_partials_while_listening(make, qtbot, quick_partials):
    rig = make().ready()
    mic = rig.listen(room(0.5))
    qtbot.wait(350)
    assert rig.recognizer.calls == []  # nobody has spoken yet: nothing to decode
    mic.feed(speech(1.0))
    qtbot.waitUntil(lambda: rig.seen.of("partial") == ["1.5秒"], timeout=WAIT)
    calls = len(rig.recognizer.calls)
    qtbot.wait(350)
    assert len(rig.recognizer.calls) > calls  # it keeps decoding ...
    assert rig.seen.of("partial") == ["1.5秒"]  # ... but the same text is not announced again
    mic.feed(speech(0.5))
    qtbot.waitUntil(lambda: rig.seen.of("partial") == ["1.5秒", "2.0秒"], timeout=WAIT)
    rig.voice.stop()
    assert rig.final() == "2.0秒"
    qtbot.wait(250)
    assert rig.seen.of("partial") == ["1.5秒", "2.0秒"]  # nothing after the end
    assert {thread for _n, _r, thread in rig.recognizer.calls} == {"hayate-voice"}


def test_a_tick_is_skipped_while_a_decode_is_running(make, qtbot, quick_partials):
    rig = make().ready()
    rig.recognizer.gate.clear()
    rig.listen(speech(1.0))
    qtbot.waitUntil(rig.recognizer.entered.is_set, timeout=WAIT)
    qtbot.wait(500)  # five partial intervals
    assert len(rig.recognizer.calls) == 1  # none queued up behind the running one
    rig.voice.stop()
    rig.recognizer.gate.set()
    assert rig.final() == "1.0秒"
    assert len(rig.recognizer.calls) == 2  # the final decode came right after it


def test_late_partial_is_not_shown_after_the_end(make, qtbot, quick_partials):
    rig = make().ready()
    rig.recognizer.gate.clear()
    rig.listen(speech(1.0))
    qtbot.waitUntil(rig.recognizer.entered.is_set, timeout=WAIT)
    rig.voice.stop()
    rig.recognizer.gate.set()
    assert rig.final() == "1.0秒"
    assert rig.seen.of("partial") == []


def test_no_partials_for_long_recordings(make, qtbot, quick_partials):
    rig = make().ready()
    rig.listen(speech(controller.PARTIAL_MAX_SECONDS + 1.0))
    qtbot.wait(400)
    assert rig.recognizer.calls == [] and rig.seen.of("partial") == []
    rig.voice.stop()
    assert rig.final() == "16.0秒"


def test_partials_stop_when_the_pc_cannot_keep_up(make, qtbot, quick_partials):
    rig = make().ready()
    slow = controller.PARTIAL_SECONDS + 0.1

    def reply(samples, rate):
        time.sleep(slow)
        return "おそい"

    rig.recognizer.reply = reply
    rig.listen(speech(1.0))
    qtbot.waitUntil(lambda: rig.seen.of("partial") == ["おそい"], timeout=WAIT)
    qtbot.wait(500)
    assert len(rig.recognizer.calls) == 1  # the final text must not queue behind interim ones


def test_failing_partial_is_only_skipped(make, qtbot, quick_partials):
    rig = make().ready()
    rig.recognizer.fail = RuntimeError("once")
    rig.listen(speech(1.0))
    qtbot.waitUntil(lambda: len(rig.recognizer.calls) >= 1, timeout=WAIT)
    rig.recognizer.fail = None
    qtbot.waitUntil(lambda: rig.seen.of("partial") == ["1.0秒"], timeout=WAIT)
    assert rig.seen.of("error") == [] and rig.voice.state == "listening"


# ====================================================================== auto stop
def test_click_to_talk_ends_after_a_pause(make, qtbot):
    rig = make().ready()
    mic = rig.listen(room(0.5), speech(1.0), auto_stop=True)
    qtbot.wait(250)
    assert rig.voice.state == "listening"  # still talking
    mic.feed(room(0.5))
    qtbot.wait(250)
    assert rig.voice.state == "listening"  # a short pause
    mic.feed(room(0.5))
    assert rig.final() == "2.5秒"
    assert rig.voice.state == "ready" and not mic.opened


def test_click_to_talk_gives_up_when_nothing_is_said(make):
    rig = make().ready()
    rig.listen(room(endpoint.NO_SPEECH_SECONDS + 0.1), auto_stop=True)
    assert rig.final() == ""
    assert rig.recognizer.calls == [] and rig.voice.state == "ready" and rig.seen.of("error") == []


def test_held_key_does_not_end_after_a_pause(make, qtbot):
    rig = make().ready()
    rig.listen(room(0.5), speech(1.0), room(3.0))  # auto_stop is off
    qtbot.wait(300)
    assert rig.voice.state == "listening"


def test_listening_never_lasts_longer_than_the_limit(make, monkeypatch):
    monkeypatch.setattr(endpoint, "MAX_SECONDS", 0.3)
    rig = make().ready()
    rig.listen(speech(0.4))  # a key-up that never arrives
    assert rig.final() == "0.4秒"
    assert rig.voice.state == "ready" and not rig.mics.last.opened


def test_a_recording_cut_at_the_limit_says_so(make, monkeypatch, qtbot):
    """The talk key is still held when the time is up: the words so far arrive, marked as cut, with the reason."""
    monkeypatch.setattr(endpoint, "MAX_SECONDS", 0.3)
    rig = make().ready()
    cut_at_final = []
    rig.voice.final.connect(lambda _text: cut_at_final.append(rig.voice.cut_short))
    rig.listen(speech(0.4))
    assert rig.final() == "0.4秒"
    qtbot.waitUntil(lambda: rig.seen.of("error") != [], timeout=WAIT)
    assert cut_at_final == [True]  # the panel can tell: not sent while the key is still down
    (message,) = rig.seen.of("error")
    assert message == controller.MSG_CUT.format(seconds="0.3") and "区切りました" in message
    kinds = [kind for kind, _value in rig.seen.events if kind in ("final", "error")]
    assert kinds == ["final", "error"]  # the reason comes after the words (and is not replaced by them)

    rig.listen(speech(0.2))  # the next recording starts afresh
    assert rig.voice.cut_short is False
    rig.voice.stop()
    assert rig.final() == ""
    assert rig.voice.cut_short is False and rig.seen.of("error") == [message]


def test_the_limit_text_names_the_real_limit():
    assert controller.MSG_CUT.format(seconds=f"{endpoint.MAX_SECONDS:g}").startswith("聞き取りは30秒まで")


class StalledRecorder(FakeRecorder):
    """A microphone that stops delivering sound (unplugged, gone to sleep) without an error."""

    seconds_since_block = 0.0


def test_a_microphone_that_stops_delivering_is_noticed(make, qtbot):
    rig = make().ready()
    mic = StalledRecorder("")
    mic.feed(speech(1.0))
    rig.voice._make_recorder = lambda device: mic
    cut_at_final = []
    rig.voice.final.connect(lambda _text: cut_at_final.append(rig.voice.cut_short))
    rig.voice.start(auto_stop=True)
    qtbot.wait(200)
    assert rig.voice.state == "listening"  # blocks are late now and then: no reason to stop yet
    mic.seconds_since_block = controller.STALL_SECONDS  # nothing has come for this long
    assert rig.final() == "1.0秒"  # what was said before is kept
    qtbot.waitUntil(lambda: rig.seen.of("error") != [], timeout=WAIT)
    assert rig.seen.of("error") == [controller.MSG_NO_AUDIO] and cut_at_final == [True]
    assert rig.voice.state == "ready" and not mic.opened


def test_a_microphone_that_never_delivers_is_noticed(make, qtbot):
    rig = make().ready()
    mic = StalledRecorder("")
    mic.seconds_since_block = controller.STALL_SECONDS  # opened, but not one block arrived
    rig.voice._make_recorder = lambda device: mic
    rig.voice.start(auto_stop=True)
    assert rig.final() == ""
    qtbot.waitUntil(lambda: rig.seen.of("error") != [], timeout=WAIT)
    assert rig.seen.of("error") == [controller.MSG_NO_AUDIO]  # not the muted-microphone advice
    assert controller.MSG_NO_AUDIO.startswith("マイクから音が届いていません。")
    assert rig.recognizer.calls == [] and rig.voice.state == "ready"


# ========================================================================= errors
def test_no_microphone(make):
    rig = make().ready()
    rig.mics.fail = recorder.RecorderError("no_device", recorder.MSG_NO_MICROPHONE)
    rig.voice.start()
    assert rig.seen.of("error") == [recorder.MSG_NO_MICROPHONE]
    assert rig.voice.state == "ready" and rig.seen.states == ["loading", "ready"]  # ready for the next try
    rig.mics.fail = None
    rig.listen(speech(0.5))  # the microphone was plugged in
    rig.voice.stop()
    assert rig.final() == "0.5秒"


def test_unexpected_microphone_failure_gets_a_plain_message(make):
    rig = make().ready()
    rig.mics.fail = ValueError("PaErrorCode -9999 with some internal detail")
    rig.voice.start(auto_stop=True)
    assert rig.seen.of("error") == [controller.MSG_MICROPHONE_FAILED] and rig.voice.state == "ready"


def test_recording_that_cannot_be_read(make, qtbot):
    rig = make().ready()
    mic = rig.listen(speech(1.0))
    mic.stop = lambda: (_ for _ in ()).throw(OSError("device unplugged"))
    with qtbot.waitSignal(rig.voice.error, timeout=WAIT) as failed:
        rig.voice.stop()
    assert failed.args == [controller.MSG_MICROPHONE_FAILED]
    assert rig.voice.state == "ready" and mic.closed == 1 and rig.seen.of("final") == []


@pytest.mark.parametrize("state", ["off", "needs_model", "downloading", "loading", "transcribing"])
def test_start_while_not_ready_says_why_and_stays(make, qtbot, state):
    rig = make(installed=state not in ("needs_model", "downloading"))
    if state == "needs_model":
        rig.voice.prepare()
    elif state == "downloading":
        rig.files.gate.clear()
        rig.voice.download_model()
    elif state == "loading":
        rig.load_failure = None
        gate = threading.Event()
        original = rig.voice._make_recognizer
        rig.voice._make_recognizer = lambda: (gate.wait(10), original())[1]
        rig.voice.prepare()
    elif state == "transcribing":
        rig.ready()
        rig.recognizer.gate.clear()
        rig.listen(speech(1.0))
        rig.voice.stop()
        qtbot.waitUntil(rig.recognizer.entered.is_set, timeout=WAIT)
    assert rig.voice.state == state
    made = len(rig.mics.made)
    before = len(rig.seen.events)
    rig.voice.start()
    assert rig.seen.events[before:] == [("error", controller.NOT_READY[state])]
    assert rig.voice.state == state and len(rig.mics.made) == made
    if state == "loading":
        gate.set()
        rig.wait_state("ready")


def test_start_while_listening_is_ignored(make):
    rig = make().ready()
    rig.listen()
    before = list(rig.seen.events)
    rig.voice.start(auto_stop=True)  # key repeat
    assert rig.seen.events == before and len(rig.mics.made) == 1


def test_start_after_an_error_tries_again(make, qtbot):
    rig = make()
    rig.load_failure = RuntimeError("no")
    rig.voice.prepare()
    rig.wait_state("error")
    rig.load_failure = None
    rig.voice.start()  # the microphone button after an error
    assert rig.voice.state == "loading"
    assert rig.seen.of("error")[-1] == controller.NOT_READY["loading"]
    rig.wait_state("ready")
    rig.listen(speech(0.5))


def test_start_after_a_failed_download_asks_for_the_model(make, qtbot):
    rig = make(installed=False)
    rig.files.fail = models.ModelError("http", models.MSG_HTTP.format(code=503))
    rig.voice.download_model()
    rig.wait_state("error")
    rig.voice.start()
    assert rig.voice.state == "needs_model"
    assert rig.seen.of("error")[-1] == controller.NOT_READY["needs_model"]


def test_every_message_is_a_japanese_sentence():
    texts = [getattr(controller, name) for name in dir(controller) if name.startswith("MSG_")]
    texts += list(controller.NOT_READY.values())
    texts += [getattr(recorder, name) for name in dir(recorder) if name.startswith("MSG_")]
    assert len(texts) >= 15
    for text in texts:
        assert text.endswith("。") and any("぀" <= ch <= "ヿ" for ch in text), text
    assert set(controller.NOT_READY) == {"off", "needs_model", "downloading", "loading", "transcribing", "error"}


# ======================================================================= shutdown
def test_shutdown_while_listening(make, qtbot):
    rig = make().ready()
    mic = rig.listen(speech(1.0))
    rig.voice.shutdown()
    assert rig.voice.state == "off" and not mic.opened and rig.seen.states[-1] == "off"
    rig.voice.shutdown()  # twice is fine
    qtbot.wait(150)
    assert rig.seen.of("final") == [] and rig.recognizer.calls == []
    assert not any(t.name == "hayate-voice" and t.is_alive() for t in threading.enumerate())


def test_nothing_works_after_shutdown(make, qtbot):
    rig = make().ready()
    rig.voice.shutdown()
    before = list(rig.seen.events)
    rig.voice.prepare()
    rig.voice.download_model()
    rig.voice.cancel_download()
    rig.voice.start()
    rig.voice.stop()
    rig.voice.cancel()
    qtbot.wait(50)
    assert rig.seen.events == before and rig.voice.state == "off" and rig.mics.made == []
    assert rig.voice.devices()[0] == ("", "既定のマイク")


def test_shutdown_while_transcribing_is_bounded_and_drops_the_result(make, qtbot):
    rig = make().ready()
    rig.voice.SHUTDOWN_SECONDS = 0.2
    rig.recognizer.gate.clear()  # a decode that hangs
    rig.listen(speech(1.0))
    rig.voice.stop()
    qtbot.waitUntil(rig.recognizer.entered.is_set, timeout=WAIT)
    started = time.monotonic()
    rig.voice.shutdown()
    assert time.monotonic() - started < 1.5
    assert rig.voice.state == "off"
    rig.recognizer.gate.set()
    qtbot.wait(150)
    assert rig.seen.of("final") == []


def test_shutdown_while_loading(make, qtbot):
    rig = make()
    rig.voice.prepare()
    rig.voice.shutdown()
    qtbot.wait(100)
    assert rig.voice.state == "off" and rig.seen.states[-1] == "off"


def test_shutdown_while_downloading_cancels_it(make, qtbot):
    rig = make(installed=False)
    rig.files.gate.clear()
    rig.voice.download_model()
    qtbot.waitUntil(lambda: rig.files.running == 1, timeout=WAIT)
    rig.voice.shutdown()
    assert rig.voice.state == "off"
    assert rig.files.runs == ["cancelled"] and rig.files.running == 0  # its thread was waited for


def test_worker_thread_exists_only_when_needed(make):
    rig = make(installed=False)
    rig.voice.prepare()
    assert not any(t.name.startswith("hayate-voice") for t in threading.enumerate())


# ============================================================ devices / creation
def test_devices_lists_the_default_first(make, monkeypatch):
    rig = make()
    monkeypatch.setattr(recorder, "list_devices", lambda: [("マイク (USB Audio)", "マイク (USB Audio)")])
    assert rig.voice.devices() == [("", "既定のマイク"), ("マイク (USB Audio)", "マイク (USB Audio)")]

    def broken():
        raise RuntimeError("PortAudio not initialized")

    monkeypatch.setattr(recorder, "list_devices", broken)
    assert rig.voice.devices() == [("", "既定のマイク")]


def test_create_voice(qtbot, tmp_path, monkeypatch):
    from hayate.voice import VoiceUnavailable

    store = SettingsStore(tmp_path / "settings.json")
    try:
        voice = create_voice(store)
    except VoiceUnavailable as e:  # a machine without a sound system (a Linux runner without PulseAudio)
        pytest.skip(f"the voice packages do not load here: {e.package} ({e.reason})")
    assert isinstance(voice, VoiceInput) and voice.state == "off"
    voice.shutdown()

    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)  # as if it were not installed
    assert create_voice(store) is None  # installed without voice: nothing to tell
    monkeypatch.undo()

    store.update(voice_enabled=False)
    assert create_voice(store) is None


class PortAudioError(Exception):
    """As sounddevice raises it at import when the sound system does not start (no PulseAudio, say)."""


@pytest.mark.parametrize("package, error", [
    ("sounddevice", OSError("PortAudio library not found")),
    ("sounddevice", PortAudioError("Error initializing PortAudio: 'PulseAudio_Initialize: Can't connect to server'")),
    ("sherpa_onnx", ImportError("DLL load failed while importing _sherpa_onnx: 指定されたモジュールが見つかりません。")),
])
def test_an_installed_package_that_does_not_load_is_not_taken_for_a_missing_one(qtbot, tmp_path, monkeypatch, package, error):
    """SVRV-M1: installed, but it does not load on this PC (a missing DLL): the app has to say so."""
    from hayate.voice import VoiceUnavailable

    store = SettingsStore(tmp_path / "settings.json")
    real_import = __import__

    def failing(name, *args, **kwargs):
        if name == package:
            raise error
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", failing)
    with pytest.raises(VoiceUnavailable) as caught:
        create_voice(store)
    monkeypatch.undo()
    assert isinstance(caught.value, ImportError)  # callers that only know ImportError still get "no voice input"
    assert (caught.value.package, caught.value.reason) == (package, type(error).__name__)
    assert "指定された" not in str(caught.value)  # the type only: an error's text can hold the user's paths


def test_importing_the_controller_does_not_load_the_voice_packages():
    code = (
        "import sys; import hayate.voice.controller, hayate.voice.models; "
        "print(sorted({'numpy', 'sounddevice', 'sherpa_onnx'} & set(sys.modules)))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=Path(__file__).parents[1])
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"


# ======================================================================= recorder
class FakePortAudioError(Exception):
    def __str__(self) -> str:  # like sounddevice: the host's text may not even be printable
        return "Error opening InputStream"


class FakeStream:
    def __init__(self, sd: "FakeSoundDevice", **options):
        self.sd, self.options = sd, options
        self.state = "new"
        sd.attempts.append(options)
        failure = sd.refuse(options)
        if failure is not None:
            raise failure

    def start(self) -> None:
        self.state = "running"
        self.sd.streams.append(self)

    def abort(self) -> None:
        self.state = "aborted"

    def close(self) -> None:
        self.state = "closed"

    def deliver(self, block: np.ndarray) -> None:
        """What PortAudio's thread does with a block of sound."""
        self.options["callback"](block.reshape(-1, 1), len(block), None, None)


class FakeSoundDevice:
    """The part of ``sounddevice`` the recorder uses; two host APIs like a Windows PC."""

    PortAudioError = FakePortAudioError

    def __init__(self) -> None:
        self.hostapis = [
            {"name": "MME", "devices": [0, 1, 2, 3, 4], "default_input_device": 0},
            {"name": "Windows WASAPI", "devices": [5, 6], "default_input_device": 5},
        ]
        self.devices = [
            {"name": "Microsoft サウンド マッパー - Input", "hostapi": 0, "max_input_channels": 2, "default_samplerate": 44100.0},
            {"name": "マイク配列 (Realtek(R) Audio)", "hostapi": 0, "max_input_channels": 2, "default_samplerate": 44100.0},
            {"name": "スピーカー (Realtek(R) Audio)", "hostapi": 0, "max_input_channels": 0, "default_samplerate": 44100.0},
            {"name": "ヘッドセット (USB Audio)", "hostapi": 0, "max_input_channels": 1, "default_samplerate": 48000.0},
            {"name": "ヘッドセット (USB Audio)", "hostapi": 0, "max_input_channels": 1, "default_samplerate": 48000.0},
            {"name": "マイク配列 (Realtek(R) Audio)", "hostapi": 1, "max_input_channels": 2, "default_samplerate": 48000.0},
            {"name": "ライン (Other)", "hostapi": 1, "max_input_channels": 2, "default_samplerate": 48000.0},
        ]
        self.default = SimpleNamespace(device=[0, 2], hostapi=0)
        self.attempts: list[dict] = []
        self.streams: list[FakeStream] = []
        self.refuse = lambda options: None
        self.rescans = 0
        self.on_rescan = lambda: None
        self._lib = SimpleNamespace(Pa_GetLastHostErrorInfo=lambda: SimpleNamespace(errorCode=0))

    def query_hostapis(self, index: int) -> dict:
        return self.hostapis[index]

    def query_devices(self, index: int) -> dict:
        return self.devices[index]

    def InputStream(self, **options) -> FakeStream:  # noqa: N802 (sounddevice's name)
        return FakeStream(self, **options)

    def WasapiSettings(self, **options) -> tuple:  # noqa: N802
        return ("wasapi", options)

    def _terminate(self) -> None:
        pass

    def _initialize(self) -> None:
        self.rescans += 1
        self.on_rescan()


@pytest.fixture
def sd(monkeypatch):
    fake = FakeSoundDevice()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    monkeypatch.setattr(recorder, "_scanned_at", 0.0)
    monkeypatch.setattr(recorder, "_open_streams", 0)
    return fake


def host_error(code: int, pa_code: int = -9999) -> FakePortAudioError:
    return FakePortAudioError("Error opening InputStream: Unanticipated host error", pa_code, (0, code, "ローカライズされた文"))


def test_list_devices_shows_the_inputs_of_the_default_host_api_once(sd):
    assert recorder.list_devices() == [
        ("マイク配列 (Realtek(R) Audio)", "マイク配列 (Realtek(R) Audio)"),
        ("ヘッドセット (USB Audio)", "ヘッドセット (USB Audio)"),
    ]
    assert sd.rescans == 1  # it looked afresh ...
    recorder.list_devices()
    assert sd.rescans == 1  # ... but not twice within moments


def test_list_devices_never_raises(sd, monkeypatch):
    sd.default.hostapi = -1  # no sound system at all
    assert recorder.list_devices() == []
    sd.default.hostapi = 0
    sd.query_devices = lambda index: (_ for _ in ()).throw(FakePortAudioError("Error querying device"))
    assert recorder.list_devices() == []
    monkeypatch.setitem(sys.modules, "sounddevice", None)  # not installed
    assert recorder.list_devices() == []


def test_recorder_collects_what_the_microphone_delivers(sd):
    mic = recorder.Recorder()
    mic.start()
    stream = sd.streams[-1]
    options = stream.options
    assert (options["samplerate"], options["blocksize"], options["channels"], options["dtype"]) == (16000, 1600, 1, "float32")
    assert options["device"] == 0 and options["extra_settings"] is None  # the system default
    assert mic.snapshot()[0].size == 0 and mic.level == 0.0

    loud = speech(0.1, rms=0.2)
    stream.deliver(loud)
    stream.deliver(room(0.1))
    samples, rate = mic.snapshot()
    assert rate == 16000 and samples.dtype == np.float32
    assert np.array_equal(samples[:1600], loud) and len(samples) == 3200
    samples[:] = 9.0  # a copy: the recording itself is untouched
    assert mic.snapshot()[0][0] == loud[0]

    final, rate = mic.stop()
    assert len(final) == 3200 and rate == 16000
    assert stream.state == "closed" and recorder._open_streams == 0
    mic.close()  # twice is fine
    assert len(mic.snapshot()[0]) == 3200  # still there after closing


def test_level_rises_at_once_and_falls_slowly(sd):
    mic = recorder.Recorder()
    mic.start()
    stream = sd.streams[-1]
    stream.deliver(speech(0.1, rms=0.2))
    top = mic.level
    assert 0.8 < top <= 1.0
    stream.deliver(np.zeros(1600, dtype=np.float32))
    assert mic.level == pytest.approx(top * 0.6)
    for _ in range(20):
        stream.deliver(np.zeros(1600, dtype=np.float32))
    assert mic.level < 0.001
    stream.deliver(speech(0.1, rms=0.003))  # room noise barely shows
    assert mic.level < 0.15
    mic.close()


def test_a_microphone_that_goes_quiet_lets_the_level_fall_and_shows_the_wait(sd, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(recorder, "_clock", lambda: clock[0])
    mic = recorder.Recorder()
    mic.start()
    assert mic.seconds_since_block == 0.0
    clock[0] += 0.5
    assert mic.seconds_since_block == pytest.approx(0.5)  # opened, nothing delivered yet
    stream = sd.streams[-1]
    stream.deliver(speech(0.1, rms=0.2))
    top = mic.level
    assert top > 0.8 and mic.seconds_since_block == 0.0
    clock[0] += recorder.BLOCK_SECONDS  # the next block is due just now: the level holds
    assert mic.level == pytest.approx(top)
    clock[0] += 10 * recorder.BLOCK_SECONDS  # ten blocks that never came: the meter falls as for silence
    assert mic.level == pytest.approx(top * 0.6**10)
    assert mic.seconds_since_block == pytest.approx(11 * recorder.BLOCK_SECONDS)
    stream.deliver(room(0.1))  # it is back
    assert mic.seconds_since_block == 0.0
    mic.close()


def test_chosen_microphone_is_opened_by_name(sd):
    mic = recorder.Recorder("ヘッドセット (USB Audio)")
    mic.start()
    assert sd.attempts[-1]["device"] == 3  # the first of the two with that name
    mic.close()


def test_missing_chosen_microphone_falls_back_to_the_default(sd):
    mic = recorder.Recorder("もう無いマイク")
    mic.start()
    assert sd.attempts[-1]["device"] == 0 and sd.rescans == 1  # looked again before giving up on it
    mic.close()


def test_microphone_plugged_in_after_the_start_is_found(sd):
    def plugged() -> None:
        sd.devices.append({"name": "新しいマイク", "hostapi": 0, "max_input_channels": 1, "default_samplerate": 48000.0})
        sd.hostapis[0]["devices"].append(7)

    sd.on_rescan = plugged
    mic = recorder.Recorder("新しいマイク")
    mic.start()
    assert sd.attempts[-1]["device"] == 7
    mic.close()


def test_refused_sample_rate_falls_back_to_the_rate_of_the_device(sd):
    sd.refuse = lambda options: FakePortAudioError("Invalid sample rate", -9997) if options["samplerate"] == 16000 else None
    mic = recorder.Recorder()
    mic.start()
    assert [a["samplerate"] for a in sd.attempts] == [16000, 44100]
    assert sd.attempts[-1]["blocksize"] == 4410 and mic.sample_rate == 44100
    sd.streams[-1].deliver(np.ones(4410, dtype=np.float32) * 0.1)
    assert mic.stop()[1] == 44100


def test_wasapi_is_asked_to_convert_before_the_rate_is_given_up(sd, monkeypatch):
    monkeypatch.setattr(recorder.sys, "platform", "win32")
    sd.default = SimpleNamespace(device=[5, 2], hostapi=1)
    sd.refuse = lambda options: FakePortAudioError("Invalid sample rate", -9997) if options["extra_settings"] is None else None
    mic = recorder.Recorder()
    mic.start()
    assert [(a["samplerate"], a["extra_settings"]) for a in sd.attempts] == [
        (16000, None), (16000, ("wasapi", {"auto_convert": True})),
    ]
    assert mic.sample_rate == 16000
    mic.close()

    sd.attempts.clear()
    sd.refuse = lambda options: FakePortAudioError("Invalid sample rate", -9997) if options["samplerate"] == 16000 else None
    mic = recorder.Recorder()
    mic.start()
    assert [(a["samplerate"], a["extra_settings"] is None) for a in sd.attempts] == [(16000, True), (16000, False), (48000, True)]
    mic.close()


def test_wasapi_settings_are_not_used_elsewhere(sd, monkeypatch):
    sd.refuse = lambda options: FakePortAudioError("Invalid sample rate", -9997) if options["samplerate"] == 16000 else None
    monkeypatch.setattr(recorder.sys, "platform", "win32")
    recorder.Recorder().start()  # MME on Windows
    assert all(a["extra_settings"] is None for a in sd.attempts)
    monkeypatch.setattr(recorder.sys, "platform", "linux")
    sd.attempts.clear()
    sd.default = SimpleNamespace(device=[5, 2], hostapi=1)
    recorder.Recorder().start()  # the name alone is not enough
    assert all(a["extra_settings"] is None for a in sd.attempts)


@pytest.mark.parametrize(
    ("failure", "kind", "message"),
    [
        (host_error(1), "denied", recorder.MSG_DENIED),  # MME, microphone access switched off
        (host_error(-2147024891), "denied", recorder.MSG_DENIED),  # WASAPI E_ACCESSDENIED
        (host_error(4), "busy", recorder.MSG_BUSY),  # MMSYSERR_ALLOCATED
        (host_error(-2004287478), "busy", recorder.MSG_BUSY),  # AUDCLNT_E_DEVICE_IN_USE
        (FakePortAudioError("Device unavailable", -9985), "busy", recorder.MSG_BUSY),
        (host_error(2), "no_device", recorder.MSG_NO_MICROPHONE),  # MMSYSERR_BADDEVICEID
        (FakePortAudioError("Invalid device", -9996), "no_device", recorder.MSG_NO_MICROPHONE),
        (host_error(77), "failed", recorder.MSG_FAILED),
        (FakePortAudioError("Internal PortAudio error", -9986), "failed", recorder.MSG_FAILED),
        (RuntimeError("anything else"), "failed", recorder.MSG_FAILED),
    ],
)
def test_microphone_failures_are_explained(sd, failure, kind, message):
    sd.refuse = lambda options: failure
    mic = recorder.Recorder()
    with pytest.raises(recorder.RecorderError) as error:
        mic.start()
    assert (error.value.kind, str(error.value)) == (kind, message)
    assert recorder._open_streams == 0 and sd.streams == []
    # A device that may be missing from a stale list is looked for again before giving up;
    # a fresh list does not help when access is denied or the device is in use.
    assert sd.rescans == (0 if kind in ("denied", "busy") else 1)
    assert "プライバシーとセキュリティ" in recorder.MSG_DENIED and "プライバシーとセキュリティ" in recorder.MSG_FAILED
    assert "プライバシー → マイク" in recorder.MSG_DENIED and "プライバシー → マイク" in recorder.MSG_FAILED  # Windows 10


def test_host_message_that_cannot_be_decoded_is_still_classified(sd):
    """On Japanese Windows sounddevice trips over the localised host text; the code is asked for directly."""
    sd._lib.Pa_GetLastHostErrorInfo = lambda: SimpleNamespace(errorCode=4)
    sd.refuse = lambda options: UnicodeDecodeError("utf-8", b"\x8ew\x92\xe8", 0, 1, "invalid start byte")
    with pytest.raises(recorder.RecorderError) as error:
        recorder.Recorder().start()
    assert error.value.kind == "busy"


def test_the_real_obstacle_wins_over_a_refused_sample_rate(sd):
    def refuse(options):
        return FakePortAudioError("Invalid sample rate", -9997) if options["samplerate"] == 16000 else host_error(4)

    sd.refuse = refuse
    with pytest.raises(recorder.RecorderError) as error:
        recorder.Recorder().start()
    assert error.value.kind == "busy"


def test_no_microphone_at_all(sd):
    sd.default = SimpleNamespace(device=[-1, 2], hostapi=0)
    with pytest.raises(recorder.RecorderError) as error:
        recorder.Recorder().start()
    assert (error.value.kind, str(error.value)) == ("no_device", recorder.MSG_NO_MICROPHONE)
    assert sd.attempts == []


def test_stale_device_list_is_refreshed_once_when_opening_fails(sd):
    sd.refuse = lambda options: FakePortAudioError("Invalid device", -9996) if sd.rescans == 0 else None
    mic = recorder.Recorder()
    mic.start()  # worked at the second look
    assert sd.rescans == 1 and len(sd.attempts) >= 2
    mic.close()


def test_an_unplugged_chosen_microphone_does_not_restart_portaudio_at_every_press(sd, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(recorder.time, "monotonic", lambda: clock[0])
    for _ in range(10):  # ten presses of the talk key within ten seconds
        mic = recorder.Recorder("もう無いマイク")
        mic.start()
        assert sd.attempts[-1]["device"] == 0  # the default one, each time
        mic.close()
        clock[0] += 0.9
    assert sd.rescans == 1
    clock[0] = 1000.0 + recorder._RETRY_RESCAN_SECONDS  # ten seconds after the last look
    recorder.Recorder("もう無いマイク").start()
    assert sd.rescans == 2


def test_failing_starts_restart_portaudio_at_most_every_ten_seconds(sd, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(recorder.time, "monotonic", lambda: clock[0])
    sd.refuse = lambda options: FakePortAudioError("Invalid device", -9996)
    for _ in range(10):
        with pytest.raises(recorder.RecorderError):
            recorder.Recorder().start()
        clock[0] += 0.5
    assert sd.rescans == 1
    sd.refuse = lambda options: host_error(1)  # access denied: no rescan at all
    clock[0] += 60
    for _ in range(10):
        with pytest.raises(recorder.RecorderError) as error:
            recorder.Recorder().start()
        assert error.value.kind == "denied"
    assert sd.rescans == 1


def test_devices_are_not_rescanned_while_a_microphone_is_open(sd):
    mic = recorder.Recorder()
    mic.start()
    assert recorder._open_streams == 1
    recorder.list_devices()
    other = recorder.Recorder("もう無いマイク")
    other.start()
    assert sd.rescans == 0  # restarting PortAudio would cut the running recording
    other.close()
    mic.close()
    monotonic = time.monotonic()
    recorder._scanned_at = monotonic - 10
    recorder.list_devices()
    assert sd.rescans == 1


def test_only_the_main_thread_restarts_the_sound_system(sd):
    listed: list[list] = []
    worker = threading.Thread(target=lambda: listed.append(recorder.list_devices()))  # e.g. the self-test
    worker.start()
    worker.join(5)
    assert len(listed[0]) == 2 and sd.rescans == 0
    recorder.list_devices()
    assert sd.rescans == 1


def test_stream_that_does_not_start_is_closed(sd):
    failing: list[FakeStream] = []

    def start(self) -> None:
        failing.append(self)
        raise host_error(4)

    FakeStream.start, original = start, FakeStream.start
    try:
        with pytest.raises(recorder.RecorderError):
            recorder.Recorder().start()
    finally:
        FakeStream.start = original
    assert failing and all(stream.state == "closed" for stream in failing)


def test_without_sounddevice_the_recorder_explains_itself(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    with pytest.raises(recorder.RecorderError) as error:
        recorder.Recorder().start()
    assert str(error.value) == recorder.MSG_UNAVAILABLE


def test_real_portaudio_lists_without_raising():
    """Whatever this machine has (usually no sound device at all, maybe no sound system): a list, never an exception."""
    if importlib.util.find_spec("sounddevice") is None:  # not imported here: the import itself may fail
        pytest.skip("sounddevice is not installed")
    devices = recorder.list_devices()
    assert isinstance(devices, list) and all(isinstance(d, tuple) and len(d) == 2 for d in devices)


# ========================================================================= engine
class FakeSherpaStream:
    def __init__(self) -> None:
        self.rate = 0
        self.audio = np.zeros(0, dtype=np.float32)
        self.result = SimpleNamespace(text="")

    def accept_waveform(self, rate: int, audio: np.ndarray) -> None:
        self.rate, self.audio = rate, audio


class FakeSherpa:
    """Stands in for the ``sherpa_onnx`` module."""

    def __init__(self) -> None:
        self.options: dict = {}
        self.streams: list[FakeSherpaStream] = []
        self.text = "  こんにちは　 世界 \n"
        self.OfflineRecognizer = SimpleNamespace(from_transducer=self._create)

    def _create(self, **options):
        self.options = options
        return self

    def create_stream(self) -> FakeSherpaStream:
        self.streams.append(FakeSherpaStream())
        return self.streams[-1]

    def decode_stream(self, stream: FakeSherpaStream) -> None:
        stream.result.text = self.text


TOKENS = "<blk>\t0\nあ\t1\nい\t2\n".encode()


@pytest.fixture
def model_folder(tmp_path, monkeypatch):
    for f in models.FILES:
        (tmp_path / f.name).write_bytes(b"x")
    (tmp_path / models.TOKENS.name).write_bytes(TOKENS)
    monkeypatch.setattr(models, "TOKENS", models.ModelFile(models.TOKENS.name, len(TOKENS), hashlib.sha256(TOKENS).hexdigest()))
    return tmp_path


def test_recognizer_setup(monkeypatch, model_folder):
    sherpa = FakeSherpa()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    monkeypatch.setattr(engine.os, "cpu_count", lambda: 8)
    engine.Recognizer(model_folder)
    options = sherpa.options
    assert options["encoder"] == str(model_folder / "encoder-epoch-99-avg-1.int8.onnx")
    assert options["decoder"] == str(model_folder / "decoder-epoch-99-avg-1.int8.onnx")
    assert options["joiner"] == str(model_folder / "joiner-epoch-99-avg-1.int8.onnx")
    assert options["tokens"] == str(model_folder / "tokens.txt")
    assert (options["num_threads"], options["decoding_method"], options["provider"]) == (4, "greedy_search", "cpu")
    assert (options["sample_rate"], options["feature_dim"]) == (16000, 80)
    assert len(sherpa.streams) == 1  # one warm-up decode


@pytest.mark.parametrize(("cores", "threads"), [(None, 1), (1, 1), (2, 1), (4, 2), (6, 3), (8, 4), (32, 4)])
def test_thread_count(monkeypatch, cores, threads):
    monkeypatch.setattr(engine.os, "cpu_count", lambda: cores)
    assert engine.default_threads() == threads


def test_transcribe_pads_and_cuts(monkeypatch, model_folder):
    sherpa = FakeSherpa()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    recognizer = engine.Recognizer(model_folder)

    clip = speech(2.0)
    assert recognizer.transcribe(clip, SR) == "こんにちは 世界"
    heard = sherpa.streams[-1]
    pad = int(0.9 * SR)
    assert heard.rate == SR and heard.audio.dtype == np.float32 and len(heard.audio) == len(clip) + 2 * pad
    assert not heard.audio[:pad].any() and not heard.audio[-pad:].any()
    assert np.array_equal(heard.audio[pad:-pad], clip)

    long = np.arange(40 * 8000, dtype=np.float32) / 1e6  # 40 s at another rate
    recognizer.transcribe(long, 8000)
    heard = sherpa.streams[-1]
    pad = int(0.9 * 8000)
    assert heard.rate == 8000 and len(heard.audio) == 30 * 8000 + 2 * pad
    assert np.array_equal(heard.audio[pad:-pad], long[-30 * 8000 :])  # the last 30 s

    before = len(sherpa.streams)
    assert recognizer.transcribe(np.zeros(0, dtype=np.float32), SR) == ""
    assert len(sherpa.streams) == before  # nothing to decode
    recognizer.transcribe([0.1] * 8000, SR)  # anything array-like, any float width
    assert sherpa.streams[-1].audio.dtype == np.float32


def test_recognizer_refuses_an_incomplete_model(monkeypatch, model_folder):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", FakeSherpa())
    (model_folder / "tokens.txt").unlink()  # sherpa-onnx itself would not complain
    with pytest.raises(FileNotFoundError, match="tokens.txt"):
        engine.Recognizer(model_folder)


def test_recognizer_refuses_a_damaged_token_table_before_sherpa_sees_it(monkeypatch, model_folder):
    """On a malformed token line sherpa-onnx calls _Exit(-1): the app would die at every start."""
    sherpa = FakeSherpa()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", sherpa)
    damaged = bytearray(TOKENS)
    damaged[len(damaged) // 3] ^= 0xFF  # same size, one byte flipped
    (model_folder / "tokens.txt").write_bytes(bytes(damaged))
    with pytest.raises(ValueError):
        engine.Recognizer(model_folder)
    assert sherpa.options == {}  # never handed to sherpa-onnx


def test_clean():
    assert engine.clean("  メモ帳を  開いて\n") == "メモ帳を 開いて"
    assert engine.clean("　こんにちは　") == "こんにちは"
    assert engine.clean("") == "" and engine.clean(" \t ") == ""
    assert engine.clean("H二Aは打ち上げ") == "H二Aは打ち上げ"  # the words stay as recognised


# ================================================================= the real model
REAL_MODEL = os.environ.get("HAYATE_VOICE_TEST_MODEL")
needs_model = pytest.mark.skipif(not REAL_MODEL, reason="set HAYATE_VOICE_TEST_MODEL to the extracted model directory")

_KANJI_DIGITS = "〇一二三四五六七八九"


def _kanji_number(digits: str) -> str:
    """Digits as the model writes them: 18 -> 十八, 100 -> 百, 2 -> 二 (up to 9999)."""
    value = int(digits)
    if value == 0:
        return _KANJI_DIGITS[0]
    out = ""
    for unit, name in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        count, value = divmod(value, unit)
        if count:
            out += ("" if count == 1 and name else _KANJI_DIGITS[count]) + name
    return out


def _normalise(text: str) -> str:
    """Compare what was said, not how it is written: no punctuation, half-width, digits as kanji."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(ch for ch in text if not unicodedata.category(ch).startswith(("P", "Z")))
    out, digits = "", ""
    for ch in text + " ":
        if ch.isdigit():
            digits += ch
            continue
        if digits:
            out, digits = out + _kanji_number(digits), ""
        out += ch
    return out.strip().upper()


def _read_wav(path: Path):
    with wave.open(str(path)) as source:
        assert source.getsampwidth() == 2
        data = np.frombuffer(source.readframes(source.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        if source.getnchannels() > 1:
            data = data.reshape(-1, source.getnchannels()).mean(axis=1)
        return data, source.getframerate()


def test_kanji_numbers():
    assert [_kanji_number(n) for n in ("2", "10", "18", "100", "110", "2024", "1")] == ["二", "十", "十八", "百", "百十", "二千二十四", "一"]
    assert _normalise("Ｈ２Ａは、１回の打ち上げ費用がおよそ１００億円と、") == "H二Aは一回の打ち上げ費用がおよそ百億円と"


@needs_model
def test_real_model_transcribes_the_bundled_clips(capsys):
    folder = Path(REAL_MODEL)
    started = time.perf_counter()
    recognizer = engine.Recognizer(folder)
    load = time.perf_counter() - started
    expected = dict(line.split(" ", 1) for line in (folder / "test_wavs" / "transcript.txt").read_text(encoding="utf-8").splitlines() if line.strip())
    assert len(expected) == 5
    report = [f"model loaded in {load:.2f} s with {engine.default_threads()} threads"]
    for name, text in sorted(expected.items()):
        samples, rate = _read_wav(folder / "test_wavs" / name)
        started = time.perf_counter()
        heard = recognizer.transcribe(samples, rate)
        seconds = time.perf_counter() - started
        report.append(f"{name}: {len(samples) / rate:5.2f} s of speech decoded in {seconds:.3f} s")
        assert _normalise(heard) == _normalise(text), name
        assert seconds < 2.0, name
    with capsys.disabled():
        print("\n" + "\n".join(report))


@needs_model
def test_real_model_end_to_end_through_the_controller(qtbot, tmp_path):
    """Hold to talk with a real decode: a 'microphone' that already holds one of the clips."""
    folder = Path(REAL_MODEL)
    samples, rate = _read_wav(folder / "test_wavs" / "3.wav")

    class ClipMicrophone(FakeRecorder):
        def snapshot(self):
            return samples.copy(), rate

    files = SimpleNamespace(is_installed=lambda: True)
    voice = VoiceInput(
        SettingsStore(tmp_path / "settings.json"),
        recorder_factory=ClipMicrophone,
        recognizer_factory=lambda: engine.Recognizer(folder),
        model_files=files,
    )
    try:
        voice.prepare()
        qtbot.waitUntil(lambda: voice.state == "ready", timeout=30000)
        voice.start()
        with qtbot.waitSignal(voice.partial, timeout=10000) as interim:
            pass
        assert interim.args[0]
        with qtbot.waitSignal(voice.final, timeout=10000) as heard:
            voice.stop()
        assert heard.args == ["ヤンバルクイナとの出会いは十八歳の時だった"]
        assert voice.state == "ready"
    finally:
        voice.shutdown()
