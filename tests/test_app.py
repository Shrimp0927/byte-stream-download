"""Drives the real window and the real player with a make-believe room."""

import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

if sys.platform != "darwin" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    pytest.skip("needs a display (try xvfb-run)", allow_module_level=True)

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from byte_stream.app import MainWindow, clock
from byte_stream.sync import Buffer, State

SECONDS = 6


class FakeSession:
    """One person's room: answers like the network would, from another thread."""

    role = "host"

    def __init__(self, on_event):
        self.on_event = on_event
        self.calls = []
        self.state = State()

    def emit(self, name, data=None):
        thread = threading.Thread(target=self.on_event, args=(name, data))
        thread.start()
        thread.join()

    def host(self, path):
        self.calls.append(("host", path))
        self.open(path)

    def join(self, code):
        self.calls.append(("join", code))

    def open(self, path):
        url = Path(path).as_uri()
        self.emit("opened", {"role": self.role, "name": Path(path).name, "size": os.path.getsize(path), "url": url})
        self.emit("invite", "byte-code-123")
        self.update(epoch=1)

    def update(self, **changes):
        self.state = replace(self.state, **changes)
        self.emit("state", self.state)

    def act(self, action, position=None, actor=None):
        self.calls.append((action, position))
        state = self.state
        changes = {"actor": actor or self.role, "action": action, "count": state.count + 1}
        now = state.now(time.time()) if position is None else position
        if action == "audio":
            changes["audio"], position = position, None
            now = state.now(time.time())
        if action in ("seek", "audio") or (action == "play" and position is not None):
            changes["epoch"] = state.epoch + 1
        playing = state.playing if action in ("seek", "audio") else action == "play"
        waiting = (self.role,) if playing else ()
        self.update(playing=playing, running=False, position=now, waiting=waiting, **changes)

    def ready(self, epoch):
        self.calls.append(("ready", epoch))
        if epoch == self.state.epoch and self.state.waiting:
            self.update(running=True, waiting=(), at=time.time() + 0.1)

    def stall(self, epoch, position):
        self.calls.append(("stall", position))

    def emote(self, name):
        self.calls.append(("emote", name))

    def leave(self):
        self.calls.append(("leave", None))

    def close(self):
        self.calls.append(("close", None))

    def count(self, name):
        return sum(call[0] == name for call in self.calls)


class FakeGuest(FakeSession):
    role = "guest"


def until(condition, seconds=5.0):
    end = time.time() + seconds
    while not condition():
        assert time.time() < end, "took too long"
        QApplication.processEvents()
        time.sleep(0.005)  # unlike qWait, this lets Python's other threads work


@pytest.fixture(scope="session")
def qt():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    return app


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    path = tmp_path_factory.mktemp("clip") / "Tiny clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=d={SECONDS}:s=320x180:r=25"]
        + ["-f", "lavfi", "-i", f"sine=d={SECONDS}", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True,
    )
    return str(path)


@pytest.fixture
def window(qt):
    made = MainWindow(session_factory=FakeSession)
    made.show()
    made.activateWindow()  # shortcuts only work in the active window
    assert QTest.qWaitForWindowActive(made)
    yield made
    made.close()


@pytest.fixture
def playing(window, clip):
    """A window with the clip open and its first picture showing."""
    window.home.opened.emit(clip)
    until(lambda: window.movie.duration and window.movie.settled and window.follower)
    return window


def key(window, which):
    QTest.keyClick(window.page, which)


def test_clock():
    assert [clock(s) for s in (0, 65.9, 3723)] == ["0:00", "1:05", "1:02:03"]


def test_first_picture_shows_while_paused(playing):
    until(lambda: playing.page.duration.text() == "0:06")
    middle = playing.movie.view.grab().toImage()
    assert middle.pixelColor(middle.rect().center()).value() > 0
    assert playing.movie.position == 0 and not playing.movie.running
    assert playing.page.invite.isVisible() and playing.page.code.text() == "byte-code-123"


def test_buttons_ask_the_room_and_the_player_follows(playing):
    session, movie = playing.session, playing.movie
    key(playing, Qt.Key_Space)
    assert session.calls[-1] == ("play", None)
    until(lambda: movie.running and movie.position > 0.5)
    assert abs(movie.position - session.state.now(time.time())) < 0.15

    key(playing, Qt.Key_Space)
    action, position = session.calls[-1]
    assert action == "pause" and position == pytest.approx(movie.position, abs=0.1)
    until(lambda: not movie.running)
    QTest.qWait(200)
    assert abs(movie.position - position) < 0.05
    assert not session.count("stall")


def test_position_is_smooth(playing):
    key(playing, Qt.Key_Space)
    until(lambda: playing.movie.position > 0.6)
    offsets = []
    for _ in range(40):
        QTest.qWait(13)
        offsets.append(playing.movie.position - time.time())
    assert sorted(offsets)[-4] - sorted(offsets)[3] < 0.06  # a busy computer may hiccup


def test_seek_settles_on_the_target(playing):
    movie, state = playing.movie, lambda: playing.session.state
    for target in (3.33, 3.33, 5.99, SECONDS, 0.0):
        playing._seek(target)
        until(lambda: state().position == target and movie.position == target)
        until(lambda: movie.settled, 2)
        assert movie.position == target and not movie.running


def test_clicking_the_bar_jumps_there_on_release(playing):
    bar = playing.page.seek
    until(lambda: bar.maximum() > 1000)
    middle = QPoint(bar.width() // 2, bar.height() // 2)
    QTest.mousePress(bar, Qt.LeftButton, pos=middle)
    assert not playing.session.count("seek") and playing.page.time.text() in ("0:02", "0:03")
    QTest.mouseRelease(bar, Qt.LeftButton, pos=middle)
    assert playing.session.calls[-1] == ("seek", pytest.approx(SECONDS / 2, abs=0.1))


def test_arrow_keys_add_up(playing):
    playing._skip(1)
    playing._skip(1)
    assert [c for c in playing.session.calls if c[0] == "seek"] == [("seek", 1), ("seek", 2)]


def test_end_pauses_once_and_play_starts_over(playing):
    session, movie = playing.session, playing.movie
    playing._seek(SECONDS - 0.8)
    key(playing, Qt.Key_Space)
    until(lambda: movie.at_end)
    QTest.qWait(500)
    assert session.count("pause") == 1 and session.calls[-1] == ("pause", movie.duration)
    assert movie.position == movie.duration and not movie.running

    key(playing, Qt.Key_Space)
    assert session.calls[-1] == ("play", 0.0)
    until(lambda: movie.running and 0.2 < movie.position < 2)


def test_running_dry_asks_the_room_to_wait(playing):
    playing.session.act("play")
    until(lambda: playing.movie.position > 0.3)
    playing.movie._player.pause()  # pictures stop coming
    playing.movie.play = lambda: None
    until(lambda: playing.session.count("stall"))


def test_friend_news_and_waiting(playing):
    page, session = playing.page, playing.session
    session.emit("friend", "joined")
    until(lambda: page.friend.text() == "Watching together" and not page.invite.isVisible())
    session.emit("route", "relay")
    until(lambda: "relayed" in page.friend.text())
    session.act("seek", 2.0, actor="guest")
    until(lambda: page.note.text() == "Your friend jumped to 0:02")
    session.update(playing=True, waiting=("guest",))
    until(lambda: page.hold.isVisible() and "your friend" in page.hold.text())
    session.act("pause", 2.0, actor="guest")
    until(lambda: page.note.text() == "Your friend paused" and not page.hold.isVisible())
    session.emit("friend", "left")
    until(lambda: page.friend.text() == "Friend not here yet")
    page.friend.click()
    assert page.invite.isVisible()


def test_controls_hide_while_running(playing, monkeypatch):
    monkeypatch.setattr("byte_stream.app.HIDE_CONTROLS_AFTER", 0.3)
    playing.page.invite.hide()
    assert playing.page.bottom.isVisible()
    key(playing, Qt.Key_Space)
    until(lambda: not playing.page.bottom.isVisible() and not playing.page.top.isVisible())
    key(playing, Qt.Key_Space)
    until(lambda: playing.page.bottom.isVisible())


def test_join_can_be_cancelled(window):
    home = window.home
    home.code.setText(" some\ncode ")
    home.join_button.click()
    assert window.session.calls == [("join", "somecode")]
    assert home.message.text() == "Connecting to your friend…" and home.cancel.isVisible()
    home.cancel.click()
    assert window.session.calls[-1][0] == "leave" and home.join_button.isEnabled()
    window.session.emit("opened", {"role": "guest", "name": "late", "size": 1, "url": "file:///x"})
    QTest.qWait(50)
    assert window.role is None


def test_error_shows_on_the_home_screen(window):
    window.home.join.emit("code")
    window.session.emit("error", "That code doesn't look right.")
    until(lambda: window.home.message.text() == "That code doesn't look right.")
    assert not window.home.cancel.isVisible()


def test_file_that_is_not_a_movie(window, tmp_path):
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"nope" * 9999)
    window.home.opened.emit(str(junk))
    until(lambda: "can't be played" in window.home.message.text())
    assert window.pages.currentWidget() is window.home and window.session.count("leave")


def test_guest_loses_connection_and_friend_leaves(qt, clip):
    window = MainWindow(session_factory=FakeGuest)
    window.show()
    window.home.join.emit("code")
    window.session.open(clip)
    until(lambda: window.movie.duration and window.movie.settled and window.follower)
    window.session.emit("buffer", Buffer(ahead=0, complete=False, speed=1000))
    window.session.act("play")
    until(lambda: window.page.hold.text() == "Buffering…")
    assert not window.session.count("ready")
    window.session.emit("buffer", Buffer())
    until(lambda: window.movie.running)
    window.session.emit("connection", "reconnecting")
    until(lambda: window.page.friend.text() == window.page.hold.text() == "Reconnecting…")
    window.session.emit("ended")
    until(lambda: window.home.message.text() == "Your friend closed the movie.")
    window.close()
    assert window.session.calls[-1][0] == "close"
