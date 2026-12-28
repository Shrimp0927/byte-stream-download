"""Keeps one player on the shared timeline.

`Follower` is plain logic with no player or network in it. The window calls
`step` several times a second with what its player is doing, and carries out
the orders it gets back.
"""

from dataclasses import dataclass

# Drift below NUDGE seconds can't be noticed. Up to JUMP it is closed by playing
# very slightly faster or slower, and beyond that by seeking.
NUDGE = 0.04
JUMP = 0.8
STALL_AFTER = 0.7
END_MARGIN = 0.3


@dataclass(frozen=True)
class State:
    """The shared answer to "where are we in the movie?"."""

    playing: bool = False  # what people asked for
    running: bool = False  # playing, and everyone is ready
    position: float = 0.0  # seconds into the movie at time `at`
    at: float = 0.0  # time.time() on this computer; may be slightly ahead
    epoch: int = 0  # changes on every seek
    waiting: tuple[str, ...] = ()  # "host" and/or "guest": who isn't ready yet
    actor: str | None = None  # who pressed something last: "host" or "guest"
    action: str | None = None  # "play", "pause", "seek" or "audio"
    count: int = 0  # how many times anyone pressed something
    audio: int | None = None  # the audio track someone chose

    def now(self, time: float) -> float:
        return self.position + max(0.0, time - self.at) if self.running else self.position


@dataclass(frozen=True)
class Player:
    """What the local player is doing."""

    position: float
    duration: float  # 0 while unknown
    settled: bool  # a picture from the last requested position is on screen


@dataclass(frozen=True)
class Buffer:
    """How much of the movie is on this computer after the player's position."""

    ahead: int = 0  # bytes
    complete: bool = True  # everything up to the end is here
    speed: float = 0.0  # bytes per second


@dataclass(frozen=True)
class Orders:
    play: bool = False
    rate: float = 1.0
    seek: float | None = None
    ready: bool = False  # tell the room we are ready for state.epoch
    stall: bool = False  # tell the room we ran dry at the player's position


class Follower:
    def __init__(self, role: str, size: int):
        self.role = role
        self.size = size
        self.state: State | None = None
        self._epoch: int | None = None
        self._aligned = 0
        self._moved = (0.0, -1.0)  # when the player last advanced, and to where

    def step(self, time: float, player: Player, buffer: Buffer = Buffer()) -> Orders:
        state = self.state
        if state is None or not player.duration:
            return Orders()

        target = min(state.now(time), player.duration)
        if state.epoch != self._epoch:
            self._epoch = state.epoch
            self._aligned = state.count
            self._moved = (time, -1.0)
            return Orders(seek=target)

        if not state.running:
            self._moved = (time, -1.0)
            seek = None
            if self._aligned != state.count:  # paused: land on the same picture
                self._aligned = state.count
                if abs(player.position - target) > NUDGE:
                    seek = target
            ready = seek is None and self.role in state.waiting and self._can_start(player, buffer)
            return Orders(seek=seek, ready=ready)

        self._aligned = state.count
        if time < state.at:
            self._moved = (state.at, -1.0)
            return Orders()
        if player.duration - target < END_MARGIN:
            return Orders(play=True)

        moving = player.position != self._moved[1]
        if moving:
            self._moved = (time, player.position)
        elif time - self._moved[0] > STALL_AFTER:
            return Orders(play=True, stall=True)

        drift = target - player.position
        if not player.settled or abs(drift) < NUDGE:
            return Orders(play=True)
        if abs(drift) > JUMP:
            # Standing still means there is nothing to play. Jumping wouldn't help,
            # and would hide the stall.
            return Orders(play=True, seek=target if moving else None)
        return Orders(play=True, rate=1 + max(-0.05, min(0.05, drift * 0.3)))

    def _can_start(self, player: Player, buffer: Buffer) -> bool:
        if not player.settled:
            return False
        if buffer.complete:
            return True
        bitrate = self.size / player.duration
        # On a connection that only just keeps up, collect more before starting.
        cushion = 3 if buffer.speed > bitrate * 1.5 else 20
        return buffer.ahead >= cushion * bitrate
