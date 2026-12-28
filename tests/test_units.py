import asyncio
import time

import pytest

from byte_stream import code
from byte_stream.download import BLOCK, Download
from byte_stream.media_server import MediaServer, parse_range
from byte_stream.playback import Playback, makes_sense
from byte_stream.sync import Buffer, Follower, Player, State


def test_codes_survive_retyping_and_reject_typos():
    made = code.create()
    assert code.key(f" {made.upper().replace('-', ' ')}\n", "host") == code.key(made, "host")
    assert code.key(made, "host") != code.key(made, "guest")
    assert code.normalize(made[1:]) is None
    assert code.normalize("https://example.com/watch") is None
    assert len({code.create() for _ in range(100)}) == 100


@pytest.mark.parametrize("header, expected", [
    ("", (0, 100)), ("Range: bytes=10-\r\n", (10, 100)), ("range: bytes=10-19\r\n", (10, 20)),
    ("Range: bytes=10-500\r\n", (10, 100)), ("Range: bytes=-5\r\n", (95, 100)),
    ("Range: bytes=100-\r\n", None), ("Range: bytes=-0\r\n", None),
])
def test_ranges(header, expected):
    assert parse_range(f"GET / HTTP/1.1\r\n{header}\r\n", 100) == expected


def test_playback_waits_for_everyone():
    room = Playback()
    room.join()
    room.act("guest", "play", None)
    assert not room.state().running
    assert room.ready("host", 0) and not room.ready("host", 0)
    assert not room.state().running
    room.ready("guest", 0, lead=0.1)
    state = room.state()
    assert state.running and state.at > time.time()
    assert state.now(state.at + 5) == pytest.approx(5)


def test_a_seek_makes_everyone_wait_again_and_ignores_old_reports():
    room = Playback()
    room.join()
    room.act("host", "seek", 42)
    assert not room.ready("guest", 0)
    assert room.state().waiting == ("guest", "host") and room.state().position == 42


def test_a_stall_resumes_from_where_the_slow_side_stopped():
    room = Playback()
    room.ready("host", 0)
    room.act("host", "play", None)
    assert room.stall("host", 0, 7.5)
    assert not room.state().running and room.state().playing and room.state().position == 7.5


def test_the_movie_pauses_when_the_friend_is_gone():
    room = Playback()
    room.join()
    room.ready("host", 0), room.ready("guest", 0)
    room.act("host", "play", None)
    room.leave()
    assert not room.state().playing and room.state().waiting == ()


@pytest.mark.parametrize("who", ["host", "guest"])
def test_another_audio_track_starts_everyone_again_from_the_same_spot(who):
    room = Playback()
    room.join()
    room.act("host", "seek", 42)
    room.act("host", "play", None)
    room.ready("host", 1), room.ready("guest", 1)
    assert room.state().running and room.state().audio is None
    room.act(who, "audio", 1.0)
    state = room.state()
    assert state.audio == 1 and isinstance(state.audio, int)
    assert (state.epoch, state.count, state.actor, state.action) == (2, 3, who, "audio")
    assert state.playing and not state.running and state.waiting == ("guest", "host")
    assert state.position == pytest.approx(42, abs=0.1)
    assert not room.ready("host", 1)
    room.ready("host", 2), room.ready("guest", 2)
    assert room.state().running


def test_another_audio_track_does_not_start_a_paused_movie():
    room = Playback()
    room.act("host", "pause", 7.5)
    room.act("host", "audio", 0)
    assert (room.state().audio, room.state().playing, room.state().position) == (0, False, 7.5)


def test_the_audio_track_stays_until_someone_chooses_another():
    room = Playback()
    room.join()
    room.act("guest", "audio", 2)
    room.act("host", "seek", 10)
    room.act("host", "play", None)
    room.leave()
    room.join(back=True)
    assert room.state().audio == 2
    room.act("host", "audio", 0)
    assert room.state().audio == 0


@pytest.mark.parametrize("action, position, expected", [
    ("audio", 0, True), ("audio", 1, True), ("seek", 4.5, True), ("play", None, True), ("pause", 3, True),
    ("audio", None, False), ("seek", None, False), ("audio", -1, False), ("audio", float("nan"), False),
    ("audio", float("inf"), False), ("play", -1, False), ("subtitles", 1, False), (None, 1, False),
])
def test_what_makes_sense(action, position, expected):
    assert makes_sense(action, position) is expected


MOVIE = 100_000_000  # bytes, 100 s


def follower(**state):
    f = Follower("guest", MOVIE)
    f.state = State(**state)
    f.step(0, Player(0, 100, False))
    return f


def test_follower_seeks_first_then_reports_ready():
    f = Follower("guest", MOVIE)
    assert f.step(0, Player(0, 100, True)) .seek is None
    f.state = State(position=30, epoch=1, waiting=("guest",))
    assert f.step(0, Player(0, 100, True)).seek == 30
    assert not f.step(0, Player(0, 100, False)).ready
    assert f.step(0, Player(30, 100, True)).ready


def test_follower_seeks_in_place_for_another_audio_track():
    f = follower(playing=True, running=True, position=30, epoch=1, count=1)
    f.state = State(playing=True, position=30, epoch=2, count=2, audio=1, waiting=("guest", "host"))
    assert f.step(0, Player(30, 100, True)).seek == 30
    assert f.step(0, Player(30, 100, True)).ready


def test_follower_wants_a_bigger_cushion_on_a_slow_connection():
    f = follower(waiting=("guest",))
    here = Player(0, 100, True)
    assert f.step(0, here, Buffer(4_000_000, False, 5_000_000)).ready
    assert not f.step(0, here, Buffer(4_000_000, False, 800_000)).ready
    assert f.step(0, here, Buffer(20_000_000, False, 800_000)).ready
    assert f.step(0, here, Buffer(1000, True, 800_000)).ready


def test_follower_closes_drift_gently_or_jumps():
    f = follower(playing=True, running=True, at=0)
    assert f.step(10, Player(10.01, 100, True)).rate == 1
    assert 1 < f.step(10, Player(9.8, 100, True)).rate <= 1.05
    assert 0.95 <= f.step(10, Player(10.2, 100, True)).rate < 1
    assert f.step(10, Player(5, 100, True)).seek == 10


def test_follower_starts_on_time_and_reports_a_stall_once_stuck():
    f = follower(playing=True, running=True, at=1)
    assert not f.step(0.9, Player(0, 100, True)).play
    assert f.step(1.1, Player(0.1, 100, True)).play
    assert not f.step(1.5, Player(0.1, 100, True)).stall
    assert f.step(1.9, Player(0.1, 100, True)).stall


def test_follower_lands_on_the_same_picture_after_a_pause():
    f = follower(playing=True, running=True, at=0, count=1)
    f.step(5, Player(5, 100, True))
    f.state = State(position=5.0, count=2)
    assert f.step(5.3, Player(5.3, 100, True)).seek == 5
    assert f.step(5.4, Player(5.02, 100, True)).seek is None


def movie(size):
    return bytes(i * 31 % 251 for i in range(1000)) * (size // 1000 + 1)


async def test_download_overlaps_requests_and_puts_the_player_first(tmp_path):
    data = movie(60 * BLOCK)[: 60 * BLOCK - 7]
    log, twice, active, most = [], [], 0, 0

    async def fetch(index, urgent):
        nonlocal active, most
        log.append((index, urgent))
        if download._have[index]:
            twice.append(index)
        active += 1
        most = max(most, active)
        try:
            await asyncio.sleep(0.01)
        finally:
            active -= 1
        return data[index * BLOCK : (index + 1) * BLOCK]

    download = Download(tmp_path / "movie", len(data))
    download.connect(fetch)
    assert await download.read(50 * BLOCK + 5, 100) == data[50 * BLOCK + 5 : 50 * BLOCK + 105]
    assert (50, True) in log and most >= 6
    assert await download.read(len(data) - 3, 100) == data[-3:]
    parts, offset = [], 0
    while offset < len(data):
        parts.append(await download.read(offset, BLOCK))
        offset += len(parts[-1])
    assert b"".join(parts) == data
    # A seek may cancel a request and ask again later, but never for what is there.
    assert not twice
    await download.close()


async def test_a_seek_cancels_old_requests(tmp_path):
    asked, cancelled = [], []

    async def hang(index, urgent):
        asked.append(index)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(index)
            raise

    download = Download(tmp_path / "movie", 200 * BLOCK)
    download.connect(hang)
    await asyncio.sleep(0.01)
    old = set(asked)
    asked.clear()
    reading = asyncio.create_task(download.read(100 * BLOCK, 10))
    await asyncio.sleep(0.01)
    assert set(cancelled) == old and asked[:2] == [100, 101]
    reading.cancel()
    await download.close()


async def test_download_recovers_from_failures_and_reconnects(tmp_path):
    data = movie(5 * BLOCK)[: 5 * BLOCK]
    failures = 3

    async def fetch(index, urgent):
        nonlocal failures
        if failures:
            failures -= 1
            raise ConnectionError
        return data[index * BLOCK : (index + 1) * BLOCK]

    async def hang(index, urgent):
        await asyncio.sleep(60)

    download = Download(tmp_path / "movie", len(data))
    download.connect(hang)
    reading = asyncio.create_task(download.read(0, 10))
    await asyncio.sleep(0.02)
    download.connect(None)
    download.connect(fetch)
    assert await asyncio.wait_for(reading, 3) == data[:10]
    await download.close()


def low_disk(data, room, path=None, **options):
    """A download that may keep `room` blocks in memory, and what it asked for."""
    asked = []

    async def fetch(index, urgent):
        asked.append(index)
        await asyncio.sleep(0)
        return data[index * BLOCK : (index + 1) * BLOCK]

    download = Download(path, len(data), memory=room * BLOCK, **options)
    download.connect(fetch)
    return download, asked


async def settle(download):
    """Until nothing more is on its way."""
    for _ in range(500):
        await asyncio.sleep(0.002)
        if not download._active:
            return
    raise AssertionError("It never stops fetching")


async def test_in_memory_a_long_movie_plays_through_in_little_room():
    data = movie(400 * BLOCK)[: 400 * BLOCK - 9]
    download, asked = low_disk(data, 64)
    for index in range(400):
        assert await download.read(index * BLOCK, BLOCK) == data[index * BLOCK : (index + 1) * BLOCK]
        assert len(download._blocks) <= 64
        assert max(asked) < index + 64
    assert sorted(asked) == list(range(400))  # each block once: nothing was dropped too early
    await download.close()


async def test_in_memory_it_stops_when_full_and_that_is_enough_to_start():
    download, asked = low_disk(movie(1000 * BLOCK)[: 1000 * BLOCK], 64)
    await download.read(0, 10)
    await settle(download)
    assert len(asked) == 48
    assert download.buffer().complete
    # Even for a movie so big that twenty seconds of it would never fit.
    f = Follower("guest", 1000 * BLOCK)
    f.state = State(playing=True, waiting=("guest",))
    f.step(0, Player(0, 20, True), download.buffer())
    assert f.step(1, Player(0, 20, True), download.buffer()).ready
    # It goes on once a good part of that has been played.
    for index in range(8):
        await download.read(index * BLOCK, BLOCK)
    assert not download._active
    for index in range(8, 16):
        await download.read(index * BLOCK, BLOCK)
    assert download._active
    await download.close()


async def test_in_memory_jumps_work_and_both_ends_stay():
    data = movie(1000 * BLOCK)[: 1000 * BLOCK]
    download, asked = low_disk(data, 64)
    for index in (0, 999, 998, 997, 996, 500, 100, 900, 501, 100):
        assert await download.read(index * BLOCK + 3, 50) == data[index * BLOCK + 3 : index * BLOCK + 53]
        await settle(download)
        assert len(download._blocks) <= 64
    asked.clear()
    for index in (0, 996, 999):  # what a player reads whenever it opens the movie
        await download.read(index * BLOCK, 50)
    assert not {0, 996, 999} & set(asked)
    await download.close()


async def test_in_memory_the_cushion_counts_only_what_is_still_here():
    download, _ = low_disk(movie(1000 * BLOCK)[: 1000 * BLOCK], 64)
    for index in range(300):
        await download.read(index * BLOCK, BLOCK)
    await settle(download)
    assert 36 * BLOCK <= download.buffer().ahead <= 64 * BLOCK
    await download.close()


async def test_when_the_disk_fills_up_it_goes_on_in_memory(tmp_path):
    data = movie(300 * BLOCK)[: 300 * BLOCK]
    failures = []
    download, _ = low_disk(data, 64, tmp_path / "movie", on_disk_failure=failures.append)
    write = download._file._write

    def fill_up(offset, block):
        if offset >= 100 * BLOCK:
            raise OSError(28, "No space left")
        write(offset, block)

    download._file._write = fill_up
    for index in range(300):
        assert await asyncio.wait_for(download.read(index * BLOCK, BLOCK), 5) == data[index * BLOCK : (index + 1) * BLOCK]
        assert len(download._blocks) <= 64
    assert [error.errno for error in failures] == [28]
    assert not (tmp_path / "movie").exists()  # the space is given back
    await download.close()


async def test_media_server_serves_ranges_and_guards_its_address(tmp_path):
    data = movie(3 * BLOCK)[: 3 * BLOCK]

    async def fetch(index, urgent):
        return data[index * BLOCK : (index + 1) * BLOCK]

    download = Download(tmp_path / "movie", len(data))
    download.connect(fetch)
    server = MediaServer(download, "Film.MKV")
    url = await server.start()
    assert url.endswith("/movie.mkv")
    port, path = int(url.split(":")[2].split("/")[0]), "/" + url.split("/", 3)[3]

    async def get(path, header=""):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n{header}\r\n".encode())
        head, _, body = (await reader.read()).partition(b"\r\n\r\n")
        writer.close()
        return head, body

    head, body = await get(path, f"Range: bytes={BLOCK - 5}-{2 * BLOCK}\r\n")
    assert b"206" in head and body == data[BLOCK - 5 : 2 * BLOCK + 1]
    assert (await get(path))[1] == data
    assert b"404" in (await get("/guess/movie.mkv"))[0]
    await server.close()
    await download.close()


async def test_the_cushion_counts_what_the_player_already_took_in(tmp_path):
    async def fetch(index, urgent):
        return bytes(BLOCK) if index < 10 else await asyncio.sleep(60)

    download = Download(tmp_path / "movie", 50 * BLOCK)
    download.connect(fetch)
    for index in range(10):
        await download.read(index * BLOCK, BLOCK)
    assert download.buffer().ahead == 10 * BLOCK
    download.ran_dry()
    assert download.buffer().ahead == BLOCK
    await download.close()


def test_the_movie_sleeps_when_the_computer_does(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    room = Playback()
    room.ready("host", 0)
    room.act("host", "play", None)
    for _ in range(3):
        clock[0] += 1
        assert not room.beat()
    clock[0] += 3600
    room.leave()  # may come before the next beat
    assert room.state().position == pytest.approx(3) and not room.state().playing


def test_only_movie_names_reach_the_player():
    assert MediaServer(None, "list.m3u8")._path.endswith("/movie")
    assert MediaServer(None, "../../Film.MKV")._path.endswith("/movie.mkv")


def test_follower_reports_a_stall_even_if_it_was_already_behind():
    f = follower(playing=True, running=True, at=0)
    for tick in range(5, 10):
        f.step(tick / 10, Player(tick / 10 - 0.3, 100, True))
    orders = [f.step(1 + tick / 10, Player(0.6, 100, True)) for tick in range(9)]
    assert not any(o.seek for o in orders) and any(o.stall for o in orders)
