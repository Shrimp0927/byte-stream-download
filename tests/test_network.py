"""Finding the other person when some ways to reach them are blocked. See also relays.py."""

import asyncio
import socket
import ssl

import pytest

from byte_stream import code, network
from byte_stream.network import Network, first, host_key, public


class Connection:
    closed = False

    def close(self, *_):
        self.closed = True


class Endpoint:
    """Answers per server: a connection after some seconds, an error, or never."""

    def __init__(self, **answers):
        self.answers = answers
        self.made = []

    async def connect(self, address, _alpn):
        relay = address.relay_url()
        answer = self.answers.get(relay[8:12] if relay else "lookup")
        if answer is None:
            await asyncio.Event().wait()
        if isinstance(answer, Exception):
            raise answer
        await asyncio.sleep(answer)
        self.made.append(Connection())
        return self.made[-1]


@pytest.fixture
def invite():
    return code.create()


async def test_the_host_waits_where_the_guest_asks(invite):
    endpoints = await Network().listen(invite)
    addresses = await Network().addresses(invite)
    asked = {(one.id().to_bytes(), one.relay_url()) for one in addresses}
    assert {(one.id().to_bytes(), relay) for one, relay in zip(endpoints, [None, *Network().relays().urls()])} <= asked
    assert len({one.id().to_bytes() for one in endpoints}) == len(endpoints) >= 5
    await asyncio.gather(*(one.close() for one in endpoints))


async def test_a_host_with_an_older_version_is_sought_at_every_relay(invite):
    old = public(code.key(invite, "host")).to_bytes()
    found = {one.relay_url() for one in await Network().addresses(invite) if one.id().to_bytes() == old}
    assert found == {None, *Network().relays().urls()}


def test_older_versions_still_find_the_host_by_lookup(invite):
    assert host_key(invite, None) == code.key(invite, "host")
    assert public(host_key(invite, "https://a/")).to_bytes() != public(host_key(invite, "https://b/")).to_bytes()


async def test_a_blocked_lookup_does_not_matter(invite):
    endpoint = Endpoint(lookup=OSError("blocked"), use1=0.01)
    async with asyncio.timeout(1):
        connection = await Network().connect(endpoint, invite)
    await asyncio.sleep(0.05)
    assert [one for one in endpoint.made if not one.closed] == [connection]


async def test_only_the_first_connection_stays_open(invite):
    endpoint = Endpoint(lookup=0.01, use1=0.01, euc1=0.01, usw1=5)
    connection = await Network().connect(endpoint, invite)
    await asyncio.sleep(0.05)
    assert [one for one in endpoint.made if not one.closed] == [connection]


async def test_nothing_works(invite):
    endpoint = Endpoint(**{name: OSError("no") for name in ("lookup", "use1", "euc1", "usw1", "aps1")})
    with pytest.raises(OSError):
        await Network().connect(endpoint, invite)


async def test_giving_up_ends_all_tries(invite):
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await Network().connect(Endpoint(), invite)
    await asyncio.sleep(0.01)
    assert len(asyncio.all_tasks()) == 1


async def test_first_needs_only_one_success():
    async def fail():
        raise OSError

    async def succeed():
        await asyncio.sleep(0.01)
        return "yes"

    assert await first([fail(), succeed(), asyncio.Event().wait()]) == "yes"


@pytest.mark.parametrize("answers, blocked", [
    ([None] * 4, False),
    ([ssl.SSLError("wrong version number")] * 3 + [None], True),
    ([ConnectionResetError()] * 2 + [None] * 2, False),
    ([socket.gaierror()] * 4, False),  # offline
    ([ssl.SSLCertVerificationError()] * 4, False),  # this computer has no certificates
])
async def test_noticing_a_network_that_blocks_us(monkeypatch, answers, blocked):
    answers = iter(answers)

    async def connect(*_, **__):
        if answer := next(answers):
            raise answer
        return None, Connection()

    monkeypatch.setattr(network.asyncio, "open_connection", connect)
    assert await Network().blocked() is blocked
