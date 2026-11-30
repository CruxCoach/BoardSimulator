"""Protocol-family sessions: one object wiring board -> decoder -> state.

This is the seam between the shared BLE peripheral and the two protocol
families. A session owns everything protocol-specific about one running
simulator:

- the BLE identity (advertised name) and GATT shape (:class:`GattProfile`),
- the protocol decoder fed from GATT writes,
- the board state the decoder updates,
- renderer construction (GUI or headless) for its rendering model.

main.py only ever talks to the :class:`Session` interface, so adding a
protocol family means adding a session class (here, or in its own module
like ``protocols.shinywall_session``) and a registry entry in boards.py —
the CLI and BLE layers stay untouched.
"""

from __future__ import annotations

import logging
import time

import config
from ble.gatt import CharacteristicSpec, GattProfile, GattUpdate, ServiceSpec
from board_state import AuroraBoardState, MoonBoardState, QuantumBoardState
from boards import (PROTOCOL_AURORA, PROTOCOL_MOONBOARD, PROTOCOL_QUANTUM,
                    PROTOCOL_SHINYWALL, Board)
from protocols.quantum_timing import (Clock, ExpiryTimer, QuantumOptions,
                                      RouteExpiry, Runner, expire_routes)
from protocols.shinywall import ShinyWallOptions

logger = logging.getLogger(__name__)

# Aurora boards expose an empty discovery service (the UUID the official
# apps historically filter on) + the Nordic UART Service whose RX
# characteristic receives the climb packets.
AURORA_GATT_PROFILE = GattProfile(
    description="discovery + UART service",
    advertised_uuid=config.AURORA_ADVERTISING_SERVICE_UUID,
    services=(
        ServiceSpec(uuid=config.AURORA_ADVERTISING_SERVICE_UUID),
        ServiceSpec(
            uuid=config.UART_SERVICE_UUID,
            characteristics=(
                CharacteristicSpec(
                    uuid=config.RX_CHARACTERISTIC_UUID,
                    flags=("write", "write-without-response"),
                    receives_writes=True,
                ),
            ),
        ),
    ),
)



def kilter_built_gatt_profile(strict_pacing: bool = False) -> GattProfile:
    """The GATT shape of a Kilter-built box (since mid-2025).

    Same services as the classic Aurora box, but the RX characteristic
    takes write-with-response only, and the box is driven in chunks
    ``KILTER_APP_CHUNK_GAP_MS`` apart. ``strict_pacing`` drops writes that
    arrive sooner, to prove an app's pacing end to end.
    """
    return GattProfile(
        description="discovery + UART service (Kilter-built box, write-only RX)",
        advertised_uuid=config.AURORA_ADVERTISING_SERVICE_UUID,
        services=(
            ServiceSpec(uuid=config.AURORA_ADVERTISING_SERVICE_UUID),
            ServiceSpec(
                uuid=config.UART_SERVICE_UUID,
                characteristics=(
                    CharacteristicSpec(
                        uuid=config.RX_CHARACTERISTIC_UUID,
                        flags=("write",),
                        receives_writes=True,
                        min_write_gap_ms=config.KILTER_APP_CHUNK_GAP_MS,
                        drop_unpaced=strict_pacing,
                    ),
                ),
            ),
        ),
    )


# A MoonBoard exposes ONLY the Nordic UART Service and advertises that
# service's UUID itself. TX is a notify-only stub a real board pushes
# on; the apps only ever write, so nothing is sent.
MOONBOARD_GATT_PROFILE = GattProfile(
    description="Nordic UART Service",
    advertised_uuid=config.UART_SERVICE_UUID,
    services=(
        ServiceSpec(
            uuid=config.UART_SERVICE_UUID,
            characteristics=(
                CharacteristicSpec(
                    uuid=config.RX_CHARACTERISTIC_UUID,
                    flags=("write", "write-without-response"),
                    receives_writes=True,
                ),
                CharacteristicSpec(
                    uuid=config.TX_CHARACTERISTIC_UUID,
                    flags=("notify",),
                ),
            ),
        ),
    ),
)

def quantum_config_payload(variant, local_name: str,
                           auto_off_seconds: int = 0) -> bytes:
    """Build the 41-byte fff5 identity record parsed by eWalls 2.0.14."""
    type_byte = {"big": 0, "small": 1, "xsmall": 2, "belay": 3,
                 "medium": 4}[variant.catalog_type]
    identity = local_name.rsplit("_", 1)[-1]
    mac = bytes.fromhex(identity) if len(identity) == 12 else b"\0" * 6
    payload = bytearray(41)
    payload[:24] = local_name.encode("ascii")[:24].ljust(24, b"\0")
    payload[24:30] = mac
    # Controller protocol/firmware/auto-off values are not hardware-captured.
    # Keep them explicitly unknown instead of confusing app version 2.0.14
    # with controller firmware identity.
    payload[30] = 0
    payload[31:34] = bytes((0, 0, 0))
    payload[34] = type_byte
    payload[35:37] = variant.columns.to_bytes(2, "big")
    payload[37:39] = variant.rows.to_bytes(2, "big")
    # Auto-off seconds, u16 BE: CruxCoach's parseQuantumControllerMetadata
    # reads u16(39) and plays ceil(s/60) minutes (31 for 0, none named).
    payload[39:41] = auto_off_seconds.to_bytes(2, "big")
    return bytes(payload)


QUANTUM_GATT_PROFILE = GattProfile(
    description="Quantum ffe0 service (fff1/fff2/fff4/fff5)",
    advertised_uuid=config.QUANTUM_SERVICE_UUID,
    services=(
        ServiceSpec(
            uuid=config.QUANTUM_SERVICE_UUID,
            characteristics=(
                CharacteristicSpec(
                    uuid=config.QUANTUM_WRITE_UUID,
                    flags=("write-without-response",),
                    receives_writes=True,
                ),
                CharacteristicSpec(
                    uuid=config.QUANTUM_NOTIFY_UUID,
                    flags=("notify",),
                ),
                CharacteristicSpec(
                    uuid=config.QUANTUM_STATE_UUID,
                    flags=("read",),
                    initial_value=bytes((1, 0x47, 0, 0)),
                ),
                CharacteristicSpec(
                    uuid=config.QUANTUM_CONFIG_UUID,
                    flags=("read",),
                    initial_value=bytes(41),
                ),
            ),
        ),
    ),
)


class Session:
    """Common shape of one running simulator's protocol wiring."""

    ble_name: str
    gatt_profile: GattProfile
    window_title: str

    def feed(self, data: bytes) -> list[GattUpdate | bytes] | None:
        """Forward raw bytes from a GATT write to the protocol decoder."""
        raise NotImplementedError

    def connection_lost(self) -> None:
        """Reset per-link transport state; controller state stays intact."""

    def central_dropped(self, peer: str) -> None:
        """A takeover dropped ``peer`` (D-Bus device path) for a newer central.

        Not a ``connection_lost``: the board never stood without a central,
        so LED state and the other centrals' transport stay as they are.
        Sessions that keep per-central state forget the dropped one's.
        """

    def attach_runner(self, run_on_loop: Runner | None) -> None:
        """Hand over the peripheral's ``run_on_loop`` (None detaches it).

        For state that changes without a write (Quantum route expiry): the
        task runs on the BLE loop and its GATT updates are published.
        """

    def create_renderer(self, headless: bool = True):
        """Build the headless renderer (stdout grid) and wire it to the state."""
        raise NotImplementedError

    def create_panel(self, parent, selection, on_switch,
                     connection_mode="single", on_connections=None,
                     instance_count=1, on_instances=None,
                     board_height=None):
        """Build the Tk GUI panel into ``parent`` and wire it to the state.

        Must be called from the main thread (Tkinter requirement). The
        controller (main._run_gui) owns a single persistent root + main loop;
        on a board-bar pick it tears the panel down and rebuilds it for the
        new selection. Returns an object with update_holds/update_status.

        ``board_height`` overrides the height the panel opens with (--window
        -height); the panel stays resizable regardless.
        """
        raise NotImplementedError


class AuroraSession(Session):
    """Kilter + the five Aurora-family boards: binary packets, LED map."""

    def __init__(self, board: Board, variant, size_id: int,
                 api_level: int, serial: str,
                 controller: str = config.CONTROLLER_AURORA,
                 strict_pacing: bool = False) -> None:
        # Imported here so MoonBoard-only runs never touch sqlite assets.
        from board_geometry import BoardGeometry
        from protocols.aurora_decoder import ProtocolDecoder
        from role_colors import RoleColorResolver

        self.board = board
        self.variant = variant
        self.controller = controller
        self.api_level = api_level
        self.geometry = BoardGeometry(board, variant, size_id)
        self.resolver = RoleColorResolver(self.geometry.roles, api_level=api_level)
        self.state = AuroraBoardState()
        self._decoder = ProtocolDecoder(
            api_level=api_level, on_message=self.state.update)

        if controller == config.CONTROLLER_KILTER_BUILT:
            self.ble_name = config.kilter_built_ble_name(board.display_name)
            self.gatt_profile = kilter_built_gatt_profile(strict_pacing)
        else:
            self.ble_name = config.aurora_ble_name(
                board.display_name, serial, api_level)
            self.gatt_profile = AURORA_GATT_PROFILE
        self.window_title = (
            f"{board.display_name} Simulator — "
            f"{variant.display_name} / {self.geometry.size.name}"
        )

    def feed(self, data: bytes) -> None:
        self._decoder.feed(data)

    def create_renderer(self, headless: bool = True):
        from render.aurora_headless import HeadlessRenderer
        renderer = HeadlessRenderer(self.geometry, self.resolver)
        self.state.register_callback(renderer.update_holds)
        return renderer

    def create_panel(self, parent, selection, on_switch,
                     connection_mode="single", on_connections=None,
                     instance_count=1, on_instances=None,
                     board_height=None):
        # Imported lazily so headless boxes without Tk still run.
        from render.aurora_gui import BoardGUI
        panel = BoardGUI(parent, self.geometry, self.ble_name, self.resolver,
                         selection=selection, on_switch=on_switch,
                         connection_mode=connection_mode,
                         on_connections=on_connections,
                         instance_count=instance_count,
                         on_instances=on_instances,
                         board_height=board_height)
        self.state.register_callback(panel.update_holds)
        return panel


class MoonSession(Session):
    """MoonBoard: ASCII frames, photo/coordinate-map rendering."""

    def __init__(self, board: Board, variant) -> None:
        from protocols.moonboard import MoonBoardProtocol

        self.board = board
        self.variant = variant
        self.state = MoonBoardState()
        # Holder semantics: the GUI variant picker can swap the decoder at
        # runtime; the decoder also holds parser state, so a clean swap is
        # simpler than mutating in place.
        self._decoder = MoonBoardProtocol(
            on_message=self.state.update, grid_rows=variant.grid_rows)

        self.ble_name = config.MOONBOARD_BLE_NAME
        self.gatt_profile = MOONBOARD_GATT_PROFILE
        self.window_title = f"MoonBoard Simulator — {variant.display_name}"

    def feed(self, data: bytes) -> None:
        self._decoder.feed(data)

    def switch_variant(self, new_variant) -> None:
        """Swap the active MoonBoard variant (GUI picker callback)."""
        from protocols.moonboard import MoonBoardProtocol

        logger.info(
            "Variant switch: %s -> %s (grid_rows %d -> %d)",
            self.variant.display_name, new_variant.display_name,
            self._decoder.grid_rows, new_variant.grid_rows,
        )
        self.variant = new_variant
        self._decoder = MoonBoardProtocol(
            on_message=self.state.update, grid_rows=new_variant.grid_rows)
        self.state.clear()

    def create_renderer(self, headless: bool = True):
        from render.moon_headless import MoonHeadlessRenderer
        renderer = MoonHeadlessRenderer(self.variant.grid_rows)
        self.state.register_callback(renderer.update_holds)
        return renderer

    def create_panel(self, parent, selection, on_switch,
                     connection_mode="single", on_connections=None,
                     instance_count=1, on_instances=None,
                     board_height=None):
        # Imported lazily so headless boxes without Tk still run.
        from render.moon_gui import MoonBoardGUI
        panel = MoonBoardGUI(parent, self.board, self.variant,
                             selection=selection, on_switch=on_switch,
                             connection_mode=connection_mode,
                             on_connections=on_connections,
                             instance_count=instance_count,
                             on_instances=on_instances,
                             board_height=board_height)
        self.state.register_callback(panel.update_holds)
        return panel


class QuantumSession(Session):
    """Quantum Board compatibility session for the eWalls 2.0.14/2.6.5 contract.

    Valid commands update rendered LEDs and return parser-compatible fff1/fff4
    state. Exact physical-controller response behaviour remains unverified.
    Routes with a finite light time go out when it runs out
    (protocols.quantum_timing); ``clock``/``timer_factory`` are for tests.
    """

    def __init__(self, board: Board, variant,
                 options: QuantumOptions | None = None,
                 clock: Clock = time.monotonic, timer_factory=None) -> None:
        from protocols.quantum import QuantumProtocol
        from quantum_geometry import QuantumGeometry

        self.board = board
        self.variant = variant
        self.options = (options or QuantumOptions()).validated()
        self.geometry = QuantumGeometry(variant)
        addresses = tuple(d.address16 for d in self.geometry.diodes)
        self.state = QuantumBoardState(addresses)
        self.events = []
        self.expiry = RouteExpiry(self.options.time_scale, clock)
        self._timer = ExpiryTimer(self._expire_on_loop, clock, timer_factory)
        self._decoder = QuantumProtocol(self.state.apply, self.events.append,
                                        on_roster=self.expiry.track)
        self.ble_name = config.quantum_ble_name(variant.key)
        config_value = quantum_config_payload(
            variant, self.ble_name, self.options.auto_off_seconds)
        service = QUANTUM_GATT_PROFILE.services[0]
        self.gatt_profile = GattProfile(
            QUANTUM_GATT_PROFILE.description,
            QUANTUM_GATT_PROFILE.advertised_uuid,
            (ServiceSpec(service.uuid, tuple(
                CharacteristicSpec(
                    char.uuid, char.flags, char.receives_writes,
                    config_value if char.uuid == config.QUANTUM_CONFIG_UUID
                    else char.initial_value)
                for char in service.characteristics)),),
        )
        self.window_title = f"Quantum Board Simulator — {variant.display_name}"

    def feed(self, data: bytes) -> list[GattUpdate | bytes]:
        replies = self._decoder.feed(data)
        self._timer.schedule(self.expiry.next_deadline())
        return replies

    def attach_runner(self, run_on_loop: Runner | None) -> None:
        self._timer.attach(run_on_loop, self.expiry.next_deadline())

    def expire_due(self) -> list[GattUpdate]:
        """Turn off the routes whose light time ran out; their GATT updates."""
        return expire_routes(self.expiry, self._decoder, self.state)

    def _expire_on_loop(self) -> list[GattUpdate]:
        updates = self.expire_due()
        self._timer.schedule(self.expiry.next_deadline())
        return updates

    def connection_lost(self) -> None:
        """Drop partial transport data but preserve controller LED state."""
        self._decoder.reset_transport()

    disconnect = connection_lost
    reconnect = connection_lost

    def create_renderer(self, headless: bool = True):
        from render.quantum_headless import QuantumHeadlessRenderer
        renderer = QuantumHeadlessRenderer(self.geometry)
        self.state.register_callback(renderer.update_holds)
        return renderer

    def create_panel(self, parent, selection, on_switch,
                     connection_mode="single", on_connections=None,
                     instance_count=1, on_instances=None,
                     board_height=None):
        from render.quantum_gui import QuantumBoardGUI
        panel = QuantumBoardGUI(
            parent, self.geometry, self.ble_name,
            selection=selection, on_switch=on_switch,
            connection_mode=connection_mode, on_connections=on_connections,
            instance_count=instance_count, on_instances=on_instances,
            board_height=board_height)
        self.state.register_callback(panel.update_holds)
        return panel


def create_session(board: Board, variant, size_id: int | None,
                   api_level: int | None, serial: str | None,
                   controller: str | None = None,
                   strict_pacing: bool = False,
                   shiny: ShinyWallOptions | None = None,
                   quantum: QuantumOptions | None = None) -> Session:
    """Build the right session for a board's protocol family.

    Aurora-only options (--size, --api-level, --serial, --controller,
    --strict-pacing) raise on a MoonBoard, Quantum or Shiny Wall rather
    than being silently ignored; Shiny Wall options (``shiny``) and Quantum
    options (``quantum``) raise on every other board. A Kilter-built
    controller has no serial and speaks API level 2 only, so --serial or
    --api-level 3 raise there too.
    """
    if shiny is not None and board.protocol != PROTOCOL_SHINYWALL:
        raise ValueError(
            "Shiny Wall options (--name, --service-uuid, --no-advertised-uuid, "
            f"--shiny-*) only apply to the Shiny Wall, not {board.display_name}")
    if quantum is not None and board.protocol != PROTOCOL_QUANTUM:
        raise ValueError("Quantum options (--quantum-*) only apply to the "
                         f"Quantum Board, not {board.display_name}")
    if board.protocol == PROTOCOL_AURORA:
        if size_id is None:
            size_id = variant.default_size_id
        controller = controller or config.CONTROLLER_AURORA
        if controller not in config.CONTROLLERS:
            raise ValueError(f"unknown controller '{controller}'")
        if controller == config.CONTROLLER_KILTER_BUILT:
            if serial is not None:
                raise ValueError(
                    "a Kilter-built controller advertises no serial; drop --serial")
            if api_level not in (None, config.KILTER_BUILT_API_LEVEL):
                raise ValueError(
                    "a Kilter-built controller speaks API level "
                    f"{config.KILTER_BUILT_API_LEVEL} only")
            api_level = config.KILTER_BUILT_API_LEVEL
        elif strict_pacing:
            raise ValueError("--strict-pacing needs --controller kilter-built")
        return AuroraSession(
            board, variant, size_id,
            api_level if api_level is not None else config.API_LEVEL,
            serial if serial is not None else config.BOARD_SERIAL,
            controller, strict_pacing,
        )
    if board.protocol == PROTOCOL_MOONBOARD:
        rejected = [name for name, value in (
            ("--size", size_id), ("--api-level", api_level),
            ("--serial", serial), ("--controller", controller),
            ("--strict-pacing", strict_pacing or None)) if value is not None]
        if rejected:
            raise ValueError(
                f"{', '.join(rejected)} only applies to Aurora-protocol "
                "boards, not the MoonBoard"
            )
        return MoonSession(board, variant)
    if board.protocol == PROTOCOL_QUANTUM:
        rejected = [name for name, value in (
            ("--size", size_id), ("--api-level", api_level),
            ("--serial", serial), ("--controller", controller),
            ("--strict-pacing", strict_pacing or None)) if value is not None]
        if rejected:
            raise ValueError(
                f"{', '.join(rejected)} only applies to Aurora-protocol "
                "boards, not Quantum"
            )
        return QuantumSession(board, variant, quantum)
    if board.protocol == PROTOCOL_SHINYWALL:
        rejected = [name for name, value in (
            ("--size", size_id), ("--api-level", api_level),
            ("--serial", serial), ("--controller", controller),
            ("--strict-pacing", strict_pacing or None)) if value is not None]
        if rejected:
            raise ValueError(
                f"{', '.join(rejected)} only applies to Aurora-protocol "
                "boards, not the Shiny Wall"
            )
        from protocols.shinywall_session import ShinyWallSession
        return ShinyWallSession(board, variant, shiny)
    raise ValueError(f"unknown protocol family '{board.protocol}'")
