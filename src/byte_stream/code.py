"""Invite codes.

A code is 16 random bytes. Both sides derive the same two identities from it,
so whoever holds the code can find the host, and the host can turn away
everyone who doesn't.
"""

import hashlib
import secrets

# No i, l, o or 0, which are easy to misread.
ALPHABET = "abcdefghjkmnpqrstuvwxyz123456789"
LENGTH = 26


def create() -> str:
    value = secrets.randbits(128)
    bare = "".join(ALPHABET[(value >> (5 * i)) & 31] for i in range(LENGTH))
    return "-".join(bare[i : i + 7] for i in range(0, LENGTH, 7))


def normalize(text: str) -> str | None:
    """The bare code, or None if the text isn't one."""
    bare = "".join(text.lower().replace("-", "").split())
    return bare if len(bare) == LENGTH and set(bare) <= set(ALPHABET) else None


def key(code: str, role: str) -> bytes:
    """The secret key that `role` ("host" or "guest") uses with this code."""
    bare = normalize(code)
    if bare is None:
        raise ValueError("Not an invite code")
    return hashlib.sha256(f"byte-stream/1/{role}/{bare}".encode()).digest()
