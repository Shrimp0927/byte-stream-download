"""Two copies of the app stay together for a long time, and any break is shown.

    python tests/soak.py movie.mp4 minutes [paused]

It plays the movie over and over. With "paused" it leaves it paused instead,
with both windows minimized. INTERNET=1 uses the real network. Needs xvfb-run.
"""

import os
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

from e2e import App


def main(movie, minutes, paused):
    folder = Path(tempfile.mkdtemp(prefix="soak-"))
    speed = {} if os.environ.get("INTERNET") else {"SPEED": "1500000"}
    host, guest = App(folder), App(folder, **speed)
    breaks, together, stuck = 0, True, 0
    try:
        host.ask("open", path=str(movie))
        code = host.until(lambda s: s["code"], 40)["code"]
        guest.join(code)
        guest.until(lambda s: not s["home"] and s["duration"], 60)
        host.until(lambda s: s["friend"].startswith("Watching"))
        if paused:
            host.ask("hide"), guest.ask("hide")
        end = time.time() + minutes * 60
        while time.time() < end:
            one, two = host.look(), guest.look()
            now = all(s["friend"].startswith("Watching") for s in (one, two))
            if now != together:
                breaks += not now
                print(time.strftime("%H:%M:%S"), "together" if now else "APART", one["friend"], "|", two["friend"], flush=True)
            together = now
            if not paused and now and not one["playing"]:
                host.ask("click", what="page.play")
            stuck += not paused and one["playing"] and not one["running"]
            time.sleep(1)
        print(f"{breaks} breaks in {minutes} minutes; {stuck} looks found it buffering")
    finally:
        for app in (host, guest):
            if app.process.poll() is None:
                os.killpg(app.process.pid, signal.SIGKILL)
        shutil.rmtree(folder, ignore_errors=True)
    return bool(breaks)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sys.exit(main(Path(sys.argv[1]).resolve(), float(sys.argv[2]), "paused" in sys.argv))
