"""Two real copies of the app watch a movie together. Takes about a minute.

    python tests/e2e.py movie.mp4 [folder for screenshots]

The movie should be a few minutes long. Needs xvfb-run.
"""

import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FRAME = 0.045  # just over one picture at 24 a second
SPEED = 1_500_000
failures = []


def check(what, good, detail=""):
    print(f"{'ok  ' if good else 'FAIL'}  {what}  {detail}", flush=True)
    if not good:
        failures.append(what)


class App:
    def __init__(self, folder, **extra):
        self.process = subprocess.Popen(
            ["xvfb-run", "-a", "-s", "-screen 0 1280x800x24", sys.executable,
             str(Path(__file__).with_name("run_local.py")), "--driven"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
            env={**os.environ, "TMPDIR": str(folder), "XDG_CACHE_HOME": str(folder), **extra},
        )

    def send(self, do, **command):
        self.process.stdin.write(json.dumps({"do": do, **command}) + "\n")
        self.process.stdin.flush()

    def receive(self):
        while not (line := self.process.stdout.readline()).startswith("{"):
            if not line:
                raise RuntimeError("the app is gone")
            print("      app says:", line.rstrip()[:300])
        return json.loads(line)

    def ask(self, do, **command):
        self.send(do, **command)
        return self.receive()

    def look(self):
        return self.ask("look")

    def until(self, test, seconds=15.0):
        """Waits for something to show; returns it, or None after a while."""
        end = time.time() + seconds
        while time.time() < end:
            if test(seen := self.look()):
                return seen
            time.sleep(0.03)
        print("      last seen:", seen)
        return None

    def join(self, code):
        self.ask("type", text=code)
        assert self.ask("click", what="home.join_button")["usable"]

    def quit(self):
        start = time.time()
        self.ask("close")
        self.process.wait(10)
        return time.time() - start


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def gaps(first, second):
    """How far apart two lists of (time, position) are, wherever they overlap."""
    offsets = [(t, p - t) for t, p in second]
    return [abs(p - t - min(offsets, key=lambda other: abs(other[0] - t))[1]) for t, p in first]


def main(movie, shots):
    shots.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="e2e-"))
    host, guest = App(folder), App(folder, SPEED=str(SPEED))
    apps = [host, guest]
    pids = []
    caches = Path.home() / "Library/Caches" if sys.platform == "darwin" else folder
    old = set(caches.glob("byte-stream/movie-*"))

    def copies():
        return set(caches.glob("byte-stream/movie-*")) - old

    def both(test, seconds=15.0):
        good = host.until(test, seconds) and guest.until(test, seconds)
        if not good:
            print("      guest:", guest.look())
        return good

    def shoot(name, at=0.0):
        for who, app in (("host", host), ("guest", guest)):
            app.send("shoot", path=str(shots / f"{name}-{who}.png"), at=at)
        host.receive(), guest.receive()

    def moving(seen):
        return seen["running"] and seen["player"] and seen["settled"]

    def measure(name, seconds, limit=0.12):
        host.send("sample", seconds=seconds), guest.send("sample", seconds=seconds)
        one, two = host.receive(), guest.receive()
        for kind in ("samples", "frames"):
            found = gaps(one[kind], two[kind])
            worst, middle = max(found), statistics.median(found)
            check(f"{name}: gap by {kind}", worst < limit, f"median {middle * 1000:.0f} ms, worst {worst * 1000:.0f} ms")
        print("      rates used:", sorted(set(one["rates"])), sorted(set(two["rates"])))

    def same_picture(name, count):
        time.sleep(0.8)
        one, two = host.look(), guest.look()
        good = (abs(one["picture"] - two["picture"]) < FRAME and one["count"] == two["count"] > count
                and not any(app["player"] or app["playing"] for app in (one, two)))
        check(name, good, f"pictures at {one['picture']:.3f} and {two['picture']:.3f}")

    def jump(name, app, part, limit=5.0):
        length, before = guest.look()["duration"], guest.look()["count"]
        start = app.ask("click", what="page.seek", part=part)["time"]
        near = lambda seen: (seen["count"] > before and moving(seen)
                             and -0.5 < seen["position"] - part * length < 12)
        good = both(near)
        check(name, good and time.time() - start < limit, f"{time.time() - start:.2f} s")

    try:
        pids = [host.look()["pid"], guest.look()["pid"]]
        shoot("1-home")
        host.ask("open", path=str(movie))
        code = host.until(lambda s: s["code"] and s["picture"] is not None)["code"]
        shoot("2-invite")
        start = time.time()
        guest.join(code)
        check("joined", guest.until(lambda s: not s["home"] and s["duration"]), f"{time.time() - start:.2f} s")
        host.until(lambda s: s["friend"] == "Watching together")
        shoot("3-joined")

        start = guest.ask("click", what="page.play")["time"]
        check("guest pressed play", both(moving), f"{time.time() - start:.2f} s")
        time.sleep(1)
        measure("after play", 4)
        shoot("4-running", at=time.time() + 0.3)
        host.ask("key", name="1"), guest.ask("key", name="7")
        for name, app, mine, theirs in (("host", host, "laugh", "fire"), ("guest", guest, "fire", "laugh")):
            check(f"{name} sees both emotes", app.until(
                lambda s: sorted(s["emotes"]) == sorted([[mine, True], [theirs, False]]), 1.5))
        for _ in range(12):
            host.ask("key", name="1"), guest.ask("key", name="7")
        shoot("4-emotes", at=time.time() + 0.6)
        measure("with many emotes", 2)
        guest.ask("click", what="page.play")
        same_picture("guest paused", 1)
        shoot("5-paused")
        host.ask("key", name="Space")
        both(moving)
        time.sleep(1)
        host.ask("key", name="Space")
        same_picture("host paused", 3)
        guest.ask("key", name="Space")
        both(moving)

        jump("guest jumped far", guest, 0.5)
        time.sleep(1)
        measure("after guest's jump", 2)
        jump("host jumped far", host, 0.8)
        time.sleep(1)
        measure("after host's jump", 2)
        guest.ask("click", what="page.seek", part=0.2)
        time.sleep(0.15)
        guest.ask("click", what="page.seek", part=0.65)
        time.sleep(0.15)
        jump("three quick jumps", guest, 0.35)
        measure("after three jumps", 2)

        length = host.look()["duration"]
        jump("near the end", host, 1 - 4 / length)
        ended = lambda s: not s["playing"] and s["position"] > length - 0.3
        check("played to the end", both(ended))
        time.sleep(0.5)
        shoot("6-end")
        guest.ask("click", what="page.play")
        check("replay from the end", both(lambda s: moving(s) and s["position"] < 5))
        measure("after replay", 2)

        guest.ask("click", what="page.leave")
        check("host is told the guest left", host.until(lambda s: s["note"] == "Your friend left", 5))
        check("temporary folder is gone", not copies() or (time.sleep(1) or not copies()))
        guest.join(code)
        check("rejoined mid-movie", guest.until(lambda s: not s["home"] and s["settled"] and s["duration"]))
        host.until(lambda s: s["friend"] == "Watching together")
        host.ask("click", what="page.play")
        check("both run after rejoining", both(moving))

        third = App(folder, SPEED=str(SPEED))
        apps.append(third)
        pids.append(third.look()["pid"])
        start = time.time()
        os.kill(pids[1], signal.SIGKILL)
        seen = host.until(lambda s: not s["playing"], 24)
        check("host pauses after a crash", seen and "lost connection" in seen["note"],
              f"{time.time() - start:.1f} s, {seen and seen['note']!r}")
        guest = third
        guest.join(code)
        check("a new guest joins", guest.until(lambda s: not s["home"] and s["settled"] and s["duration"]))
        host.until(lambda s: s["friend"] == "Watching together")
        guest.ask("click", what="page.play")
        check("both run after the crash", both(moving))

        before = copies()
        host.ask("click", what="page.leave")
        seen = guest.until(lambda s: s["home"], 5)
        check("guest goes home with a message", seen and seen["message"], seen and seen["message"])
        time.sleep(1)
        # The killed guest could not clean up; that folder is cleared a day later. In memory there is none.
        check("its folder is gone", len(copies()) == max(0, len(before) - 1))
        shoot("7-closed")
        for name, app in (("host", host), ("guest", guest)):
            took = app.quit()
            check(f"{name} quits", took < 2 and app.process.returncode == 0, f"{took:.2f} s, code {app.process.returncode}")
        time.sleep(0.2)
        check("no processes left", not any(map(alive, pids)))
    finally:
        for app in apps:
            if app.process.poll() is None:
                os.killpg(app.process.pid, signal.SIGKILL)
        shutil.rmtree(folder, ignore_errors=True)
    print(f"{len(failures)} failed" if failures else "All good")
    return bool(failures)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sys.exit(main(Path(sys.argv[1]).resolve(), Path(sys.argv[2] if len(sys.argv) > 2 else "/tmp/e2e-shots")))
