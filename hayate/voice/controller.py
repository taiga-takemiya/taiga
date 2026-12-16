"""Voice input for the panel: hold a key or click the microphone, speak, get the text.

``VoiceInput`` is the only thing the rest of the app sees. Everything runs on this PC:
the microphone is open only while listening, the sound never leaves the process and
nothing but lengths and timings is logged.

Threads: the public methods and every signal belong to the GUI thread. Loading the
model and decoding run on one worker thread, a model download on a thread of its own;
both hand their results back through a queued signal, so the state machine itself is
single-threaded. Results that arrive for a recording that is no longer current are
dropped (``_take``). A slot connected to one of the signals may call straight back into
this object, so every method finishes its own bookkeeping before it emits.

Importing this module needs neither numpy nor sounddevice nor sherpa-onnx: they are
imported when voice input is created (``create_voice``) and used.
"""

from __future__ import annotations

import importlib.util
import logging
import queue
import threading
import time
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from ..config import SettingsStore
from . import VoiceUnavailable, models

log = logging.getLogger("hayate.voice")

PACKAGES = ("numpy", "sherpa_onnx", "sounddevice")  # in this order: sounddevice starts PortAudio when imported

TICK_MS = 66  # level display and the checks while listening, about 15 times a second
PARTIAL_SECONDS = 0.4  # interim text is refreshed about this often ...
PARTIAL_MAX_SECONDS = 15.0  # ... but not for long recordings: every refresh decodes all of it
SILENT_SECONDS = 0.5  # a recording this long without one non-zero sample means a dead microphone
#: No sound at all from the microphone for this long (a block is due every 0.1 s): it was
#: unplugged or went to sleep without an error. Some Bluetooth headsets take a second to start.
STALL_SECONDS = 3.0

# ---- text for the user ----------------------------------------------------------
DEFAULT_MICROPHONE = "既定のマイク"
MSG_LOAD_FAILED = "音声モデルを読み込めませんでした。設定の「音声」で音声モデルを削除して、もう一度ダウンロードしてください。"
MSG_DOWNLOAD_FAILED = "音声モデルをダウンロードできませんでした。もう一度お試しください。"
MSG_MICROPHONE_FAILED = "マイクを開けませんでした。マイクの接続を確認して、もう一度お試しください。"
MSG_DECODE_FAILED = "音声を文字に変換できませんでした。もう一度お試しください。"
MSG_SILENT = (
    "マイクから音が届いていません。ミュートと、Windows の設定のマイクの許可"
    "（11 は「プライバシーとセキュリティ → マイク」、10 は「プライバシー → マイク」）を確認してください。"
)
MSG_NO_AUDIO = "マイクから音が届いていません。マイクの接続を確認して、もう一度お試しください。"
MSG_CUT = "聞き取りは{seconds}秒までのため、そこで区切りました。続きがあれば、もう一度話してください。"
NOT_READY = {
    "off": "音声入力の準備ができていません。",
    "needs_model": "音声モデルがまだダウンロードされていません。",
    "downloading": "音声モデルをダウンロード中です。終わるまでお待ちください。",
    "loading": "音声モデルを読み込み中です。少し待ってから、もう一度お試しください。",
    "transcribing": "前の音声を文字にしています。少し待ってから、もう一度お試しください。",
    "error": "音声入力を使えません。設定の「音声」を確認してください。",
}


class _Worker:
    """One background thread that runs queued jobs in order (the model is used by one job at a time)."""

    def __init__(self) -> None:
        self._jobs: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    def submit(self, job: Callable[[], None]) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="hayate-voice", daemon=True)
            self._thread.start()
        self._jobs.put(job)

    def stop(self, timeout: float) -> None:
        """Finish the job in hand, drop the rest; wait at most ``timeout`` seconds."""
        thread, self._thread = self._thread, None
        if thread is not None:
            self._stopping.set()
            self._jobs.put(None)
            thread.join(timeout)

    def _run(self) -> None:
        while (job := self._jobs.get()) is not None and not self._stopping.is_set():
            try:
                job()
            except Exception:
                log.exception("voice job failed")


class _Download:
    """One run of the model download; ``cancel`` tells its thread to give up."""

    def __init__(self) -> None:
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None


class VoiceInput(QObject):
    state_changed = Signal(str)  # "off" | "needs_model" | "downloading" | "loading" | "ready" | "listening" | "transcribing" | "error"
    level = Signal(float)  # 0.0 .. 1.0 microphone level while listening
    partial = Signal(str)  # interim text while listening
    final = Signal(str)  # recognised text when listening ends; "" when nothing was heard
    error = Signal(str)  # Japanese message for the user
    progress = Signal(float)  # 0.0 .. 1.0 while downloading the model
    _posted = Signal(object)  # a callable from a worker thread, to be run on the GUI thread

    #: After ``stop()`` the microphone stays open for this long: PortAudio hands the sound
    #: over in blocks of 100 ms, and without the wait the block being filled when the key
    #: came up (the end of the last word) would be thrown away.
    TAIL_MS = 120
    SHUTDOWN_SECONDS = 3.0  # how long shutdown() waits for a load or decode in hand

    def __init__(
        self,
        store: SettingsStore,
        parent: QObject | None = None,
        *,
        recorder_factory: Callable[[str], Any] | None = None,
        recognizer_factory: Callable[[], Any] | None = None,
        model_files: Any = None,
    ):
        """The keyword arguments replace the microphone, the recogniser and ``models`` in tests."""
        super().__init__(parent)
        self._store = store
        self._make_recorder = recorder_factory or _open_recorder
        self._make_recognizer = recognizer_factory or _load_recognizer
        self._models = model_files or models
        self._state = "off"
        self._closed = False
        self._worker = _Worker()
        self._recognizer: Any = None
        self._recorder: Any = None
        self._download: _Download | None = None
        self._last_download: _Download | None = None  # may still be cleaning up after a cancel
        self._take = 0  # number of the current recording; results of older ones are dropped
        self._auto_stop = False
        self._cut_reason = ""  # why this recording was ended by us rather than by the user ("" = it was not)
        self._listening_since = 0.0
        self._partials = False  # interim decodes are still worth doing for this recording
        self._partial_running = False
        self._partial_at = 0.0
        self._partial_text = ""
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)
        self._tail = QTimer(self)
        self._tail.setSingleShot(True)
        self._tail.timeout.connect(self._finish)
        self._posted.connect(self._run_posted, Qt.ConnectionType.QueuedConnection)

    @property
    def state(self) -> str:
        return self._state

    @property
    def cut_short(self) -> bool:
        """The recording whose ``final`` arrives now was cut off by the time limit or a silent
        microphone, not ended by the user: there may be more to say, so it should not be sent
        by itself. The reason follows as an ``error`` right after the ``final``.
        """
        return bool(self._cut_reason)

    # ================================================================= model
    def prepare(self) -> None:
        """Load the model in the background; also notices a model that was added or removed."""
        if self._closed or self._state in ("downloading", "loading", "listening", "transcribing"):
            return
        self._sync_model()

    def download_model(self) -> None:
        if self._closed or self._state not in ("off", "needs_model", "error"):
            return
        if self._models.is_installed():
            self._sync_model()
            return
        job = _Download()
        previous, self._download, self._last_download = self._last_download, job, job
        job.thread = threading.Thread(
            target=self._download_job, args=(job, previous), name="hayate-voice-download", daemon=True
        )
        job.thread.start()
        self._set_state("downloading")
        self.progress.emit(0.0)

    def cancel_download(self) -> None:
        job = self._download
        if self._closed or job is None:
            return
        job.cancel.set()  # its thread removes what it wrote; the next download waits for that
        self._download = None
        self._set_state("needs_model")

    def _sync_model(self) -> None:
        """Bring the state in line with what is on disk and in memory."""
        if not self._models.is_installed():
            self._recognizer = None
            self._set_state("needs_model")
        elif self._recognizer is not None:
            self._set_state("ready")
        else:
            self._set_state("loading")
            self._worker.submit(self._load_job)

    def _load_job(self) -> None:  # worker thread
        started = time.perf_counter()
        try:
            recognizer = self._make_recognizer()
        except Exception as e:
            log.warning("the speech model did not load: %s", type(e).__name__)  # its text holds the user's path
            recognizer = None
        else:
            log.info("speech model loaded in %.2f s", time.perf_counter() - started)
        self._post(lambda: self._loaded(recognizer))

    def _loaded(self, recognizer: Any) -> None:
        if recognizer is None:
            self._fail(MSG_LOAD_FAILED)
        else:
            self._recognizer = recognizer
            self._set_state("ready")

    def _download_job(self, job: _Download, previous: _Download | None) -> None:  # download thread
        if previous is not None and previous.thread is not None:
            previous.thread.join()  # a cancelled download is still removing its files
        started = time.perf_counter()
        failure: Exception | None = None
        try:
            self._models.download(
                lambda fraction: self._post(lambda: self._downloading(job, fraction)), job.cancel.is_set,
                retrying=lambda _seconds: self._post(lambda: self._download_retrying(job)),
            )
        except Exception as e:
            failure = e
            if not job.cancel.is_set():
                log.warning("the speech model download failed: %s", type(e).__name__)
        else:
            log.info("speech model downloaded in %.0f s", time.perf_counter() - started)
        self._post(lambda: self._downloaded(job, failure))

    def _downloading(self, job: _Download, fraction: float) -> None:
        if job is self._download:
            self.progress.emit(fraction)

    def _download_retrying(self, job: _Download) -> None:
        """The connection failed and the download starts over after a pause: say so, or the bar
        would stand still for up to 20 s with nothing to explain it. (The state stays
        "downloading", so the cancel button stays.)"""
        if job is self._download:
            self.error.emit(models.MSG_RETRY)

    def _downloaded(self, job: _Download, failure: Exception | None) -> None:
        if job is not self._download:
            if failure is None and self._state == "needs_model":
                self._sync_model()  # it finished in the moment it was cancelled: the model is there
            return
        self._download = None
        if failure is None:
            self._sync_model()
        else:
            self._fail(str(failure) if isinstance(failure, models.ModelError) else MSG_DOWNLOAD_FAILED)

    # ============================================================= listening
    def start(self, *, auto_stop: bool = False) -> None:
        """Open the microphone and listen; with ``auto_stop`` a pause after speech ends it."""
        if self._closed or self._state == "listening":
            return
        if self._state == "error":
            self._sync_model()  # try again; listening is possible once the model is back
        if self._state != "ready":
            self.error.emit(NOT_READY[self._state])
            return
        try:
            recorder = self._make_recorder(self._store.get().voice_device)
            recorder.start()
        except Exception as e:
            self.error.emit(_microphone_message(e))
            return
        self._recorder = recorder
        self._take += 1
        self._auto_stop = auto_stop
        self._cut_reason = ""
        self._listening_since = self._partial_at = time.monotonic()
        self._partials = True
        self._partial_running = False
        self._partial_text = ""
        self._timer.start()
        self._set_state("listening")

    def stop(self) -> None:
        """Stop listening and turn what was said into text (``final``)."""
        if self._closed or self._state != "listening":
            return
        self._timer.stop()
        self._tail.start(self.TAIL_MS)
        self._set_state("transcribing")

    def cancel(self) -> None:
        """Stop listening and forget what was said: no ``final``."""
        if self._closed or self._state not in ("listening", "transcribing"):
            return
        self._end_take()
        self._set_state("ready")

    def devices(self) -> list[tuple[str, str]]:
        """(id, label) of the microphones for the settings; the system default comes first."""
        entries = [("", DEFAULT_MICROPHONE)]
        try:
            from . import recorder

            entries += recorder.list_devices()
        except Exception as e:
            log.warning("listing the microphones failed: %s", type(e).__name__)
        return entries

    def shutdown(self) -> None:
        """Stop everything and release the model; the object is of no use afterwards."""
        if self._closed:
            return
        self._closed = True
        self._end_take()
        job, self._download = self._download, None
        if job is not None:
            job.cancel.set()
        self._worker.stop(self.SHUTDOWN_SECONDS)
        last = self._last_download
        if last is not None and last.thread is not None:
            last.thread.join(1.0)  # normally it notices the cancel at once; a stalled connection is left behind
        self._recognizer = None
        self._set_state("off")

    def _tick(self) -> None:
        recorder = self._recorder
        if self._state != "listening" or recorder is None:
            return
        from . import endpoint

        self.level.emit(float(recorder.level))
        if self._recorder is not recorder:
            return  # a slot ended the recording
        now = time.monotonic()
        if getattr(recorder, "seconds_since_block", 0.0) >= STALL_SECONDS:
            log.warning("the microphone stopped delivering sound")
            self._end_now(MSG_NO_AUDIO)  # neither the pause rule nor the key would end this soon
            return
        if now - self._listening_since >= endpoint.MAX_SECONDS:
            # Also for a held key: a key-up that never arrives must not keep the microphone open.
            self._end_now(_cut_message())
            return
        partial_due = self._partials and not self._partial_running and now - self._partial_at >= PARTIAL_SECONDS
        if not (self._auto_stop or partial_due):
            return
        samples, rate = recorder.snapshot()
        reason = endpoint.stop_reason(samples, rate) if self._auto_stop else None
        if reason is not None:
            self._end_now(_cut_message() if reason == endpoint.TOO_LONG else "")
            return
        if not partial_due:
            return
        self._partial_at = now
        if len(samples) > PARTIAL_MAX_SECONDS * rate:
            self._partials = False
        elif endpoint.has_speech(samples, rate):
            self._partial_running = True
            take, recognizer = self._take, self._recognizer
            self._worker.submit(lambda: self._partial_job(take, recognizer, samples, rate))

    def _end_now(self, cut_reason: str = "") -> None:
        """Listening ended by itself (pause after speech, nothing said, too long): no tail to wait for.

        ``cut_reason``: the recording was cut off (time limit, silent microphone); told after the ``final``.
        """
        self._timer.stop()
        self._cut_reason = cut_reason
        self._set_state("transcribing")
        self._finish()

    def _finish(self) -> None:
        """Close the microphone and decode the recording, or report that nothing was said."""
        from . import endpoint

        if self._state != "transcribing" or self._recorder is None:
            return  # a slot cancelled while the state changed
        take, cut = self._take, self._cut_reason
        recorder, self._recorder = self._recorder, None
        listened = time.monotonic() - self._listening_since
        try:
            samples, rate = recorder.stop()
        except Exception as e:
            log.warning("reading the recording failed: %s", type(e).__name__)
            self._close(recorder)
            self._set_state("ready")
            self.error.emit(MSG_MICROPHONE_FAILED)
            return
        log.info("recorded %.1f s", len(samples) / rate)
        if endpoint.has_speech(samples, rate):
            recognizer = self._recognizer
            self._worker.submit(lambda: self._final_job(take, recognizer, samples, rate))
            return
        self._deliver(take, "")
        if not cut and listened >= SILENT_SECONDS and not samples.any() and take == self._take and not self._closed:
            self.error.emit(MSG_SILENT)  # real microphones are never perfectly silent

    def _partial_job(self, take: int, recognizer: Any, samples: Any, rate: int) -> None:  # worker thread
        started = time.perf_counter()
        try:
            text = recognizer.transcribe(samples, rate)
        except Exception as e:
            log.warning("interim decode failed: %s", type(e).__name__)
            text = ""
        seconds = time.perf_counter() - started
        self._post(lambda: self._partial_done(take, text, seconds))

    def _partial_done(self, take: int, text: str, seconds: float) -> None:
        if take != self._take:
            return
        self._partial_running = False
        if seconds > PARTIAL_SECONDS:
            self._partials = False  # this PC cannot keep up; the final text must not wait behind interim ones
        if self._state == "listening" and text and text != self._partial_text:
            self._partial_text = text
            self.partial.emit(text)

    def _final_job(self, take: int, recognizer: Any, samples: Any, rate: int) -> None:  # worker thread
        started = time.perf_counter()
        try:
            text: str | None = recognizer.transcribe(samples, rate)
        except Exception as e:
            log.warning("decode failed: %s", type(e).__name__)
            text = None
        else:
            log.info("decoded %.1f s in %.2f s", len(samples) / rate, time.perf_counter() - started)
        self._post(lambda: self._final_done(take, text))

    def _final_done(self, take: int, text: str | None) -> None:
        if take != self._take or self._state != "transcribing":
            return
        if text is None:
            self._set_state("ready")
            self.error.emit(MSG_DECODE_FAILED)
        else:
            self._deliver(take, text)

    def _deliver(self, take: int, text: str) -> None:
        cut = self._cut_reason
        self.final.emit(text)
        if take != self._take or self._closed:
            return  # a slot cancelled, started anew or shut down
        if self._state == "transcribing":
            self._set_state("ready")
        if cut:
            self.error.emit(cut)  # after the words: why listening stopped before the user ended it

    # ================================================================ helpers
    def _set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            self.state_changed.emit(state)

    def _fail(self, message: str) -> None:
        """Voice input cannot be used until something is retried (``prepare``, ``start``, a download)."""
        self._set_state("error")
        self.error.emit(message)

    def _end_take(self) -> None:
        """Close the microphone and disown whatever is still on its way for this recording."""
        self._timer.stop()
        self._tail.stop()
        self._take += 1
        recorder, self._recorder = self._recorder, None
        if recorder is not None:
            self._close(recorder)

    @staticmethod
    def _close(recorder: Any) -> None:
        try:
            recorder.close()
        except Exception as e:
            log.warning("closing the microphone failed: %s", type(e).__name__)

    def _post(self, call: Callable[[], None]) -> None:
        """From a worker thread: run ``call`` on the GUI thread."""
        if self._closed:
            return
        try:
            self._posted.emit(call)
        except RuntimeError:
            pass  # the Qt object is gone: the app is closing

    def _run_posted(self, call: Callable[[], None]) -> None:
        if not self._closed:
            call()


def _cut_message() -> str:
    from . import endpoint

    return MSG_CUT.format(seconds=f"{endpoint.MAX_SECONDS:g}")


def create_voice(store: SettingsStore, parent: QObject | None = None) -> VoiceInput | None:
    """The voice input, or None when it is switched off or its optional packages are not installed.

    Raises ``VoiceUnavailable`` when a package is installed but does not load (a missing
    DLL, say): the user wants voice input and has to be told why there is none.
    """
    if not store.get().voice_enabled:
        return None
    for name in PACKAGES:
        try:
            __import__(name)
        # OSError: a native library (PortAudio, onnxruntime) does not load. Anything else: the
        # package's own start failed, as sounddevice's PortAudioError without a sound system.
        except Exception as e:
            if not _installed(name):
                log.info("voice input is not available: %s is not installed", name)
                return None
            log.warning("voice input cannot be used: %s is installed but does not load (%s)", name, type(e).__name__)
            raise VoiceUnavailable(name, type(e).__name__) from e
    return VoiceInput(store, parent)


def _installed(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):  # a broken parent package, or a module without a spec
        return False


def _open_recorder(device: str) -> Any:
    from .recorder import Recorder

    return Recorder(device)


def _load_recognizer() -> Any:
    from .engine import Recognizer

    return Recognizer()


def _microphone_message(error: Exception) -> str:
    from .recorder import RecorderError

    if isinstance(error, RecorderError):
        return str(error)
    log.warning("opening the microphone failed: %s", type(error).__name__)
    return MSG_MICROPHONE_FAILED
