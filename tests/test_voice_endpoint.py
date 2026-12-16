"""Energy endpointing for click-to-talk, on synthetic signals (noise for a room, a tone for a voice)."""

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
    signal = join(room(0.5, rms=0.0002), voice(2.0, rms=0.006), room(5.0, rms=0.0002))  # 30x the room, but tiny
    assert stop_time(signal) == (6.0, endpoint.NO_SPEECH)
    assert stop_time(join(room(0.5, rms=0.0002), voice(2.0, rms=0.012), room(5.0, rms=0.0002)))[1] == endpoint.END_OF_SPEECH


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
    assert not endpoint.has_speech(join(room(1.0), voice(1.0, rms=0.006), room(1.0)), SR)  # too quiet


def test_has_speech_keeps_anything_that_may_hold_a_word():
    assert endpoint.has_speech(voice(0.35), SR)
    assert endpoint.has_speech(join(room(1.0), voice(0.3), room(1.0)), SR)
    # A held key: speech from the first sample to the last, nothing quiet to compare with.
    assert endpoint.has_speech(voice(1.2), SR)
    assert endpoint.has_speech(voice(1.2, sr=44100), 44100)
    # In doubt (a noisy room, nothing said) the recogniser decides.
    assert endpoint.has_speech(room(2.0, rms=0.02), SR)


def test_constants_match_the_specification():
    assert endpoint.FLOOR_SECONDS == 0.3 and endpoint.SPEECH_FACTOR == 3.0 and endpoint.MIN_SPEECH_RMS == 0.008
    assert endpoint.MIN_SPEECH_SECONDS == 0.2 and endpoint.END_SILENCE_SECONDS == 0.9
    assert endpoint.NO_SPEECH_SECONDS == 6.0 and endpoint.MAX_SECONDS == 30.0 and endpoint.MIN_CLIP_SECONDS == 0.3
