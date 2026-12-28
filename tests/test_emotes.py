"""Emotes in the window."""

import pytest
from PySide6.QtCore import Qt
from test_app import clip, key, playing, qt, until, window  # noqa: F401 (fixtures)

from byte_stream import reactions
from byte_stream.reactions import EMOTES, Emote


@pytest.fixture
def together(playing):
    playing.session.emit("friend", "joined")
    until(lambda: playing.friend_here)
    return playing


def flying(window):
    return [(emote.name, emote.mine) for emote in window.page.findChildren(Emote)]


def sent(window):
    return [name for what, name in window.session.calls if what == "emote"]


def test_every_emote_has_a_picture(qt):
    assert all(not reactions.picture(name).isNull() for name in EMOTES)


def test_a_click_sends_it_and_shows_it_here_too(together, monkeypatch):
    monkeypatch.setattr(reactions, "TIME", 300)
    page = together.page
    assert not page.picker.isVisible()
    page.emotes.click()
    assert page.picker.isVisible()
    page.picks["fire"].click()
    assert sent(together) == ["fire"] and flying(together) == [("fire", True)]
    assert page.picker.isVisible()  # for the next one
    until(lambda: not flying(together))


def test_number_keys_send_them_too(together, monkeypatch):
    monkeypatch.setattr(reactions, "GAP", 0)
    for number in range(8):
        key(together, Qt.Key(Qt.Key_1 + number))
    assert sent(together) == list(EMOTES)
    assert together.session.count("play") == together.session.count("seek") == 0


def test_the_friends_emotes_rise_on_the_other_side(together):
    together.session.emit("emote", "wow")
    together.session.emit("emote", "from the future")
    until(lambda: flying(together))
    assert flying(together) == [("wow", False)] and not sent(together)
    emote = together.page.findChild(Emote)
    before = emote.y()
    assert emote.x() < together.page.width() / 3
    until(lambda: emote.y() < before - 20)


def test_rapid_tapping_is_limited(together):
    for _ in range(50):
        together._emote("clap")
    assert len(sent(together)) <= 2
    for _ in range(100):
        together._on_emote("clap")
    assert flying(together).count(("clap", False)) == reactions.MOST


def test_nobody_there_to_see_it(playing):
    playing._emote("love")
    assert "isn't here" in playing.page.note.text()
    playing.session.emit("friend", "joined")
    playing.session.emit("version", "0.6.0")
    until(lambda: playing.friend_here and not playing.shares_emotes)
    playing._emote("love")
    assert "needs to update" in playing.page.note.text()
    assert not sent(playing) and not flying(playing)


def test_leaving_clears_them(together):
    together.page.picker.show()
    together._emote("cry")
    together._go_home()
    until(lambda: not flying(together))
    assert together.page.picker.isHidden()
