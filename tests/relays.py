"""Do two people find each other when their networks block some of the servers?
Uses real relays on this computer, and no lookup server at all.

    python tests/relays.py path/to/iroh-relay

The program is on the releases page of github.com/n0-computer/iroh.
"""

import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from iroh import Endpoint, EndpointAddr, EndpointOptions, RelayConfig, RelayMap, RelayMode, preset_minimal

from byte_stream import code as codes
from byte_stream.network import ALPN, Network
from byte_stream.session import Session

PORTS = range(3341, 3345)
NOWHERE = "http://127.0.0.1:9"


def url(port):
    return f"http://127.0.0.1:{port}/"


class Filtered(Network):
    """A network that lets only some relays through."""

    def __init__(self, open_ports):
        self.open = [url(port) for port in open_ports]

    def relays(self):
        return RelayMap.from_urls([url(port) for port in PORTS])

    def through(self, relay):
        return relay if relay is None or relay in self.open else NOWHERE

    async def bind(self, key, relay=None):
        known = RelayMap.empty()
        for one in [relay] if relay else self.relays().urls():
            known.insert(RelayConfig(url=self.through(one)))
        return await Endpoint.bind(EndpointOptions(
            preset=preset_minimal(), relay_mode=RelayMode.custom(known), secret_key=key, alpns=[ALPN]))

    async def addresses(self, code):
        return [EndpointAddr(address.id(), self.through(address.relay_url()), [])
                for address in await super().addresses(code)]


class Person(Session):
    def __init__(self, open_ports):
        self.network_type = lambda: Filtered(open_ports)
        self.latest = {}
        super().__init__(self.latest.__setitem__)

    def until(self, name, seconds=30):
        end = time.time() + seconds
        while name not in self.latest and "error" not in self.latest and time.time() < end:
            time.sleep(0.01)
        return self.latest.get(name)


class OldHost(Filtered):
    """Before 0.7.1, with one identity."""

    async def listen(self, code):
        return [await self.bind(codes.key(code, "host"))]


def meet(movie, host_ports, guest_ports, old=False):
    host, friend = Person(host_ports), Person(guest_ports)
    if old:
        host.network_type = lambda: OldHost(host_ports)
    try:
        start = time.time()
        host.host(str(movie))
        code = host.until("invite")
        invited = time.time() - start
        if not code:
            return f"no invite: {host.latest.get('problem')}"
        start = time.time()
        friend.join(code)
        opened = friend.until("opened")
        joined = time.time() - start
        if not opened:
            return f"not joined: {friend.latest.get('error')}"
        with urllib.request.urlopen(opened["url"]) as answer:
            same = answer.read() == movie.read_bytes()
        assert same and friend.until("route")
        return f"joined (invite {invited:.1f} s, join {joined:.1f} s, {friend.latest['route']})"
    finally:
        friend.close(), host.close()


def main(program):
    folder = Path(tempfile.mkdtemp())
    movie = folder / "movie.mp4"
    movie.write_bytes(os.urandom(5_000_000))
    relays = []
    for port in PORTS:
        config = folder / f"{port}.toml"
        config.write_text(f'http_bind_addr = "127.0.0.1:{port}"\nenable_metrics = false\n')
        relays.append(subprocess.Popen([program, "--dev", "-c", str(config)], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL))
    time.sleep(1)
    one, two, three, four = PORTS
    failed = 0
    try:
        for name, mine, theirs, works in (
            ("nothing blocked", PORTS, PORTS, True),
            ("an older host", [two], PORTS, True),
            ("the host is left with one", [two], PORTS, True),
            ("the guest is left with one", PORTS, [three], True),
            ("both blocked, one in common", [one, four], [three, four], True),
            ("both blocked, nothing in common", [one, two], [three, four], False),
        ):
            result = meet(movie, mine, theirs, old="older" in name)
            good = result.startswith("joined") == works
            failed += not good
            print("ok  " if good else "FAIL", f"{name}: {result}", flush=True)
    finally:
        for relay in relays:
            relay.terminate()
    return failed


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
