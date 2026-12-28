"""The window: a home screen, and a player that follows the shared timeline."""

import ctypes
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
from functools import partial
from pathlib import Path

os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")
os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.*=false")

from PySide6.QtCore import QMargins, QObject, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QActionGroup, QCursor, QGuiApplication, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaFormat, QMediaMetaData, QMediaPlayer
from PySide6.QtQml import QQmlComponent
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from . import __version__, reactions, tracks
from .software_player import HttpFile, SoftwarePlayer
from .sync import Buffer, Follower, Player, State

TICK = 100  # milliseconds between looks at the player
HIDE_CONTROLS_AFTER = 2.5
FRAME_GAP = 0.25  # longer than this without a new picture: don't guess the position
AT_END = 0.3

STYLE = """
* { color: #f2f2f4; font-size: 15px; }
QMainWindow, #home { background: #111113; }
#heading { font-size: 28px; font-weight: 600; }
#dim { color: #a5a5b0; }
#message { color: #ff8a7a; }
#message[busy="true"] { color: #a5a5b0; }
QPushButton { border: 1px solid #3a3a42; border-radius: 8px; background: #1d1d21; padding: 8px 16px; }
QPushButton:hover { background: #2a2a30; }
QPushButton:focus, QLineEdit:focus { border-color: #ffb454; }
QPushButton:disabled { color: #77777f; }
#primary { background: #ffb454; border-color: #ffb454; color: #221500; font-weight: 600; }
#primary:hover { background: #ffc478; }
#primary:focus { border-color: #fff; }
#primary:disabled { background: #6d512c; border-color: #6d512c; }
#drop { border: 2px dashed #3a3a42; border-radius: 14px; }
#drop:focus, #drop[dragging="true"] { border-color: #ffb454; }
#drop[dragging="true"] { background: #2a2a30; }
#drop QLabel#strong { font-size: 19px; font-weight: 600; }
QLineEdit { border: 1px solid #3a3a42; border-radius: 8px; background: #111113; padding: 8px 12px;
            selection-background-color: #ffb454; selection-color: #221500; }
#top { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #cc000000, stop:1 #00000000); }
#bottom { background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #00000000, stop:1 #dd000000); }
#title { font-weight: 600; }
#icon, #friend { border: none; background: transparent; padding: 8px; }
#icon:hover, #friend:hover { background: #33ffffff; }
#pill { background: #cc000000; border-radius: 16px; padding: 8px 18px; }
#emotes { background: #cc000000; border-radius: 14px; }
#invite { background: #1d1d21; border: 1px solid #3a3a42; border-radius: 14px; }
#invite #strong { font-size: 20px; font-weight: 600; }
QSlider { background: transparent; min-height: 24px; }
QSlider::groove:horizontal { height: 4px; border-radius: 2px; background: #55ffffff; }
QSlider::sub-page:horizontal { border-radius: 2px; background: #ffb454; }
QSlider::handle:horizontal { width: 14px; margin: -5px 0; border-radius: 7px; background: #fff; }
QMenu { background: #1d1d21; border: 1px solid #3a3a42; padding: 6px; }
QMenu::item { padding: 6px 24px 6px 8px; border-radius: 6px; }
QMenu::item:selected { background: #2f2f36; }
QMenu::item:disabled { color: #a5a5b0; }
QMenu::indicator { width: 16px; height: 16px; margin-left: 6px; }
QMenu::separator { height: 1px; background: #3a3a42; margin: 6px 4px; }
QToolTip { background: #1d1d21; border: 1px solid #3a3a42; padding: 4px; }
"""

# QML makes the player, not Python. Qt's sound thread calls back into objects that
# Python made, and can then deadlock with a main thread that waits for it.
MOVIE_QML = b"""
import QtQml
import QtMultimedia
VideoOutput {
    id: output
    endOfStreamPolicy: VideoOutput.KeepLastFrame
    property QtObject player: MediaPlayer { videoOutput: output; audioOutput: AudioOutput {} }
}
"""

ICONS = {
    "play": '<path d="M7 4.5v15l12.5-7.5z"/>',
    "pause": '<path d="M6 4.5h4v15H6zM14 4.5h4v15h-4z"/>',
    "sound": '<path d="M3 9v6h4l5 5V4L7 9z"/><path d="M15 8.5a5 5 0 0 1 0 7M17.5 5.5a9 9 0 0 1 0 13" '
    'fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round"/>',
    "muted": '<path d="M3 9v6h4l5 5V4L7 9z"/><path d="M16 9.5l5 5M21 9.5l-5 5" '
    'stroke="#fff" stroke-width="2" stroke-linecap="round"/>',
    "emotes": '<circle cx="12" cy="12" r="9" fill="none" stroke="#fff" stroke-width="2"/>'
    '<circle cx="8.8" cy="10" r="1.3"/><circle cx="15.2" cy="10" r="1.3"/>'
    '<path d="M7.8 14a4.8 4.8 0 0 0 8.4 0" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round"/>',
    "tracks": '<path d="M4 4.5h16v12h-9l-4 4v-4H4z" fill="none" stroke="#fff" stroke-width="2" stroke-linejoin="round"/>'
    '<path d="M7.5 9h9M7.5 12.5h5" stroke="#fff" stroke-width="2"/>',
    "expand": '<path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5" fill="none" stroke="#fff" stroke-width="2"/>',
    "shrink": '<path d="M9 4v5H4M20 9h-5V4M15 20v-5h5M4 15h5v5" fill="none" stroke="#fff" stroke-width="2"/>',
}

CANT_PLAY = {
    "host": "This movie's format can't be played here. MP4 or MKV files with H.264 video work best.",
    "guest": "This movie can't be played on your computer. Ask your friend for an MP4 with H.264 video.",
}


def icon(name: str) -> QIcon:
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="72" height="72" viewBox="0 0 24 24" fill="#fff">{ICONS[name]}</svg>'
    pixmap = QPixmap()
    pixmap.loadFromData(svg.encode(), "SVG")
    return QIcon(pixmap)


def clock(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def label(text: str = "", name: str = "") -> QLabel:
    made = QLabel(text, objectName=name)
    made.setTextFormat(Qt.PlainText)  # names and messages can come from the other computer
    return made


def version_number(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def restyle(widget: QWidget, **properties) -> None:
    for name, value in properties.items():
        widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class Movie(QObject):
    """Qt's media player, with an exact position and a clear idea of when a seek is done."""

    ended = Signal()
    failed = Signal()
    silent = Signal()  # the picture is fine but the sound can't be decoded
    _found = Signal(object, object)  # tracks, and the search that found them

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.view = QQuickWidget()
        self.view.setClearColor(Qt.black)
        self.view.setResizeMode(QQuickWidget.SizeRootObjectToView)
        self._qml = QQmlComponent(self.view.engine())
        self._qml.setData(MOVIE_QML, QUrl())
        self._output = self._qml.create()
        self.view.setContent(QUrl(), self._qml, self._output)
        self._qt_player: QMediaPlayer = self._output.property("player")
        self.audio: QAudioOutput = self._qt_player.audioOutput()
        self._software_player = SoftwarePlayer(self._output.property("videoSink"), self.audio, self)
        self._player = self._qt_player
        self._devices = QMediaDevices(self)
        self._devices.audioOutputsChanged.connect(
            lambda: self.audio.setDevice(QMediaDevices.defaultAudioOutput())
        )
        self._qt_player.mediaStatusChanged.connect(self._on_qt_status)
        self._qt_player.errorOccurred.connect(self._on_qt_error)
        self._software_player.mediaStatusChanged.connect(self._on_status)
        self._software_player.errorOccurred.connect(lambda *_: self.failed.emit())
        self._sink = self._output.property("videoSink")
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._sink.subtitleTextChanged.connect(self._on_subtitle)
        self._found.connect(self._on_found, Qt.QueuedConnection)
        self._search: Search | None = None
        self._codec_missing = QTimer(self, singleShot=True)
        self._codec_missing.timeout.connect(self._use_software)
        self._reset()
        self._reset_tracks()

    def _reset(self) -> None:
        self._codec_missing.stop()
        self._target = 0.0  # where we last asked the player to go
        self._settled = False
        self._seek_time = time.time()
        self._picture_time = 0.0  # when a picture came that isn't clearly from the target
        self._position = 0.0  # last known position...
        self._since: float | None = None  # ...and since when it has been moving on from there
        self._play_time = 0.0
        self.at_end = False

    def _reset_tracks(self) -> None:
        self.tracks = tracks.Tracks()
        self.audio_track: int | None = None  # None for the movie's own choice...
        self._own_audio = -1  # ...which Qt makes when it opens it
        self.subtitles = -1  # off
        self._apply_tracks()
        if self._search:
            self._search.stop()
            self._search = None

    def choose_audio(self, track: int | None) -> None:
        """Follow it with a seek, which some movies need for the switch."""
        self.audio_track = track
        self._apply_tracks()

    def choose_subtitles(self, track: int) -> None:
        self.subtitles = track
        self._apply_tracks()

    def _apply_tracks(self) -> None:
        if self._player is self._software_player:
            self._player.audio_track = self.audio_track
            self._player.show_subtitles(self.subtitles)
            return
        player, audio = self._qt_player, self._own_audio if self.audio_track is None else self.audio_track
        if 0 <= audio < len(player.audioTracks()) and audio != player.activeAudioTrack():
            player.setActiveAudioTrack(audio)
        if self.subtitles < len(player.subtitleTracks()) and self.subtitles != player.activeSubtitleTrack():
            player.setActiveSubtitleTrack(self.subtitles)

    def _on_subtitle(self, text: str) -> None:
        if (words := tracks.plain(text)) != text:
            self._sink.setSubtitleText(words)

    def _on_found(self, found, search) -> None:
        if search is self._search:
            self.tracks = found

    def load(self, url: str) -> None:
        self._reset()
        self._reset_tracks()
        self._player = self._qt_player
        self._player.setPlaybackRate(1.0)
        self._player.setSource(QUrl(url))
        self._player.pause()  # shows the first picture

    def _use_software(self) -> None:
        """Qt can't show this movie, so take over from it."""
        qt = self._qt_player
        url, state, rate = qt.source(), qt.playbackState(), qt.playbackRate()
        self._player = self._software_player
        qt.stop()
        qt.setSource(QUrl())
        self._player.setSource(url)
        self._player.setPlaybackRate(rate)
        self._apply_tracks()
        self.seek(self._target)
        if state == QMediaPlayer.PlayingState:
            self._player.play()

    def unload(self) -> None:
        self._player.stop()
        self._player.setSource(QUrl())
        self._output.clearOutput()
        self._reset()
        self._reset_tracks()

    @property
    def duration(self) -> float:
        return self._player.duration() / 1000

    @property
    def running(self) -> bool:
        return self._player.playbackState() == QMediaPlayer.PlayingState

    @property
    def settled(self) -> bool:
        if not self._settled:
            # Odd files may never show a picture near the target. Don't wait forever.
            now = time.time()
            if (self._picture_time and now - self._picture_time > 1) or now - self._seek_time > 8:
                self._settled = True
        return self._settled

    @property
    def position(self) -> float:
        position = self._position
        if self.running and self.settled:
            now = time.time()
            if self._since:
                position += min(now - self._since, FRAME_GAP) * self._player.playbackRate()
            if now - (self._since or self._play_time) > FRAME_GAP:
                # No pictures: they are far apart, or only sound is left. Qt's own
                # position is coarser, but it also stands still when data runs out.
                position = max(position, self._player.position() / 1000)
        return min(position, self.duration or position)

    def play(self) -> None:
        if not self.running and not self.at_end:
            self._play_time = time.time()
            self._player.play()

    def pause(self) -> None:
        if self.running:
            self._position, self._since = self.position, None
            self._player.pause()

    def set_rate(self, rate: float) -> None:
        rate = round(rate, 2)  # fewer changes are easier on the sound
        if abs(rate - self._player.playbackRate()) > 0.001:
            self._player.setPlaybackRate(rate)

    def seek(self, target: float) -> None:
        self._target = self._position = target
        self._since = None
        self._settled = False
        self._picture_time = 0.0
        self._seek_time = self._play_time = time.time()
        self.at_end = False
        self._sink.setSubtitleText("")  # Qt would leave it until the next one is due
        # The very last moment often has no picture of its own.
        self._player.setPosition(round(max(0.0, min(target, self.duration - 0.1) if self.duration else target) * 1000))
        if self._player.playbackState() == QMediaPlayer.StoppedState:
            self._player.pause()

    def _on_frame(self, frame) -> None:
        now = time.time()
        if not frame.isValid():  # past the last picture
            self._settled = self._settled or self.duration > 0
            return
        if self._codec_missing.isActive():  # there is a picture, so it was the sound
            self._codec_missing.stop()
            self.silent.emit()
        start, end = frame.startTime() / 1e6, frame.endTime() / 1e6
        if start < 0:
            self._settled = True
            return
        if not self._settled:
            if not start - 0.1 <= self._target <= max(start, end) + 0.25:
                self._picture_time = self._picture_time or now
                return
            self._settled = True
        if self.running:
            self._position, self._since = start, now

    def _on_qt_status(self, status) -> None:
        if self._player is not self._qt_player:
            return
        if status == QMediaPlayer.LoadedMedia:
            # Qt shows AV1 only with help from the graphics card, and otherwise
            # nothing at all, without a word.
            for track in self._player.videoTracks()[:1]:
                if track.value(QMediaMetaData.VideoCodec) == QMediaFormat.VideoCodec.AV1:
                    return self._use_software()
        self._on_status(status)

    def _on_status(self, status) -> None:
        if status == QMediaPlayer.EndOfMedia:
            self._settled = self.at_end = True
            self._position, self._since = self.duration, None
            self.ended.emit()
        elif status == QMediaPlayer.LoadedMedia:
            if self._own_audio < 0:  # Qt says this again after some pauses
                self._own_audio = self._qt_player.activeAudioTrack()
            self._apply_tracks()
            if not self._search:
                self._search = Search(self._player.source(), self._found.emit)
                self._search.start()
        elif status == QMediaPlayer.InvalidMedia:
            self.failed.emit()

    def _on_qt_error(self, error, _text) -> None:
        if self._player is not self._qt_player:
            return
        if error == QMediaPlayer.FormatError and self.duration:
            # A codec is missing, for picture or sound. A picture will tell.
            self._codec_missing.start(3000 if self._player.source().isLocalFile() else 15000)
        elif error != QMediaPlayer.NoError:
            self.failed.emit()


class Search(threading.Thread):
    """Reads which tracks a movie has, which can take a moment over the network."""

    def __init__(self, url: QUrl, tell):
        super().__init__(name="tracks", daemon=True)
        self._url, self._tell = url, tell
        self._file: HttpFile | None = None
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True
        if self._file:
            self._file.abort()

    def run(self) -> None:
        try:
            if self._url.isLocalFile():
                source = self._url.toLocalFile()
            else:
                source = self._file = HttpFile(self._url.toString())
            if not self._stopped:
                found = tracks.read(source)
                if not self._stopped:
                    self._tell(found, self)
        except Exception:
            pass  # then there is no menu
        finally:
            if self._file:
                self._file.abort()


def stay_responsive() -> None:
    """A Mac slows down apps that are out of sight, so much that the connection
    to a friend breaks. This asks it not to. The computer can still go to sleep."""
    try:
        objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
        objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p

        def send(target, message, *args, types=()):
            call = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, *types)
            return call(("objc_msgSend", objc))(target, objc.sel_registerName(message.encode()), *args)

        string = send(objc.objc_getClass(b"NSString"), "stringWithUTF8String:",
                      b"Watching with a friend", types=(ctypes.c_char_p,))
        info = send(objc.objc_getClass(b"NSProcessInfo"), "processInfo")
        user_initiated_allowing_idle_system_sleep = 0x00FFFFFF & ~(1 << 20)
        activity = send(info, "beginActivityWithOptions:reason:", user_initiated_allowing_idle_system_sleep,
                        string, types=(ctypes.c_uint64, ctypes.c_void_p))
        send(activity, "retain")
    except Exception:
        pass  # nice to have, never worth an error


class Awake:
    """Keeps the display on while the movie runs, if the system lets us."""

    def __init__(self):
        self._helper: subprocess.Popen | None = None
        self._bus = False

    def set(self, on: bool) -> None:
        try:
            if sys.platform == "darwin":
                self._mac(on)
            else:
                self._linux(on)
        except Exception:
            pass  # nice to have, never worth an error

    def _mac(self, on: bool) -> None:
        if on and not self._helper:
            self._helper = subprocess.Popen(["caffeinate", "-d", "-w", str(os.getpid())])
        elif not on and self._helper:
            self._helper.terminate()
            self._helper.wait()
            self._helper = None

    def _linux(self, on: bool) -> None:
        from PySide6.QtDBus import QDBusConnection, QDBusMessage

        if on and not self._bus:
            bus = QDBusConnection.connectToBus(QDBusConnection.SessionBus, "awake")
            name = "org.freedesktop.ScreenSaver"
            call = QDBusMessage.createMethodCall(name, "/org/freedesktop/ScreenSaver", name, "Inhibit")
            call.setArguments(["Byte Stream", "Playing a movie"])
            bus.send(call)
        elif not on and self._bus:
            QDBusConnection.disconnectFromBus("awake")  # which also ends the request
        self._bus = on


class ElidedLabel(QLabel):
    """One line that ends in "…" when there is no room for all of it."""

    def __init__(self, name: str):
        super().__init__(objectName=name)
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self._full = ""

    def set_full(self, text: str) -> None:
        self._full = " ".join(text.split())
        self._elide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        self.setText(self.fontMetrics().elidedText(self._full, Qt.ElideRight, self.width()))


class Bar(QSlider):
    """A slider that goes to where you click."""

    dragged = Signal(int)
    chosen = Signal(int)

    def __init__(self):
        super().__init__(Qt.Horizontal, focusPolicy=Qt.NoFocus)

    def _move(self, event) -> None:
        handle = 14
        span = max(1, self.width() - handle)
        part = (event.position().x() - handle / 2) / span
        self.setValue(self.minimum() + round(max(0.0, min(1.0, part)) * (self.maximum() - self.minimum())))
        self.dragged.emit(self.value())

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.setSliderDown(True)
            self._move(event)

    def mouseMoveEvent(self, event) -> None:
        if self.isSliderDown():
            self._move(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.isSliderDown():
            self.setSliderDown(False)
            self.chosen.emit(self.value())

    def wheelEvent(self, event) -> None:
        event.ignore()


class Home(QWidget):
    opened = Signal(str)  # a file
    join = Signal(str)  # a code
    cancelled = Signal()

    def __init__(self):
        super().__init__(objectName="home", acceptDrops=True)
        self.setAttribute(Qt.WA_StyledBackground)

        self.drop = QPushButton(objectName="drop", minimumHeight=170)
        self.drop.clicked.connect(self._choose)
        inside = QVBoxLayout(self.drop, spacing=4)
        inside.addStretch()
        for part in (label("Open a movie", "strong"), label("Drop a file here, or click to choose one", "dim")):
            part.setAttribute(Qt.WA_TransparentForMouseEvents)
            inside.addWidget(part, alignment=Qt.AlignCenter)
        inside.addStretch()

        self.code = QLineEdit(placeholderText="Paste the code")
        self.code.returnPressed.connect(self._join)
        self.join_button = QPushButton("Join", objectName="primary")
        self.join_button.clicked.connect(self._join)
        row = QHBoxLayout(spacing=8)
        row.addWidget(self.code)
        row.addWidget(self.join_button)

        self.message = label(name="message")
        self.message.setWordWrap(True)
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self.cancelled)
        status = QWidget(minimumHeight=60)
        line = QHBoxLayout(status, contentsMargins=QMargins(), spacing=12)
        line.addWidget(self.message, 1)
        line.addWidget(self.cancel)

        self.newer = QPushButton(focusPolicy=Qt.NoFocus)  # says which version there is
        self.newer.hide()

        column = QWidget(maximumWidth=480)
        layout = QVBoxLayout(column, spacing=8)
        layout.addWidget(label("Watch a movie together", "heading"), alignment=Qt.AlignCenter)
        layout.addSpacing(16)
        layout.addWidget(self.drop)
        layout.addSpacing(20)
        layout.addWidget(label("Got a code from your friend?", "dim"))
        layout.addLayout(row)
        layout.addWidget(status)
        layout.addWidget(self.newer, alignment=Qt.AlignCenter)
        outer = QHBoxLayout(self)
        outer.addStretch(1)
        outer.addWidget(column, 100, Qt.AlignVCenter)
        outer.addStretch(1)
        self.say("")

    def say(self, text: str, busy: bool = False, cancel: bool = True) -> None:
        self.message.setText(text)
        restyle(self.message, busy=busy)
        self.cancel.setVisible(busy and cancel)
        for widget in (self.drop, self.code, self.join_button, self.newer):
            widget.setDisabled(busy)
        self.setAcceptDrops(not busy)

    def _choose(self) -> None:
        from .session import MOVIE_TYPES

        kinds = " ".join("*" + kind for kind in MOVIE_TYPES)
        path, _ = QFileDialog.getOpenFileName(self, "Open a movie", "", f"Movies ({kinds});;All files (*)")
        if path:
            self.opened.emit(path)

    def _join(self) -> None:
        if code := "".join(self.code.text().split()):
            self.join.emit(code)

    def dragEnterEvent(self, event) -> None:
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
            restyle(self.drop, dragging=True)

    def dragLeaveEvent(self, _event) -> None:
        restyle(self.drop, dragging=False)

    def dropEvent(self, event) -> None:
        restyle(self.drop, dragging=False)
        event.acceptProposedAction()
        self.opened.emit(next(url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()))


class PlayerPage(QWidget):
    """The picture with everything that lies on top of it. Only looks, no decisions."""

    def __init__(self, video: QWidget):
        super().__init__()

        def button(text: str = "", name: str = "") -> QPushButton:
            return QPushButton(text, objectName=name, focusPolicy=Qt.NoFocus)

        def icon_button(tip: str) -> QPushButton:
            made = button(name="icon")
            made.setIconSize(QSize(24, 24))
            made.setToolTip(tip)
            made.setAccessibleName(tip)
            return made

        self.leave = button("Leave")
        self.title = ElidedLabel("title")
        self.friend = button(name="friend")
        self.top = QFrame(objectName="top")
        line = QHBoxLayout(self.top, contentsMargins=QMargins(16, 12, 12, 32), spacing=12)
        line.addWidget(self.leave)
        line.addWidget(self.title, 1)
        line.addWidget(self.friend)

        self.play = icon_button("Play or pause (Space)")
        self.time = label("0:00")
        self.seek = Bar()
        self.duration = label("0:00")
        self.emotes = icon_button("Emotes (1 to 8)")
        self.emotes.setIcon(icon("emotes"))
        self.tracks = icon_button("Audio and subtitles")
        self.tracks.setIcon(icon("tracks"))
        self.tracks.hide()  # until there is something to choose
        self.menu = QMenu(self)
        self.mute = icon_button("Mute (M)")
        self.volume = Bar()
        self.volume.setFixedWidth(100)
        self.volume.setRange(0, 100)
        self.volume.setValue(100)
        self.full = icon_button("Full screen (F)")
        self.bottom = QFrame(objectName="bottom")
        line = QHBoxLayout(self.bottom, contentsMargins=QMargins(12, 32, 12, 8), spacing=10)
        for widget in (self.play, self.time, self.seek, self.duration, self.emotes, self.tracks, self.mute, self.volume, self.full):
            line.addWidget(widget, 1 if widget is self.seek else 0)
        for bar in (self.top, self.bottom):
            policy = bar.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            bar.setSizePolicy(policy)

        self.picker = QFrame(objectName="emotes")
        self.picker.hide()
        line = QHBoxLayout(self.picker, contentsMargins=QMargins(8, 4, 8, 4), spacing=2)
        self.picks: dict[str, QPushButton] = {}
        for number, (name, text) in enumerate(reactions.EMOTES.items(), 1):
            self.picks[name] = icon_button(f"{text} ({number})")
            self.picks[name].setIcon(QIcon(reactions.picture(name)))
            self.picks[name].setIconSize(QSize(32, 32))
            line.addWidget(self.picks[name])

        self.note = label(name="pill")
        self.hold = label(name="pill")

        self.invite = QFrame(objectName="invite", maximumWidth=440)
        self.code = QLineEdit(readOnly=True, focusPolicy=Qt.ClickFocus, alignment=Qt.AlignCenter)
        self.copy = button("Copy code", "primary")
        self.hide_invite = button("Hide")
        about = label("Send them this code to paste into Byte Stream.", "dim")
        about.setWordWrap(True)
        row = QHBoxLayout(spacing=8)
        row.addWidget(self.copy, 1)
        row.addWidget(self.hide_invite)
        card = QVBoxLayout(self.invite, contentsMargins=QMargins(24, 22, 24, 24), spacing=6)
        card.addWidget(label("Invite your friend", "strong"))
        card.addWidget(about)
        card.addSpacing(10)
        card.addWidget(self.code)
        card.addSpacing(6)
        card.addLayout(row)

        over = QWidget()
        stack = QVBoxLayout(over, contentsMargins=QMargins(), spacing=0)
        stack.addWidget(self.top)
        stack.addWidget(self.note, alignment=Qt.AlignHCenter)
        stack.addStretch()
        centre = QHBoxLayout(contentsMargins=QMargins(16, 0, 16, 0))
        centre.addStretch(1)
        centre.addWidget(self.invite, 100)
        centre.addStretch(1)
        stack.addLayout(centre)
        stack.addSpacing(12)
        stack.addWidget(self.hold, alignment=Qt.AlignHCenter)
        stack.addStretch()
        stack.addWidget(self.picker, alignment=Qt.AlignRight)
        stack.addWidget(self.bottom)

        layers = QGridLayout(self, contentsMargins=QMargins())
        layers.addWidget(video, 0, 0)
        layers.addWidget(over, 0, 0)
        over.raise_()

    def show_friend(self, here: bool, text: str) -> None:
        dot = QPixmap(20, 20)
        dot.loadFromData(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><circle cx="20" cy="20" r="11" '
            f'fill="{"#5fd38a" if here else "#a5a5b0"}"/></svg>'.encode(),
            "SVG",
        )
        self.friend.setIcon(QIcon(dot))
        self.friend.setText(text)


class MainWindow(QMainWindow):
    _event = Signal(str, object)  # carries session events over to this thread

    def __init__(self, session_factory=None):
        super().__init__(windowTitle="Byte Stream")
        self.resize(1000, 640)
        self.setMinimumSize(560, 460)
        self.setStyleSheet(STYLE)

        self.movie = Movie(self)
        self.home = Home()
        self.page = PlayerPage(self.movie.view)
        self.pages = QStackedWidget()
        self.pages.addWidget(self.home)
        self.pages.addWidget(self.page)
        self.setCentralWidget(self.pages)
        self.home.setFocus()
        self.awake = Awake()

        self.movie.ended.connect(self._movie_ended)
        self.movie.failed.connect(self._movie_failed)
        self.movie.silent.connect(
            lambda: self._note("This movie's sound can't be played here, so it will be silent.", 10)
        )
        self.home.opened.connect(self._host)
        self.home.join.connect(self._join)
        self.home.cancelled.connect(lambda: self._go_home())

        page = self.page
        page.leave.clicked.connect(lambda: self._go_home())
        page.friend.clicked.connect(lambda: page.invite.setVisible(self.role == "host"))
        page.hide_invite.clicked.connect(page.invite.hide)
        page.copy.clicked.connect(self._copy)
        page.play.clicked.connect(self._toggle_play)
        page.seek.dragged.connect(lambda ms: page.time.setText(clock(ms / 1000)))
        page.seek.chosen.connect(lambda ms: self._seek(ms / 1000))
        page.emotes.clicked.connect(lambda: page.picker.setVisible(page.picker.isHidden()))
        for name, pick in page.picks.items():
            pick.clicked.connect(lambda _on, name=name: self._emote(name))
        page.tracks.clicked.connect(self._choose_tracks)
        page.mute.clicked.connect(self._toggle_mute)
        page.volume.dragged.connect(self._set_volume)
        page.full.clicked.connect(self._toggle_full)
        for key, action in {
            Qt.Key_Space: self._toggle_play,
            Qt.Key_Left: lambda: self._skip(-10),
            Qt.Key_Right: lambda: self._skip(10),
            Qt.Key_F: self._toggle_full,
            Qt.Key_M: self._toggle_mute,
            Qt.Key_Escape: lambda: self.isFullScreen() and self._toggle_full(),
            **{Qt.Key(Qt.Key_1 + n): partial(self._emote, name) for n, name in enumerate(reactions.EMOTES)},
        }.items():
            QShortcut(QKeySequence(key), page, action, autoRepeat=False)

        self._note_timer = QTimer(self, singleShot=True)
        self._note_timer.timeout.connect(page.note.hide)
        self._copied_timer = QTimer(self, singleShot=True, interval=1500)
        self._copied_timer.timeout.connect(lambda: page.copy.setText("Copy code"))
        self._timer = QTimer(self, interval=TICK, timerType=Qt.PreciseTimer)
        self._timer.timeout.connect(self._tick)

        self._new_room()
        self._opening = False
        self._show_volume()
        self._event.connect(self._on_event, Qt.QueuedConnection)
        if session_factory is None:
            from . import session

            session_factory = session.Session
        self.session = session_factory(self._event.emit)

    def look_for_updates(self) -> None:
        from .updates import Updates

        def offer(version):
            self.home.newer.setText(f"Update to version {version}")
            self.home.newer.show()

        def reopen():
            from .updates import reopen

            reopen()
            self.close()

        updates = self._updates = Updates(self)
        updates.available.connect(offer)
        updates.status.connect(lambda text: self.home.say(text, busy=True, cancel=False))
        updates.failed.connect(self.home.say)
        updates.installed.connect(reopen)
        self.home.newer.clicked.connect(updates.start)
        updates.check()

    # ---- Entering and leaving a room

    def _new_room(self) -> None:
        self.role: str | None = None  # set while a movie is open
        self.follower: Follower | None = None
        self.state: State | None = None
        self.buffer = Buffer()
        self.friend_here = False
        self.connected = True
        self.relayed = False
        self.their_version = version_number(__version__)
        self._emote_time = 0.0
        self.page.picker.hide()
        for emote in self.page.findChildren(reactions.Emote):
            emote.setParent(None)
            emote.deleteLater()
        self._aim: float | None = None  # where we asked to go, until the room answers
        self._aim_time = 0.0
        self._holding_since = 0.0
        self._mouse = QCursor.pos()
        self._mouse_time = time.time()
        self.page.note.hide()
        self.page.hold.hide()
        self.page.code.setText("Creating code…")
        self.page.copy.setEnabled(False)

    def _host(self, path: str) -> None:
        self._enter("Opening…", lambda: self.session.host(path))

    def _join(self, code: str) -> None:
        self._enter("Connecting to your friend…", lambda: self.session.join(code))

    def _enter(self, text: str, start) -> None:
        if not self._opening and not self.role:
            self._opening = True
            self._new_room()
            self.home.say(text, busy=True)
            start()

    def _opened(self, room: dict) -> None:
        self._opening = False
        self.role = room["role"]
        self.follower = Follower(self.role, room["size"])
        self.friend_here = self.role == "guest"
        if self.role == "guest":
            self.buffer = Buffer(complete=False)  # until the session says more
        name = Path(room["name"]).stem
        self.setWindowTitle(name)
        self.page.title.set_full(name)
        self.page.invite.setVisible(self.role == "host")
        self.home.say("")
        self.home.code.clear()
        self.pages.setCurrentWidget(self.page)
        self.page.setFocus()
        self.movie.load(room["url"])
        self._show_friend()
        if room.get("version"):
            self._on_version(room["version"])
        self._timer.start()
        self._tick()

    def _go_home(self, reason: str = "") -> None:
        self.session.leave()
        self._opening = False
        self._timer.stop()
        if self.role:
            self.movie.unload()
        self._new_room()
        self.awake.set(False)
        self.unsetCursor()
        if self.isFullScreen():
            self._toggle_full()
        self.setWindowTitle("Byte Stream")
        self.home.say(reason)
        self.pages.setCurrentWidget(self.home)
        self.home.setFocus()

    def closeEvent(self, event) -> None:
        self._timer.stop()
        self.hide()
        self.movie.unload()
        self.awake.set(False)
        self.session.close()
        event.accept()

    # ---- News from the session

    def _on_event(self, name: str, data) -> None:
        if name == "opened":
            if self._opening:
                self._opened(data)
        elif self._opening or self.role:  # otherwise it is from a room we left
            getattr(self, f"_on_{name}")(data)

    def _on_error(self, text: str) -> None:
        self._go_home(text)

    def _on_ended(self, _data) -> None:
        self._go_home("Your friend closed the movie.")

    def _on_problem(self, text: str) -> None:
        self._note(text, max(6, len(text) / 12))  # long enough to read it

    def _on_invite(self, code: str) -> None:
        self.page.code.setText(code)
        self.page.code.setCursorPosition(0)
        self.page.copy.setEnabled(True)

    def _on_buffer(self, buffer: Buffer) -> None:
        self.buffer = buffer

    def _on_route(self, route: str) -> None:
        self.relayed = route == "relay"
        self._show_friend()

    def _on_version(self, theirs: str) -> None:
        self.their_version = version_number(theirs)
        if theirs != __version__:
            self._note(f"Your friend has version {theirs} and you have {__version__}. It works best with the same one.", 8)

    @property
    def shares_audio(self) -> bool:
        return self.their_version >= (0, 6)

    @property
    def shares_emotes(self) -> bool:
        return self.their_version >= (0, 7)

    def _on_connection(self, status: str) -> None:
        self.connected = self.friend_here = status == "connected"
        self._show_friend()

    def _on_friend(self, news: str) -> None:
        self.friend_here = news in ("joined", "back")
        if self.friend_here:
            self.page.invite.hide()
        self._note(
            {
                "joined": "Your friend joined",
                "back": "Your friend is back",
                "left": "Your friend left",
                "lost": "Your friend lost connection. They can rejoin with the same code.",
            }[news]
        )
        self._show_friend()

    def _on_state(self, state: State) -> None:
        before, self.state = self.state, state
        self._aim = None
        if self.role and state.audio != self.movie.audio_track:
            self.movie.choose_audio(state.audio)
        if before and self.role and state.count != before.count and state.actor != self.role:
            if state.action == "seek":
                self._note(f"Your friend jumped to {clock(state.position)}")
            elif state.action == "play":
                self._note("Your friend pressed play")
            elif state.action == "audio":
                names = self.movie.tracks.audio
                known = state.audio is not None and state.audio < len(names)
                self._note(f"Your friend changed the audio to {names[state.audio]}" if known
                           else "Your friend changed the audio")
            elif not self._is_end(state.position):  # the movie just ran out
                self._note("Your friend paused")
        if self.role:
            self._tick()

    # ---- What people ask for. The room decides, and the player follows it.

    @property
    def _can_act(self) -> bool:
        return bool(self.state and self.movie.duration)

    def _is_end(self, position: float) -> bool:
        return self.movie.duration > 0 and self.movie.duration - position < AT_END

    def _toggle_play(self) -> None:
        if not self._can_act:
            return
        if self.state.playing:
            self.session.act("pause", self.movie.position)
        elif self._is_end(self.movie.position):
            self.session.act("play", 0.0)
        else:
            self.session.act("play")

    def _seek(self, position: float) -> None:
        if self._can_act:
            self._aim = max(0.0, min(self.movie.duration, position))
            self._aim_time = time.time()
            self.session.act("seek", self._aim)

    def _skip(self, seconds: float) -> None:
        self._seek((self.movie.position if self._aim is None else self._aim) + seconds)

    def _emote(self, name: str) -> None:
        if not self.friend_here:
            return self._note("Your friend isn't here to see that")
        if not self.shares_emotes:
            return self._note("Your friend needs to update Byte Stream to see emotes")
        if time.monotonic() - self._emote_time >= reactions.GAP:
            self._emote_time = time.monotonic()
            self.session.emote(name)
            self._show_emote(name, mine=True)

    def _on_emote(self, name) -> None:
        self._show_emote(name, mine=False)

    def _show_emote(self, name, mine: bool) -> None:
        # The friend may have a newer version, with emotes we don't know.
        shown = self.page.findChildren(reactions.Emote)
        if name in reactions.EMOTES and sum(emote.mine == mine for emote in shown) < reactions.MOST:
            reactions.Emote(self.page, name, mine)

    def _choose_tracks(self) -> None:
        menu, found = self.page.menu, self.movie.tracks
        menu.clear()

        def section(title, names, current, choose):
            menu.addAction(title).setEnabled(False)
            group = QActionGroup(menu)
            for number, name in names:
                action = menu.addAction(name.replace("&", "&&"))
                action.setCheckable(True)
                action.setChecked(number == current)
                action.triggered.connect(lambda _on, number=number: choose(number))
                group.addAction(action)

        if len(found.audio) > 1:
            current = found.default if self.movie.audio_track is None else self.movie.audio_track
            title = "Audio, for both of you" if self.shares_audio else "Audio (your friend needs to update first)"
            section(title, enumerate(found.audio), current, self._choose_audio)
            for action in menu.actions():
                action.setEnabled(self.shares_audio and action.isCheckable())
        if len(found.audio) > 1 and found.subtitles:
            menu.addSeparator()
        if found.subtitles:
            names = [(-1, "Off"), *enumerate(found.subtitles)]
            section("Subtitles, only for you", names, self.movie.subtitles, self.movie.choose_subtitles)
            for number, action in enumerate(menu.actions()[-len(found.subtitles):]):
                if number in found.pictures:
                    action.setText(action.text() + " (can't be shown)")
                    action.setEnabled(False)
        button, size = self.page.tracks, menu.sizeHint()
        corner = button.mapToGlobal(QPoint(button.width() - size.width(), -size.height()))
        menu.popup(corner)

    def _choose_audio(self, track: int) -> None:
        current = self.movie.tracks.default if self.movie.audio_track is None else self.movie.audio_track
        if self._can_act and track != current:
            self.session.act("audio", track)

    def _movie_ended(self) -> None:
        if self.role == "host" and self.state and self.state.playing:
            self.session.act("pause", self.movie.duration)

    def _movie_failed(self) -> None:
        if self.role:
            self._go_home(CANT_PLAY[self.role])

    # ---- Following the shared timeline

    def _tick(self) -> None:
        movie = self.movie
        self.follower.state = self.state
        orders = self.follower.step(
            time.time(), Player(movie.position, movie.duration, movie.settled), self.buffer
        )
        if not orders.play:
            movie.pause()
        if orders.seek is not None:
            movie.seek(orders.seek)
            if self.role == "guest":
                self.buffer = Buffer(complete=False)  # what we knew was about the old position
        if orders.play:
            movie.set_rate(orders.rate)
            movie.play()
        if orders.ready:
            self.session.ready(self.state.epoch)
        if orders.stall:
            self.session.stall(self.state.epoch, movie.position)
        self._render()

    # ---- What's on screen

    def _render(self) -> None:
        page, now = self.page, time.time()
        running = bool(self.state and self.state.running)
        playing = bool(self.state and self.state.playing)
        self.awake.set(running)

        if page.play.property("playing") != playing:
            page.play.setProperty("playing", playing)
            page.play.setIcon(icon("pause" if playing else "play"))
        page.seek.setMaximum(max(1, round(self.movie.duration * 1000)))
        page.duration.setText(clock(self.movie.duration))
        page.tracks.setVisible(len(self.movie.tracks.audio) > 1 or bool(self.movie.tracks.subtitles))
        if self._aim is not None and now - self._aim_time > 3:
            self._aim = None
        if not page.seek.isSliderDown():
            position = self.movie.position if self._aim is None else self._aim
            page.seek.setValue(round(position * 1000))
            page.time.setText(clock(position))

        # Every start has a short wait. Only mention the ones people notice.
        text = ""
        if not self.connected:
            text = "Reconnecting…"
        elif playing and not running and self.state.waiting:
            self._holding_since = self._holding_since or now
            if now - self._holding_since > 0.5:
                mine = self.role in self.state.waiting
                text = "Buffering…" if mine else "Waiting for your friend to buffer…"
        else:
            self._holding_since = 0.0
        page.hold.setText(text)
        page.hold.setVisible(bool(text))

        if QCursor.pos() != self._mouse:
            self._mouse, self._mouse_time = QCursor.pos(), now
        busy = (
            not running
            or now - self._mouse_time < HIDE_CONTROLS_AFTER
            or page.invite.isVisible()
            or page.seek.isSliderDown()
            or page.volume.isSliderDown()
            or page.bottom.underMouse()
            or page.picker.underMouse()
            or page.menu.isVisible()
            or page.leave.underMouse()
            or page.friend.underMouse()
        )
        if busy != page.top.isVisible():
            page.top.setVisible(busy)
            page.bottom.setVisible(busy)
            if not busy:
                page.picker.hide()
            self.setCursor(Qt.ArrowCursor if busy else Qt.BlankCursor)

    def _show_friend(self) -> None:
        if self.friend_here:
            text = "Watching together" + (" (slower, relayed connection)" if self.relayed else "")
        else:
            text = "Reconnecting…" if self.role == "guest" else "Friend not here yet"
        self.page.show_friend(self.friend_here, text)

    def _note(self, text: str, seconds: float = 3.5) -> None:
        self.page.note.setText(textwrap.fill(text, 64))
        self.page.note.show()
        self._note_timer.start(round(seconds * 1000))

    def _copy(self) -> None:
        QGuiApplication.clipboard().setText(self.page.code.text())
        self.page.copy.setText("Copied")
        self._copied_timer.start()

    def _set_volume(self, percent: int) -> None:
        # Ears hear loudness on a curve, so the slider follows one too.
        self.movie.audio.setVolume((percent / 100) ** 2)
        self.movie.audio.setMuted(percent == 0)
        self._show_volume()

    def _toggle_mute(self) -> None:
        self.movie.audio.setMuted(not self.movie.audio.isMuted())
        self._show_volume()

    def _show_volume(self) -> None:
        self.page.mute.setIcon(icon("muted" if self.movie.audio.isMuted() else "sound"))
        self.page.full.setIcon(icon("shrink" if self.isFullScreen() else "expand"))

    def _toggle_full(self) -> None:
        self.setWindowState(self.windowState() ^ Qt.WindowFullScreen)
        self._show_volume()


def main() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # let Ctrl+C in a terminal work
    app = QApplication(sys.argv)
    app.setApplicationName("Byte Stream")
    if sys.platform == "darwin":
        stay_responsive()
    app.setDesktopFileName("byte-stream")
    app.setWindowIcon(QIcon(str(Path(__file__).with_name("icon.svg"))))
    app.setStyle("Fusion")  # the same look on every system
    app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    window = MainWindow()
    window.show()
    from .updates import installed

    if installed():
        window.look_for_updates()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
