"""Runs the networking in a thread of its own, away from the window."""

import asyncio
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import code as codes
from .guest import Guest, RoomError, cache_folder
from .host import Host
from .media_server import MOVIE_TYPES
from .network import BLOCKED, Network


class Session:
    """Methods can be called from any thread and return at once. Results come
    back through `on_event(name, data)`, called from the network thread."""

    network_type = Network

    def __init__(self, on_event: Callable[[str, object], None]):
        self._on_event = on_event
        self._room: Host | Guest | None = None
        self._opening: asyncio.Task | None = None
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="network", daemon=True)
        self._thread.start()
        threading.Thread(target=clear_old_downloads, daemon=True).start()

    def host(self, path: str) -> None:
        self._call(self._start, self._host, Path(path))

    def join(self, code: str) -> None:
        self._call(self._start, self._join, code)

    def leave(self) -> None:
        self._call(self._start, None)

    def act(self, action: str, position: float | None = None) -> None:
        self._call(self._tell, "act", action, position)

    def ready(self, epoch: int) -> None:
        self._call(self._tell, "ready", epoch)

    def stall(self, epoch: int, position: float) -> None:
        self._call(self._tell, "stall", epoch, position)

    def emote(self, name: str) -> None:
        self._call(self._tell, "emote", name)

    def close(self) -> None:
        if self._loop.is_closed():
            return
        self.leave()

        async def finish():
            if self._opening:
                await asyncio.wait((self._opening,), timeout=3)

        try:
            asyncio.run_coroutine_threadsafe(finish(), self._loop).result(3.5)
        except TimeoutError:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(1)
        if not self._thread.is_alive():
            self._loop.close()

    def _call(self, fn, *args) -> None:
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(fn, *args)

    def _tell(self, method: str, *args) -> None:
        if self._room:
            getattr(self._room, method)(*args)

    def _start(self, opener, *args) -> None:
        """Leaves the current room, then opens the next one, if any. Whatever
        was still opening is abandoned."""
        previous, room = self._opening, self._room
        self._room = None
        if previous:
            previous.cancel()

        async def clean_up():
            if previous:
                await asyncio.wait((previous,))
            if room:
                await self._shut(room)

        # A task of its own, so that switching again can't interrupt it.
        cleaning = self._loop.create_task(clean_up())

        async def switch():
            try:
                await asyncio.shield(cleaning)
            except asyncio.CancelledError:
                await cleaning
                raise
            if opener:
                await opener(*args)

        self._opening = self._loop.create_task(switch())

    async def _shut(self, room) -> None:
        try:
            async with asyncio.timeout(3):
                await room.close()
        except Exception:
            pass

    def _emitter(self):
        """Events from a room we already left are dropped."""
        def emit(name, data):
            if self._room is emit.room:
                self._on_event(name, data)
                if name in ("ended", "error"):  # nothing more will come of this room
                    self._start(None)

        emit.room = None
        return emit

    async def _host(self, path: Path) -> None:
        emit = self._emitter()
        try:
            if path.suffix.lower() not in MOVIE_TYPES:
                raise RoomError("That doesn't look like a movie file.")
            if not path.is_file() or not path.stat().st_size:
                raise RoomError("That file can't be opened.")
            room = Host(path.resolve(), self.network_type(), emit)
        except RoomError as error:
            self._on_event("error", str(error))
            return
        except OSError:
            self._on_event("error", "That file can't be opened.")
            return
        emit.room = self._room = room
        # The movie can be watched right away; the invite follows once online.
        emit("opened", {"role": "host", "name": path.name, "size": room.size, "url": path.resolve().as_uri()})
        emit("state", room.playback.state())
        try:
            await room.open()
        except Exception:
            if await room.network.blocked():
                return emit("problem", BLOCKED)
            emit("problem", "Couldn't create an invite. Check your internet connection, then open the movie again.")
        else:
            emit("invite", room.code)

    async def _join(self, code: str) -> None:
        if codes.normalize(code) is None:
            self._on_event("error", "That code doesn't look right. Copy the whole code your friend sent.")
            return
        emit = self._emitter()
        room = Guest(code, self.network_type(), emit)
        try:
            opened = await room.open()
        except asyncio.CancelledError:
            await self._shut(room)
            raise
        except Exception as error:
            await self._shut(room)
            friendly = isinstance(error, RoomError)
            self._on_event("error", str(error) if friendly else "Couldn't join. Check your internet connection and try again.")
            return
        emit.room = self._room = room
        emit("opened", opened)


def clear_old_downloads() -> None:
    """Removes what a crash may have left. Recent folders may be in use."""
    for folder in cache_folder().glob("movie-*"):
        try:
            if time.time() - folder.stat().st_mtime > 24 * 3600:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass
