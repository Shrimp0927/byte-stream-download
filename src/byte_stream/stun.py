"""Asks a public server which address our packets come from. A friend needs it to
reach us directly. iroh asks its own servers, but some networks block those."""

import asyncio
import os
import socket
import struct

SERVERS = (("stun.l.google.com", 19302), ("stun.cloudflare.com", 3478), ("stun1.l.google.com", 19302))
COOKIE = 0x2112A442


async def outside_address(sock: socket.socket, servers=SERVERS, seconds: float = 1.5) -> str | None:
    """The public "ip:port" of an IPv4 UDP socket, or None if nobody answers."""
    loop = asyncio.get_running_loop()
    sock.setblocking(False)
    number = os.urandom(12)

    async def ask(name: str, port: int) -> None:
        try:
            found = await loop.getaddrinfo(name, port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
            for _ in range(3):  # packets can get lost
                await loop.sock_sendto(sock, struct.pack("!HHI", 1, 0, COOKIE) + number, found[0][4])
                await asyncio.sleep(0.4)
        except OSError:
            pass  # another one may answer

    asking = [asyncio.create_task(ask(*server)) for server in servers]
    try:
        async with asyncio.timeout(seconds):
            while True:
                if address := parse(await loop.sock_recv(sock, 2048), number):
                    return address
    except OSError:  # which a timeout is too
        return None
    finally:
        for task in asking:
            task.cancel()
        await asyncio.gather(*asking, return_exceptions=True)


def parse(answer: bytes, number: bytes) -> str | None:
    if len(answer) < 20 or answer[:2] != b"\x01\x01" or answer[8:20] != number:
        return None
    at = 20
    while at + 4 <= len(answer):
        kind, length = struct.unpack_from("!HH", answer, at)
        value = answer[at + 4 : at + 4 + length]
        if kind == 0x0020 and len(value) == 8 and value[1] == 1:  # the address, scrambled with the cookie
            port, ip = struct.unpack("!HI", value[2:])
            return f"{socket.inet_ntoa(struct.pack('!I', ip ^ COOKIE))}:{port ^ COOKIE >> 16}"
        at += 4 + (length + 3) // 4 * 4
    return None
