"""The speech model on disk: presence, removal and the streaming download.

The downloader is run against a local HTTP server that serves a small synthetic
``tar.bz2`` with the layout of the real archive (a top folder, the wanted files in another
order, larger look-alikes and other extras). One opt-in test fetches the real archive.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import socket
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from hayate.voice import models
from hayate.voice.models import ModelError, ModelFile

TOP = "sherpa-onnx-zipformer-ja-test"


def _blob(seed: int, size: int) -> bytes:
    return hashlib.shake_256(bytes([seed])).digest(size)  # does not compress: the archive stays large


CONTENT = {
    "encoder-epoch-99-avg-1.int8.onnx": _blob(1, 300_000),
    "decoder-epoch-99-avg-1.int8.onnx": _blob(2, 40_000),
    "joiner-epoch-99-avg-1.int8.onnx": _blob(3, 30_000),
    "tokens.txt": "\n".join(f"tok{i} {i}" for i in range(500)).encode(),
}
SMALL_FILES = tuple(ModelFile(name, len(data), hashlib.sha256(data).hexdigest()) for name, data in CONTENT.items())


def build_archive(content: dict[str, bytes] = CONTENT, *, leave_out: str | None = None) -> bytes:
    """Like the real archive: fp32 look-alikes around the int8 files, tokens early, clutter between."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:bz2") as archive:

        def add(name: str, data: bytes) -> None:
            info = tarfile.TarInfo(f"{TOP}/{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

        folder = tarfile.TarInfo(TOP)
        folder.type = tarfile.DIRTYPE
        archive.addfile(folder)
        link = tarfile.TarInfo(f"{TOP}/links/tokens.txt")  # same name, but not a file
        link.type = tarfile.SYMTYPE
        link.linkname = "../../../etc/passwd"
        archive.addfile(link)
        add("decoder-epoch-99-avg-1.onnx", _blob(10, 60_000))
        for name in ("joiner-epoch-99-avg-1.int8.onnx", "tokens.txt"):
            if name != leave_out:
                add(name, content[name])
        add("encoder-epoch-99-avg-1.onnx", _blob(11, 400_000))
        if leave_out != "decoder-epoch-99-avg-1.int8.onnx":
            add("decoder-epoch-99-avg-1.int8.onnx", content["decoder-epoch-99-avg-1.int8.onnx"])
        add("test_wavs/1.wav", _blob(12, 20_000))
        if leave_out != "encoder-epoch-99-avg-1.int8.onnx":
            add("encoder-epoch-99-avg-1.int8.onnx", content["encoder-epoch-99-avg-1.int8.onnx"])
        add("README.md", b"# model\n")
        add("joiner-epoch-99-avg-1.onnx", _blob(13, 50_000))
    return buffer.getvalue()


ARCHIVE = build_archive()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
        server: _Server = self.server  # type: ignore[assignment]
        server.requests.append(self.path)
        server.agents.append(self.headers.get("User-Agent", ""))
        body = server.pages.get(self.path.split("?")[0])
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/model.tar.bz2")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/truncated":  # announces everything, sends half, hangs up
            self.send_response(200)
            self.send_header("Content-Length", str(len(ARCHIVE)))
            self.end_headers()
            self.wfile.write(ARCHIVE[: len(ARCHIVE) // 2])
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
        elif self.path == "/flaky":  # hangs up halfway while flaky_left > 0, then serves the archive
            server.flaky_left -= 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(ARCHIVE)))
            self.end_headers()
            self.wfile.write(ARCHIVE if server.flaky_left < 0 else ARCHIVE[: len(ARCHIVE) // 2])
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
        elif self.path in ("/busy", "/proxy-auth"):
            self.send_error(503 if self.path == "/busy" else 407)
        elif self.path == "/stalled":  # sends a little and then nothing
            self.send_response(200)
            self.send_header("Content-Length", str(len(ARCHIVE)))
            self.end_headers()
            self.wfile.write(ARCHIVE[:5000])
            self.wfile.flush()
            server.release.wait(10)
        elif self.path == "/nolength":  # HTTP/1.0 style: the body ends when the connection does
            self.send_response(200)
            self.end_headers()
            self.wfile.write(ARCHIVE)
        elif self.path == "/slow":  # in pieces, so that a cancel arrives in the middle
            self.send_response(200)
            self.send_header("Content-Length", str(len(ARCHIVE)))
            self.end_headers()
            try:
                for start in range(0, len(ARCHIVE), 20_000):
                    self.wfile.write(ARCHIVE[start : start + 20_000])
                    self.wfile.flush()
                    time.sleep(0.01)
            except OSError:
                pass  # the client went away: that is the point
        elif body is None:
            self.send_error(404)
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[str] = []
        self.agents: list[str] = []
        self.release = threading.Event()
        self.flaky_left = 0
        self.pages: dict[str, bytes] = {
            "/model.tar.bz2": ARCHIVE,
            "/incomplete.tar.bz2": build_archive(leave_out="decoder-epoch-99-avg-1.int8.onnx"),
            "/portal": b"<html><body>Please sign in to the network</body></html>" * 50,
        }

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}{path}"


@pytest.fixture(scope="module")
def server():
    httpd = _Server()
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield httpd
    httpd.release.set()
    httpd.shutdown()
    httpd.server_close()
    thread.join(5)


@pytest.fixture(autouse=True)
def small_model(monkeypatch):
    monkeypatch.setattr(models, "FILES", SMALL_FILES)
    monkeypatch.setattr(models, "TOKENS", SMALL_FILES[3])
    monkeypatch.setattr(models, "RETRY_PAUSES", (0.0, 0.0))  # the retries without their waits


@pytest.fixture
def dest(tmp_path) -> Path:
    return tmp_path / "models" / "ja"


def never() -> bool:
    return False


def fetch(server: _Server, dest: Path, path: str = "/model.tar.bz2", **kwargs) -> list[float]:
    seen: list[float] = []
    models.download(seen.append, kwargs.pop("cancelled", never), url=server.url(path), dest=dest, **kwargs)
    return seen


def assert_nothing_left(dest: Path) -> None:
    assert not dest.exists() or list(dest.iterdir()) == []
    assert not models.is_installed(dest)


# ----------------------------------------------------------------- download
def test_download_keeps_only_the_wanted_files(server, dest):
    seen = fetch(server, dest)
    assert sorted(p.name for p in dest.iterdir()) == sorted([*CONTENT, models.MARKER])
    for name, data in CONTENT.items():
        assert (dest / name).read_bytes() == data
    assert models.is_installed(dest)
    assert seen == sorted(seen) and seen[-1] == 1.0 and seen[0] < 0.5 and len(seen) >= 4
    assert all(0.0 <= value <= 1.0 for value in seen)
    assert server.agents[-1].startswith("Hayate/")  # a generic client name, nothing about the user


def test_download_follows_redirects_as_github_does(server, dest):
    fetch(server, dest, "/redirect")
    assert models.is_installed(dest)


def test_download_without_a_content_length(server, dest):
    seen = fetch(server, dest, "/nolength")
    assert models.is_installed(dest) and seen[-1] == 1.0 and seen == sorted(seen)


def test_download_again_is_a_no_op(server, dest):
    fetch(server, dest)
    before = len(server.requests)
    assert fetch(server, dest) == [1.0]
    assert len(server.requests) == before


def test_download_replaces_the_leftovers_of_a_killed_run(server, dest):
    dest.mkdir(parents=True)
    (dest / "tokens.txt").write_bytes(b"half")
    (dest / ("encoder-epoch-99-avg-1.int8.onnx" + models.PART)).write_bytes(b"x" * 1000)
    fetch(server, dest)
    assert models.is_installed(dest)
    assert not list(dest.glob("*" + models.PART))


def test_cancel_leaves_nothing_behind(server, dest):
    seen: list[float] = []
    with pytest.raises(ModelError) as failure:
        models.download(seen.append, lambda: len(seen) >= 3, url=server.url("/slow"), dest=dest)
    assert failure.value.kind == "cancelled" and str(failure.value) == models.MSG_CANCELLED
    assert 3 <= len(seen) and seen[-1] < 1.0
    assert_nothing_left(dest)


def test_cancel_before_the_first_byte(server, dest):
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, cancelled=lambda: True)
    assert failure.value.kind == "cancelled"
    assert_nothing_left(dest)


def test_checksum_mismatch_is_refused(server, dest, monkeypatch):
    wrong = list(SMALL_FILES)
    wrong[0] = ModelFile(wrong[0].name, wrong[0].size, "0" * 64)
    monkeypatch.setattr(models, "FILES", tuple(wrong))
    with pytest.raises(ModelError) as failure:
        fetch(server, dest)
    assert failure.value.kind == "checksum" and str(failure.value) == models.MSG_CHECKSUM
    assert_nothing_left(dest)


def test_wrong_size_is_refused_before_it_is_written(server, dest, monkeypatch):
    wrong = list(SMALL_FILES)
    wrong[0] = ModelFile(wrong[0].name, wrong[0].size + 1, wrong[0].sha256)
    monkeypatch.setattr(models, "FILES", tuple(wrong))
    with pytest.raises(ModelError) as failure:
        fetch(server, dest)
    assert failure.value.kind == "checksum"
    assert_nothing_left(dest)


def test_archive_without_one_of_the_files(server, dest):
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/incomplete.tar.bz2")
    assert failure.value.kind == "checksum"
    assert_nothing_left(dest)


def test_a_web_page_instead_of_the_archive(server, dest):
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/portal")  # e.g. the sign-in page of a hotel network
    assert failure.value.kind == "checksum"
    assert_nothing_left(dest)


def test_http_error(server, dest):
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/gone")
    assert failure.value.kind == "http" and "404" in str(failure.value)
    assert_nothing_left(dest)


def test_dropped_connection(server, dest):
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/truncated")
    assert failure.value.kind == "network" and str(failure.value) == models.MSG_INTERRUPTED
    assert_nothing_left(dest)


def test_stalled_connection_times_out(server, dest):
    started = time.monotonic()
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/stalled", timeout=0.3)
    server.release.set()
    assert failure.value.kind == "network"
    assert time.monotonic() - started < 5
    assert_nothing_left(dest)


def test_a_dropped_connection_is_retried(server, dest):
    """A Wi-Fi drop at 90 % of a 713 MB download: it starts over by itself instead of failing."""
    server.flaky_left = 2  # two attempts break off, the third one succeeds
    before = server.requests.count("/flaky")
    seen = fetch(server, dest, "/flaky")
    assert models.is_installed(dest)
    assert server.requests.count("/flaky") - before == 3
    assert seen[-1] == 1.0 and seen.count(0.0) == 2  # the progress started over for each new attempt


def test_the_pause_before_a_retry_is_announced_after_the_bar_went_back(server, dest, monkeypatch):
    """V-DL-PAUSE: the caller hears of each pause when it begins, with its length, to tell the user."""
    monkeypatch.setattr(models, "RETRY_PAUSES", (0.05, 0.1))
    server.flaky_left = 2
    seen: list[tuple[str, float, float]] = []
    clock = time.monotonic
    models.download(
        lambda fraction: seen.append(("progress", fraction, clock())), never,
        url=server.url("/flaky"), dest=dest, retrying=lambda seconds: seen.append(("retrying", seconds, clock())),
    )
    assert models.is_installed(dest)
    retries = [index for index, event in enumerate(seen) if event[0] == "retrying"]
    assert [seen[index][1] for index in retries] == [0.05, 0.1]
    for index, pause in zip(retries, (0.05, 0.1)):
        assert seen[index - 1][:2] == ("progress", 0.0)  # the bar is back at the start when it is said
        following = seen[index + 1]  # the next attempt reports only after the pause
        assert following[0] == "progress" and following[2] - seen[index][2] >= pause * 0.9


def test_retries_end_after_two_more_attempts(server, dest):
    server.flaky_left = 10
    before = server.requests.count("/flaky")
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/flaky")
    assert failure.value.kind == "network" and str(failure.value) == models.MSG_INTERRUPTED
    assert server.requests.count("/flaky") - before == 3
    assert_nothing_left(dest)


def test_a_busy_server_is_retried_but_a_missing_file_is_not(server, dest):
    before = list(server.requests)
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/busy")
    assert failure.value.kind == "http" and "503" in str(failure.value)
    with pytest.raises(ModelError):
        fetch(server, dest, "/gone")
    with pytest.raises(ModelError):
        fetch(server, dest, "/portal")  # damaged data comes again the same way
    added = server.requests[len(before):]
    assert (added.count("/busy"), added.count("/gone"), added.count("/portal")) == (3, 1, 1)


def test_the_pause_before_a_retry_ends_at_once_on_cancel(server, dest, monkeypatch):
    monkeypatch.setattr(models, "RETRY_PAUSES", (30.0, 30.0))
    server.flaky_left = 1
    cancel = threading.Event()
    seen: list[float] = []

    def progress(fraction: float) -> None:
        seen.append(fraction)

    timer = threading.Timer(0.5, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(ModelError) as failure:
            models.download(progress, cancel.is_set, url=server.url("/flaky"), dest=dest)
    finally:
        timer.cancel()
    assert failure.value.kind == "cancelled"
    assert time.monotonic() - started < 5  # not the 30 s pause
    assert_nothing_left(dest)


def test_a_proxy_that_wants_a_password_is_named(server, dest):
    before = server.requests.count("/proxy-auth")
    with pytest.raises(ModelError) as failure:
        fetch(server, dest, "/proxy-auth")
    assert failure.value.kind == "proxy" and str(failure.value) == models.MSG_PROXY
    assert server.requests.count("/proxy-auth") - before == 1  # waiting will not help: no retry


def test_a_proxy_that_wants_a_password_for_https_is_named(dest, monkeypatch):
    """The real archive is https: the proxy refuses the tunnel (CONNECT), which urllib reports as URLError."""
    import urllib.request

    seen: list[bytes] = []
    proxy = socket.socket()
    proxy.bind(("127.0.0.1", 0))
    proxy.listen(5)

    def answer() -> None:
        while True:
            try:
                conn, _ = proxy.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\r\n\r\n" not in data and (chunk := conn.recv(4096)):
                    data += chunk
                seen.append(data.split(b"\r\n", 1)[0])
                conn.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=answer, daemon=True).start()
    address = f"http://127.0.0.1:{proxy.getsockname()[1]}"
    # Only this local fake proxy is used: nothing leaves the machine.
    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(urllib.request.ProxyHandler({"https": address, "http": address})))
    try:
        with pytest.raises(ModelError) as failure:
            models.download(lambda _f: None, never, url="https://example.invalid/model.tar.bz2", dest=dest, timeout=5)
    finally:
        proxy.close()
    assert failure.value.kind == "proxy" and str(failure.value) == models.MSG_PROXY
    assert seen == [b"CONNECT example.invalid:443 HTTP/1.1"]  # asked once, not retried
    assert_nothing_left(dest)


def test_the_pc_is_kept_awake_while_downloading(server, dest, monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(models, "_set_execution_state", lambda flags: calls.append(flags) or True)
    fetch(server, dest)
    assert calls == [models.ES_CONTINUOUS | models.ES_SYSTEM_REQUIRED, models.ES_CONTINUOUS]  # and given back after
    calls.clear()
    with pytest.raises(ModelError):
        fetch(server, dest / "other", "/gone")
    assert calls == [models.ES_CONTINUOUS | models.ES_SYSTEM_REQUIRED, models.ES_CONTINUOUS]  # also after a failure
    calls.clear()
    fetch(server, dest)  # already there: nothing to keep awake for
    assert calls == []


def test_keeping_awake_is_harmless_off_windows():
    if os.name == "nt":
        pytest.skip("off Windows only")
    assert models._set_execution_state(models.ES_CONTINUOUS) is False


def test_no_network(dest):
    with socket.socket() as probe:  # a port nobody listens on
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(ModelError) as failure:
        models.download(lambda _f: None, never, url=f"http://127.0.0.1:{port}/model.tar.bz2", dest=dest, timeout=2)
    assert failure.value.kind == "network" and str(failure.value) == models.MSG_NETWORK
    assert_nothing_left(dest)


def test_not_enough_disk_space_is_noticed_before_downloading(server, dest, monkeypatch):
    monkeypatch.setattr(models.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1_000_000))
    before = len(server.requests)
    with pytest.raises(ModelError) as failure:
        fetch(server, dest)
    assert failure.value.kind == "disk" and "空き容量" in str(failure.value)
    assert len(server.requests) == before
    assert_nothing_left(dest)


def test_disk_full_message_asks_for_what_the_check_needs(server, dest, monkeypatch):
    monkeypatch.setattr(models, "FILES", (models.ENCODER, models.DECODER, models.JOINER, models.TOKENS))  # the real sizes
    monkeypatch.setattr(models.shutil, "disk_usage", lambda _path: SimpleNamespace(free=170_000_000))
    with pytest.raises(ModelError) as failure:
        fetch(server, dest)
    assert failure.value.kind == "disk"
    asked = int(str(failure.value).split("約")[1].split("MB")[0])
    assert asked == 180  # 160 MB of files and 16 MiB to spare, rounded up: more than the 170 MB there are
    monkeypatch.setattr(models.shutil, "disk_usage", lambda _path: SimpleNamespace(free=asked * 1_000_000))
    monkeypatch.setattr(models, "_fetch", lambda *args: (_ for _ in ()).throw(ModelError("cancelled", models.MSG_CANCELLED)))
    with pytest.raises(ModelError) as failure:
        fetch(server, dest)
    assert failure.value.kind == "cancelled"  # with the space asked for, the check lets the download begin


def test_disk_full_while_writing(server, dest, monkeypatch):
    def full(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(models.os, "fsync", full)
    with pytest.raises(ModelError) as failure:
        fetch(server, dest)
    assert failure.value.kind == "disk" and "空き容量" in str(failure.value)
    assert_nothing_left(dest)


def test_destination_that_cannot_be_written(server, tmp_path):
    blocker = tmp_path / "models"
    blocker.write_text("a file where the folder should be")
    with pytest.raises(ModelError) as failure:
        fetch(server, blocker / "ja")
    assert failure.value.kind == "disk" and str(failure.value) == models.MSG_WRITE_FAILED


def test_messages_are_japanese_sentences():
    for name in dir(models):
        if name.startswith("MSG_"):
            text = getattr(models, name)
            assert text.endswith("。") and any("぀" <= ch <= "ヿ" for ch in text), name


# -------------------------------------------------------- presence / removal
def test_is_installed_needs_the_marker_and_every_file(server, dest):
    assert not models.is_installed(dest)
    fetch(server, dest)
    marker = (dest / models.MARKER).read_text(encoding="utf-8")

    (dest / "tokens.txt").write_bytes(b"short")
    assert not models.is_installed(dest)  # a file changed size
    (dest / "tokens.txt").write_bytes(CONTENT["tokens.txt"])
    assert models.is_installed(dest)

    (dest / models.MARKER).unlink()
    assert not models.is_installed(dest)  # the files alone are not enough
    (dest / models.MARKER).write_text("not json", encoding="utf-8")
    assert not models.is_installed(dest)
    (dest / models.MARKER).write_text("[]", encoding="utf-8")
    assert not models.is_installed(dest)
    (dest / models.MARKER).write_text(marker, encoding="utf-8")
    assert models.is_installed(dest)

    (dest / "joiner-epoch-99-avg-1.int8.onnx").unlink()
    assert not models.is_installed(dest)


def test_a_damaged_token_table_is_not_an_installed_model(server, dest):
    """sherpa-onnx ends the process on a malformed token line, so a same-size damage must count as missing."""
    fetch(server, dest)
    tokens = bytearray(CONTENT["tokens.txt"])
    tokens[len(tokens) // 3] ^= 0xFF
    (dest / "tokens.txt").write_bytes(bytes(tokens))
    assert not models.tokens_intact(dest) and not models.is_installed(dest)
    fetch(server, dest)  # so the next download replaces it
    assert models.tokens_intact(dest) and models.is_installed(dest)
    assert (dest / "tokens.txt").read_bytes() == CONTENT["tokens.txt"]


def test_a_cancelled_download_stuck_in_a_read_does_not_remove_the_next_one(server, dest, monkeypatch):
    """A voice input shut down during a stalled download leaves its thread behind; the next download must survive it."""
    release = threading.Event()
    monkeypatch.setattr(server, "release", release)
    stale_cancel = threading.Event()
    failures: list[BaseException] = []

    def run(path: str, cancelled) -> None:
        try:
            fetch(server, dest, path, cancelled=cancelled)
        except BaseException as e:  # noqa: BLE001 (collected for the asserts below)
            failures.append(e)

    stale = threading.Thread(target=run, args=("/stalled", stale_cancel.is_set))
    stale.start()
    deadline = time.monotonic() + 5
    while "/stalled" not in server.requests and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)  # it is now waiting for bytes that do not come
    stale_cancel.set()
    fresh = threading.Thread(target=run, args=("/model.tar.bz2", never))
    fresh.start()
    time.sleep(0.3)
    assert fresh.is_alive() and not models.is_installed(dest)  # it waits for the stale run to clean up
    release.set()  # the stalled read returns; the stale run notices its cancel and removes its files
    stale.join(10)
    fresh.join(10)
    assert not stale.is_alive() and not fresh.is_alive()
    assert [getattr(e, "kind", type(e).__name__) for e in failures] == ["cancelled"]
    assert models.is_installed(dest)
    assert sorted(p.name for p in dest.iterdir()) == sorted([*CONTENT, models.MARKER])


def test_marker_of_another_model_version_does_not_count(server, dest, monkeypatch):
    fetch(server, dest)
    grown = list(SMALL_FILES)
    grown[1] = ModelFile(grown[1].name, grown[1].size + 7, grown[1].sha256)
    monkeypatch.setattr(models, "FILES", tuple(grown))
    assert not models.is_installed(dest)


def test_remove(server, dest):
    fetch(server, dest)
    models.remove(dest)
    assert not dest.exists() and not models.is_installed(dest)
    models.remove(dest)  # nothing there: fine


def test_remove_leaves_foreign_files_alone(server, dest):
    fetch(server, dest)
    (dest / "notes.txt").write_text("mine")
    models.remove(dest)
    assert [p.name for p in dest.iterdir()] == ["notes.txt"]


def test_remove_reports_a_file_that_cannot_be_deleted(server, dest, monkeypatch):
    fetch(server, dest)
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "tokens.txt":
            raise PermissionError(errno.EACCES, "in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(ModelError) as failure:
        models.remove(dest)
    assert failure.value.kind == "disk" and str(failure.value) == models.MSG_REMOVE_FAILED
    assert not models.is_installed(dest)  # the marker went first


def test_model_dir_is_inside_the_app_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HAYATE_HOME", str(tmp_path / "home"))
    assert models.model_dir() == tmp_path / "home" / "models" / "ja-reazonspeech-k2-v2"
    assert not models.is_installed()
    models.remove()  # nothing there: no error


# ------------------------------------------------------------ the real model
def test_real_model_description(monkeypatch):
    monkeypatch.undo()  # the real FILES
    assert [f.name for f in models.FILES] == [
        "encoder-epoch-99-avg-1.int8.onnx", "decoder-epoch-99-avg-1.int8.onnx", "joiner-epoch-99-avg-1.int8.onnx", "tokens.txt",
    ]
    assert sum(f.size for f in models.FILES) == 160_372_200
    assert all(len(f.sha256) == 64 and int(f.sha256, 16) >= 0 for f in models.FILES)
    assert models.ARCHIVE_URL.startswith("https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/")
    assert models.ARCHIVE_URL.endswith(".tar.bz2")


@pytest.mark.skipif(not os.environ.get("HAYATE_VOICE_TEST_MODEL"), reason="set HAYATE_VOICE_TEST_MODEL to the extracted model directory")
def test_description_matches_the_files_of_the_official_archive(monkeypatch):
    monkeypatch.undo()
    folder = Path(os.environ["HAYATE_VOICE_TEST_MODEL"])
    for f in models.FILES:
        data = (folder / f.name).read_bytes()
        assert len(data) == f.size, f.name
        assert hashlib.sha256(data).hexdigest() == f.sha256, f.name


@pytest.mark.skipif(not os.environ.get("HAYATE_VOICE_TEST_DOWNLOAD"), reason="set HAYATE_VOICE_TEST_DOWNLOAD=1 to fetch the real 713 MB archive")
def test_real_download(tmp_path, monkeypatch, capsys):
    """Fetches the official archive from GitHub; HAYATE_VOICE_TEST_DOWNLOAD_DIR keeps the result."""
    monkeypatch.undo()
    folder = Path(os.environ.get("HAYATE_VOICE_TEST_DOWNLOAD_DIR") or tmp_path) / "ja-reazonspeech-k2-v2"
    models.remove(folder)
    seen: list[float] = []
    started = time.monotonic()
    models.download(seen.append, never, dest=folder)
    seconds = time.monotonic() - started
    assert models.is_installed(folder)
    assert sorted(p.name for p in folder.iterdir()) == sorted([*(f.name for f in models.FILES), models.MARKER])
    for f in models.FILES:  # hashed again, independently of the downloader
        assert hashlib.sha256((folder / f.name).read_bytes()).hexdigest() == f.sha256, f.name
    assert seen == sorted(seen) and seen[-1] == 1.0 and len(seen) > 100
    with capsys.disabled():
        print(f"\nreal download: {seconds:.0f} s, {len(seen)} progress steps, four files verified in {folder}")
