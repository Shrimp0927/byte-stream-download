"""Finding out our own public address."""

import asyncio
import socket
import struct

import pytest

from byte_stream import code, stun
from byte_stream.network import Network, host_key

OUTSIDE = "203.0.113.7:54321"


def answer(request, kind=0x0101, ip="203.0.113.7", port=54321):
    address = struct.pack("!BBHI", 0, 1, port ^ 0x2112, struct.unpack("!I", socket.inet_aton(ip))[0] ^ stun.COOKIE)
    body = struct.pack("!HH", 0x8022, 5) + b"hello\0\0\0" + struct.pack("!HH", 0x0020, 8) + address
    return struct.pack("!HHI", kind, len(body), stun.COOKIE) + request[8:20] + body


@pytest.fixture
async def server():
    """Tells everyone the same address, once it has been asked `deaf` + 1 times."""

    class Server(asyncio.DatagramProtocol):
        asked, deaf = [], 0

        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, sender):
            self.asked = [*self.asked, sender[1]]
            if len(self.asked) > self.deaf:
                self.transport.sendto(b"junk", sender)
                self.transport.sendto(answer(b"x" * 20), sender)  # meant for someone else
                self.transport.sendto(answer(data), sender)

    transport, made = await asyncio.get_running_loop().create_datagram_endpoint(Server, ("127.0.0.1", 0))
    made.address = transport.get_extra_info("sockname")
    yield made
    transport.close()


async def ask(*servers, seconds=1.5):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", 0))
        return await stun.outside_address(sock, servers, seconds)


async def test_the_answer_is_understood(server):
    assert await ask(server.address) == OUTSIDE


async def test_a_lost_packet_and_a_dead_server_do_not_matter(server):
    server.deaf = 1
    assert await ask(("127.0.0.1", 9), ("no.such.name.invalid", 1), server.address) == OUTSIDE


async def test_nobody_answers():
    assert await ask(("127.0.0.1", 9), seconds=0.2) is None


@pytest.mark.parametrize("data", [b"", b"\x01\x01" * 9, answer(b"x" * 20)[:-3], answer(b"x" * 20, kind=0x0111)])
def test_nonsense_is_ignored(data):
    assert stun.parse(data, b"x" * 12) is None


@pytest.mark.parametrize("relay", [False, True])
async def test_the_app_tells_friends_that_address(server, monkeypatch, relay):
    monkeypatch.setattr(stun.outside_address, "__defaults__", ((server.address,), 1.5))
    invite, relay = code.create(), Network().relays().urls()[0] if relay else None
    endpoint = await Network().bind(host_key(invite, relay), relay)
    try:
        async with asyncio.timeout(5):
            while OUTSIDE not in endpoint.addr().direct_addresses():
                await asyncio.sleep(0.05)
        assert server.asked[0] in [int(one.rpartition(":")[2]) for one in endpoint.bound_sockets()]
    finally:
        await endpoint.close()
