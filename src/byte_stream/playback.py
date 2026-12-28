"""The shared playback state. The host owns it; the guest gets copies."""

import math
import time

from .sync import State

ASLEEP = 5  # seconds between beats
ACTIONS = ("play", "pause", "seek", "audio")


def makes_sense(action, position) -> bool:
    """For what comes from the other computer."""
    if action not in ACTIONS:
        return False
    if position is None:
        return action in ("play", "pause")
    return math.isfinite(position) and position >= 0


class Playback:
    """`waiting` holds whoever isn't ready yet. The movie only runs while it is
    empty, so nobody gets ahead of the other person."""

    def __init__(self):
        self.playing = False
        self.position = 0.0
        self.at = 0.0
        self.epoch = 0
        self.people = {"host"}
        self.waiting = {"host"}
        self.actor = None
        self.action = None
        self.count = 0
        self.audio: int | None = None
        self._interrupted = None  # the count when someone dropped out of a playing movie
        self._beat = time.time()

    def beat(self) -> bool:
        """Call this every second. After a gap the computer was asleep, and so
        was the movie: pauses it where it was, and says so."""
        last, self._beat = self._beat, time.time()
        if self._beat - last < ASLEEP or not self.playing:
            return False
        self.position = self.state().now(last)
        self.playing = False
        return True

    def state(self) -> State:
        return State(
            self.playing, self.playing and not self.waiting, self.position, self.at,
            self.epoch, tuple(sorted(self.waiting)), self.actor, self.action, self.count, self.audio,
        )

    # `lead` delays a start by a moment, so both sides hear of it in time.

    def act(self, who: str, action: str, position: float | None, lead: float = 0) -> None:
        """For "audio", the position is the number of the track. Everyone starts
        again from the same spot, so that the switch happens at the same moment."""
        with _Change(self, lead):
            if action == "audio":
                self.audio = int(position)
                self.epoch += 1
                self.waiting = set(self.people)
            elif action == "pause":
                self.playing = False
                if position is not None:
                    self.position = position
            else:
                if action == "play":
                    self.playing = True
                if position is not None:
                    self.position = position
                    self.epoch += 1
                    self.waiting = set(self.people)
            self.actor, self.action = who, action
            self.count += 1

    def ready(self, who: str, epoch: int, lead: float = 0) -> bool:
        if epoch != self.epoch or who not in self.waiting:
            return False
        with _Change(self, lead):
            self.waiting.discard(who)
        return True

    def stall(self, who: str, epoch: int, position: float) -> bool:
        if epoch != self.epoch or who in self.waiting:
            return False
        with _Change(self, 0):
            self.waiting.add(who)
            self.position = position
        return True

    def join(self, back: bool = False) -> None:
        """`back` is for someone who dropped out. The movie goes on by itself if
        it was playing then and nobody pressed anything since."""
        with _Change(self, 0):
            self.people.add("guest")
            self.waiting.add("guest")
            if back:  # they may have stopped at another picture
                self.epoch += 1
                self.waiting = set(self.people)
                self.playing = self.playing or self._interrupted == self.count

    def leave(self) -> None:
        with _Change(self, 0):
            self._interrupted = self.count if self.playing else None
            self.people.discard("guest")
            self.waiting.discard("guest")
            self.playing = False


class _Change:
    """Brings the position up to date before a change and sets the clock after."""

    def __init__(self, playback: Playback, lead: float):
        self.playback, self.lead = playback, lead

    def __enter__(self):
        self.playback.beat()
        self.now = time.time()
        self.before = self.playback.state()
        self.playback.position = self.before.now(self.now)

    def __exit__(self, *exc):
        if self.before.running:
            self.playback.at = max(self.now, self.before.at)
        else:
            self.playback.at = self.now + self.lead
