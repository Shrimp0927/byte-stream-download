"""The side that has the movie: serves its bytes and owns the playback state."""

import asyncio
import itertools
import os
import time
from collections.abc import Callable
from pathlib import Path

from . import __version__
from . import code as codes
from .download import BLOCK, MovieFile, block_length
from .network import Control, Network, log, public, route, why
from .playback import Playback, makes_sense

SILENCE = 20  # seconds without a word before the friend counts as gone
QUIET = 4  # seconds without a word before someone else may take the seat


class Guest:
    def __init__(self, client: str, control: Control):
        self.client, self.control = client, control
        self.extra = []  # more connections, only for the movie
        self.rtt = 0.1
        self.heard = time.monotonic()

    def silence(self) -> float:
        return time.monotonic() - self.heard


class Host:
    def __init__(self, path: Path, network: Network, emit: Callable[[str, object], None]):
        self.path, self.network, self.emit = path, network, emit
        self.size = path.stat().st_size
        self.code = codes.create()
        self.playback = Playback()
        self.guest: Guest | None = None
        self.endpoints = []  # all the ways to find us
        self._file = MovieFile(path, os.O_RDONLY)
        self._tasks: set[asyncio.Task] = set()
        self._route = None
        self._acted: dict[str, int] = {}  # client -> the last of its presses we handled
        self._pressed = 0  # the count after the last press on this computer
        self._lost: str | None = None  # the client that dropped out last
        self._readable = True

    async def open(self) -> None:
        self._spawn(self._watch_sleep())
        self.endpoints = await self.network.listen(self.code)
        for endpoint in self.endpoints:
            self._spawn(self._accept(endpoint))
            self._spawn(self._drop_if_unreachable(endpoint))
        await self.network.online(self.endpoints)

    async def close(self) -> None:
        guest, self.guest = self.guest, None
        if guest:
            await guest.control.goodbye("bye")
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await asyncio.gather(*(endpoint.close() for endpoint in self.endpoints))
        await self._file.close()

    def act(self, action: str, position: float | None = None, who: str = "host") -> None:
        self.playback.act(who, action, position, self._lead())
        if who == "host":
            self._pressed = self.playback.count
        self._broadcast()

    def ready(self, epoch: int, who: str = "host") -> None:
        if self.playback.ready(who, epoch, self._lead()):
            self._broadcast()

    def stall(self, epoch: int, position: float, who: str = "host") -> None:
        if self.playback.stall(who, epoch, position):
            self._broadcast()

    def emote(self, name: str) -> None:
        if self.guest:
            self.guest.control.post(t="emote", name=name)

    def _lead(self) -> float:
        return min(0.5, self.guest.rtt / 2 + 0.05) if self.guest else 0

    def _broadcast(self) -> None:
        state = self.playback.state()
        if self.guest:
            # Versions before 0.6 stumble over an audio track among the other fields.
            fields = {name: value for name, value in vars(state).items() if name != "audio"}
            self.guest.control.post(
                t="state", state=fields, audio=state.audio, acted=self._acted.get(self.guest.client, 0))
        self.emit("state", state)

    def _spawn(self, work) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _watch_sleep(self) -> None:
        while True:
            if self.playback.beat():
                self._broadcast()
            await asyncio.sleep(1)

    async def _drop_if_unreachable(self, endpoint) -> None:
        """A server that this network blocks would be tried again for hours."""
        try:
            await self.network.online([endpoint], 60)
        except TimeoutError:
            if endpoint is not self.endpoints[0]:
                self.endpoints.remove(endpoint)
                await endpoint.close()

    async def _accept(self, endpoint) -> None:
        while incoming := await endpoint.accept_next():
            self._spawn(self._welcome(incoming))

    async def _welcome(self, incoming) -> None:
        connection = None
        try:
            async with asyncio.timeout(10):
                connection = await (await incoming.accept()).connect()
                if connection.remote_id().to_bytes() != public(codes.key(self.code, "guest")).to_bytes():
                    connection.close(1, b"")
                    return
                control = Control(connection, await connection.accept_bi())
                await control.prioritize()
                hello = await control.receive()
                client = str(hello["client"])
                if hello["t"] == "extra":
                    if not self.guest or self.guest.client != client:
                        raise ValueError("Not watching")
                    await control.send(t="welcome")
                    self.guest.extra.append(connection)
                    self._spawn(self._serve(connection))
                    return
                if self.guest and self.guest.client != client and self.guest.silence() < QUIET:
                    await control.goodbye("full")
                    return
                await control.send(t="welcome", name=self.path.name, size=self.size, version=__version__)
        except Exception:
            if connection:
                connection.close(1, b"")
            return
        before, guest = self.guest, Guest(client, control)
        self.guest = guest
        self._route = None
        if before:
            before.control.close()
        if before and before.client == client:
            log("Friend switched to a new connection")  # nobody has to notice
        else:
            back = client == self._lost
            self.playback.join(back)
            self.emit("friend", "back" if back else "joined")
            log("Friend came back" if back else "Friend joined")
            if not back and hello.get("version"):  # versions before 0.4 don't say
                self.emit("version", str(hello["version"])[:20])
        self._broadcast()
        serving = asyncio.create_task(self._serve(connection))
        left = "lost"
        try:
            while True:
                async with asyncio.timeout(SILENCE):
                    message = await control.receive()
                guest.heard = time.monotonic()
                if self.guest is not guest:
                    return
                if message.get("t") == "bye":
                    left = "left"
                    break
                self._handle(guest, message)
        except Exception as error:
            if self.guest is guest:
                log(f"Lost the friend: {why(error, connection)}")
            # They are probably on their way back already, with a new connection.
            while self.guest is guest and guest.silence() < SILENCE:
                await asyncio.sleep(0.1)
        finally:
            serving.cancel()
            for extra in guest.extra:
                extra.close(0, b"")
            control.close()
        if self.guest is guest:
            self.guest = None
            self._lost = client if left == "lost" else None
            self.playback.leave()
            self._broadcast()
            self.emit("friend", left)

    def _handle(self, guest: Guest, message: dict) -> None:
        kind, position = message.get("t"), message.get("position")
        if position is not None and not makes_sense("seek", position):
            raise ValueError("Bad position")
        if kind == "ping":
            guest.rtt = max(0.0, min(2.0, float(message["rtt"])))
            guest.control.post(t="pong", sent=message["sent"], time=time.time())
            now = route(guest.control.connection)
            if now and now != self._route:
                self._route = now
                log(f"Route: {now}")
                self.emit("route", now)
        elif kind == "act":
            self._acted[guest.client] = int(message.get("n", 0))
            if makes_sense(message["action"], position):
                self.act(message["action"], position, "guest")
        elif kind == "emote":
            self.emit("emote", str(message["name"])[:20])
        elif kind == "late":
            self._late(guest, int(message["base"]), message["presses"])
        elif kind == "ready":
            self.ready(message["epoch"], "guest")
        elif kind == "stall" and position is not None:
            self.stall(message["epoch"], position, "guest")

    def _late(self, guest: Guest, base: int, presses: list) -> None:
        """What the friend pressed during a break. If someone pressed something
        here meanwhile, that stands: the friend couldn't know about it."""
        stands = self._pressed > base
        for n, action, position in presses:
            if n <= self._acted.get(guest.client, 0):
                continue
            self._acted[guest.client] = int(n)
            if makes_sense(action, position) and not stands:
                self.playback.act("guest", action, position, self._lead())
        log(f"{len(presses)} late presses{', dropped for newer ones here' if stands else ''}")
        self._broadcast()  # which also says that we heard them

    async def _serve(self, connection) -> None:
        """Answers every request for a block on a stream of its own, so many
        can be on their way at once."""
        try:
            async with asyncio.TaskGroup() as group:
                for order in itertools.count():
                    group.create_task(self._send_block(await connection.accept_bi(), order))
        except Exception:
            pass  # the connection closed

    async def _read_block(self, index: int) -> bytes:
        length = block_length(self.size, index)
        try:
            data = await self._file.read(index * BLOCK, length)
            if len(data) != length:
                raise OSError("The file got shorter")
        except OSError:
            if self._readable:  # say it once, though every block will fail
                self.emit("problem", "The movie file changed or can no longer be read.")
            self._readable = False
            raise
        self._readable = True
        return data

    async def _send_block(self, stream, order: int) -> None:
        send = stream.send()
        try:
            request = await stream.recv().read_exact(5)
            index, urgent = int.from_bytes(request[:4], "big"), request[4]
            if index * BLOCK >= self.size:
                raise ValueError("No such block")
            # One block after the other, rather than a bit of each at a time.
            await send.set_priority(10 if urgent else -order)
            data = await self._read_block(index)
            await send.write_all(data)
            await send.finish()
            if await send.stopped() is not None:
                raise ConnectionError("No longer wanted")  # drops what isn't sent yet
        except Exception:
            try:
                await send.reset(1)
            except Exception:
                pass
