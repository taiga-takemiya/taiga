"""Energy endpointing for click-to-talk, on synthetic signals (noise for a room, a tone for a voice).

The last test uses the recorded clips that come with the speech model, only when
``HAYATE_VOICE_TEST_MODEL`` points at the extracted model directory.
"""

import os
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from hayate.voice import endpoint  # noqa: E402

SR = 16000
ROOM = 0.001  # RMS of a quiet room
VOICE = 0.1  # RMS of somebody speaking


def room(seconds: float, rms: float = ROOM, sr: int = SR, seed: int = 0) -> np.ndarray:
    return np.random.default_rng(seed).normal(0.0, rms, int(seconds * sr)).astype(np.float32)


def voice(seconds: float, rms: float = VOICE, sr: int = SR) -> np.ndarray:
    t = np.arange(int(seconds * sr)) / sr
    return (rms * np.sqrt(2.0) * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)


def syllables(seconds: float, rms: float, sr: int = SR) -> np.ndarray:
    """Soft speech: 150 ms of voice, then a 60 ms consonant gap at room level, over and over."""
    out = []
    while sum(len(p) for p in out) < seconds * sr:
        out += [voice(0.15, rms=rms, sr=sr), room(0.06, sr=sr, seed=len(out))]
    return np.concatenate(out)[: int(seconds * sr)]


def typing(seconds: float, rms: float, sr: int = SR) -> np.ndarray:
    """Key clicks of 30 ms, eight a second: loud, but never for long."""
    out = []
    while sum(len(p) for p in out) < seconds * sr:
        out += [voice(0.03, rms=rms, sr=sr), room(0.095, sr=sr, seed=len(out))]
    return np.concatenate(out)[: int(seconds * sr)]


def silence(seconds: float, sr: int = SR) -> np.ndarray:
    return np.zeros(int(seconds * sr), dtype=np.float32)


def join(*parts: np.ndarray) -> np.ndarray:
    return np.concatenate(parts)


def stop_time(signal: np.ndarray, sr: int = SR, step: float = 0.05) -> tuple[float, str] | None:
    """Feed the signal as a microphone would and return when, and why, listening ends."""
    for end in np.arange(step, len(signal) / sr + step / 2, step):
        reason = endpoint.stop_reason(signal[: int(round(end * sr))], sr)
        if reason is not None:
            return round(float(end), 2), reason
    return None


# ------------------------------------------------------------------- frames
def test_frame_rms_measures_complete_frames():
    signal = join(silence(0.03), voice(0.06, rms=0.2), room(0.02))  # 3 frames and a part of one
    rms = endpoint.frame_rms(signal, SR)
    assert len(rms) == 3
    assert rms[0] == 0.0
    assert rms[1] == pytest.approx(0.2, rel=0.05) and rms[2] == pytest.approx(0.2, rel=0.05)
    assert len(endpoint.frame_rms(silence(0.01), SR)) == 0


def test_noise_floor_is_the_quietest_stretch_so_far():
    assert endpoint.noise_floor(endpoint.frame_rms(room(0.2), SR)) is None  # not enough yet
    assert endpoint.noise_floor(endpoint.frame_rms(room(0.5, rms=0.004), SR)) == pytest.approx(0.004, rel=0.15)
    loud_then_quiet = join(room(0.5, rms=0.05), room(0.5, rms=0.002))
    assert endpoint.noise_floor(endpoint.frame_rms(loud_then_quiet, SR)) == pytest.approx(0.002, rel=0.15)


def test_digital_silence_before_the_first_samples_is_not_the_noise_floor():
    rms = endpoint.frame_rms(join(silence(0.6), room(0.6, rms=0.02)), SR)
    assert endpoint.noise_floor(rms) == pytest.approx(0.02, rel=0.15)
    assert endpoint.noise_floor(endpoint.frame_rms(silence(2.0), SR)) is None


# ------------------------------------------------------------ click-to-talk
def test_a_pause_after_speech_ends_the_listening():
    signal = join(room(0.5), voice(1.5), room(3.0))
    when, reason = stop_time(signal)
    assert reason == endpoint.END_OF_SPEECH
    assert 2.0 + 0.85 <= when <= 2.0 + 1.0  # 0.9 s after the last word


def test_listening_goes_on_while_somebody_speaks_and_during_short_pauses():
    signal = join(room(0.5), voice(1.0), room(0.7), voice(1.0), room(0.7), voice(1.0))
    assert stop_time(signal) is None
    when, reason = stop_time(join(signal, room(2.0)))
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(len(signal) / SR + 0.9, abs=0.1)


def test_nothing_said_gives_up_after_six_seconds():
    assert stop_time(room(5.9)) is None
    when, reason = stop_time(room(7.0))
    assert reason == endpoint.NO_SPEECH and when == pytest.approx(6.0, abs=0.05)
    assert stop_time(silence(7.0)) == (6.0, endpoint.NO_SPEECH)  # a muted microphone


def test_speech_after_a_long_hesitation_is_still_heard():
    signal = join(room(5.0), voice(2.0), room(2.0))  # starts before the six seconds are over
    when, reason = stop_time(signal)
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(7.9, abs=0.1)


def test_hard_stop_at_thirty_seconds():
    signal = join(room(0.5), voice(31.0))
    assert endpoint.stop_reason(signal[: int(29.9 * SR)], SR) is None
    assert endpoint.stop_reason(signal[: 30 * SR], SR) == endpoint.TOO_LONG


def test_short_bursts_are_not_speech():
    click = voice(0.09, rms=0.3)  # a mouse click, a key
    signal = join(room(1.0), click, room(1.0), click, room(5.0))
    assert stop_time(signal) == (6.0, endpoint.NO_SPEECH)


def test_a_burst_during_the_final_pause_does_not_end_it_early():
    signal = join(room(0.5), voice(1.0), room(0.6), voice(0.06, rms=0.3), room(3.0))
    when, reason = stop_time(signal)
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(0.5 + 1.0 + 0.6 + 0.06 + 0.9, abs=0.1)


def test_speaking_at_once_is_heard_as_soon_as_there_is_a_pause():
    signal = join(voice(2.0), room(3.0))  # no quiet lead-in to measure the room with
    when, reason = stop_time(signal)
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(2.9, abs=0.1)


def test_the_click_that_started_listening_does_not_hide_the_voice():
    signal = join(voice(0.06, rms=0.3), room(0.4), voice(1.5), room(3.0))
    when, reason = stop_time(signal)
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(0.06 + 0.4 + 1.5 + 0.9, abs=0.1)


def test_threshold_follows_a_noisy_room():
    noisy = 0.02
    # Three times the room is the bar: a voice only twice as loud does not count ...
    assert stop_time(join(room(0.5, rms=noisy), voice(2.0, rms=0.04), room(4.0, rms=noisy))) == (6.0, endpoint.NO_SPEECH)
    # ... a clear one does, and the noisy pause afterwards still ends it.
    when, reason = stop_time(join(room(0.5, rms=noisy), voice(2.0, rms=0.2), room(4.0, rms=noisy)))
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(3.4, abs=0.1)


def test_very_quiet_sound_is_never_speech():
    signal = join(room(0.5, rms=0.0002), voice(2.0, rms=0.0025), room(5.0, rms=0.0002))  # 12x the room, but tiny
    assert stop_time(signal) == (6.0, endpoint.NO_SPEECH)
    assert stop_time(join(room(0.5, rms=0.0002), voice(2.0, rms=0.004), room(5.0, rms=0.0002)))[1] == endpoint.END_OF_SPEECH


def test_soft_speech_that_dips_at_every_consonant_is_heard():
    signal = join(room(0.5), syllables(3.0, rms=0.0056), room(3.0))  # -45 dBFS, loud for 180 ms at most in one go
    when, reason = stop_time(signal)
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(0.5 + 3.0 + 0.9, abs=0.15)


def test_typing_is_not_speech():
    signal = join(room(0.5), typing(5.0, rms=0.3), room(1.0))
    assert stop_time(signal) == (6.0, endpoint.NO_SPEECH)
    assert not endpoint.has_speech(signal, SR)


def test_other_sample_rates():
    sr = 48000
    signal = join(room(0.5, sr=sr), voice(1.5, sr=sr), room(3.0, sr=sr))
    when, reason = stop_time(signal, sr=sr)
    assert reason == endpoint.END_OF_SPEECH and when == pytest.approx(2.9, abs=0.1)


def test_empty_and_tiny_input():
    assert endpoint.stop_reason(silence(0.0), SR) is None
    assert endpoint.stop_reason(voice(0.1), SR) is None
    assert endpoint.stop_reason(voice(0.5), SR) is None  # loud, but nothing to compare with yet


# --------------------------------------------------------------- has_speech
def test_has_speech_drops_short_and_quiet_clips():
    assert not endpoint.has_speech(silence(0.0), SR)
    assert not endpoint.has_speech(voice(0.25), SR)  # a slip of the finger
    assert not endpoint.has_speech(room(3.0), SR)
    assert not endpoint.has_speech(silence(3.0), SR)
    assert not endpoint.has_speech(join(room(1.0), voice(0.09, rms=0.3), room(1.0)), SR)  # only a click
    assert not endpoint.has_speech(join(room(1.0), voice(1.0, rms=0.0025), room(1.0)), SR)  # too quiet
    assert not endpoint.has_speech(room(3.0, rms=0.001), SR)  # a quiet room (-60 dBFS)


def test_has_speech_keeps_anything_that_may_hold_a_word():
    assert endpoint.has_speech(voice(0.35), SR)
    assert endpoint.has_speech(join(room(1.0), voice(0.3), room(1.0)), SR)
    # A held key: speech from the first sample to the last, nothing quiet to compare with.
    assert endpoint.has_speech(voice(1.2), SR)
    assert endpoint.has_speech(voice(1.2, sr=44100), 44100)
    # Soft speech (-45 dBFS) that falls below the bar at every consonant.
    assert endpoint.has_speech(syllables(1.0, rms=0.0056), SR)
    assert endpoint.has_speech(join(room(1.0), syllables(0.45, rms=0.0056), room(1.0)), SR)
    # In doubt (a noisy room, nothing said) the recogniser decides.
    assert endpoint.has_speech(room(2.0, rms=0.02), SR)


def test_constants_match_the_specification():
    # MIN_SPEECH_RMS is 0.003, not the 0.008 first specified: soft speech is often quieter.
    assert endpoint.FLOOR_SECONDS == 0.3 and endpoint.SPEECH_FACTOR == 3.0 and endpoint.MIN_SPEECH_RMS == 0.003
    assert endpoint.MIN_SPEECH_SECONDS == 0.2 and endpoint.SPEECH_WINDOW_SECONDS == 0.3
    assert endpoint.END_SILENCE_SECONDS == 0.9
    assert endpoint.NO_SPEECH_SECONDS == 6.0 and endpoint.MAX_SECONDS == 30.0 and endpoint.MIN_CLIP_SECONDS == 0.3


# ------------------------------------------------------- real, soft speech
def _clip_at(path: Path, dbfs: float) -> tuple[np.ndarray, float]:
    """A bundled clip scaled so that its speech is at ``dbfs``; also the end of its last loud frame."""
    with wave.open(str(path)) as w:
        assert w.getframerate() == SR
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    rms = endpoint.frame_rms(samples, SR)
    speech = np.sqrt(np.mean(np.square(rms[rms > rms.max() * 0.01])))  # the frames that are not silence
    last_loud = (np.flatnonzero(rms >= speech * 0.5)[-1] + 1) * endpoint.FRAME_SECONDS  # clearly a word
    return samples * np.float32(10 ** (dbfs / 20) / speech), float(last_loud)


@pytest.mark.skipif(not os.environ.get("HAYATE_VOICE_TEST_MODEL"), reason="set HAYATE_VOICE_TEST_MODEL to the extracted model directory")
@pytest.mark.parametrize("name", ["1.wav", "2.wav", "3.wav", "4.wav", "5.wav"])
def test_soft_recorded_speech_in_a_quiet_room_is_heard_to_the_end(name):
    """Speech at -45 dBFS with -60 dBFS room noise: kept for decoding, and listening lasts to its end."""
    clip, last_loud = _clip_at(Path(os.environ["HAYATE_VOICE_TEST_MODEL"]) / "test_wavs" / name, -45.0)
    lead = 0.5  # the moment between the click and the first word
    speech = join(room(lead, seed=1), clip + room(len(clip) / SR, seed=2)[: len(clip)])
    assert endpoint.has_speech(speech, SR)
    when, reason = stop_time(join(speech, room(3.0, seed=3)))
    assert reason == endpoint.END_OF_SPEECH
    if name == "5.wav":
        # Between its two phrases (6.6 s to 7.9 s) this clip holds only its own background sound,
        # which at this level is below the bar: a pause longer than 0.9 s, so listening ends there.
        assert lead + 6.6 + 0.8 <= when <= lead + 7.9
    else:
        assert lead + last_loud + 0.5 <= when <= len(speech) / SR + 1.2
    assert not endpoint.has_speech(room(len(speech) / SR, seed=4), SR)
    assert stop_time(room(7.0, seed=5)) == (6.0, endpoint.NO_SPEECH)
