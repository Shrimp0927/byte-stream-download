"""The guest's copy of the movie: blocks fetched many at a time into a
temporary file. If the disk has no room for that, only a part of the movie
around the player is kept, in memory.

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
MEMORY = 500_000_000  # bytes to use when the disk has no room

Fetch = Callable[[int, bool], Awaitable[bytes]]  # (block, urgent) -> bytes


def block_length(size: int, index: int) -> int:
    return min(BLOCK, size - index * BLOCK)


def spare_memory() -> int:
    """How much to use: less on a computer that doesn't have much."""
    try:
        return min(MEMORY, os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 8)
    except (OSError, ValueError):
        return MEMORY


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
    """With a `path` it keeps the whole movie there. Without one, or once the
    disk fails, it keeps up to `memory` bytes of it in memory: mostly what comes
    next, some of what was just played, and both ends of the file, where players
    look things up whenever they open it."""

    def __init__(self, path: Path | None, size: int, on_disk_failure: Callable[[OSError], None] = lambda e: None,
                 memory: int = MEMORY):
        self.size = size
        self.count = (size + BLOCK - 1) // BLOCK
        self.speed = 0.0
        self.mark = 0  # block where the player last started reading
        self._path = path
        self._file = MovieFile(path, os.O_RDWR | os.O_CREAT) if path else None
        self._blocks: dict[int, bytes] = {}  # used when there is no file
        self._room = max(16, memory // BLOCK)  # how many of those to keep
        self._ends = self._room // 32, self.count - self._room // 16  # kept: before the first, from the second on
        self._ahead = self._room * 3 // 4  # how far to fetch
        self._resting = False  # enough is here, so nothing is fetched for a while
        self._removing: asyncio.Task | None = None
        self._have = bytearray(self.count)
        self._waiting: dict[int, list[asyncio.Future]] = {}
        self._active: dict[int, asyncio.Task] = {}
        self._cursor = 0
        self._fetch: Fetch | None = None
        self._on_disk_failure = on_disk_failure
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
        start = offset - index * BLOCK
        if not self._have[index]:
            return (await self._wait(index))[start : start + length]
        file, block = self._file, self._blocks.get(index)
        self._fill()
        if file:
            return await file.read(offset, min(length, block_length(self.size, index) - start))
        return block[start : start + length]

    def buffer(self) -> Buffer:
        # Counted from the mark and not the last read, because the player takes
        # in a lot before it shows anything, and that is a cushion too.
        # In memory, what was played long ago is gone again and doesn't count.
        start = self.mark
        if self._cursor > start:
            start = max(start, self._have.rfind(0, start, self._cursor) + 1)
        gap = self._have.find(0, max(self.mark, self._cursor))
        end = self.count if gap < 0 else gap
        full = not self._file and end >= self._cursor + self._ahead * 3 // 4  # it won't get to be more
        return Buffer((end - start) * BLOCK, gap < 0 or full, self.speed)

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
        if self._removing:
            await self._removing
        if self._file:
            await self._file.close()
        self._blocks.clear()

    async def _wait(self, index: int) -> bytes:
        if index not in self._active:  # a seek: old requests would only be in its way
            for old in self._active.keys() - self._waiting.keys():
                self._active.pop(old).cancel()
        future = asyncio.get_running_loop().create_future()
        futures = self._waiting.setdefault(index, [])
        futures.append(future)
        self._fill()
        try:
            return await future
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
        index, end = self._cursor, self.count
        if not self._file:
            end = min(end, index + self._ahead)
            gap = self._have.find(0, index, end)
            # Fetching in bursts, rather than a block for each one played, also
            # keeps the measured speed honest.
            self._resting = gap < 0 or (self._resting and gap >= index + self._ahead * 3 // 4)
            if self._resting:
                end = index
        while len(self._active) < limit:
            index = self._have.find(0, index, end)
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
        except Exception:
            await asyncio.sleep(0.2)  # connection trouble: ask again shortly
        else:
            await self._keep(index, data)
            for future in self._waiting.pop(index, ()):
                if not future.done():
                    future.set_result(data)
        if self._active.get(index) is asyncio.current_task():
            del self._active[index]
            self._fill()

    async def _keep(self, index: int, data: bytes) -> None:
        if self._file:
            try:
                await self._file.write(index * BLOCK, data)
            except OSError as error:
                self._leave_disk(error)
        self._have[index] = 1
        if self._file:
            return
        self._blocks[index] = data
        while len(self._blocks) > self._room:
            oldest = max(self._blocks, key=self._uselessness)
            del self._blocks[oldest]
            self._have[oldest] = 0

    def _uselessness(self, index: int) -> int:
        if index < self._ends[0] or index >= self._ends[1]:
            return -1
        ahead = index - self._cursor
        return 0 if 0 <= ahead < self._ahead else abs(ahead)

    def _leave_disk(self, error: OSError) -> None:
        """Gives the space back, and goes on in memory from where the player is."""
        if not self._file:
            return  # another block failed first
        file, self._file = self._file, None
        self._have = bytearray(self.count)

        async def remove():
            await file.close()
            self._path.unlink(missing_ok=True)

        self._removing = asyncio.create_task(remove())
        self._on_disk_failure(error)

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
