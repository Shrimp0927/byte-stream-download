"""The player that takes over when Qt can't decode a movie."""

import asyncio
import io
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import av
import numpy as np
import pytest
from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QMediaPlayer, QVideoFrame, QVideoFrameFormat
from PySide6.QtWidgets import QApplication
from test_app import FakeSession, clip, qt, window  # noqa: F401 (fixtures)

from byte_stream import software_player
from byte_stream.download import BLOCK, Download
from byte_stream.media_server import MediaServer
from byte_stream.software_player import Decoder, HttpFile, SoftwarePlayer, to_qt

SECONDS = 3
RATE = 25


def make(path: Path, pixels: str, width: int, sound: list[str]) -> str:
    """Each picture is a little brighter than the one before, so its brightness
    tells which one it is. From left to right it gets brighter too."""
    unit = 4 if "10" in pixels else 1
    source = f"color=black:d={SECONDS}:s={width}x180:r={RATE},format={pixels}"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi"]
        + ["-i", f"{source},geq=lum='{unit}*(20+2*N+X/16)':cb={unit * 128}:cr={unit * 128}"]
        + sound
        + ["-c:v", "libsvtav1", "-preset", "12", "-crf", "20", "-g", "25", str(path)],
        check=True,
        capture_output=True,
        timeout=40,
    )
    return str(path)


@pytest.fixture(scope="session")
def clips(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    if "libsvtav1" not in subprocess.run(["ffmpeg", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("needs ffmpeg with libsvtav1")
    folder = tmp_path_factory.mktemp("av1")
    tone = ["-f", "lavfi", "-i", f"sine=d={SECONDS}:r=48000", "-c:a", "libopus"]
    return SimpleNamespace(
        stereo=make(folder / "stereo.mkv", "yuv420p", 320, [*tone, "-ac", "2"]),
        surround=make(folder / "surround.mkv", "yuv420p10le", 322, [*tone, "-ac", "6"]),
        silent=make(folder / "silent.mkv", "yuv420p", 322, []),
    )


class Served:
    """A real media server on its own thread. Blocks from `stall_at` on never arrive."""

    def __init__(self, path: Path, folder: Path, stall_at: int | None = None):
        data = path.read_bytes()

        async def fetch(index, _urgent):
            if stall_at is not None and index >= stall_at:
                await asyncio.Event().wait()
            return data[index * BLOCK : (index + 1) * BLOCK]

        async def start():
            self.download = Download(folder / "copy", len(data))
            self.download.connect(fetch)
            self.server = MediaServer(self.download, path.name)
            return await self.server.start()

        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.url = self._run(start())

    def _run(self, work):
        return asyncio.run_coroutine_threadsafe(work, self.loop).result(5)

    def close(self):
        self._run(self.server.close())
        self._run(self.download.close())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


@pytest.fixture
def serve(tmp_path):
    served = []

    def start(path, **options):
        served.append(Served(Path(path), tmp_path, **options))
        return served[-1].url

    yield start
    for one in served:
        one.close()


@pytest.fixture
def big(tmp_path):
    path = tmp_path / "big.mkv"
    path.write_bytes(np.random.default_rng(1).bytes(3 * BLOCK + 777))
    return path


def wait(condition, seconds=5.0):
    end = time.time() + seconds
    while not condition():
        assert time.time() < end, "took too long"
        time.sleep(0.005)


@pytest.fixture
def decode():
    made = []

    def start(source: str, at: float = 0.0) -> Decoder:
        decoder = Decoder(QUrl(source) if source.startswith("http") else QUrl.fromLocalFile(source), at)
        made.append(decoder)
        decoder.start()
        return decoder

    yield start
    for decoder in made:
        decoder.stop()


def luma(picture: QVideoFrame) -> np.ndarray:
    """The brightness of a Qt picture, without padding."""
    wide = picture.pixelFormat() == QVideoFrameFormat.Format_YUV420P10
    assert picture.map(QVideoFrame.ReadOnly)
    stride = picture.bytesPerLine(0)
    data = np.frombuffer(picture.bits(0), np.uint8)[: stride * picture.height()].reshape(-1, stride)
    data = data[:, : picture.width() * (2 if wide else 1)].copy()
    picture.unmap()
    return data.view(np.uint16) if wide else data


def number(picture: QVideoFrame) -> float:
    """Which picture of a clip this is, going by its brightness."""
    unit = 4 if picture.pixelFormat() == QVideoFrameFormat.Format_YUV420P10 else 1
    middle = picture.width() // 2
    return (luma(picture)[80:100, middle - 8 : middle + 8].mean() / unit - 20 - middle / 16) / 2


# ---- HttpFile


def test_http_file_reads_and_seeks(serve, big):
    data = big.read_bytes()
    file = HttpFile(serve(big))
    assert file.read(10) == data[:10] and file.tell() == 10
    assert file.seek(-5, io.SEEK_END) == len(data) - 5
    assert file.read(100) == data[-5:]
    assert file.read(100) == b""
    assert file.seek(BLOCK - 3) == BLOCK - 3
    assert file.seek(1, io.SEEK_CUR) == BLOCK - 2
    got = b""
    while more := file.read(50_000):
        got += more
    assert got == data[BLOCK - 2 :]
    assert file.seek(0, io.SEEK_END) == len(data)
    file.abort()


def test_abort_ends_a_waiting_read(serve, big):
    file = HttpFile(serve(big, stall_at=1))
    file.seek(BLOCK)
    ended = []

    def read():
        try:
            file.read(10)
        except Exception as error:
            ended.append(error)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    time.sleep(0.2)
    assert thread.is_alive()
    file.abort()
    thread.join(1)
    assert not thread.is_alive() and isinstance(ended[0], OSError)
    with pytest.raises(OSError):
        file.read(10)


def test_a_movie_that_is_not_there(serve, big):
    with pytest.raises(OSError):
        HttpFile(serve(big) + "x")


# ---- Decoder


@pytest.mark.parametrize("name", ["stereo", "surround", "silent"])
@pytest.mark.parametrize("at, first", [(0, 0), (1.5, 37), (SECONDS, SECONDS * RATE - 1)])
def test_first_picture_is_the_one_at_the_start(clips, decode, name, at, first):
    decoder = decode(getattr(clips, name), at)
    wait(lambda: decoder.pictures or decoder.done)
    assert not decoder.error
    picture = decoder.pictures[0]
    assert number(picture) == pytest.approx(first, abs=0.6)
    assert picture.startTime() / 1e6 == pytest.approx(first / RATE, abs=0.01)
    assert decoder.duration == pytest.approx(SECONDS, abs=0.1)


def test_decodes_all_pictures_in_order(clips, serve, decode):
    decoder = decode(serve(clips.stereo))
    numbers = []

    def drain():
        while decoder.pictures:
            numbers.append(number(decoder.pictures.popleft()))
        decoder.sounds.clear()
        return decoder.done and not decoder.pictures

    wait(drain)
    assert not decoder.error
    assert np.allclose(numbers, range(SECONDS * RATE), atol=0.6)


@pytest.mark.parametrize("name", ["stereo", "surround"])
@pytest.mark.parametrize("at", [0, 1.503])
def test_sound_begins_at_the_start(clips, decode, name, at):
    decoder = decode(getattr(clips, name), at)
    wait(lambda: len(decoder.sounds) > 10)
    parts = list(decoder.sounds)[:10]
    assert parts[0][0] == pytest.approx(at, abs=0.01)
    assert all(part.shape[1] == 2 and part.dtype == np.float32 for _, part in parts)
    for (start, part), (following, _) in zip(parts, parts[1:]):
        assert following == pytest.approx(start + len(part) / software_player.SOUND_RATE, abs=0.002)
    assert np.abs(parts[5][1]).max() > 0.01


def test_decodes_only_a_little_ahead(clips, decode):
    decoder = decode(clips.silent)
    wait(lambda: len(decoder.pictures) >= software_player.PICTURES)
    time.sleep(0.2)
    assert len(decoder.pictures) <= software_player.MOST_PICTURES and not decoder.done


def test_stop_ends_the_thread(clips, decode):
    decoder = decode(clips.stereo)
    wait(lambda: decoder.pictures)
    decoder.stop()
    decoder.join(1)
    assert not decoder.is_alive() and not decoder.error


def test_stop_ends_the_thread_while_the_movie_stalls(clips, serve, decode):
    decoder = decode(serve(clips.stereo, stall_at=0))
    wait(lambda: decoder._file)
    time.sleep(0.1)
    assert not decoder.done
    decoder.stop()
    wait(lambda: decoder.done, 1)
    assert not decoder.error


def test_stop_while_still_connecting(clips, serve, decode, monkeypatch):
    """Two quick seeks: the first decoder is stopped before its file is open."""
    connecting, go = threading.Event(), threading.Event()

    class Slow(HttpFile):
        def __init__(self, url):
            super().__init__(url)
            connecting.set()
            go.wait(5)

    monkeypatch.setattr(software_player, "HttpFile", Slow)
    decoder = decode(serve(clips.stereo, stall_at=0))
    assert connecting.wait(5)
    decoder.stop()
    go.set()
    try:
        wait(lambda: decoder.done, 1)
    finally:
        decoder.stop()


def test_broken_file_is_an_error(tmp_path, decode):
    junk = tmp_path / "junk.mkv"
    junk.write_bytes(b"nope" * 9999)
    decoder = decode(str(junk))
    wait(lambda: decoder.done)
    assert decoder.error and not decoder.pictures


# ---- to_qt


@pytest.mark.parametrize("name, bits", [("silent", 8), ("surround", 10)])
def test_to_qt_keeps_the_pixels(clips, name, bits):
    with av.open(getattr(clips, name)) as movie:
        frame = next(movie.decode(video=0))
    picture = to_qt(frame, 1.0, 0.04)
    kind = QVideoFrameFormat.Format_YUV420P10 if bits == 10 else QVideoFrameFormat.Format_YUV420P
    assert picture.pixelFormat() == kind and (picture.width(), picture.height()) == (322, 180)
    assert (picture.startTime(), picture.endTime()) == (1_000_000, 1_040_000)
    size = 2 if bits == 10 else 1
    assert picture.map(QVideoFrame.ReadOnly)
    for index, plane in enumerate(frame.planes):
        width = plane.width * size
        stride = picture.bytesPerLine(index)
        made = np.frombuffer(picture.bits(index), np.uint8)[: stride * plane.height].reshape(-1, stride)
        real = np.frombuffer(plane, np.uint8).reshape(-1, plane.line_size)
        assert np.array_equal(made[:, :width], real[:, :width])
    picture.unmap()


# ---- In the app


def until(condition, seconds=5.0):
    """Not with QTest.qWait: it keeps all other Python threads waiting, and one
    of them decodes the movie. The app's own event loop doesn't."""
    end = time.time() + seconds
    while not condition():
        assert time.time() < end, "took too long"
        QApplication.processEvents()
        time.sleep(0.002)


def run_for(seconds):
    end = time.time() + seconds
    until(lambda: time.time() > end)


def open_movie(window, path):
    window.home.opened.emit(path)
    until(lambda: window.movie.duration and window.movie.settled and window.follower)


def shown(window) -> float:
    return number(window.movie._output.property("videoSink").videoFrame())


def test_av1_in_the_app(window, clips, clip):  # noqa: F811
    open_movie(window, clips.stereo)
    movie, session = window.movie, window.session
    assert isinstance(movie._player, SoftwarePlayer)
    assert movie.duration == pytest.approx(SECONDS, abs=0.1)
    assert shown(window) == pytest.approx(0, abs=0.6)

    # Plays in real time.
    session.act("play")
    until(lambda: movie.running and movie.position > 0.2)
    began, start = time.time(), movie.position
    until(lambda: movie.position > 1.6)
    assert time.time() - began == pytest.approx(movie.position - start, abs=0.2)
    assert shown(window) == pytest.approx(movie.position * RATE, abs=4)

    # Pauses.
    session.act("pause", movie.position)
    until(lambda: not movie.running)
    held = shown(window)
    run_for(0.15)
    assert shown(window) == pytest.approx(held, abs=1.6)

    # Jumps while paused.
    for target in (0.5, 2.0):
        window._seek(target)
        until(lambda: movie.position == target and movie.settled)
        until(lambda: abs(shown(window) - target * RATE) < 1.6, 1)
        assert not movie.running

    # Jumps while playing.
    session.act("play")
    until(lambda: movie.running and movie.position > 2.1)
    window._seek(1.0)
    until(lambda: movie.running and 1.1 < movie.position < 1.8)
    assert shown(window) == pytest.approx(movie.position * RATE, abs=4)
    assert not session.count("stall")

    # Reaches the end once.
    pauses = session.count("pause")
    window._seek(SECONDS - 0.4)
    until(lambda: movie.at_end)
    until(lambda: not session.state.playing)
    run_for(0.3)
    assert session.count("pause") == pauses + 1
    assert movie.position == movie.duration and not movie.running
    assert shown(window) == pytest.approx(SECONDS * RATE - 1, abs=0.6)

    # Starts over.
    window._toggle_play()
    assert session.calls[-1] == ("play", 0.0)
    until(lambda: movie.running and 0.1 < movie.position < 1)

    # An ordinary movie is for Qt again.
    window._go_home()
    assert movie._software_player.playbackState() == QMediaPlayer.StoppedState
    open_movie(window, clip)
    assert movie._player is movie._qt_player and movie.duration == pytest.approx(6, abs=0.1)
    window.session.act("play")
    until(lambda: movie.running and movie.position > 0.2)


def test_av1_that_is_still_arriving(window, clips, serve):  # noqa: F811
    url = serve(clips.surround)
    size = Path(clips.surround).stat().st_size
    window.session.host = lambda path: (
        window.session.emit("opened", {"role": "host", "name": "x", "size": size, "url": url}),
        window.session.update(epoch=1),
    )
    open_movie(window, clips.surround)
    assert isinstance(window.movie._player, SoftwarePlayer)
    window.session.act("play")
    until(lambda: window.movie.running and window.movie.position > 0.5)
    assert shown(window) == pytest.approx(window.movie.position * RATE, abs=4)


def test_movie_nobody_can_decode(window, clips, tmp_path):  # noqa: F811
    """The file says AV1, but what's inside is noise."""
    broken = tmp_path / "broken.mkv"
    data = Path(clips.silent).read_bytes()
    with av.open(clips.silent) as movie:
        for packet in movie.demux(video=0):
            if packet.size:
                data = data.replace(bytes(packet), b"\xff" * packet.size)
    broken.write_bytes(data)
    window.home.opened.emit(str(broken))
    until(lambda: "can't be played" in window.home.message.text())
    assert window.pages.currentWidget() is window.home and window.session.count("leave")
