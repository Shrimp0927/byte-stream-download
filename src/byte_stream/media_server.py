"""Hands the downloading movie to the local player over HTTP on this computer
only, which lets the player start and seek before everything has arrived."""

import asyncio
import re
import secrets
from pathlib import PurePath

from .download import BLOCK, Download

MOVIE_TYPES = (".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi", ".mpg", ".mpeg", ".wmv", ".flv")


class MediaServer:
    def __init__(self, download: Download, name: str):
        self.download = download
        # The name comes from the friend. A playlist type, for one, could send the
        # player to other addresses.
        suffix = PurePath(name).suffix.lower()
        self._path = f"/{secrets.token_urlsafe(16)}/movie{suffix if suffix in MOVIE_TYPES else ''}"
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}{self._path}"

    async def close(self) -> None:
        self._server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _serve(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            method, path = request.split(" ", 2)[:2]
            if path != self._path or method not in ("GET", "HEAD"):
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            size = self.download.size
            span = parse_range(request, size)
            if span is None:
                writer.write(
                    f"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */{size}\r\n"
                    "Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
                )
                return
            start, end = span
            writer.write(
                "HTTP/1.1 206 Partial Content\r\nContent-Type: application/octet-stream\r\n"
                f"Accept-Ranges: bytes\r\nContent-Range: bytes {start}-{end - 1}/{size}\r\n"
                f"Content-Length: {end - start}\r\nConnection: close\r\n\r\n".encode()
            )
            if method == "GET":
                await self._send(reader, writer, start, end)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _send(self, reader, writer, start: int, end: int) -> None:
        # The player drops its request when it seeks. Notice at once, so its
        # old position stops steering the download.
        async def body():
            offset = start
            self.download.mark = start // BLOCK
            while offset < end:
                data = await self.download.read(offset, min(BLOCK, end - offset))
                writer.write(data)
                offset += len(data)
                await writer.drain()

        sending = asyncio.create_task(body())
        gone = asyncio.create_task(reader.read())
        try:
            await asyncio.wait((sending, gone), return_when=asyncio.FIRST_COMPLETED)
        finally:
            sending.cancel()
            gone.cancel()
            await asyncio.gather(sending, gone, return_exceptions=True)


def parse_range(request: str, size: int) -> tuple[int, int] | None:
    """The [start, end) a request asks for, or None if it can't be met."""
    match = re.search(r"^range:\s*bytes=(\d*)-(\d*)\s*$", request, re.I | re.M)
    if not match:
        return 0, size
    first, last = match.groups()
    if not first:
        return (max(0, size - int(last)), size) if last and int(last) else None
    start, end = int(first), min(int(last) + 1, size) if last else size
    return (start, end) if start < end else None
