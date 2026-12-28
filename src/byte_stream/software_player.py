"""Plays what Qt's player can't, most of all AV1 video on computers whose
graphics card doesn't decode it.

`SoftwarePlayer` stands in for QMediaPlayer: it has the few methods and signals
the window uses. FFmpeg, by way of PyAV, decodes in a thread. A timer in the
window's thread puts each picture on screen when it's due and keeps the sound
device filled.
"""

import http.client
import io
import threading
import time
from collections import deque
from urllib.parse import urlsplit

import av
import numpy as np
from PySide6.QtCore import QObject, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioFormat, QAudioOutput, QAudioSink, QMediaPlayer, QVideoFrame, QVideoFrameFormat

from .tracks import default_audio, is_text, plain

PICTURES = 12  # decoded ahead, if there is sound for as long
MOST_PICTURES = 48
MOST_SUBTITLES = 3  # at the same time
SOUND = 0.6  # seconds decoded ahead
SOUND_RATE = 48000
SOUND_BUFFER = 0.2

F = QVideoFrameFormat
PIXELS = {"yuv420p": F.Format_YUV420P, "yuvj420p": F.Format_YUV420P, "yuv420p10le": F.Format_YUV420P10}
# From the numbers FFmpeg uses to the names Qt uses.
SPACES = {1: F.ColorSpace_BT709, 5: F.ColorSpace_BT601, 6: F.ColorSpace_BT601, 9: F.ColorSpace_BT2020}
TRANSFERS = {1: F.ColorTransfer_BT709, 6: F.ColorTransfer_BT601, 16: F.ColorTransfer_ST2084, 18: F.ColorTransfer_STD_B67}


class HttpFile(io.RawIOBase):
    """The movie at an http address, as a file. `abort` ends a read that is
    waiting for data, which FFmpeg's own http code can't do from here."""

    def __init__(self, url: str):
        parts = urlsplit(url)
        self._host, self._path = parts.netloc, parts.path
        self._offset = 0
        self._size = None
        self._answer = self._socket = None
        self._aborted = False
        self._request()

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._offset

    def seek(self, offset, whence=0):
        target = offset + (0, self._offset, self._size)[whence]
        if target != self._offset:
            self._drop()
            self._offset = target
        return target

    def read(self, count=-1):
        if self._offset >= self._size:
            return b""
        if not self._answer:
            self._request()
        data = self._answer.read(count if count >= 0 else None)
        if not data:
            raise OSError("The movie stopped arriving")
        self._offset += len(data)
        return data

    def abort(self):
        self._aborted = True
        self._drop()

    def _request(self):
        connection = http.client.HTTPConnection(self._host)
        connection.connect()
        self._socket = connection.sock
        if self._aborted:
            self._drop()
            raise OSError("Aborted")
        connection.request("GET", self._path, headers={"Range": f"bytes={self._offset}-"})
        self._answer = connection.getresponse()
        if self._answer.status != 206:
            raise OSError("The movie isn't there")
        self._size = int(self._answer.getheader("Content-Range").rpartition("/")[2])

    def _drop(self):
        self._answer = None
        if self._socket:
            try:
                self._socket.shutdown(2)
            except OSError:
                pass


class Decoder(threading.Thread):
    """Decodes from one position onward until stopped. A seek starts a new one."""

    def __init__(self, url: QUrl, start: float, audio: int | None = None):
        super().__init__(name="decoder", daemon=True)
        self.url, self.start_at = url, start
        self.audio = audio  # the number of the track, or None for the movie's own choice
        self.pictures: deque[QVideoFrame] = deque()
        self.sounds: deque[tuple[float, np.ndarray]] = deque()
        self.subtitles: dict[int, deque[tuple[float, float, str]]] = {}  # of all tracks: from, until, text
        self.duration = 0.0
        self.done = False
        self.error = ""
        self._file: HttpFile | None = None
        self._stopped = threading.Event()

    def stop(self) -> None:
        self._stopped.set()
        if self._file:
            self._file.abort()

    def run(self) -> None:
        try:
            if self.url.isLocalFile():
                source = self.url.toLocalFile()
            else:
                source = self._file = HttpFile(self.url.toString())
                if self._stopped.is_set():  # while it was still connecting
                    source.abort()
                    raise OSError("Stopped")
            with av.open(source) as movie:
                self._decode(movie)
        except Exception as error:  # FFmpeg, files and the network each have their own
            if not self._stopped.is_set():
                self.error = str(error) or type(error).__name__
        self.done = True

    def _decode(self, movie) -> None:
        if not movie.streams.video:
            raise ValueError("There is no video")
        picture = movie.streams.video[0]
        picture.codec_context.thread_type = "AUTO"
        streams = [picture]
        number = self.audio
        if number is None or number >= len(movie.streams.audio):
            number = default_audio(movie)
        has_sound = bool(movie.streams.audio) and movie.streams.audio[number].codec_context is not None
        if has_sound:
            streams.append(movie.streams.audio[number])
        texts = {stream.index: n for n, stream in enumerate(movie.streams.subtitles) if is_text(stream)}
        self.subtitles = {n: deque() for n in texts.values()}
        streams += [movie.streams[index] for index in texts]
        resampler = av.AudioResampler("flt", "stereo", SOUND_RATE)
        began = (movie.start_time or 0) / av.time_base
        duration = (movie.duration or 0) / av.time_base
        if self.start_at > 0:
            movie.seek(round((self.start_at + began) * av.time_base))
        self.duration = duration

        any_picture = False
        shown = None  # the newest picture from before the start
        for packet in movie.demux(streams):
            if self._stopped.is_set():
                return
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                continue  # a damaged spot
            if packet.stream.index in texts:
                self._add_subtitle(self.subtitles[texts[packet.stream.index]], packet, frames, began)
                continue
            for frame in frames:
                if frame.time is None:
                    continue
                at = frame.time - began
                if isinstance(frame, av.VideoFrame):
                    any_picture = True
                    length = float(frame.duration * frame.time_base) if frame.duration else 0.04
                    if at + length <= self.start_at:
                        shown = (frame, at, length)
                    else:
                        shown = None
                        self.pictures.append(to_qt(frame, at, length))
                else:
                    for part in resampler.resample(frame):
                        self._add_sound(at, part)
            while self._enough(has_sound) and not self._stopped.wait(0.01):
                pass
        if not any_picture:
            raise ValueError("No picture could be decoded")
        if shown and not self.pictures:  # a start at the very end
            self.pictures.append(to_qt(*shown))

    def _add_subtitle(self, track: deque, packet, parts, began: float) -> None:
        text = "\n".join(plain(part.ass.decode(errors="replace").split(",", 8)[-1]) for part in parts if part.ass)
        if text.strip() and packet.pts is not None:
            start = float(packet.pts * packet.time_base) - began
            # Without a length, a few seconds are enough to read it.
            track.append((start, start + (float(packet.duration * packet.time_base) if packet.duration else 4), text))

    def _add_sound(self, at: float, part) -> None:
        samples = part.to_ndarray().reshape(-1, 2)
        early = round((self.start_at - at) * SOUND_RATE)
        if early < len(samples):
            self.sounds.append((max(at, self.start_at), samples[max(0, early):]))

    def _enough(self, has_sound: bool) -> bool:
        count = len(self.pictures)
        try:
            ahead = self.sounds[-1][0] - self.sounds[0][0]
        except IndexError:
            ahead = 0
        return count >= MOST_PICTURES or (count >= PICTURES and (ahead >= SOUND or not has_sound))


def to_qt(frame, at: float, length: float) -> QVideoFrame:
    if frame.format.name not in PIXELS:
        frame = frame.reformat(format="yuv420p10le" if frame.format.components[0].bits > 8 else "yuv420p")
    kind = QVideoFrameFormat(QSize(frame.width, frame.height), PIXELS[frame.format.name])
    space = SPACES.get(int(frame.colorspace), F.ColorSpace_BT709 if frame.height > 576 else F.ColorSpace_BT601)
    kind.setColorSpace(space)
    kind.setColorTransfer(TRANSFERS.get(int(getattr(frame, "color_trc", 1)), F.ColorTransfer_BT709))
    full = int(frame.color_range) == 2
    kind.setColorRange(F.ColorRange_Full if full else F.ColorRange_Video)
    made = QVideoFrame(kind)
    if not made.map(QVideoFrame.WriteOnly):
        raise MemoryError("No room for a picture")
    for index, plane in enumerate(frame.planes):
        source = np.frombuffer(plane, np.uint8).reshape(plane.height, -1)
        target = np.frombuffer(made.bits(index), np.uint8)
        stride = made.bytesPerLine(index)
        target = target[: stride * plane.height].reshape(plane.height, stride)
        width = min(stride, source.shape[1])
        target[:, :width] = source[:, :width]
    made.unmap()
    made.setStartTime(round(at * 1e6))
    made.setEndTime(round((at + length) * 1e6))
    return made


class SoftwarePlayer(QObject):
    mediaStatusChanged = Signal(object)
    errorOccurred = Signal(object, str)

    def __init__(self, sink, audio: QAudioOutput, parent: QObject):
        super().__init__(parent)
        self._sink, self.audio = sink, audio
        self._url = QUrl()
        self._decoder: Decoder | None = None
        self._state = QMediaPlayer.StoppedState
        self._rate = 1.0
        self._duration = 0.0
        self.audio_track: int | None = None  # from the next seek on
        self._subtitles = -1
        self._timer = QTimer(self, interval=5, timerType=Qt.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._speaker = Speaker(audio)
        self._reset(0.0)

    def _reset(self, position: float) -> None:
        self._at = position  # where the movie is...
        self._since: float | None = None  # ...and since when it has been moving on
        self._shown_until: float | None = None  # end of the picture on screen
        self._speaker.clear()

    # ---- What the window uses

    def setSource(self, url: QUrl) -> None:
        self.stop()
        self._url = url
        self._duration = 0.0

    def source(self) -> QUrl:
        return self._url

    def play(self) -> None:
        self._begin(QMediaPlayer.PlayingState)

    def pause(self) -> None:
        self._at, self._since = self._now(), None
        self._speaker.pause()
        self._begin(QMediaPlayer.PausedState)

    def stop(self) -> None:
        self._timer.stop()
        self._state = QMediaPlayer.StoppedState
        self._sink.setSubtitleText("")
        if self._decoder:
            self._decoder.stop()
            self._decoder = None
        self._reset(0.0)

    def show_subtitles(self, track: int) -> None:
        """-1 turns them off."""
        self._subtitles = track
        self._show_subtitle()

    def setPosition(self, milliseconds: int) -> None:
        if self._decoder:
            self._decoder.stop()
        self._reset(milliseconds / 1000)
        self._decoder = Decoder(self._url, self._at, self.audio_track)
        self._decoder.start()

    def position(self) -> int:
        return round(self._now() * 1000)

    def duration(self) -> int:
        return round(self._duration * 1000)

    def playbackState(self):
        return self._state

    def playbackRate(self) -> float:
        return self._rate

    def setPlaybackRate(self, rate: float) -> None:
        if self._since:
            self._at, self._since = self._now(), time.perf_counter()
        self._rate = rate

    # ---- Keeping time

    def _begin(self, state) -> None:
        if self._url.isEmpty():
            return
        if not self._decoder:
            self.setPosition(round(self._at * 1000))
        self._state = state
        self._timer.start()

    def _now(self) -> float:
        if not self._since:
            return self._at
        return self._at + (time.perf_counter() - self._since) * self._rate

    def _tick(self) -> None:
        decoder = self._decoder
        if decoder.error:
            missing = not self._duration
            self.stop()
            self.errorOccurred.emit(QMediaPlayer.FormatError if missing else QMediaPlayer.ResourceError, decoder.error)
            return
        if decoder.duration and not self._duration:
            self._duration = decoder.duration
            self.mediaStatusChanged.emit(QMediaPlayer.LoadedMedia)

        pictures = decoder.pictures
        if self._shown_until is None:
            if pictures:
                self._show(pictures.popleft())
            return
        if self._state != QMediaPlayer.PlayingState:
            return
        if self._since is None and (pictures or decoder.done):
            self._since = time.perf_counter()

        now, due = self._now(), None
        while pictures and pictures[0].startTime() / 1e6 <= now:
            due = pictures.popleft()
        if due:
            self._show(due)
        elif not pictures and now > self._shown_until:
            if decoder.done:
                self._timer.stop()
                self._speaker.clear()
                self._at, self._since = self._duration, None
                self._state = QMediaPlayer.StoppedState
                self.mediaStatusChanged.emit(QMediaPlayer.EndOfMedia)
                return
            # Out of data. Stand still until there is more.
            self._at, self._since = self._shown_until, None
            self._speaker.pause()
            return
        if self._since:
            self._speaker.feed(decoder.sounds, now, self._rate)

    def _show(self, picture: QVideoFrame) -> None:
        self._shown_until = picture.endTime() / 1e6
        self._sink.setVideoFrame(picture)
        self._show_subtitle()

    def _show_subtitle(self) -> None:
        """What goes with the picture on screen."""
        track = self._decoder.subtitles.get(self._subtitles) if self._decoder else None
        if not track:
            return self._sink.setSubtitleText("")
        at = self._now() if self._shown_until is None else self._shown_until
        while track and track[0][1] <= at:
            track.popleft()
        due = dict.fromkeys(text for start, end, text in tuple(track) if start < at < end)
        self._sink.setSubtitleText("\n".join(list(due)[-MOST_SUBTITLES:]))


class Speaker:
    """Keeps the sound device filled, and the sound with the picture. Small
    differences are closed by playing it a touch faster or slower."""

    def __init__(self, audio: QAudioOutput):
        self._audio = audio
        self._sink: QAudioSink | None = None
        self._out = None
        self._device = None
        self._samples = np.zeros((0, 2), np.float32)
        self._aligned = False  # false until the first sound is out, on time
        self._time = 0.0  # when in the movie the first of those samples belongs
        audio.volumeChanged.connect(self._set_volume)
        audio.mutedChanged.connect(self._set_volume)

    def pause(self) -> None:
        if self._sink:
            self._sink.suspend()

    def clear(self) -> None:
        if self._sink:
            self._sink.stop()
        self._sink = self._out = None
        self._aligned = False
        self._samples = self._samples[:0]

    def feed(self, sounds: deque, now: float, rate: float) -> None:
        if not self._sink or self._audio.device() != self._device:
            self._open()
        if not self._out:  # no sound device: let it pass
            while sounds and sounds[0][0] < now:
                sounds.popleft()
            return
        if self._sink.state().name == "SuspendedState":
            self._sink.resume()

        wanted = self._sink.bytesFree() // 8
        if wanted < SOUND_RATE // 100:
            return
        queued = self._sink.bufferSize() // 8 - wanted
        while sounds and len(self._samples) < wanted * 1.1 + 2:
            at, more = sounds.popleft()
            if len(self._samples) == 0 or abs(self._time + len(self._samples) / SOUND_RATE - at) > 0.1:
                self._samples = self._samples[:0]
                self._time = at
            self._samples = np.concatenate((self._samples, more))
        if len(self._samples) < 2:
            return

        early = self._time - (now + queued / SOUND_RATE * rate)
        slack = 0.15 if self._aligned else 0.005
        if early > slack:  # not yet
            quiet = min(wanted, round(early * SOUND_RATE))
            self._out.write(bytes(quiet * 8))
            return
        if early < -slack:  # too late for these
            late = min(len(self._samples), round(-early * SOUND_RATE))
            self._samples = self._samples[late:]
            self._time += late / SOUND_RATE
            return
        self._aligned = True
        step = rate * (1 - max(-0.01, min(0.01, early * 0.5)))
        count = min(wanted, int((len(self._samples) - 1) / step))
        spots = np.arange(count) * step
        whole = np.arange(len(self._samples))
        both = [np.interp(spots, whole, self._samples[:, side]) for side in (0, 1)]
        self._out.write(np.stack(both, axis=1).astype(np.float32).tobytes())
        used = int(count * step)
        self._samples = self._samples[used:]
        self._time += used / SOUND_RATE

    def _open(self) -> None:
        self.clear()
        self._device = self._audio.device()
        if self._device.isNull():
            return
        kind = QAudioFormat()
        kind.setSampleRate(SOUND_RATE)
        kind.setChannelCount(2)
        kind.setSampleFormat(QAudioFormat.Float)
        self._sink = QAudioSink(self._device, kind)
        self._sink.setBufferSize(round(SOUND_BUFFER * SOUND_RATE) * 8)
        self._set_volume()
        self._out = self._sink.start()

    def _set_volume(self, *_) -> None:
        if self._sink:
            self._sink.setVolume(0.0 if self._audio.isMuted() else self._audio.volume())
