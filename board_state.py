"""Thread-safe board state, one flavour per protocol family.

Both families replace the whole state on every decoded message and notify
registered observers; they differ only in the shape of a hold:

- Aurora: keyed by LED position, value is the wire (r, g, b).
- MoonBoard: keyed by (column, row) grid cell, value is
  (role_code, r, g, b) — the role travels in the ASCII token, not in a
  colour, so it is part of the state.
- Shiny Wall: keyed by hold index, value is the decoded role
  (1 start, 2 hand, 3 foot, 4 top, whatever the vector code scheme;
  10 + d is an accepted unknown code d).
"""

import logging
import threading
from typing import Callable, Iterable

logger = logging.getLogger(__name__)

# Aurora: position -> (r, g, b)
AuroraHoldMap = dict[int, tuple[int, int, int]]
# MoonBoard: (column, row) -> (role_code, r, g, b)
MoonHoldMap = dict[tuple[int, int], tuple[int, int, int, int]]


class QuantumLight:
    """Rendered Quantum diode, kept dependency-free for renderer callbacks."""

    __slots__ = ("r", "g", "b", "role", "route_id", "user_id")

    def __init__(self, r: int, g: int, b: int, role: str = "route",
                 route_id: str = "", user_id: str = "") -> None:
        self.r, self.g, self.b = r, g, b
        self.role = role
        self.route_id = route_id
        self.user_id = user_id

    def __eq__(self, other: object) -> bool:
        return isinstance(other, QuantumLight) and (
            self.r, self.g, self.b, self.role, self.route_id, self.user_id
        ) == (other.r, other.g, other.b, other.role,
              other.route_id, other.user_id)


QuantumHoldMap = dict[int, QuantumLight]
# Shiny Wall: hold index -> role (lit holds only)
ShinyHoldMap = dict[int, int]


class _BaseBoardState:
    """Lock, observer list and replace-all semantics shared by both
    families. Subclasses translate their decoder's message shape into the
    state dict via :meth:`update`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holds: dict = {}
        self._callbacks: list[Callable] = []

    def register_callback(self, callback: Callable) -> None:
        """Register a callback to be notified on state changes."""
        self._callbacks.append(callback)

    def _replace(self, new_state: dict) -> None:
        with self._lock:
            self._holds = new_state
        logger.info("Board state updated: %d holds active", len(new_state))
        for callback in self._callbacks:
            try:
                callback(new_state)
            except Exception:
                logger.exception("Error in board state callback")

    def get_holds(self) -> dict:
        """Return a copy of the current holds dictionary."""
        with self._lock:
            return dict(self._holds)

    def clear(self) -> None:
        """Clear all holds."""
        self.update([])

    def update(self, holds: list) -> None:  # pragma: no cover - abstract
        raise NotImplementedError


class AuroraBoardState(_BaseBoardState):
    """State of an Aurora-protocol board: lit LED positions + colours."""

    def update(self, holds: list[tuple[int, int, int, int]]) -> None:
        """Replace the entire board state with new hold data.

        Args:
            holds: List of (position, r, g, b) tuples from the Aurora
                protocol decoder.
        """
        self._replace({position: (r, g, b) for position, r, g, b in holds})


class MoonBoardState(_BaseBoardState):
    """State of a MoonBoard: lit grid cells + role + colour."""

    def update(self, holds: list[tuple[int, int, int, int, int, int]]) -> None:
        """Replace the entire board state with new hold data.

        Args:
            holds: List of (role_code, column, row, r, g, b) tuples from
                the MoonBoard protocol decoder. Each frame is a complete
                climb, so the previous state is fully replaced.
        """
        self._replace({
            (column, row): (role_code, r, g, b)
            for role_code, column, row, r, g, b in holds
        })


class QuantumBoardState(_BaseBoardState):
    """Controller-like persistent state for Quantum commands.

    Route layers are keyed by route id and stacked in paint order. The
    hold-type layers (start 0x65, step 0x66, finish 0x67) carry no UUID on
    the wire: one board-wide set per type, painted over the routes. Each
    diode shows its last paint (docs/quantum-e2e.md, "Hold-type layers"):

    - a new hold-type frame replaces that type's set (92-diode chunks
      merge) and is owned by the route painted last, the one eWalls 2.6.5
      always paints right before it;
    - a route paint (0x41/0x44/0x48, black included) takes its diodes back;
    - a fresh paint of the owning route, its removal (0x42, 0x43, a 0x44
      replacing the user's route, its light time running out) or 0x45
      clears the owned hold types;
    - 0x46 recolours only the route layer, never the hold types.
    Reconnects reset transport parsing, not this controller state.
    """

    HOLD_TYPES = {"SET_START_HOLDS": "start", "SET_STEP_HOLDS": "step",
                  "SET_FINISH_HOLDS": "finish"}

    def __init__(self, all_addresses: tuple[int, ...]) -> None:
        super().__init__()
        self._all_addresses = all_addresses
        self._routes: dict[str, dict[int, QuantumLight]] = {}
        self._route_users: dict[str, str] = {}
        # role -> diode -> (light, owning route id or None)
        self._editor: dict[str, dict[int, tuple[QuantumLight, str | None]]] = {}
        self._all_on: dict[int, QuantumLight] = {}
        self._last_route: str | None = None

    def update(self, holds: list) -> None:
        self._replace(dict(holds))

    def clear(self) -> None:
        self._routes.clear()
        self._route_users.clear()
        self._editor.clear()
        self._all_on.clear()
        self._last_route = None
        self._replace({})

    def _publish(self) -> None:
        merged: QuantumHoldMap = dict(self._all_on)
        for layer in self._routes.values():
            merged.update(layer)
        for layer in self._editor.values():
            merged.update({address: light for address, (light, _owner)
                           in layer.items()})
        self._replace(merged)

    def _drop_hold_types(self, routes: set[str] = frozenset(),
                         diodes: Iterable[int] = ()) -> None:
        """Remove hold types owned by ``routes`` or lying on ``diodes``."""
        painted = set(diodes)
        for layer in self._editor.values():
            for address in [a for a, (_light, owner) in layer.items()
                            if owner in routes or a in painted]:
                del layer[address]

    def _remove_routes(self, routes: list[str]) -> None:
        for route in routes:
            self._routes.pop(route, None)
            self._route_users.pop(route, None)
        if self._last_route in routes:
            self._last_route = None
        self._drop_hold_types(set(routes))

    def expire_route(self, route_id: str) -> None:
        """A route's light time ran out: it goes out as 0x42 removes it,
        with the hold types it owns; other routes stay lit."""
        self._remove_routes([route_id])
        self._publish()

    def apply(self, action) -> None:
        """Apply a :class:`protocols.quantum.QuantumAction`."""
        name = action.command.name
        color = action.color
        if name in ("ACTIVATE_WALL", "ACTIVATE_WALL_LED_ID", "BOARD_SWIPE"):
            if name == "BOARD_SWIPE":
                self._remove_routes([r for r, user in self._route_users.items()
                                     if user == action.user_id and r != action.route_id])
            if action.replace or action.route_id not in self._routes:
                # A fresh paint goes on top and clears its old hold types.
                self._routes.pop(action.route_id, None)
                self._routes[action.route_id] = {}
                self._drop_hold_types({action.route_id})
            layer = self._routes[action.route_id]
            for address in action.diodes:
                layer[address] = QuantumLight(*color, "route",
                                              action.route_id, action.user_id)
            self._drop_hold_types(diodes=action.diodes)
            self._route_users[action.route_id] = action.user_id
            self._last_route = action.route_id
        elif name == "TURN_OFF_BY_ROUTE":
            self._remove_routes([action.route_id])
        elif name == "TURN_OFF_BY_USER":
            self._remove_routes([r for r, user in self._route_users.items()
                                 if user == action.user_id])
        elif name == "TURN_OFF_ALL":
            self._routes.clear()
            self._route_users.clear()
            self._editor.clear()
            self._all_on.clear()
            self._last_route = None
        elif name == "CHANGE_ROUTE_PARAMS":
            layer = self._routes.get(action.route_id, {})
            for address, light in list(layer.items()):
                layer[address] = QuantumLight(*color, light.role,
                                              light.route_id, light.user_id)
        elif name == "TURN_ON_ALL":
            self._all_on = {
                address: QuantumLight(*color, "all")
                for address in self._all_addresses
            }
        elif name in self.HOLD_TYPES:
            role = self.HOLD_TYPES[name]
            if action.replace or role not in self._editor:
                self._editor[role] = {}
            owner = self._last_route
            owner_user = self._route_users.get(owner, "") if owner is not None else ""
            for other, layer in self._editor.items():
                if other != role:
                    for address in action.diodes:
                        layer.pop(address, None)
            self._editor[role].update({
                address: (QuantumLight(*color, role, owner or "", owner_user), owner)
                for address in action.diodes
            })
        # REQUEST_USER_ROUTE_LIST is intentionally state-neutral.
        self._publish()


class ShinyWallBoardState(_BaseBoardState):
    """State of a Shiny Wall: lit hold indices and their roles.

    Every clear and every state vector replaces the whole wall, like the
    controller's full-state messages.
    """

    def update(self, holds) -> None:
        """Replace the wall with ``holds`` (index -> role, or pairs)."""
        self._replace({int(i): int(c) for i, c in dict(holds).items() if c})
