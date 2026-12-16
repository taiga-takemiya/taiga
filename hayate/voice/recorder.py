"""Microphone capture with sounddevice (PortAudio).

A ``Recorder`` holds an input stream only between ``start()`` and ``stop()`` / ``close()``:
the microphone is open while the app listens and at no other time. PortAudio delivers
the sound on its own thread; that callback only stores the block and updates the level.

PortAudio looks at the sound devices once, when it starts. It is asked to look again
(which is only possible while no stream is open) when the devices are listed, when a
chosen microphone is not found and when opening fails in a way a fresh list may cure,
so that a headset plugged in after the app started can be used without a restart.
Looking again means restarting PortAudio, which is slow on Windows and happens on the
GUI thread while the user waits to speak, so it is rationed.
"""

from __future__ import annotations

import logging
import math
import sys
import threading
import time
from typing import Any

import numpy as np

log = logging.getLogger("hayate.voice")

SAMPLE_RATE = 16000  # what the recogniser works with; other rates are accepted when a device insists
BLOCK_SECONDS = 0.1
_LEVEL_FLOOR_DB = -50.0  # shown as 0.0
_LEVEL_TOP_DB = -10.0  # shown as 1.0
_LEVEL_DECAY = 0.6  # per block: the level falls slowly, so the display does not flicker
_RESCAN_SECONDS = 2.0  # the devices are not listed afresh more often than this ...
_RETRY_RESCAN_SECONDS = 10.0  # ... nor looked at again for a failed start more often than this

# ---- text for the user ----------------------------------------------------------
MSG_NO_MICROPHONE = "マイクが見つかりません。マイクを接続してから、もう一度お試しください。"
MSG_DENIED = (
    "マイクを使えません。Windows の設定でマイクの使用を許可してください"
    "（Windows 11 は「プライバシーとセキュリティ → マイク」、10 は「プライバシー → マイク」）。"
)
MSG_BUSY = "マイクを使用できません。ほかのアプリが使っている場合は、そのアプリを閉じてからお試しください。"
MSG_FAILED = (
    "マイクを開けませんでした。接続と、Windows の設定のマイクの許可"
    "（Windows 11 は「プライバシーとセキュリティ → マイク」、10 は「プライバシー → マイク」）を確認してください。"
)
MSG_UNAVAILABLE = "音声入力の部品を読み込めませんでした。設定の「音声」を確認してください。"

# PortAudio's own error codes, and the host codes (Windows MME / WASAPI) behind its
# "unanticipated host error". Codes are compared rather than text: the host's sentence is
# localised, and sounddevice cannot always decode it.
_PA_HOST_ERROR = -9999
_PA_INVALID_DEVICE = -9996
_PA_DEVICE_UNAVAILABLE = -9985
_DENIED_CODES = {1, -2147024891}  # MME "undefined error" (what the privacy switch produces), E_ACCESSDENIED
_BUSY_CODES = {4, -2004287478}  # MMSYSERR_ALLOCATED, AUDCLNT_E_DEVICE_IN_USE
_ABSENT_CODES = {2, 6, -2004287484}  # MMSYSERR_BADDEVICEID, MMSYSERR_NODRIVER, AUDCLNT_E_DEVICE_INVALIDATED
# The entry that stands for "whatever the system default is" under Windows MME; the
# settings list has its own first entry for that.
_MAPPER_MARKS = ("Sound Mapper", "サウンド マッパー")

_portaudio = threading.RLock()  # PortAudio is not safe to enter from two threads at once
_open_streams = 0
_scanned_at = -math.inf  # never (monotonic time may be small just after the PC starts)
_clock = time.monotonic  # when blocks arrive (replaced in tests)


class RecorderError(Exception):
    """The microphone cannot be used; ``str()`` is a Japanese sentence for the user."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # "no_device" | "denied" | "busy" | "failed"


def list_devices() -> list[tuple[str, str]]:
    """(id, label) of the microphones of the default host API; the id is the device name.

    Never raises: without sounddevice or without any sound system the list is empty.
    """
    try:
        sd = _sounddevice()
        with _portaudio:
            _rescan(sd)
            return [(name, name) for name in _inputs(sd) if not any(mark in name for mark in _MAPPER_MARKS)]
    except Exception as e:
        log.warning("listing the microphones failed: %s", type(e).__name__)
        return []


class Recorder:
    """One recording from one microphone (``device`` is a name from ``list_devices``; "" = default)."""

    def __init__(self, device: str = ""):
        self._device = device
        self._lock = threading.Lock()  # guards the fields the PortAudio callback writes
        self._blocks: list[np.ndarray] = []
        self._level = 0.0
        self._last_block = _clock()  # when the last block arrived (or the microphone was opened)
        self._rate = SAMPLE_RATE
        self._stream: Any = None

    @property
    def sample_rate(self) -> int:
        return self._rate

    @property
    def level(self) -> float:
        """Current loudness for a level display, 0.0 .. 1.0 (peak with a slow fall).

        Blocks that do not arrive count as silence, so the display does not freeze when
        the microphone stops delivering.
        """
        with self._lock:
            level, last = self._level, self._last_block
        missing = (_clock() - last) / BLOCK_SECONDS - 1.0  # blocks overdue since the last one
        return level * _LEVEL_DECAY ** missing if missing > 0 else level

    @property
    def seconds_since_block(self) -> float:
        """Seconds since the microphone last delivered sound (since it was opened, before the first block)."""
        with self._lock:
            last = self._last_block
        return max(0.0, _clock() - last)

    def start(self) -> None:
        """Open the microphone and begin recording. Raises ``RecorderError``."""
        global _open_streams
        if self._stream is not None:
            return
        sd = _sounddevice()
        with _portaudio:
            try:
                stream, rate = self._open(sd)
            except RecorderError as e:
                # The device list may be stale (unplugged or newly default device): look again, once.
                # A fresh list does not help when access is denied or the device is in use.
                if e.kind in ("denied", "busy") or not _rescan(sd, retry=True):
                    raise
                stream, rate = self._open(sd)
            self._stream, self._rate = stream, rate
            _open_streams += 1
        with self._lock:
            if not self._blocks:
                self._last_block = _clock()  # the wait for the first block starts now

    def snapshot(self) -> tuple[np.ndarray, int]:
        """A copy of everything recorded so far: (mono float32 samples, sample rate)."""
        with self._lock:
            blocks = list(self._blocks)
        samples = np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.float32)
        return samples, self._rate

    def stop(self) -> tuple[np.ndarray, int]:
        """Close the microphone and return the recording."""
        self.close()
        return self.snapshot()

    def close(self) -> None:
        """Close the microphone; what was recorded stays available. Safe to call twice."""
        global _open_streams
        stream, self._stream = self._stream, None
        if stream is None:
            return
        with _portaudio:
            _open_streams -= 1
            try:
                stream.abort()
                stream.close()
            except Exception as e:  # the device may have been unplugged meanwhile
                log.warning("closing the microphone failed: %s", type(e).__name__)

    # ------------------------------------------------------------------ internals
    def _open(self, sd: Any) -> tuple[Any, int]:
        index = _find(sd, self._device)
        try:
            info = sd.query_devices(index)
            host = str(sd.query_hostapis(info["hostapi"])["name"])
        except Exception as e:
            raise _translate(sd, e) from e
        attempts: list[tuple[int, Any]] = [(SAMPLE_RATE, None)]
        if sys.platform == "win32" and "WASAPI" in host:
            # Shared-mode WASAPI only takes the mixer's rate unless it is told to convert.
            attempts.append((SAMPLE_RATE, sd.WasapiSettings(auto_convert=True)))
        native = int(info.get("default_samplerate") or 0)
        if native > 0 and native != SAMPLE_RATE:
            attempts.append((native, None))
        errors: list[RecorderError] = []
        for rate, extra in attempts:
            stream = None
            try:
                stream = sd.InputStream(
                    samplerate=rate,
                    blocksize=int(rate * BLOCK_SECONDS),
                    device=index,
                    channels=1,
                    dtype="float32",
                    callback=self._on_block,
                    extra_settings=extra,
                )
                stream.start()
                return stream, rate
            except Exception as e:
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
                errors.append(_translate(sd, e))
                log.info("microphone did not open at %d Hz: %s", rate, type(e).__name__)
        # A refused sample rate says little; an attempt that names the real obstacle wins.
        raise next((e for e in errors if e.kind != "failed"), errors[-1])

    def _on_block(self, indata: np.ndarray, frames: int, when: Any, status: Any) -> None:
        """PortAudio's thread: keep the block, update the level, nothing else."""
        block = indata[:, 0].copy()
        peak = float(np.abs(block).max()) if frames else 0.0
        shown = _display_level(peak)
        now = _clock()
        with self._lock:
            self._blocks.append(block)
            self._level = shown if shown > self._level else self._level * _LEVEL_DECAY
            self._last_block = now


def _sounddevice() -> Any:
    try:
        import sounddevice
    except Exception as e:  # OSError: no PortAudio library; PortAudioError: no sound system to start
        raise RecorderError("failed", MSG_UNAVAILABLE) from e
    return sounddevice


def _rescan(sd: Any, *, retry: bool = False) -> bool:
    """Make PortAudio look at the sound devices again; False when that is not possible or not due.

    ``retry``: for a microphone that could not be found or opened. Each press of the talk
    key would otherwise restart PortAudio while the microphone stays unplugged.

    Only on the main thread: PortAudio sets up COM for the thread that starts it, and a
    short-lived thread (the self-test) must not be the one the sound system hangs on.
    """
    global _scanned_at
    if _open_streams or threading.current_thread() is not threading.main_thread():
        return False
    if time.monotonic() - _scanned_at < (_RETRY_RESCAN_SECONDS if retry else _RESCAN_SECONDS):
        return False
    try:
        try:
            sd._terminate()
        except Exception:
            pass  # was not running
        sd._initialize()
    except Exception as e:
        log.warning("restarting the sound system failed: %s", type(e).__name__)
        return False
    _scanned_at = time.monotonic()
    return True


def _inputs(sd: Any) -> dict[str, int]:
    """Name -> index of the input devices of the default host API (the first one wins a shared name)."""
    api = sd.default.hostapi
    if api < 0:
        return {}
    found: dict[str, int] = {}
    for index in sd.query_hostapis(api)["devices"]:
        info = sd.query_devices(index)
        if info["max_input_channels"] > 0:
            found.setdefault(str(info["name"]), index)
    return found


def _find(sd: Any, name: str) -> int:
    """PortAudio index of the microphone to open; the default one when ``name`` is "" or gone."""
    try:
        if name:
            index = _inputs(sd).get(name)
            if index is None and _rescan(sd, retry=True):
                index = _inputs(sd).get(name)
            if index is not None:
                return index
            log.info("the chosen microphone is not connected; using the default one")
        index = int(sd.default.device[0])
    except Exception as e:
        raise _translate(sd, e) from e
    if index < 0:
        raise RecorderError("no_device", MSG_NO_MICROPHONE)
    return index


def _translate(sd: Any, error: Exception) -> RecorderError:
    """The Japanese explanation for a failure to open the microphone."""
    if isinstance(error, RecorderError):
        return error
    code, host_code = _error_codes(sd, error)
    if host_code in _DENIED_CODES:
        return RecorderError("denied", MSG_DENIED)
    if host_code in _BUSY_CODES or code == _PA_DEVICE_UNAVAILABLE:
        return RecorderError("busy", MSG_BUSY)
    if host_code in _ABSENT_CODES or code == _PA_INVALID_DEVICE:
        return RecorderError("no_device", MSG_NO_MICROPHONE)
    return RecorderError("failed", MSG_FAILED)


def _error_codes(sd: Any, error: Exception) -> tuple[int | None, int | None]:
    """(PortAudio error code, host error code) of a failed sounddevice call, as far as known."""
    try:
        if isinstance(error, UnicodeDecodeError):
            # sounddevice failed to decode the host's (localised) message while building its
            # own error; the code is still there to be asked for.
            return _PA_HOST_ERROR, int(sd._lib.Pa_GetLastHostErrorInfo().errorCode)
        args = error.args if isinstance(error, sd.PortAudioError) else ()
        code = int(args[1]) if len(args) > 1 else None
        host_code = int(args[2][1]) if len(args) > 2 else None
        return code, host_code
    except Exception:
        return None, None


def _display_level(peak: float) -> float:
    """Map a peak amplitude to 0.0 .. 1.0 on a decibel scale (speech is far from full scale)."""
    if peak <= 0.0:
        return 0.0
    decibels = 20.0 * math.log10(peak)
    return min(1.0, max(0.0, (decibels - _LEVEL_FLOOR_DB) / (_LEVEL_TOP_DB - _LEVEL_FLOOR_DB)))
