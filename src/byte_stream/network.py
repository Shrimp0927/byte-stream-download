"""Direct, encrypted connections between two computers, by way of iroh.

iroh looks up the other side by its public key and punches through both home
routers. If that is impossible it falls back to an encrypted public relay.
"""

import asyncio
import json
import socket
import ssl
import sys
import time
from urllib.parse import urlsplit

from iroh import (
    Endpoint, EndpointAddr, EndpointId, EndpointOptions, RelayMap, RelayMode, SecretKey, preset_minimal,
)

from . import code as codes
from . import stun

ALPN = b"byte-stream/1"
BLOCKED = (
    "Your network blocks the servers that help you find each other. Look for a security feature "
    "in your router or your internet provider's app, or try another network."
)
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
    """Reaches people over the internet. Tests swap in one that stays local.

    A public lookup server knows where the host is, and public relays pass on
    the first messages. Some internet providers and routers block a few of
    those. So the host also waits at every relay, under a separate identity for
    each, and the guest tries them all. One that both can reach is enough."""

    def relays(self) -> RelayMap:
        return RelayMode.default_mode().relay_map()

    async def bind(self, key: bytes, relay: str | None = None) -> Endpoint:
        """With a `relay` it can only be found there."""
        options = {"secret_key": key, "alpns": [ALPN]}
        if relay:
            only = RelayMap.empty()
            only.insert(self.relays().get(relay))
            options |= {"preset": preset_minimal(), "relay_mode": RelayMode.custom(only)}
        # Routers give each local port an address of its own, so iroh has to use the port we asked about.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("0.0.0.0", 0))
            port = sock.getsockname()[1]
            outside = await stun.outside_address(sock)
        if outside:
            try:
                endpoint = await Endpoint.bind(EndpointOptions(**options, bind_addr=f"0.0.0.0:{port}"))
                await endpoint.add_external_addr(outside)
                return endpoint
            except Exception as error:
                log(f"Can't use the public address: {error}")
        return await Endpoint.bind(EndpointOptions(**options))

    async def listen(self, code: str) -> list[Endpoint]:
        relays = [None, *self.relays().urls()]
        return list(await asyncio.gather(*(self.bind(host_key(code, relay), relay) for relay in relays)))

    async def online(self, endpoints: list[Endpoint], seconds: float = 20) -> None:
        """Returns once a guest can find one of them."""
        async with asyncio.timeout(seconds):
            await first(endpoint.online() for endpoint in endpoints)

    async def addresses(self, code: str) -> list[EndpointAddr]:
        relays = self.relays().urls()
        host = public(host_key(code, None))
        return [
            EndpointAddr(host, None, []),
            *(EndpointAddr(public(host_key(code, relay)), relay, []) for relay in relays),
            # Hosts before 0.7.1 have one identity, and wait at just one of these.
            *(EndpointAddr(host, relay, []) for relay in relays),
        ]

    async def connect(self, endpoint: Endpoint, code: str):
        """Tries every way to the host at once. The first to answer wins."""
        return await first((endpoint.connect(address, ALPN) for address in await self.addresses(code)),
                           lambda connection: connection.close(0, b""))

    async def blocked(self) -> bool:
        """Whether this network cuts us off from most of the servers. Being
        offline doesn't count."""
        async def cut_off(relay: str) -> bool:
            try:
                async with asyncio.timeout(6):
                    _, writer = await asyncio.open_connection(urlsplit(relay).hostname.rstrip("."), 443, ssl=True)
                writer.close()
            except (ssl.SSLCertVerificationError, socket.gaierror):
                return False  # an answer we can't check on this computer, or no internet at all
            except OSError:
                return True
            return False

        answers = await asyncio.gather(*(cut_off(relay) for relay in self.relays().urls()))
        return sum(answers) > len(answers) / 2


def host_key(code: str, relay: str | None) -> bytes:
    return codes.key(code, f"host at {relay}" if relay else "host")


async def first(works, drop=lambda result: None):
    """The first result there is. Others that still come are handed to `drop`."""
    tries = {asyncio.ensure_future(work) for work in works}
    error = ConnectionError("Nothing to try")

    def late(one: asyncio.Future) -> None:
        if not one.cancelled() and not one.exception():
            drop(one.result())

    try:
        while tries:
            done, tries = await asyncio.wait(tries, return_when=asyncio.FIRST_COMPLETED)
            good = [one for one in done if not one.exception()]
            if good:
                tries.update(good[1:])
                return good[0].result()
            error = done.pop().exception()
        raise error
    finally:
        for one in tries:
            one.add_done_callback(late)
            one.cancel()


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
