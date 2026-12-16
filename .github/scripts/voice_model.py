"""Get the real speech model for the voice tests: the files the app keeps plus the recorded clips.

usage: voice_model.py key                            print key=... for $GITHUB_OUTPUT
       voice_model.py fetch FOLDER [--from ARCHIVE]   extract the model into FOLDER
       voice_model.py check FOLDER                    verify a folder restored from the cache

The tests read the folder named by HAYATE_VOICE_TEST_MODEL: the four model files the app
downloads (FILES in hayate/voice/models.py) and the archive's test_wavs (five recorded clips
and their transcript). The 713 MB archive at ARCHIVE_URL is streamed and never stored, as in
the app, and every model file is checked against its SHA-256 before the folder is used.
``--from`` reads a local copy of the archive instead (for trying this out). ``check`` verifies
a folder again (the same SHA-256 and clips), for one restored from the cache.

The cache key names the archive URL and the expected files, so a change of model in
models.py fetches anew while unchanged runs restore the folder from the cache.
"""

from __future__ import annotations

import hashlib
import http.client
import re
import shutil
import sys
import tarfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from hayate.voice import models  # noqa: E402  (standard library only)

LAYOUT = "model files + test_wavs, v1"  # change when this script extracts something else
CLIP = re.compile(r"test_wavs/[A-Za-z0-9_.-]+")
ATTEMPTS = 3
PAUSE = 20.0  # seconds between attempts
TIMEOUT = 60.0  # seconds without a byte before the connection counts as lost


def cache_key() -> str:
    spec = "\n".join([LAYOUT, models.ARCHIVE_URL, *(f"{f.name} {f.size} {f.sha256}" for f in models.FILES)])
    return "voice-model-" + hashlib.sha256(spec.encode("utf-8")).hexdigest()[:24]


def _extract(source, folder: Path) -> dict[str, str]:
    """Write the wanted members of the archive stream into ``folder``; returns name -> SHA-256."""
    wanted = {f.name for f in models.FILES}
    hashes: dict[str, str] = {}
    with tarfile.open(fileobj=source, mode="r|bz2") as archive:
        for member in archive:
            if not member.isfile():
                continue
            name = member.name.split("/", 1)[1] if "/" in member.name else member.name  # below the top folder
            if name not in wanted and not CLIP.fullmatch(name):
                continue
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            reader = archive.extractfile(member)
            assert reader is not None
            with reader, open(target, "wb") as out:
                for chunk in iter(lambda: reader.read(1 << 20), b""):
                    digest.update(chunk)
                    out.write(chunk)
            hashes[name] = digest.hexdigest()
            print(f"  {name}: {target.stat().st_size:,} bytes", flush=True)
    return hashes


def _problems(hashes: dict[str, str]) -> list[str]:
    """What is wrong with a model folder, given name -> SHA-256 of its files (nothing when it is complete)."""
    problems = [
        f"{f.name}: {'missing' if f.name not in hashes else 'SHA-256 ' + hashes[f.name] + ', expected ' + f.sha256}"
        for f in models.FILES if hashes.get(f.name) != f.sha256
    ]
    clips = sorted(name for name in hashes if name.startswith("test_wavs/"))
    if "test_wavs/transcript.txt" not in hashes or sum(name.endswith(".wav") for name in clips) < 5:
        problems.append(f"test_wavs are not as expected (a transcript and five clips): {clips}")
    return problems


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check(folder: Path) -> int:
    started = time.monotonic()
    names = [f.name for f in models.FILES]
    clips = sorted(p.relative_to(folder).as_posix() for p in (folder / "test_wavs").glob("*") if p.is_file())
    hashes = {name: _sha256(folder / name) for name in [*names, *clips] if (folder / name).is_file()}
    problems = _problems(hashes)
    if problems:
        print(f"{folder} does not hold the model the app expects:\n  " + "\n  ".join(problems))
        return 1
    size = sum((folder / name).stat().st_size for name in hashes)
    print(f"model in {folder} verified in {time.monotonic() - started:.0f} s (restored from the cache): "
          f"{len(names)} model files, {len(clips)} files of test_wavs, {size:,} bytes")
    return 0


def fetch(folder: Path, local: Path | None) -> int:
    part = folder.with_name(folder.name + ".part")
    started = time.monotonic()
    hashes: dict[str, str] = {}
    for attempt in range(1, ATTEMPTS + 1):
        shutil.rmtree(part, ignore_errors=True)
        part.mkdir(parents=True)
        print(f"reading {local or models.ARCHIVE_URL} (attempt {attempt})", flush=True)
        try:
            if local is not None:
                with open(local, "rb") as source:
                    hashes = _extract(source, part)
            else:
                request = urllib.request.Request(models.ARCHIVE_URL, headers={"User-Agent": "hayate-ci"})
                with urllib.request.urlopen(request, timeout=TIMEOUT) as source:  # system proxy and certificates
                    hashes = _extract(source, part)
            break
        except (OSError, EOFError, tarfile.TarError, http.client.HTTPException) as e:
            print(f"  failed: {type(e).__name__}: {e}", flush=True)
            if attempt == ATTEMPTS or local is not None:
                return 1
            time.sleep(PAUSE)
    problems = _problems(hashes)
    clips = sorted(name for name in hashes if name.startswith("test_wavs/"))
    if problems:
        print("the archive does not hold the model the app expects:\n  " + "\n  ".join(problems))
        return 1
    shutil.rmtree(folder, ignore_errors=True)
    part.rename(folder)
    print(f"model ready in {folder} after {time.monotonic() - started:.0f} s: "
          f"{len(models.FILES)} model files verified, {len(clips)} files of test_wavs")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["key"]:
        print(f"key={cache_key()}")
        return 0
    if argv[:1] == ["fetch"] and len(argv) in (2, 4) and (len(argv) == 2 or argv[2] == "--from"):
        return fetch(Path(argv[1]).resolve(), Path(argv[3]) if len(argv) == 4 else None)
    if argv[:1] == ["check"] and len(argv) == 2:
        return check(Path(argv[1]).resolve())
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
