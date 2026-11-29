"""Connection modes of the simulated controller and the takeover rule.

Pure logic, no BlueZ: which mode a board gets, whether it advertises
while a central is on, and — in ``takeover`` — which centrals to drop.

* ``single`` — exclusive: stop advertising while a central is on (real
  Aurora hardware; what CruxRelay exists for).
* ``multi`` — keep advertising and serve every central that connects.
* ``takeover`` — keep advertising, accept the next central and drop the
  previous one: the newest connection wins, one central at a time. The
  official Shiny Wall app 1.1.7 asks "Do you want to connect to the wall?
  If another device is already connected, it will be disconnected." and
  the dropped phone shows "You've been disconnected from the wall". A
  second phone can only connect while the controller advertises, so the
  real controller keeps advertising and drops the old link itself.
* ``auto`` (CLI only) — ``takeover`` for the Shiny Wall, ``single`` for
  every other board.
"""

from __future__ import annotations

from typing import Iterable, Sequence

SINGLE = "single"
MULTI = "multi"
TAKEOVER = "takeover"
AUTO = "auto"

MODES = (SINGLE, MULTI, TAKEOVER)
CLI_CHOICES = (AUTO,) + MODES

SHINYWALL_KEY = "shinywall"
SHINYWALL_REASON = "shinywall default, per official app 1.1.7"
OTHER_REASON = "default for every board but the Shiny Wall"


def validate_mode(mode: str) -> str:
    """``mode`` if it is an effective mode (not ``auto``), else ValueError."""
    if mode not in MODES:
        raise ValueError(f"connection mode must be one of {MODES}, not {mode!r}")
    return mode


def resolve_connection_mode(requested: str, board_key: str) -> tuple[str, str]:
    """``(effective mode, reason)`` for ``--connections`` on ``board_key``.

    An explicit mode is kept for every board; ``auto`` follows the board.
    The reason is what the startup log prints next to the mode.
    """
    if requested == AUTO:
        if board_key == SHINYWALL_KEY:
            return TAKEOVER, f"auto: {SHINYWALL_REASON}"
        return SINGLE, f"auto: {OTHER_REASON}"
    return validate_mode(requested), f"--connections {requested}"


def keeps_advertising(mode: str) -> bool:
    """Whether the controller advertises while a central is connected.

    ``multi`` does so to take more centrals, ``takeover`` to let the next
    phone in (and then drop the previous one).
    """
    return validate_mode(mode) in (MULTI, TAKEOVER)


def describe(mode: str) -> str:
    """One phrase for logs: what this mode does on the air."""
    return {
        SINGLE: "single (exclusive: advertising stops while a central is on)",
        MULTI: "multi (keeps advertising, serves every central)",
        TAKEOVER: "takeover (keeps advertising; the newest central wins, "
                  "the previous one is dropped)",
    }[validate_mode(mode)]


def takeover_victims(order: Sequence[str], mode: str) -> tuple[str, ...]:
    """Centrals to disconnect, oldest first; ``order`` is oldest → newest.

    Only ``takeover`` drops anyone, and only while more than one central is
    on: everything but the newest goes. ``single`` and ``multi`` never drop
    a central.
    """
    if validate_mode(mode) != TAKEOVER or len(order) < 2:
        return ()
    return tuple(order[:-1])


class CentralOrder:
    """Arrival order of the centrals connected to one board.

    ``update`` takes the full set currently connected (BlueZ reports a set,
    not an order): centrals that left are forgotten, new ones are appended.
    Several newcomers in one update have no observable order between them,
    so they are appended sorted, which keeps the result deterministic.
    """

    def __init__(self) -> None:
        self._order: list[str] = []

    def update(self, connected: Iterable[str]) -> tuple[str, ...]:
        current = set(connected)
        self._order = [c for c in self._order if c in current]
        known = set(self._order)
        self._order.extend(sorted(current - known))
        return self.order

    def add(self, central: str) -> tuple[str, ...]:
        """Mark one central as the newest (if it is not already on)."""
        if central not in self._order:
            self._order.append(central)
        return self.order

    def discard(self, central: str) -> None:
        if central in self._order:
            self._order.remove(central)

    @property
    def order(self) -> tuple[str, ...]:
        return tuple(self._order)

    @property
    def newest(self) -> str | None:
        return self._order[-1] if self._order else None

    def __len__(self) -> int:
        return len(self._order)
