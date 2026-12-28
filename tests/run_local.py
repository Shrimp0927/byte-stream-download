"""Runs the real app on the network from local.py, so that two copies on this
computer can watch together without internet.

    python tests/run_local.py            use it by hand
    python tests/run_local.py --driven   take commands as JSON lines (see e2e.py)

SPEED=1000000 limits a guest's download to that many bytes per second.
INTERNET=1 uses the real network instead.
"""

import asyncio
import json
import os
import sys
import threading
import time
from functools import reduce

from PySide6.QtCore import QObject, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtTest import QTest

from byte_stream import app, guest, reactions, session
from local import LocalNetwork


class SlowGuest(guest.Guest):
    speed = float(os.environ.get("SPEED", 0))
    _free = 0.0

    async def _fetch(self, index, urgent):
        data = await super()._fetch(index, urgent)
        if self.speed:
            self._free = max(self._free, time.monotonic()) + len(data) / self.speed
            try:
                await asyncio.sleep(self._free - time.monotonic())
            except asyncio.CancelledError:
                self._free -= len(data) / self.speed  # never sent, so it takes no time
                raise
        return data


class Driver(QObject):
    """Presses real buttons and keys, and says what the window shows."""

    command = Signal(dict)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.frames = []
        window.movie._output.property("videoSink").videoFrameChanged.connect(
            lambda frame: self.frames.append((time.time(), frame.startTime() / 1e6))
        )
        self.command.connect(self.run)
        threading.Thread(target=self.listen, daemon=True).start()

    def listen(self):
        for line in sys.stdin:
            self.command.emit(json.loads(line))

    def run(self, command):
        getattr(self, command.pop("do"))(**command)

    def answer(self, **data):
        print(json.dumps(data), flush=True)

    def click(self, what, part=None):
        widget = reduce(getattr, what.split("."), self.window)
        spot = QPoint() if part is None else QPoint(round(7 + part * (widget.width() - 14)), widget.height() // 2)
        self.answer(time=time.time(), usable=widget.isVisible() and widget.isEnabled())
        QTest.mouseClick(widget, Qt.LeftButton, Qt.NoModifier, spot)

    def key(self, name):
        self.window.activateWindow()  # shortcuts only work in the active window
        QTest.qWaitForWindowActive(self.window)
        self.answer(time=time.time())
        key = getattr(Qt, "Key_" + name)
        if self.window.isActiveWindow():
            QTest.keyClick(self.window.page, key)
        else:  # a Mac has one active app at a time, and only that one gets keys
            for shortcut in self.window.page.findChildren(QShortcut):
                if shortcut.key() == QKeySequence(key):
                    shortcut.activated.emit()

    def type(self, text):
        self.answer()
        self.window.home.code.clear()
        QTest.keyClicks(self.window.home.code, text)

    def open(self, path):
        self.answer()
        self.window.home.opened.emit(path)

    def hide(self):
        self.answer()
        self.window.showMinimized()

    def close(self):
        self.answer()
        self.window.close()

    def look(self):
        window, page = self.window, self.window.page
        state = window.state
        shown = window.movie._output.property("videoSink").videoFrame()
        self.answer(
            pid=os.getpid(), time=time.time(), position=window.movie.position, duration=window.movie.duration,
            player=window.movie.running, settled=window.movie.settled,
            picture=shown.startTime() / 1e6 if shown.isValid() else None,
            playing=bool(state and state.playing), running=bool(state and state.running and time.time() >= state.at),
            waiting=state.waiting if state else (), count=state.count if state else 0,
            home=window.pages.currentWidget() is window.home, message=window.home.message.text(),
            code=page.code.text() if page.copy.isEnabled() else "", friend=page.friend.text(),
            note=page.note.text() if page.note.isVisible() else "",
            hold=page.hold.text() if page.hold.isVisible() else "",
            audio=self.audio(), subtitle=window.movie._sink.subtitleText(),
            choice=page.tracks.isVisible(), emotes=[
                (emote.name, emote.mine) for emote in page.findChildren(reactions.Emote)],
            buffer=[window.buffer.ahead, window.buffer.complete, window.buffer.speed],
        )

    def audio(self):
        """The number of the audio track that is really playing."""
        movie = self.window.movie
        if movie._player is movie._qt_player:
            return movie._player.activeAudioTrack()
        return movie._player._decoder.audio if movie._player._decoder else None

    def pick(self, part, number):
        """Chooses from the menu: the audio, or the subtitles, where 0 is off."""
        self.window.page.tracks.click()
        menu, sections = self.window.page.menu, []
        for action in menu.actions():
            if not action.isCheckable() and action.text():
                sections.append([])
            elif action.text():
                sections[-1].append(action)
        action = sections[part][number]
        self.answer(text=action.text(), usable=action.isEnabled())
        QTimer.singleShot(400, lambda: (action.trigger(), menu.hide()))

    def sample(self, seconds):
        """The position 25 times a second, plus every picture as it is handed to the screen."""
        samples, rates, end = [], [], time.time() + seconds
        self.frames.clear()
        timer = QTimer(self, interval=40, timerType=Qt.PreciseTimer)

        def take():
            samples.append((time.time(), self.window.movie.position))
            rates.append(self.window.movie._player.playbackRate())
            if time.time() > end:
                timer.stop()
                self.answer(samples=samples, frames=self.frames, rates=rates)

        timer.timeout.connect(take)
        timer.start()

    def shoot(self, path, at=0.0):
        def take():
            self.window.grab().save(path)
            self.answer()

        timer = QTimer(self, singleShot=True, timerType=Qt.PreciseTimer)
        timer.timeout.connect(take)
        timer.start(max(0, round((at - time.time()) * 1000)))


class DrivenWindow(app.MainWindow):
    def __init__(self):
        super().__init__()
        self.driver = Driver(self)


if __name__ == "__main__":
    if not os.environ.get("INTERNET"):
        session.Session.network_type = LocalNetwork
    session.Guest = SlowGuest
    if "--driven" in sys.argv:
        app.MainWindow = DrivenWindow
    app.main()
