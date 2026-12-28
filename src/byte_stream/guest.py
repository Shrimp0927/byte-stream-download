"""The side that joins: fetches the movie and mirrors the host's state."""

import asyncio
import dataclasses
import math
import os
import secrets
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from . import __version__
from . import code as codes
from .download import Download, spare_memory
from .media_server import MediaServer
from .network import ALPN, Control, Network, log, public, route, why
from .sync import State

SILENCE = 6  # seconds without a word before trying a new connection
HOLD_AFTER = 15  # seconds without a word before pausing; less than the host waits
MAX_CONNECTIONS = 8
SPARE_DISK = 200_000_000
CRASH_NOTICED = 12  # seconds until the host surely gives away the seat of a dead connection
ASLEEP = 5
LOW_DISK = "Your disk is too full for the whole movie, so jumps may take longer to load."


class RoomError(Exception):
    """Can't join, with a message for people. Trying again won't help."""


class RoomFull(RoomError):
    pass


def cache_folder() -> Path:
    """Where movies are kept while watching. Not the system's temporary folder,
    which on many Linux systems is in memory."""
    if sys.platform == "darwin":
        caches = Path.home() / "Library/Caches"
    else:
        caches = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return caches / "byte-stream"


class Guest:
    def __init__(self, code: str, network: Network, emit: Callable[[str, object], None]):
        self.code, self.network, self.emit = code, network, emit
        self.client = secrets.token_hex(8)
        self.endpoint = None
        self.control: Control | None = None
        self.download: Download | None = None
        self.server: MediaServer | None = None
        self._busy: dict = {}  # connection -> number of blocks on their way
        self._width = 1.0  # how many of those connections to use
        self._folder: Path | None = None
        self._in_memory = False
        self._running: asyncio.Task | None = None
        self._state: State | None = None
        self._offset = 0.0  # the host's clock minus ours
        self._rtt = 0.1
        self._samples: list[tuple[float, float]] = []
        self._seen = 0  # the host's count of presses, as we last heard it
        self._presses: list[tuple[int, str, float | None]] = []  # not yet confirmed by the host
        self._pressed = 0  # how many there were in all
        self._base = 0  # what we had seen at the first of those
        self._returning = False  # connected again, but no state heard yet
        self._heard = 0.0  # when the host last said anything
        self._route = None

    async def open(self) -> dict:
        self.endpoint = await self.network.bind(codes.key(self.code, "guest"))
        started = time.monotonic()
        while True:
            try:
                movie = await self._connect()
                break
            except RoomFull:
                # It may be our own seat, if this app just crashed.
                if time.monotonic() - started > CRASH_NOTICED:
                    raise
                await asyncio.sleep(1)
            except Exception:
                if time.monotonic() - started > 40:
                    raise RoomError(
                        "Couldn't reach your friend. Check the code, and that they still have the movie "
                        "open. If it keeps failing, one of you could try another network."
                    ) from None
                await asyncio.sleep(1)
        name, size = str(movie["name"])[:300], movie["size"]
        if not isinstance(size, int) or size <= 0:
            raise RoomError("Your friend's movie can't be read.")
        self.download = self._make_download(size)
        self.server = MediaServer(self.download, name)
        url = await self.server.start()
        self._running = asyncio.create_task(self._run())
        return {"role": "guest", "name": name, "size": size, "url": url, "version": str(movie.get("version", ""))[:20]}

    def _make_download(self, size: int) -> Download:
        try:
            cache_folder().mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(cache_folder()).free < size + SPARE_DISK:
                raise OSError("Not enough free space")
            self._folder = Path(tempfile.mkdtemp(prefix="movie-", dir=cache_folder()))
            return Download(self._folder / "movie", size, self._disk_failed, spare_memory())
        except OSError as error:
            log(f"Keeping the movie in memory: {error}")
            self._in_memory = True
            return Download(None, size, memory=spare_memory())

    async def close(self) -> None:
        if self._running:
            self._running.cancel()
            await asyncio.gather(self._running, return_exceptions=True)
        if self.control:
            await self.control.goodbye("bye")
        if self.server:
            await self.server.close()
        if self.download:
            await self.download.close()
        if self._folder:
            shutil.rmtree(self._folder, ignore_errors=True)
        if self.endpoint:
            await self.endpoint.close()

    def act(self, action: str, position: float | None = None) -> None:
        self._pressed += 1
        if not self._presses:
            self._base = self._seen
        press = (self._pressed, action, position)
        self._presses.append(press)
        if self.control and not self._returning:  # otherwise it goes along with the late ones
            self._post(t="act", n=self._pressed, action=action, position=position)
        else:
            self._press_alone(*press)

    def _press_alone(self, n: int, action: str, position: float | None) -> None:
        """During a break, show what was pressed. The host hears of it later."""
        state = self._state
        if not state:
            return
        audio = state.audio
        if action == "audio":
            audio, position = position, None
        if position is None:
            position = state.now(time.time() + self._offset)
        # Below zero, so that it never looks like one of the host's own.
        self._state = dataclasses.replace(
            state, playing=action == "play" or (action != "pause" and state.playing), running=False,
            position=position, epoch=-n if action in ("seek", "audio") else state.epoch, waiting=("host",),
            actor="guest", action=action, count=-n, audio=audio)
        self._emit_state()

    def ready(self, epoch: int) -> None:
        self._post(t="ready", epoch=epoch)

    def stall(self, epoch: int, position: float) -> None:
        self.download.ran_dry()
        self.emit("buffer", self.download.buffer())
        self._post(t="stall", epoch=epoch, position=position)

    def emote(self, name: str) -> None:
        self._post(t="emote", name=name)

    def _post(self, **message) -> None:
        if self.control:
            self.control.post(**message)

    async def _connect(self, seconds: float = 15) -> dict:
        async with asyncio.timeout(seconds):
            peer = public(codes.key(self.code, "host"))
            connection = await self.endpoint.connect(await self.network.address(peer), ALPN)
            try:
                control = Control(connection, await connection.open_bi())
                await control.prioritize()
                await control.send(t="hello", client=self.client, version=__version__)
                answer = await control.receive()
                if answer["t"] == "full":
                    raise RoomFull("Someone else is already watching with this code.")
                if answer["t"] != "welcome":
                    raise ValueError("Unexpected answer")
            except BaseException:
                connection.close(0, b"")
                raise
        self.control = control
        return answer

    async def _run(self) -> None:
        """Lives through as many connections as it takes."""
        if self._in_memory:
            self.emit("problem", LOW_DISK)
        while True:
            self._samples.clear()
            self._route = None
            self._busy, self._width = {self.control.connection: 0}, 1.0
            self.download.connect(self._fetch)
            self._heard = time.time()
            self._returning = True
            self.emit("connection", "connected")
            log("Connected to the host")
            pinging = asyncio.create_task(self._ping())
            tuning = asyncio.create_task(self._tune())
            try:
                while True:
                    async with asyncio.timeout(SILENCE):
                        message = await self.control.receive()
                    self._heard = time.time()
                    if message["t"] == "bye":
                        self.emit("ended", None)
                        return
                    self._handle(message)
            except Exception as error:
                log(f"Lost the host: {why(error, self.control.connection)}")
            finally:  # also when leaving, where close() still has to say goodbye
                pinging.cancel()
                tuning.cancel()
                self.download.connect(None)
                for extra in list(self._busy)[1:]:
                    extra.close(0, b"")
            self.control.close()
            self.control = None
            self.emit("connection", "reconnecting")
            for press in self._presses:  # these may have been lost with the connection
                self._press_alone(*press)
            # Most breaks are short, so the movie keeps running from what's here.
            holding = asyncio.create_task(self._hold())
            delay = 0.25
            try:
                while True:
                    try:
                        await self._connect(6)
                        break
                    except RoomError as error:
                        self.emit("error", str(error))
                        return
                    except Exception:
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, 4)
            finally:
                holding.cancel()

    async def _hold(self) -> None:
        """Pauses once the host will have given up on us too."""
        await asyncio.sleep(max(0, self._heard + HOLD_AFTER - time.time()))
        if self._state and not self._presses:
            position = self._state.now(time.time() + self._offset)
            self._state = dataclasses.replace(
                self._state, playing=False, running=False, position=position, waiting=())
            self._emit_state()

    def _handle(self, message: dict) -> None:
        if message["t"] == "state":
            fields = message["state"]
            fields["waiting"] = tuple(fields["waiting"])
            done = message.get("acted")  # hosts before 0.3.2 don't say, and get no second try
            self._presses = [press for press in self._presses if done is not None and press[0] > done]
            returning, self._returning = self._returning, False
            if returning and self._presses:
                self._post(t="late", base=self._base, presses=self._presses)
            if self._presses and self._state and self._state.count < 0:
                return  # the answer to those presses is on its way
            audio = message.get("audio")
            self._state = State(**fields, audio=audio if type(audio) is int and audio >= 0 else None)
            self._seen = self._state.count
            self._emit_state()
        elif message["t"] == "emote":
            self.emit("emote", str(message["name"])[:20])
        elif message["t"] == "pong":
            self._clock(message["sent"], message["time"])

    def _clock(self, sent: float, theirs: float) -> None:
        # The quickest recent round trip gives the least distorted reading.
        now = time.time()
        rtt, offset = now - sent, theirs - (sent + now) / 2
        if abs(offset - self._offset) > rtt + self._rtt + 0.1:
            self._samples.clear()  # someone's clock was set
        self._samples = [*self._samples[-9:], (rtt, offset)]
        self._rtt, offset = min(self._samples)
        moved = len(self._samples) == 1 or abs(offset - self._offset) > 0.005
        self._offset = offset
        if moved:
            self._emit_state()

    def _emit_state(self) -> None:
        # Until the clocks are compared, start times would mean nothing.
        if self._state and self._samples:
            self.emit("state", dataclasses.replace(self._state, at=self._state.at - self._offset))

    async def _ping(self) -> None:
        count = 0
        while self.control:
            self._post(t="ping", sent=time.time(), rtt=self._rtt)
            now = route(self.control.connection)
            if now and now != self._route:
                self._route = now
                log(f"Route: {now}")
                self.emit("route", now)
            count += 1
            for _ in range(1 if count < 5 else 4):
                self.emit("buffer", self.download.buffer())
                before = time.time()
                await asyncio.sleep(0.25)
                if time.time() - before > ASLEEP and self.control:
                    log(f"Paused by the system for {time.time() - before:.0f} s")
                    self.control.close()  # this computer slept: start afresh

    async def _tune(self) -> None:
        """Lost packets make a connection slow down even if the link has room,
        and more connections fill it. Once it's full, packets queue up and round
        trips take longer. Then fewer are better: one delivers blocks in order."""
        main, quickest = self.control.connection, math.inf
        while True:
            await asyncio.sleep(0.25)
            rtt = main.rtt()  # in ms
            if rtt is None:
                continue
            quickest = min(quickest, rtt)
            if rtt > quickest * 1.1 + 10:
                self._width = max(1, self._width - 1)
            elif self._busy[main]:
                self._width = min(MAX_CONNECTIONS, self._width + 0.5)
            if self._width >= len(self._busy) + 1 and not await self._add_connection():
                await asyncio.sleep(5)

    async def _add_connection(self) -> bool:
        try:
            async with asyncio.timeout(5):
                peer = public(codes.key(self.code, "host"))
                connection = await self.endpoint.connect(await self.network.address(peer), ALPN)
                control = Control(connection, await connection.open_bi())
                await control.send(t="extra", client=self.client)
                await control.receive()
        except Exception:
            return False
        self._busy[connection] = 0
        return True

    async def _fetch(self, index: int, urgent: bool) -> bytes:
        connection = min(list(self._busy)[: int(self._width)], key=self._busy.get)
        self._busy[connection] += 1
        try:
            stream = await connection.open_bi()
            send, receive = stream.send(), stream.recv()
            await send.write_all(index.to_bytes(4, "big") + bytes([urgent]))
            await send.finish()
            return await receive.read_to_end(1 << 20)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if connection.close_reason() and connection is not next(iter(self._busy)):
                self._busy.pop(connection, None)
            raise ConnectionError("Block failed") from error
        finally:
            if connection in self._busy:
                self._busy[connection] -= 1

    def _disk_failed(self, error: OSError) -> None:
        log(f"Going on in memory, as the disk failed: {error}")
        self.emit("problem", LOW_DISK)
