"""Direct, encrypted connections between two computers, by way of iroh.

iroh looks up the other side by its public key and punches through both home
routers. If that is impossible it falls back to an encrypted public relay.
"""

import asyncio
import json
import sys
import time

from iroh import Endpoint, EndpointAddr, EndpointId, EndpointOptions, SecretKey

ALPN = b"byte-stream/1"
MAX_MESSAGE = 64 * 1024


def log(text: str) -> None:
    """For finding out later why a connection broke. On a Mac the launcher keeps
    this in ~/Library/Logs/Byte Stream.log."""
    try:
        print(time.strftime("%H:%M:%S"), text, file=sys.stderr, flush=True)
    except Exception:
        pass


def why(error: BaseException, connection) -> str:
    try:
        closed = connection.close_reason()
    except Exception:
        closed = None
    return f"{type(error).__name__} {error}".strip() + f"; the connection says {closed or 'open'}"


class Network:
    """Reaches people over the internet. Tests swap in one that stays local."""

    async def bind(self, key: bytes) -> Endpoint:
        return await Endpoint.bind(EndpointOptions(secret_key=key, alpns=[ALPN]))

    async def online(self, endpoint: Endpoint) -> None:
        async with asyncio.timeout(20):
            await endpoint.online()

    async def address(self, peer: EndpointId) -> EndpointAddr:
        return EndpointAddr(peer, None, [])


def public(key: bytes) -> EndpointId:
    return SecretKey.from_bytes(key).public()


def route(connection) -> str | None:
    for path in connection.paths():
        if path.is_selected:
            return "relay" if path.is_relay else "direct"
    return None


class Control:
    """Small JSON messages, each with a length in front, on a stream of their
    own that goes ahead of movie data."""

    def __init__(self, connection, stream):
        self.connection = connection
        self._send, self._recv = stream.send(), stream.recv()
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    async def prioritize(self) -> None:
        await self._send.set_priority(100)

    async def send(self, **message) -> None:
        body = json.dumps(message).encode()
        async with self._lock:
            await self._send.write_all(len(body).to_bytes(4, "big") + body)

    def post(self, **message) -> None:
        """Send without waiting. A failure shows up as a closed connection."""
        async def quietly():
            try:
                await self.send(**message)
            except Exception:
                pass

        task = asyncio.create_task(quietly())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def receive(self) -> dict:
        length = int.from_bytes(await self._recv.read_exact(4), "big")
        if length > MAX_MESSAGE:
            raise ValueError("Message too long")
        message = json.loads(await self._recv.read_exact(length))
        if not isinstance(message, dict):
            raise ValueError("Not a message")
        return message

    async def goodbye(self, kind: str) -> None:
        """Say why we're closing, and give it a moment to arrive."""
        try:
            async with asyncio.timeout(1):
                await self.send(t=kind)
                await self.connection.closed()
        except Exception:
            pass
        self.close()

    def close(self) -> None:
        try:
            self.connection.close(0, b"")
        except Exception:
            pass
