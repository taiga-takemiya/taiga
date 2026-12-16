"""When to stop listening, decided from signal energy alone (pure functions, no state).

Click-to-talk has no key release to end it, so the recording so far is examined a few
times a second: the noise floor is the quietest 300 ms heard so far (at first simply the
first 300 ms), speech is anything clearly above it for a moment, and a pause after speech
ends the recording. Taking the quietest stretch rather than only the first one keeps this
working when the user starts talking at once, or when the click itself is in the recording.

Samples are mono float arrays in -1.0 .. 1.0 at any sample rate.
"""

from __future__ import annotations

import numpy as np

FRAME_SECONDS = 0.03  # energy is measured in frames of this length
FLOOR_SECONDS = 0.3  # length of the stretch that defines the noise floor
SPEECH_FACTOR = 3.0  # speech is this many times louder than the noise floor ...
MIN_SPEECH_RMS = 0.008  # ... and never quieter than this
MIN_SPEECH_SECONDS = 0.2  # shorter bursts (a click, a key) are not speech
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
    if not _has_run(loud, _frames(MIN_SPEECH_SECONDS)):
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
    return _has_run(frame_rms(samples, sample_rate) > MIN_SPEECH_RMS, _frames(MIN_SPEECH_SECONDS))


def _frames(seconds: float) -> int:
    return max(1, round(seconds / FRAME_SECONDS))


def _has_run(flags: np.ndarray, length: int) -> bool:
    """Are there ``length`` consecutive true values?"""
    if len(flags) < length:
        return False
    return bool(np.any(np.convolve(flags.astype(np.int32), np.ones(length, dtype=np.int32), mode="valid") == length))
