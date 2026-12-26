"""Two sessions meet over the real network and share a file. Needs internet.

    python tests/internet.py
"""

import hashlib
import os
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from byte_stream.session import Session


class Person(Session):
    def __init__(self):
        self.latest, self.news = {}, threading.Condition()
        super().__init__(self.note)

    def note(self, name, data):
        with self.news:
            self.latest[name] = data
            self.news.notify_all()

    def until(self, name, seconds=60):
        with self.news:
            if not self.news.wait_for(lambda: name in self.latest or "error" in self.latest, seconds) or name not in self.latest:
                sys.exit(f"No {name}. Got {self.latest}")
            return self.latest[name]


movie = Path(tempfile.mkdtemp()) / "movie.mp4"
movie.write_bytes(os.urandom(30_000_000))
host, guest = Person(), Person()
start = time.time()
host.host(str(movie))
invite = host.until("invite")
print(f"invite after {time.time() - start:.1f} s")
start = time.time()
guest.join(invite)
url = guest.until("opened")["url"]
print(f"joined after {time.time() - start:.1f} s")
start = time.time()
data = urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=0-"}), timeout=60).read()
print(f"{len(data) / 1e6 / (time.time() - start):.0f} MB/s, {guest.until('route')}")
good = hashlib.sha256(data).digest() == hashlib.sha256(movie.read_bytes()).digest()
guest.close(), host.close()
sys.exit(0 if good else "The bytes differ")
