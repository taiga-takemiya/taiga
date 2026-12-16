"""When to stop listening, decided from signal energy alone (pure functions, no state).

Click-to-talk has no key release to end it, so the recording so far is examined a few
times a second: the noise floor is the quietest 300 ms heard so far (at first simply the
first 300 ms), speech is anything clearly above it for a moment, and a pause after speech
ends the recording. Taking the quietest stretch rather than only the first one keeps this
working when the user starts talking at once, or when the click itself is in the recording.

"For a moment" means loud frames filling most of a short window, not an unbroken run of
them: soft speech dips below any threshold at its consonants, while a click or a key press
is loud for a few frames only, however loud it is.

Samples are mono float arrays in -1.0 .. 1.0 at any sample rate.
"""

from __future__ import annotations

import numpy as np

FRAME_SECONDS = 0.03  # energy is measured in frames of this length
FLOOR_SECONDS = 0.3  # length of the stretch that defines the noise floor
SPEECH_FACTOR = 3.0  # speech is this many times louder than the noise floor ...
MIN_SPEECH_RMS = 0.003  # ... and never quieter than this (-50 dBFS: soft speech into a quiet microphone)
MIN_SPEECH_SECONDS = 0.2  # speech is loud for this long ...
SPEECH_WINDOW_SECONDS = 0.3  # ... within this window; shorter bursts (a click, a key) are not speech
END_SILENCE_SECONDS = 0.9  # a pause this long after speech ends the recording
NO_SPEECH_SECONDS = 6.0  # nothing said for this long: give up
MAX_SECONDS = 30.0  # nothing is recorded beyond this (the recogniser's limit)
MIN_CLIP_SECONDS = 0.3  # shorter recordings are a slip of the finger

END_OF_SPEECH = "end_of_speech"
NO_SPEECH = "no_speech"
TOO_LONG = "too_long"


def frame_rms(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    """RMS of each complete frame."""
    size = max(1, int(sample_rate * FRAME_SECONDS))
    count = len(samples) // size
    frames = np.asarray(samples[: count * size], dtype=np.float32).reshape(count, size)
    return np.sqrt(np.mean(np.square(frames, dtype=np.float64), axis=1))


def noise_floor(rms: np.ndarray) -> float | None:
    """RMS of the quietest ``FLOOR_SECONDS`` so far; None while there is not enough sound to tell.

    Some drivers deliver digital silence before the first real samples; a floor of zero
    would turn every bit of room noise into speech, so that lead-in is not counted.
    """
    heard = rms[int(np.argmax(rms > 0.0)) :] if np.any(rms > 0.0) else rms[:0]
    width = _frames(FLOOR_SECONDS)
    if len(heard) < width:
        return None
    power = np.convolve(np.square(heard), np.ones(width), mode="valid") / width
    return float(np.sqrt(power.min()))


def stop_reason(samples: np.ndarray, sample_rate: int) -> str | None:
    """Why click-to-talk listening should end now, or None to keep listening."""
    seconds = len(samples) / sample_rate
    if seconds >= MAX_SECONDS:
        return TOO_LONG
    rms = frame_rms(samples, sample_rate)
    floor = noise_floor(rms)
    loud = rms > max(SPEECH_FACTOR * floor, MIN_SPEECH_RMS) if floor is not None else np.zeros(len(rms), dtype=bool)
    if not _speech_in(loud):
        return NO_SPEECH if seconds >= NO_SPEECH_SECONDS else None
    quiet = len(loud) - 1 - int(np.flatnonzero(loud)[-1])  # frames since the last loud one
    return END_OF_SPEECH if quiet >= _frames(END_SILENCE_SECONDS) else None


def has_speech(samples: np.ndarray, sample_rate: int) -> bool:
    """False for recordings that cannot hold a word: too short, or quiet throughout.

    Deliberately an absolute test. A held key often has speech from the first sample to
    the last, so there is no quiet stretch to compare with; in doubt the recogniser decides.
    """
    if len(samples) < MIN_CLIP_SECONDS * sample_rate:
        return False
    return _speech_in(frame_rms(samples, sample_rate) > MIN_SPEECH_RMS)


def _frames(seconds: float) -> int:
    return max(1, round(seconds / FRAME_SECONDS))


def _speech_in(loud: np.ndarray) -> bool:
    """Do loud frames make up ``MIN_SPEECH_SECONDS`` of some ``SPEECH_WINDOW_SECONDS``?"""
    need = _frames(MIN_SPEECH_SECONDS)
    window = min(_frames(SPEECH_WINDOW_SECONDS), len(loud))
    if window < need:
        return False
    counts = np.convolve(loud.astype(np.int32), np.ones(window, dtype=np.int32), mode="valid")
    return bool(counts.max() >= need)
