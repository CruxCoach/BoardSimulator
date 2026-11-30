"""Quantum route light time: the fff5 auto-off value and route expiry.

A route activated with 0x41/0x44 carries its light time as u16 BE in bytes
37-38: seconds when flag 0x80 of byte 39 is set (eWalls 2.6.5's
``routeLightWireSeconds``), minutes otherwise (CruxCoach plays
``ceil(autoOff/60)`` minutes, 31 when fff5 names no auto-off). 0xffff
(``ROUTE_LIGHT_BOARD_DEFAULT``) keeps it lit until it is removed.

When a roster entry's time runs out the simulator removes it the way 0x42
removes a route: its diodes and the hold types it owns go out, the other
routes stay lit, the roster drops it and fff4 is refreshed. No hardware
capture shows what firmware does then; see :func:`expiry_update` for the
fff1 choice. ``--quantum-time-scale`` shortens every light time for tests.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, Mapping

from ble.gatt import GattUpdate
from protocols.quantum import (ROUTE_LIGHT_BOARD_DEFAULT, Command,
                               QuantumAction, encode_broadcast)

logger = logging.getLogger(__name__)

MAX_AUTO_OFF_SECONDS = 0xFFFF
TIMED_COMMANDS = frozenset({Command.ACTIVATE_WALL, Command.BOARD_SWIPE})
Clock = Callable[[], float]
Updates = list[GattUpdate]
# BLEPeripheral.run_on_loop: run a task on the BLE loop, publish its updates.
Runner = Callable[[Callable[[], Updates]], bool]


@dataclass(frozen=True)
class QuantumOptions:
    """``--quantum-*`` knobs; the defaults are the simulator without them."""

    # fff5 bytes 39-40 (u16 BE), where CruxCoach reads the controller's
    # auto-off seconds; 0 names none.
    auto_off_seconds: int = 0
    # Simulated seconds per real second: 30 lights a 31-minute route 62 s.
    time_scale: float = 1.0

    def validated(self) -> "QuantumOptions":
        if (isinstance(self.auto_off_seconds, bool)
                or not isinstance(self.auto_off_seconds, int)
                or not 0 <= self.auto_off_seconds <= MAX_AUTO_OFF_SECONDS):
            raise ValueError(
                f"--quantum-auto-off must be 0-{MAX_AUTO_OFF_SECONDS} seconds")
        if not math.isfinite(self.time_scale) or self.time_scale <= 0:
            raise ValueError("--quantum-time-scale must be a positive number")
        return self


def light_seconds(duration: int, seconds: bool) -> int | None:
    """A roster entry's light time in seconds, None when it never expires.

    0xffff stays until removed. 0, which neither eWalls (2.6.5 clamps to at
    least 1 s) nor CruxCoach sends, is read the same way (assumption).
    """
    if duration in (0, ROUTE_LIGHT_BOARD_DEFAULT):
        return None
    return duration if seconds else duration * 60


def short_id(value: str) -> str:
    """The first eight hex digits of a UUID, for log lines."""
    return value.replace("-", "")[:8]


def seconds_text(value: float) -> str:
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


@dataclass(frozen=True)
class RouteTimer:
    route_id: str
    user_id: str
    nominal_s: int  # light time on the wire, in seconds
    effective_s: float  # after the time scale
    deadline: float  # clock value at which the route goes out


class RouteExpiry:
    """Deadlines of the roster's routes, following each roster change.

    Pure: the clock is injected and nothing sleeps. A fresh 0x41/0x44 paint
    (re)starts a route's time, a 92-diode continuation chunk keeps it, 0x46
    restarts it with its new duration (assumption) and every removal from
    the roster forgets it.
    """

    def __init__(self, time_scale: float = 1.0,
                 clock: Clock = time.monotonic) -> None:
        self.time_scale = time_scale
        self.clock = clock
        self._timers: dict[str, RouteTimer | None] = {}  # None: until removed

    def track(self, action: QuantumAction,
              players: Mapping[str, QuantumAction]) -> None:
        """Follow one roster change (``QuantumProtocol.on_roster``)."""
        for route in [r for r in self._timers if r not in players]:
            del self._timers[route]
        route = action.route_id
        if route not in players:
            return
        if action.command in TIMED_COMMANDS:
            if not action.replace and route in self._timers:
                return
        elif action.command != Command.CHANGE_ROUTE_PARAMS:
            return
        self._arm(players[route])

    def _arm(self, player: QuantumAction) -> None:
        route, user = short_id(player.route_id), short_id(player.user_id)
        nominal = light_seconds(player.duration, player.seconds)
        if nominal is None:
            self._timers[player.route_id] = None
            logger.info("Quantum route %s stays lit until removed "
                        "(duration 0x%04x) (user %s)", route,
                        player.duration, user)
            return
        effective = nominal / self.time_scale
        self._timers[player.route_id] = RouteTimer(
            player.route_id, player.user_id, nominal, effective,
            self.clock() + effective)
        wire = f"{player.duration} {'s' if player.seconds else 'min'}"
        if self.time_scale != 1:
            wire += f" = {nominal}s, time scale {self.time_scale:g}"
        logger.info("Quantum route %s expires in %ss (%s) (user %s)",
                    route, seconds_text(effective), wire, user)

    def next_deadline(self) -> float | None:
        return min((t.deadline for t in self._timers.values() if t),
                   default=None)

    def pop_due(self) -> list[RouteTimer]:
        """Forget and return the routes whose time has run out, oldest first."""
        now = self.clock()
        due = sorted((t for t in self._timers.values()
                      if t and t.deadline <= now), key=lambda t: t.deadline)
        for timer in due:
            del self._timers[timer.route_id]
        return due


def expiry_update(expired: QuantumAction,
                  players: Mapping[str, QuantumAction]) -> GattUpdate:
    """fff1/fff4 after ``expired`` went out, as a removal of it sends today.

    fff4 gets the 0x47 roster snapshot, as after every write. fff1 gets the
    0x43 user-off ``01 43 <user> 00 00 00`` (what CruxCoach sends to remove
    its route, and the simulator's answer to it) when that was the user's
    last route; while the user keeps another route it stays silent, like
    0x42, since a user-off would report those routes off as well.
    """
    keeps_route = any(p.user_id == expired.user_id for p in players.values())
    notification = None if keeps_route else encode_broadcast(
        QuantumAction(Command.TURN_OFF_BY_USER, user_id=expired.user_id))
    snapshot = encode_broadcast(
        QuantumAction(Command.REQUEST_USER_ROUTE_LIST), players.values())
    return GattUpdate(notification, snapshot)


def expire_routes(expiry: RouteExpiry, decoder, state) -> Updates:
    """Turn off ``expiry``'s due routes in the roster of ``decoder``
    (QuantumProtocol) and on ``state`` (QuantumBoardState); their updates."""
    updates = []
    for timer in expiry.pop_due():
        player = decoder.remove_player(timer.route_id)
        if player is None:
            continue
        scaled = (f", {timer.nominal_s}s at time scale {expiry.time_scale:g}"
                  if expiry.time_scale != 1 else "")
        logger.info("Quantum route %s expired after %ss (user %s)%s",
                    short_id(timer.route_id), seconds_text(timer.effective_s),
                    short_id(timer.user_id), scaled)
        state.expire_route(timer.route_id)
        updates.append(expiry_update(player, decoder.players))
    return updates


def _daemon_timer(delay: float, callback: Callable[[], None]):
    timer = threading.Timer(delay, callback)
    timer.daemon = True
    timer.name = "quantum-expiry"
    timer.start()
    return timer


class ExpiryTimer:
    """Wakes the BLE loop when the next route runs out.

    ``attach(run_on_loop)`` takes ``BLEPeripheral.run_on_loop`` (or the
    multiplexer's, bound to a slot): it runs ``task`` on the BLE loop like a
    write and publishes the GATT updates it returns, so feed and expiry never
    race; it returns False once the peripheral stopped, which ends the chain.
    Unattached, nothing is scheduled (tests drive expiry with a fake clock).
    """

    def __init__(self, task: Callable[[], Updates], clock: Clock = time.monotonic,
                 timer_factory: Callable | None = None) -> None:
        self._task = task
        self._clock = clock
        self._factory = timer_factory or _daemon_timer
        self._run_on_loop: Runner | None = None
        self._timer = None
        self._deadline: float | None = None
        self._generation = 0
        self._lock = threading.Lock()

    def attach(self, run_on_loop: Runner | None,
               deadline: float | None = None) -> None:
        with self._lock:
            self._run_on_loop = run_on_loop
        self.schedule(deadline)

    def schedule(self, deadline: float | None) -> None:
        """Wake at ``deadline`` (clock time) instead of the previous wake-up."""
        with self._lock:
            if self._run_on_loop is None:
                deadline = None
            if self._timer is not None and deadline == self._deadline:
                return
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._deadline = deadline
            self._generation += 1
            if deadline is None:
                return
            generation = self._generation
            self._timer = self._factory(max(0.0, deadline - self._clock()),
                                        lambda: self._fire(generation))

    def _fire(self, generation: int) -> None:
        with self._lock:
            if generation != self._generation:
                return  # replaced after it had already fired
            self._timer = None
            run = self._run_on_loop
        if run is not None and not run(self._task):
            logger.debug("Quantum expiry dropped: the BLE peripheral stopped")
