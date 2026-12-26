"""The guest's copy of the movie: blocks fetched many at a time into a
temporary file.

The network is the slow part, so requests overlap: enough of them to fill the
link. Blocks the player is waiting for go first, then those that follow, as a
cushion for slow spells. A seek cancels what it no longer needs.
"""

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from .sync import Buffer

BLOCK = 128 * 1024
MIN_REQUESTS = 24
MAX_REQUESTS = 96

Fetch = Callable[[int, bool], Awaitable[bytes]]  # (block, urgent) -> bytes


def block_length(size: int, index: int) -> int:
    return min(BLOCK, size - index * BLOCK)


class MovieFile:
    """Reads and writes off the event loop. Cancelling a caller doesn't stop the
    thread it was waiting for, so closing waits for those first."""

    def __init__(self, path: Path, flags: int):
        self._file = os.open(path, flags, 0o600)
        self._busy: set[asyncio.Future] = set()

    async def read(self, offset: int, length: int) -> bytes:
        return await self._run(os.pread, self._file, length, offset)

    async def write(self, offset: int, data: bytes) -> None:
        await self._run(self._write, offset, data)

    async def close(self) -> None:
        if self._busy:
            await asyncio.wait(self._busy)
        os.close(self._file)

    async def _run(self, fn, *args):
        work = asyncio.get_running_loop().run_in_executor(None, fn, *args)
        self._busy.add(work)
        work.add_done_callback(self._busy.discard)
        return await asyncio.shield(work)

    def _write(self, offset: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            done = os.pwrite(self._file, view, offset)
            view, offset = view[done:], offset + done


class Download:
    def __init__(self, path: Path, size: int, on_error: Callable[[OSError], None] = lambda e: None):
        self.size = size
        self.count = (size + BLOCK - 1) // BLOCK
        self.speed = 0.0
        self.mark = 0  # block where the player last started reading
        self._file = MovieFile(path, os.O_RDWR | os.O_CREAT)
        self._have = bytearray(self.count)
        self._waiting: dict[int, list[asyncio.Future]] = {}
        self._active: dict[int, asyncio.Task] = {}
        self._cursor = 0
        self._fetch: Fetch | None = None
        self._on_error = on_error
        self._window = (0.0, 0)  # start of the current speed sample, bytes in it
        self._closed = False

    def connect(self, fetch: Fetch | None) -> None:
        """Use `fetch` to get blocks from now on; None while offline."""
        self._fetch = None
        for task in self._active.values():
            task.cancel()
        self._active.clear()
        self._window = (0.0, 0)
        self._fetch = fetch
        self._fill()

    async def read(self, offset: int, length: int) -> bytes:
        """Up to `length` bytes at `offset`, once they have arrived."""
        index = offset // BLOCK
        self._cursor = index
        if self._have[index]:
            self._fill()
        else:
            await self._wait(index)
        end = min(offset + length, index * BLOCK + block_length(self.size, index))
        return await self._file.read(offset, end - offset)

    def buffer(self) -> Buffer:
        # Counted from the mark and not the last read, because the player takes
        # in a lot before it shows anything, and that is a cushion too.
        gap = self._have.find(0, self.mark)
        end = self.count if gap < 0 else gap
        return Buffer((end - self.mark) * BLOCK, gap < 0, self.speed)

    def ran_dry(self) -> None:
        """The player used up everything it had taken in."""
        self.mark = self._cursor

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._fetch = None
        tasks = list(self._active.values())
        for task in tasks:
            task.cancel()
        for futures in self._waiting.values():
            for future in futures:
                future.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._file.close()

    async def _wait(self, index: int) -> None:
        if index not in self._active:  # a seek: old requests would only be in its way
            for old in self._active.keys() - self._waiting.keys():
                self._active.pop(old).cancel()
        future = asyncio.get_running_loop().create_future()
        futures = self._waiting.setdefault(index, [])
        futures.append(future)
        self._fill()
        try:
            await future
        finally:
            futures.remove(future)
            if not futures and self._waiting.get(index) is futures:
                del self._waiting[index]

    def _fill(self) -> None:
        if self._fetch is None:
            return
        for index in self._waiting:
            if index not in self._active:
                self._start(index, True)
        limit = max(MIN_REQUESTS, min(MAX_REQUESTS, int(self.speed * 0.5 / BLOCK)))
        index = self._cursor
        while len(self._active) < limit:
            index = self._have.find(0, index)
            if index < 0:
                break
            if index not in self._active:
                self._start(index, False)
            index += 1
        if not self._active:
            self._window = (0.0, 0)

    def _start(self, index: int, urgent: bool) -> None:
        self._active[index] = asyncio.create_task(self._get(index, urgent, self._fetch))

    async def _get(self, index: int, urgent: bool, fetch: Fetch) -> None:
        try:
            data = await fetch(index, urgent)
            if len(data) != block_length(self.size, index):
                raise ConnectionError("Incomplete block")
            self._measure(len(data))
            await self._file.write(index * BLOCK, data)
        except OSError as error:
            if error.errno is not None and not isinstance(error, ConnectionError):
                self._fetch = None  # the disk failed: asking for more won't help
                self._on_error(error)
            await asyncio.sleep(0.2)
        except Exception:
            await asyncio.sleep(0.2)  # connection trouble: ask again shortly
        else:
            self._have[index] = 1
            for future in self._waiting.pop(index, ()):
                if not future.done():
                    future.set_result(None)
        if self._active.get(index) is asyncio.current_task():
            del self._active[index]
            self._fill()

    def _measure(self, size: int) -> None:
        now = time.monotonic()
        start, total = self._window
        if not start:
            self._window = (now, 0)
            return
        total += size
        elapsed = now - start
        if elapsed < 0.4:
            self._window = (start, total)
            return
        speed = total / elapsed
        self.speed = self.speed * 0.5 + speed * 0.5 if self.speed else speed
        self._window = (now, 0)
