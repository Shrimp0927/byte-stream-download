"""Choosing the audio track and the subtitles, in both players."""

import subprocess
import time

import numpy as np
import pytest
from test_app import FakeGuest, FakeSession, qt, until, window  # noqa: F401 (fixtures)
from test_software_player import serve  # noqa: F401 (fixture)

from byte_stream import tracks
from byte_stream.app import MainWindow
from byte_stream.software_player import SOUND_RATE, Decoder, SoftwarePlayer
from PySide6.QtCore import QUrl
from PySide6.QtTest import QTest

SECONDS = 8
TONES = (440, 880)  # in English and in Japanese, which is the default
SUBTITLES = """1
00:00:01,000 --> 00:00:03,000
%s <i>there</i>

2
00:00:04,000 --> 00:00:07,000
Fish & chips
again
"""


@pytest.fixture(scope="session", params=["libx264", "libsvtav1"])
def movie(request, tmp_path_factory):
    """In Qt's player the first, and in ours the second."""
    folder = tmp_path_factory.mktemp("tracks")
    made = str(folder / "Two languages.mkv")
    for word in ("Hello", "Hallo"):
        (folder / word).write_text(SUBTITLES % word)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=d={SECONDS}:s=320x180:r=25"]
        + [part for tone in TONES for part in ("-f", "lavfi", "-i", f"sine={tone}:d={SECONDS}")]
        + ["-f", "srt", "-i", str(folder / "Hello"), "-f", "srt", "-i", str(folder / "Hallo")]
        + [part for n in range(5) for part in ("-map", str(n))]
        + ["-c:v", request.param, "-preset", "12" if request.param == "libsvtav1" else "fast", "-pix_fmt", "yuv420p"]
        + ["-c:a", "aac", "-c:s:0", "srt", "-c:s:1", "ass", "-disposition:a:0", "0", "-disposition:a:1", "default"]
        + ["-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=jpn"]
        + ["-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "title=Signs & songs", made],
        check=True, capture_output=True,
    )
    return made


@pytest.fixture
def playing(window, movie):
    window.home.opened.emit(movie)
    until(lambda: window.movie.duration and window.movie.settled and window.movie.tracks.audio)
    return window


def choices(window):
    """What the menu shows: text -> whether it's chosen."""
    window._render()
    assert window.page.tracks.isVisible()
    window._choose_tracks()
    found = {action.text(): action.isChecked() for action in window.page.menu.actions() if action.isCheckable()}
    window.page.menu.hide()
    return found


def pick(window, text):
    choices(window)
    next(action for action in window.page.menu.actions() if action.text() == text).trigger()


def active_audio(movie):
    if isinstance(movie._player, SoftwarePlayer):
        return movie._player._decoder.audio
    return movie._player.activeAudioTrack()


def test_names():
    assert tracks.name(1, "jpn") == "Japanese"
    assert tracks.name(2, "") == tracks.name(2, "und") == "Track 2"
    assert tracks.name(1, "eng", "Commentary") == "English: Commentary"
    assert tracks.name(1, "eng", "English  5.1") == "English 5.1"
    assert tracks.name(1, "ger", forced=True) == "German (forced)"
    assert len(tracks.name(1, "eng", "x" * 500)) == tracks.LONGEST


def test_subtitles_lose_their_codes():
    assert tracks.plain(r"{\an8}{\i1}One{\i0}\Ntwo\hthree") == "One\ntwo three"
    assert tracks.plain(r"{\p1}m 0 0 l 100 0{\p0}") == ""
    assert tracks.plain("Plain, really") == "Plain, really"


def test_what_a_movie_has(movie):
    found = tracks.read(movie)
    assert found.audio == ("English", "Japanese") and found.default == 1
    assert found.subtitles == ("English", "Signs & songs") and not found.pictures


def test_the_menu_shows_what_there_is(playing):
    assert choices(playing) == {"English": False, "Japanese": True, "Off": True, "Signs && songs": False}
    texts = [action.text() for action in playing.page.menu.actions() if action.text()]
    assert texts == ["Audio, for both of you", "English", "Japanese",
                     "Subtitles, only for you", "Off", "English", "Signs && songs"]


def test_picture_subtitles_cant_be_chosen(playing):
    playing.movie.tracks = tracks.Tracks(("Track 1",), 0, ("English", "German"), frozenset({0}))
    playing._choose_tracks()
    off, first, second = [action for action in playing.page.menu.actions() if action.isCheckable()]
    assert not first.isEnabled() and "can't be shown" in first.text() and second.isEnabled()
    playing.page.menu.hide()


def test_choosing_audio_goes_through_the_room(playing):
    session, movie = playing.session, playing.movie
    session.act("play")
    until(lambda: movie.running and movie.position > 0.5)
    pick(playing, "Japanese")  # already so
    assert not session.count("audio")
    playing._choose_audio(0)
    assert session.count("audio") == 1
    until(lambda: active_audio(movie) == 0)
    at = session.state.position
    until(lambda: movie.running and movie.position > at + 0.4)
    assert abs(movie.position - session.state.now(time.time())) < 0.15
    assert choices(playing)["Japanese"] is False
    session.act("audio", 1, actor="guest")
    until(lambda: active_audio(movie) == 1)
    until(lambda: playing.page.note.text() == "Your friend changed the audio to Japanese")


def test_a_dropped_choice_goes_back_to_the_movies_own(playing):
    movie = playing.movie
    playing.session.act("audio", 0)
    until(lambda: active_audio(movie) == 0)
    playing.session.update(audio=None, epoch=9)
    until(lambda: active_audio(movie) in (1, None))
    assert choices(playing)["Japanese"]


def test_a_friend_with_an_older_version_cant_follow(playing):
    playing.session.emit("version", "0.5.0")
    until(lambda: not playing.shares_audio)
    choices(playing)
    usable = [action.text() for action in playing.page.menu.actions() if action.isEnabled() and action.text()]
    assert usable == ["Off", "English", "Signs && songs"]
    playing.session.emit("version", "0.6.0")
    until(lambda: playing.shares_audio)


def test_a_choice_from_before_we_joined(qt, movie):
    window = MainWindow(session_factory=FakeGuest)
    window.show()
    window.session.state = window.session.state.__class__(audio=0)
    window.home.join.emit("code")
    window.session.open(movie)
    until(lambda: window.movie.duration and window.movie.settled and active_audio(window.movie) == 0)
    window.session.act("audio", 7)  # there is no such track
    until(lambda: window.movie.settled)
    window.close()


def test_subtitles_show_and_go(playing):
    movie, session = playing.movie, playing.session
    shown = movie._sink.subtitleText
    playing._seek(0.7)
    until(lambda: movie.settled and movie.position == 0.7)
    assert shown() == ""
    movie.choose_subtitles(0)
    session.act("play")
    until(lambda: shown() == "Hello there")
    assert movie.position < 1.3  # a busy computer may lag, but never lead
    movie.choose_subtitles(1)
    assert not session.count("audio")  # nobody else is bothered
    until(lambda: movie.position > 3.2)
    assert shown() == ""
    until(lambda: shown() == "Fish & chips\nagain")
    playing._seek(3.4)
    until(lambda: movie.position == 3.4)
    assert shown() == ""
    until(lambda: shown() and movie.position > 3.9)
    movie.choose_subtitles(-1)
    until(lambda: shown() == "")


def test_a_new_movie_starts_without_choices(playing, movie):
    playing.movie.choose_audio(0)
    playing.movie.choose_subtitles(0)
    playing._go_home()
    assert not playing.movie.tracks.audio
    playing.session.state = playing.session.state.__class__()
    playing.home.opened.emit(movie)
    until(lambda: playing.movie.duration and playing.movie.settled and playing.movie.tracks.audio)
    assert choices(playing)["Japanese"] and choices(playing)["Off"]
    assert active_audio(playing.movie) in (1, None)


@pytest.mark.parametrize("track, tone", [(None, 880), (0, 440), (1, 880), (9, 880)])
def test_our_player_decodes_the_chosen_track(movie, track, tone):
    decoder = Decoder(QUrl.fromLocalFile(movie), 1.0, track)
    decoder.start()
    until(lambda: decoder.error or len(decoder.pictures) >= 12)
    sound = [samples[:, 0] for _, samples in tuple(decoder.sounds)]
    decoder.stop()
    assert not decoder.error
    sound = np.concatenate(sound)[:8192]
    assert abs(np.abs(np.fft.rfft(sound)).argmax() * SOUND_RATE / len(sound) - tone) < 12


def test_tracks_are_read_over_the_network(qt, movie, serve):
    window = MainWindow(session_factory=FakeSession)
    window.show()
    window.home.opened.emit(movie)
    until(lambda: window.movie.tracks.audio)
    window.movie.load(serve(movie))
    assert not window.movie.tracks.audio
    until(lambda: window.movie.tracks.audio == ("English", "Japanese"))
    window.movie.load(serve(movie))
    window.close()  # while it may still be reading
    QTest.qWait(100)
