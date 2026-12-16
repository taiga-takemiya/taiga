"""The speech model on disk: which files, where they live and how they get there.

The model is the ReazonSpeech k2-v2 zipformer (Apache-2.0) as published in the official
sherpa-onnx release archive. That archive also holds the large fp32 files, so it is
streamed: only the four int8 files below are written and the archive is never stored.
A marker file written last is what "the model is present" means, so a download that was
interrupted at any point never looks like a model.

Nothing here needs the optional voice packages (standard library only).
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import math
import os
import posixpath
import shutil
import tarfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Callable

from .. import APP_NAME, __version__
from ..config import app_dir

ARCHIVE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    "sherpa-onnx-zipformer-ja-reazonspeech-2024-08-01.tar.bz2"
)
ARCHIVE_BYTES = 713_097_333  # scales the progress when the server does not send a length
MARKER = "ok.json"
PART = ".part"
TIMEOUT = 30.0  # seconds without a byte before a connection counts as lost
_CHUNK = 1 << 16
_PROGRESS_STEP = 0.002  # progress is reported in steps of this size, not once per chunk
_SPARE_BYTES = 16 << 20  # free space asked for beyond the files themselves
_one_download = threading.Lock()  # see download()

# ---- text for the user ----------------------------------------------------------
MSG_NETWORK = "ネットワークに接続できませんでした。接続を確認して、もう一度お試しください。"
MSG_INTERRUPTED = "ダウンロードが途中で切れました。接続を確認して、もう一度お試しください。"
MSG_HTTP = "ダウンロードできませんでした（HTTP {code}）。時間をおいて、もう一度お試しください。"
MSG_DISK_FULL = "ディスクの空き容量が足りません。約{megabytes}MBの空きを用意してから、もう一度お試しください。"
MSG_WRITE_FAILED = "音声モデルを保存できませんでした。保存先に書き込めるか確認してください。"
MSG_CHECKSUM = "ダウンロードしたデータが正しくありませんでした。もう一度お試しください。"
MSG_CANCELLED = "ダウンロードをキャンセルしました。"
MSG_REMOVE_FAILED = "ファイルが使用中の可能性があります。ハヤテを再起動してから、もう一度お試しください。"


@dataclass(frozen=True)
class ModelFile:
    name: str
    size: int
    sha256: str


ENCODER = ModelFile(
    "encoder-epoch-99-avg-1.int8.onnx", 154_670_139, "2c7bd08a8a99f9ddd0d9e458456577b1f6279214e51426f114f9eced44c54e1d"
)
DECODER = ModelFile(
    "decoder-epoch-99-avg-1.int8.onnx", 2_959_337, "8f0bff94d38797b03b762634ed03211a8e303d06cc4603cdd0cf4199d6eb1485"
)
JOINER = ModelFile(
    "joiner-epoch-99-avg-1.int8.onnx", 2_696_970, "49cc7ea1d3d35a40a27442db5e89996da64bf0e683a903dce76e99e57a12e4de"
)
TOKENS = ModelFile("tokens.txt", 45_754, "2c3ac659818a48a0c04010e0593bbc4d7c8a24a054340b01131499c05fd52def")
FILES: tuple[ModelFile, ...] = (ENCODER, DECODER, JOINER, TOKENS)


class ModelError(Exception):
    """The model could not be downloaded or removed; ``str()`` is a Japanese sentence for the user."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # "network" | "http" | "disk" | "checksum" | "cancelled"


def model_dir() -> Path:
    return app_dir() / "models" / "ja-reazonspeech-k2-v2"


def is_installed(dest: Path | None = None) -> bool:
    """True when the marker is there, every file still has its recorded size and the token table is intact.

    Sizes are cheap to check and catch a damaged download; the large files are not hashed.
    """
    try:
        folder = Path(dest) if dest is not None else model_dir()
        recorded = json.loads((folder / MARKER).read_text(encoding="utf-8"))["files"]
        sizes = all(recorded[f.name] == f.size and (folder / f.name).stat().st_size == f.size for f in FILES)
        return sizes and tokens_intact(folder)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def tokens_intact(folder: Path) -> bool:
    """Does the token table still have its published hash?

    Checked before every load (45 KB, well under a millisecond): sherpa-onnx ends the whole
    process, instead of raising, when one of its lines is malformed, and since the model is
    loaded at start-up the app would then die at every start.
    """
    try:
        return hashlib.sha256((Path(folder) / TOKENS.name).read_bytes()).hexdigest() == TOKENS.sha256
    except OSError:
        return False


def remove(dest: Path | None = None) -> None:
    """Delete the model. The marker goes first, so a half-removed model never counts as present."""
    try:
        folder = Path(dest) if dest is not None else model_dir()
        _clear(folder)
    except OSError as e:
        raise ModelError("disk", MSG_REMOVE_FAILED) from e


def download(
    progress: Callable[[float], None],
    cancelled: Callable[[], bool],
    *,
    url: str = ARCHIVE_URL,
    dest: Path | None = None,
    timeout: float = TIMEOUT,
) -> None:
    """Fetch the archive and keep the model files; blocks, so call it from a worker thread.

    ``progress`` receives 0.0 .. 1.0 (by compressed bytes read) and ``cancelled`` is asked
    before every read. Raises ``ModelError``; after a failure nothing is left in ``dest``.

    One download at a time per process: a cancelled run can stay stuck in a read for up to
    ``timeout`` (a stalled connection outlives the voice input that started it), and when it
    wakes up it removes its files, which must not be the files of the run that followed it.
    """
    folder = Path(dest) if dest is not None else model_dir()
    with _one_download:
        _download(folder, url, progress, cancelled, timeout)


def _download(folder: Path, url: str, progress: Callable[[float], None], cancelled: Callable[[], bool], timeout: float) -> None:
    if is_installed(folder):
        progress(1.0)
        return
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _clear(folder, keep_folder=True)  # leftovers of a run that was killed
        free = shutil.disk_usage(folder).free
    except OSError as e:
        raise _disk_error(e) from e
    try:
        if free < _space_needed():
            raise _disk_full()
        _fetch(url, folder, progress, cancelled, timeout)
        _install(folder)
    except BaseException:
        try:
            _clear(folder)
        except OSError:
            pass  # the next download clears again before it starts
        raise
    progress(1.0)


# ------------------------------------------------------------------- internals
class _Body:
    """The HTTP body as ``tarfile`` reads it: counts bytes, reports progress, obeys cancel.

    Everything that can go wrong on the network side becomes a ``ModelError`` here, so the
    caller can tell it apart from damaged data and from a failing disk.
    """

    def __init__(
        self, response: IO[bytes], length: int | None, progress: Callable[[float], None], cancelled: Callable[[], bool]
    ):
        self._response = response
        self._length = length  # what the server announced; None when it did not say
        self._progress = progress
        self._cancelled = cancelled
        self._count = 0
        self._reported = 0.0

    def read(self, size: int = -1) -> bytes:
        if self._cancelled():
            raise ModelError("cancelled", MSG_CANCELLED)
        try:
            data = self._response.read(size)
        except (OSError, http.client.HTTPException) as e:  # timeout, reset, TLS, short chunked body
            raise ModelError("network", MSG_INTERRUPTED) from e
        if not data and size != 0 and self._length is not None and self._count < self._length:
            raise ModelError("network", MSG_INTERRUPTED)  # the server closed before the announced length
        self._count += len(data)
        fraction = min(self._count / (self._length or ARCHIVE_BYTES), 0.999)  # 1.0 only once installed
        if fraction - self._reported >= _PROGRESS_STEP:
            self._reported = fraction
            self._progress(fraction)
        return data


def _fetch(url: str, folder: Path, progress: Callable[[float], None], cancelled: Callable[[], bool], timeout: float) -> None:
    """Stream the archive and write the wanted members as verified ``*.part`` files."""
    wanted = {f.name: f for f in FILES}
    request = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{__version__}"})
    try:
        # The default opener follows the system proxy settings and trusts the system certificates.
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise ModelError("http", MSG_HTTP.format(code=e.code)) from e
    except (OSError, http.client.HTTPException) as e:  # URLError is an OSError
        raise ModelError("network", MSG_NETWORK) from e
    with response:
        announced = response.headers.get("Content-Length", "")
        body = _Body(response, int(announced) if announced.isdigit() else None, progress, cancelled)
        try:
            with tarfile.open(fileobj=body, mode="r|bz2", bufsize=_CHUNK) as archive:
                for member in archive:
                    spec = wanted.get(posixpath.basename(member.name))
                    if spec is None or not member.isfile():
                        continue
                    source = archive.extractfile(member)
                    if member.size != spec.size or source is None:
                        raise ModelError("checksum", MSG_CHECKSUM)
                    _extract(source, spec, folder / (spec.name + PART))
                    del wanted[spec.name]
                    if not wanted:
                        break  # the rest of the archive is not needed
        except (tarfile.TarError, EOFError) as e:  # not a bzip2 tar archive, or it ends too early
            raise ModelError("checksum", MSG_CHECKSUM) from e
    if wanted:
        raise ModelError("checksum", MSG_CHECKSUM)


def _extract(source: IO[bytes], spec: ModelFile, part: Path) -> None:
    digest = hashlib.sha256()
    written = 0
    try:
        with open(part, "wb") as out:
            while chunk := source.read(_CHUNK):
                digest.update(chunk)
                written += out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except OSError as e:  # reading raises ModelError or TarError, so this is the disk
        raise _disk_error(e) from e
    if written != spec.size or digest.hexdigest() != spec.sha256:
        raise ModelError("checksum", MSG_CHECKSUM)


def _install(folder: Path) -> None:
    """Give the verified files their names and write the marker last."""
    try:
        for f in FILES:
            os.replace(folder / (f.name + PART), folder / f.name)
        marker = folder / (MARKER + PART)
        marker.write_text(json.dumps({"files": {f.name: f.size for f in FILES}}), encoding="utf-8")
        os.replace(marker, folder / MARKER)
    except OSError as e:
        raise _disk_error(e) from e


def _clear(folder: Path, *, keep_folder: bool = False) -> None:
    names = [MARKER, *(f.name for f in FILES)]
    for name in (*names, *(name + PART for name in names)):
        (folder / name).unlink(missing_ok=True)
    if not keep_folder:
        try:
            folder.rmdir()
        except OSError:
            pass  # absent, or it holds something that is not ours


def _space_needed() -> int:
    """Free bytes a download asks for: the kept files and some room to spare."""
    return sum(f.size for f in FILES) + _SPARE_BYTES


def _disk_full() -> ModelError:
    megabytes = math.ceil(_space_needed() / 1e7) * 10  # what the check asks for, rounded up to 10 MB
    return ModelError("disk", MSG_DISK_FULL.format(megabytes=megabytes))


def _disk_error(e: OSError) -> ModelError:
    full = e.errno == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112)  # ERROR_(HANDLE_)DISK_FULL
    return _disk_full() if full else ModelError("disk", MSG_WRITE_FAILED)
