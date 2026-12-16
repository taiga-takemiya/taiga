"""Speech to text on this PC: sherpa-onnx with the ReazonSpeech zipformer (see ``models``).

The model sees a whole utterance at once (it is not a streaming model); a few seconds of
speech decode in a fraction of a second on a laptop CPU. Output is plain Japanese text
without punctuation.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import numpy as np

from . import models

MODEL_SAMPLE_RATE = 16000  # other rates are resampled by sherpa-onnx
PAD_SECONDS = 0.9  # silence on both sides, as the model's own wrapper adds: short clips need it
MAX_SECONDS = 30.0  # the model is not meant for longer input; the end of a recording matters most
_WARM_UP_SECONDS = 0.5


def default_threads() -> int:
    return max(1, min(4, (os.cpu_count() or 2) // 2))


def clean(text: str) -> str:
    """Trim and collapse whitespace; the words themselves are left exactly as recognised."""
    return " ".join(text.split())


class Recognizer:
    """A loaded model. Loading takes a second or two, so create it on a worker thread."""

    def __init__(self, directory: Path | None = None, *, num_threads: int | None = None):
        import sherpa_onnx  # here, not at the top: loading its native library takes a moment

        folder = Path(directory) if directory is not None else models.model_dir()
        paths = {f.name: folder / f.name for f in models.FILES}
        missing = [name for name, path in paths.items() if not path.is_file()]
        if missing:  # sherpa-onnx itself does not notice a missing token table
            raise FileNotFoundError(f"speech model files are missing: {', '.join(missing)}")
        if not models.tokens_intact(folder):  # a malformed line would end the whole process, not raise
            raise ValueError("the speech model's token table is damaged")
        self._lock = threading.Lock()
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(paths[models.ENCODER.name]),
            decoder=str(paths[models.DECODER.name]),
            joiner=str(paths[models.JOINER.name]),
            tokens=str(paths[models.TOKENS.name]),
            num_threads=num_threads or default_threads(),
            sample_rate=MODEL_SAMPLE_RATE,
            feature_dim=80,
            decoding_method="greedy_search",
            provider="cpu",
        )
        # One decode now, so that nothing set up on first use is paid for by the first utterance.
        self.transcribe(np.zeros(int(_WARM_UP_SECONDS * MODEL_SAMPLE_RATE), dtype=np.float32), MODEL_SAMPLE_RATE)

    def transcribe(self, samples: np.ndarray, sample_rate: int) -> str:
        """Text of one utterance (mono float samples in -1.0 .. 1.0); "" when nothing is recognised."""
        audio = np.asarray(samples, dtype=np.float32).reshape(-1)
        if len(audio) == 0:
            return ""
        audio = audio[-int(MAX_SECONDS * sample_rate) :]
        pad = np.zeros(int(PAD_SECONDS * sample_rate), dtype=np.float32)
        audio = np.concatenate([pad, audio, pad])
        with self._lock:  # one decode at a time
            stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, audio)
            self._recognizer.decode_stream(stream)
            text = stream.result.text
        return clean(text)
