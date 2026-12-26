"""A network for tests: real QUIC connections that never leave this computer.

Addresses pass through a folder, so two processes can find each other too.
"""

import asyncio
import tempfile
from pathlib import Path

from iroh import Endpoint, EndpointAddr, EndpointOptions, RelayMode, preset_minimal

from byte_stream.network import ALPN, Network


class LocalNetwork(Network):
    folder = Path(tempfile.gettempdir()) / "local-network"

    async def bind(self, key):
        endpoint = await Endpoint.bind(EndpointOptions(
            preset=preset_minimal(), relay_mode=RelayMode.disabled(),
            secret_key=key, alpns=[ALPN], bind_addr="127.0.0.1:0",
        ))
        self.folder.mkdir(exist_ok=True)
        (self.folder / endpoint.id().to_bytes().hex()).write_text(endpoint.bound_sockets()[0])
        return endpoint

    async def online(self, endpoint):
        await asyncio.sleep(0)

    async def address(self, peer):
        address = (self.folder / peer.to_bytes().hex()).read_text()
        return EndpointAddr(peer, None, [address])
