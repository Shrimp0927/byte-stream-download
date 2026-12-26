"""Two sessions talking over real encrypted connections on this computer."""

import asyncio
import os
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from byte_stream import code
from byte_stream.session import Session
from local import LocalNetwork


class Person(Session):
    network_type = LocalNetwork

    def __init__(self):
        self.events = []
        self.latest = {}
        self._news = threading.Condition()
        super().__init__(self._note)

    def _note(self, name, data):
        with self._news:
            self.events.append((name, data))
            self.latest[name] = data
            self._news.notify_all()

    def until(self, check, seconds=15):
        with self._news:
            assert self._news.wait_for(lambda: check(self.latest), seconds), f"Got only {self.events[-8:]}"
            return self.latest


@pytest.fixture
def film(tmp_path):
    path = tmp_path / "Film.mp4"
    path.write_bytes(os.urandom(20_000_123))
    return path


@pytest.fixture
def people():
    made = []

    def person():
        made.append(Person())
        return made[-1]

    yield person
    for p in made:
        p.close()


@pytest.fixture
def pair(film, people):
    host, guest = people(), people()
    host.host(str(film))
    invite = host.until(lambda e: "invite" in e)["invite"]
    guest.join(invite)
    guest.until(lambda e: "opened" in e and "state" in e)
    host.until(lambda e: e.get("friend") == "joined")
    return host, guest


def fetch(url, span=None):
    request = urllib.request.Request(url, headers={"Range": f"bytes={span}"} if span else {})
    with urllib.request.urlopen(request, timeout=20) as answer:
        return answer.read()


def test_the_guest_gets_exactly_the_same_bytes(pair, film):
    _, guest = pair
    url = guest.latest["opened"]["url"]
    assert fetch(url, "19999000-") == film.read_bytes()[19999000:]
    assert fetch(url) == film.read_bytes()
    assert guest.latest["route"] == "direct"


def test_the_movie_can_use_more_connections(pair, film):
    host, guest = pair
    room = guest._room
    assert asyncio.run_coroutine_threadsafe(room._add_connection(), guest._loop).result(10)
    room._width = 2.0
    assert fetch(guest.latest["opened"]["url"]) == film.read_bytes()
    main, extra = list(room._busy)[:2]
    assert extra.stats().udp_rx_bytes > 1_000_000
    assert len([e for e in host.events if e[0] == "friend"]) == 1
    host._loop.call_soon_threadsafe(host._room.guest.control.close)
    guest.until(lambda e: e["connection"] == "reconnecting")
    assert extra.close_reason()
    guest.until(lambda e: e["connection"] == "connected")


def test_either_side_controls_both(pair):
    host, guest = pair
    guest.act("play")
    host.ready(0)
    host.until(lambda e: e["state"].playing and e["state"].waiting == ("guest",))
    guest.ready(0)
    a = host.until(lambda e: e["state"].running)["state"]
    b = guest.until(lambda e: e["state"].running)["state"]
    assert abs(a.at - b.at) < 0.03
    host.act("seek", 42.0)
    assert guest.until(lambda e: e["state"].epoch == 1)["state"].position == 42
    guest.act("pause", 43.0)
    state = host.until(lambda e: not e["state"].playing)["state"]
    assert (state.position, state.actor, state.action) == (43, "guest", "pause")


def test_a_third_person_is_refused(pair, people, monkeypatch):
    monkeypatch.setattr("byte_stream.guest.CRASH_NOTICED", 1)
    host, guest = pair
    third = people()
    third.join(host.latest["invite"])
    assert "already watching" in third.until(lambda e: "error" in e)["error"]
    guest.act("play")
    host.until(lambda e: e["state"].playing)


def test_a_bad_code_is_explained(people):
    person = people()
    person.join("hello")
    assert "doesn't look right" in person.until(lambda e: "error" in e)["error"]


def test_joining_can_be_cancelled(people):
    person = people()
    person.join(code.create())
    time.sleep(0.2)
    person.leave()
    time.sleep(0.5)
    assert person.events == []


def test_a_dropped_guest_comes_back_and_keeps_its_movie(pair, film):
    host, guest = pair
    host.act("play")
    before = host.until(lambda e: e["state"].playing)["state"]
    host._loop.call_soon_threadsafe(lambda: host._room.guest.control.close())
    guest.until(lambda e: e.get("connection") == "reconnecting")
    guest.until(lambda e: e.get("connection") == "connected")
    time.sleep(0.5)
    # A short break changes nothing: no news, no pause, no jump.
    assert [data for name, data in host.events if name == "friend"] == ["joined"]
    assert host.latest["state"] == before and guest.latest["state"].playing
    assert fetch(guest.latest["opened"]["url"]) == film.read_bytes()


def test_the_movie_goes_on_when_a_lost_guest_is_back(pair, monkeypatch):
    monkeypatch.setattr("byte_stream.host.SILENCE", 1.5)
    monkeypatch.setattr("byte_stream.guest.HOLD_AFTER", 1)
    host, guest = pair
    host.act("play")
    guest.until(lambda e: e["state"].playing)
    connect = guest._room._connect

    async def no_way(*_):
        raise ConnectionError

    guest._room._connect = no_way
    host._loop.call_soon_threadsafe(lambda: host._room.guest.control.close())
    guest.until(lambda e: not e["state"].playing)
    host.until(lambda e: e["friend"] == "lost" and not e["state"].playing)
    guest._room._connect = connect
    host.until(lambda e: e["friend"] == "back" and e["state"].playing)
    guest.until(lambda e: e["state"].playing)


@pytest.fixture
def apart(pair):
    """Breaks the connection for as long as it is told to."""
    host, guest = pair
    host.act("play")
    guest.until(lambda e: e["state"].playing)
    connect = guest._room._connect

    async def no_way(*_):
        raise ConnectionError

    def cut():
        guest._room._connect = no_way
        host._loop.call_soon_threadsafe(lambda: host._room.guest.control.close())
        guest.until(lambda e: e["connection"] == "reconnecting")

    def mend():
        guest._room._connect = connect

    return host, guest, cut, mend


def test_what_the_guest_presses_during_a_break_counts_after_it(apart):
    host, guest, cut, mend = apart
    cut()
    guest.act("seek", 50.0)
    guest.act("pause", 51.0)
    # It shows right away on this side, though the host can't know yet.
    guest.until(lambda e: not e["state"].playing and e["state"].position == 51)
    assert host.latest["state"].playing
    mend()
    state = host.until(lambda e: not e["state"].playing)["state"]
    assert (state.position, state.actor, state.count) == (51, "guest", 3)
    guest.until(lambda e: e["state"].count == 3)
    guest.act("play")  # and from here on everything is as usual
    host.until(lambda e: e["state"].count == 4 and e["state"].playing)
    guest.until(lambda e: e["state"].count == 4)


def test_a_press_that_was_lost_on_the_way_is_sent_again_once(apart):
    host, guest, cut, mend = apart
    post = guest._room.control.post
    guest._room.control.post = lambda **message: message["t"] == "act" or post(**message)
    guest.act("pause", 7.0)
    cut()
    guest.until(lambda e: not e["state"].playing)
    mend()
    host.until(lambda e: not e["state"].playing and e["state"].position == 7)
    guest.until(lambda e: e["state"].count == 2)
    cut(), mend()
    guest.until(lambda e: e["connection"] == "connected")
    time.sleep(0.5)
    assert host.latest["state"].count == 2


def test_presses_keep_their_order_around_the_reconnection(apart):
    host, guest, cut, mend = apart
    cut()
    guest.act("seek", 50.0)
    handle = guest._room._handle

    def first_press_again(message):
        guest._room._handle = handle
        guest._room.act("pause", 60.0)  # connected, but the host hasn't spoken yet
        handle(message)

    guest._room._handle = first_press_again
    mend()
    state = host.until(lambda e: e["state"].count == 3)["state"]
    assert (state.playing, state.position) == (False, 60)


def test_the_host_pressing_something_during_a_break_stands(apart):
    host, guest, cut, mend = apart
    cut()
    guest.act("seek", 50.0)
    host.act("pause", 20.0)
    mend()
    guest.until(lambda e: e["state"].count == 2 and e["state"].position == 20 and not e["state"].playing)
    time.sleep(0.5)
    assert host.latest["state"].count == 2 and host.latest["state"].position == 20


def test_presses_survive_a_break_so_long_that_the_guest_counted_as_gone(apart, monkeypatch):
    monkeypatch.setattr("byte_stream.host.SILENCE", 1)
    host, guest, cut, mend = apart
    cut()
    guest.act("seek", 50.0)
    host.until(lambda e: e["friend"] == "lost")
    mend()
    state = host.until(lambda e: e["friend"] == "back" and e["state"].position == 50)["state"]
    assert state.playing


def test_leaving_tells_the_other_and_removes_the_download(pair):
    host, guest = pair
    folder = guest._room._folder
    assert folder.exists()
    guest.leave()
    host.until(lambda e: e["friend"] == "left")
    guest.join(host.latest["invite"])
    host.until(lambda e: e["friend"] == "joined")
    host.leave()
    guest.until(lambda e: "ended" in e)
    deadline = time.time() + 5
    while folder.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert not folder.exists()


def test_a_file_that_is_not_a_movie(people, tmp_path):
    (tmp_path / "notes.txt").write_text("hi")
    (tmp_path / "empty.mp4").touch()
    person = people()
    person.host(str(tmp_path / "notes.txt"))
    assert "movie" in person.until(lambda e: "error" in e)["error"]
    person.host(str(tmp_path / "empty.mp4"))
    person.until(lambda e: "can't be opened" in e["error"])


def test_a_crashed_guest_gets_its_seat_back(pair, people):
    host, guest = pair
    guest._loop.call_soon_threadsafe(guest._loop.stop)  # gone without a goodbye
    guest._thread.join()
    again = people()
    again.join(host.latest["invite"])
    again.until(lambda e: "opened" in e, 25)
