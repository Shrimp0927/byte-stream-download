"""Two real copies of the app choose languages. Takes about 30 seconds.

    python tests/e2e_tracks.py movie.mkv [folder for screenshots]

The movie should be a minute or longer, with two audio and two subtitle tracks,
and subtitles that are nearly always there. Needs xvfb-run.
"""

import sys
import tempfile
import time
from pathlib import Path

from e2e import SPEED, App, check, failures, gaps


def main(movie, shots):
    shots.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="e2e-"))
    host, guest = App(folder), App(folder, SPEED=str(SPEED))

    def both(test, seconds=15.0):
        return host.until(test, seconds) and guest.until(test, seconds)

    def together(name):
        time.sleep(1)
        host.send("sample", seconds=2), guest.send("sample", seconds=2)
        worst = max(gaps(host.receive()["samples"], guest.receive()["samples"]))
        check(f"{name}: together", worst < 0.12, f"worst {worst * 1000:.0f} ms")

    def switch(name, app, number):
        before, start = app.look(), time.time()
        app.ask("pick", part=0, number=number)
        check(name, both(lambda s: s["audio"] == number and s["running"] and s["player"] and s["settled"]
                         and s["count"] > before["count"]), f"{time.time() - start - 0.4:.2f} s")
        note = (guest if app is host else host).look()["note"]
        check(f"{name}: the other one is told", "changed the audio" in note, note)
        moved = app.look()["position"] - before["position"]
        check(f"{name}: goes on from the same spot", -0.5 < moved < time.time() - start + 0.1, f"{moved:.2f} s")
        together(name)

    try:
        host.ask("open", path=str(movie))
        guest.join(host.until(lambda s: s["code"] and s["picture"] is not None)["code"])
        check("both have the menu", both(lambda s: not s["home"] and s["duration"] and s["choice"]))
        host.until(lambda s: s["friend"] == "Watching together")
        host.ask("click", what="page.play")
        both(lambda s: s["player"] and s["settled"])
        time.sleep(1)
        switch("guest switches the audio", guest, 1)
        switch("host switches back", host, 0)

        guest.ask("pick", part=1, number=2)
        check("guest has subtitles", guest.until(lambda s: s["subtitle"], 6), guest.look()["subtitle"])
        check("host has none", not host.look()["subtitle"])
        together("with subtitles")
        guest.send("pick", part=1, number=1), guest.receive()
        time.sleep(0.2)
        guest.ask("shoot", path=str(shots / "menu.png"))
        time.sleep(1)
        guest.ask("click", what="page.play")
        time.sleep(1)
        switch_paused = guest.look()
        guest.ask("pick", part=0, number=1)
        check("switch while paused", both(lambda s: s["audio"] == 1 and s["settled"] and not s["player"]
                                          and abs(s["position"] - switch_paused["position"]) < 0.05))
        guest.ask("click", what="page.seek", part=0.6)
        both(lambda s: s["count"] > switch_paused["count"] + 1 and s["settled"])
        guest.ask("click", what="page.play")
        check("subtitles after a jump", guest.until(lambda s: s["subtitle"] and s["player"], 8), guest.look()["subtitle"])
        check("audio stays after a jump", both(lambda s: s["audio"] == 1))
        together("after a jump")
        guest.ask("shoot", path=str(shots / "subtitle.png"))

        guest.ask("click", what="page.leave")
        host.until(lambda s: s["note"] == "Your friend left")
        guest.join(host.look()["code"])
        check("audio is right after joining again", guest.until(
            lambda s: not s["home"] and s["settled"] and s["audio"] == 1))
    finally:
        for app in (host, guest):
            app.quit()
    print(f"{len(failures)} failed" if failures else "All good")
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2] if len(sys.argv) > 2 else tempfile.mkdtemp())))
