"""Clean-room Quantum binary protocols (eWalls 2.x default, 1.44 legacy).

eWalls 2.0.14 and 2.6.5 share one binary encoder: device address ``01``,
command, payload, big-endian CRC-16/MODBUS over everything before it, raw
16-byte UUIDs and no length field. 2.6.5 brings back 0x46 and the hold-type
commands 0x65-0x67 on that wire, chunks every diode list at 92 and marks a
route duration given in seconds with bit 0x80 of the flag byte (39).
"""

from __future__ import annotations

import json
import logging
import math
import struct
from dataclasses import dataclass, replace as replace_fields
from enum import Enum, IntEnum
from types import MappingProxyType
from typing import Callable, Iterable, Mapping

from ble.gatt import GattUpdate

logger = logging.getLogger(__name__)


class Command(IntEnum):
    ACTIVATE_WALL = 0x41
    TURN_OFF_BY_ROUTE = 0x42
    TURN_OFF_BY_USER = 0x43
    BOARD_SWIPE = 0x44
    TURN_OFF_ALL = 0x45
    CHANGE_ROUTE_PARAMS = 0x46
    CHANGE_ROUTE_COLOR = 0x46  # alias: the eWalls 2.6.5 name
    REQUEST_USER_ROUTE_LIST = 0x47
    ACTIVATE_WALL_LED_ID = 0x48
    TURN_ON_ALL = 0x64
    SET_START_HOLDS = 0x65
    SET_STEP_HOLDS = 0x66  # 2.6.5 BleCommand name; the app's middle holds
    SET_FINISH_HOLDS = 0x67


class WireVersion(str, Enum):
    """Wire syntax. 2.0.14 and 2.6.5 are the same big-endian 2.x wire."""

    CURRENT = "2.x"
    EWALLS_2_0_14 = "2.x"  # alias of CURRENT
    EWALLS_2_6_5 = "2.x"  # alias of CURRENT
    EWALLS_1_44 = "1.44"


class ResponsePolicy(str, Enum):
    """Response behaviour selected independently of wire syntax."""

    STATEFUL = "stateful"
    SILENT = "silent"


# eWalls 2.6.5 BleCommand: 0x41-0x47, 0x64-0x67. 0x48 exists only in 1.44.
CURRENT_COMMANDS = frozenset(set(Command) - {Command.ACTIVATE_WALL_LED_ID})
LEGACY_ONLY_COMMANDS = frozenset(set(Command) - CURRENT_COMMANDS)
ROUTE_COMMANDS = frozenset({Command.ACTIVATE_WALL, Command.BOARD_SWIPE,
                            Command.ACTIVATE_WALL_LED_ID})
HOLD_TYPE_COMMANDS = frozenset({Command.SET_START_HOLDS, Command.SET_STEP_HOLDS,
                                Command.SET_FINISH_HOLDS})
# 2.x wire: eWalls 2.6.5 BLE_MAX_DIODES (92 for 0x41/0x44/0x65-0x67).
CHUNK_LIMITS = {
    Command.ACTIVATE_WALL: 92, Command.BOARD_SWIPE: 92,
    Command.ACTIVATE_WALL_LED_ID: 32, Command.SET_START_HOLDS: 92,
    Command.SET_STEP_HOLDS: 92, Command.SET_FINISH_HOLDS: 92,
}
# 1.44 chunked the hold-type commands at 120 diodes.
LEGACY_CHUNK_LIMITS = {
    **CHUNK_LIMITS, Command.SET_START_HOLDS: 120,
    Command.SET_STEP_HOLDS: 120, Command.SET_FINISH_HOLDS: 120,
}
FIXED_LENGTHS = {
    Command.TURN_OFF_BY_ROUTE: 21, Command.TURN_OFF_BY_USER: 21,
    Command.TURN_OFF_ALL: 8, Command.CHANGE_ROUTE_PARAMS: 25,
    Command.TURN_ON_ALL: 9,
}
EXCEPTION_CODES = {
    1: "ILLEGAL_FUNCTION", 2: "ILLEGAL_DATA_ADDRESS",
    3: "ILLEGAL_DATA_VALUE", 4: "SLAVE_DEVICE_FAILURE",
    5: "ROUTE_IN_USE", 6: "SPOT_UNAVAILABLE", 7: "COLOR_TAKEN",
    8: "USER_ID_IN_USE", 9: "NO_MORE_USERS_ACCEPTED",
    10: "USER_ID_IN_ROUTESETTER_MODE", 11: "ACAD_ID_NOT_IN_MAP",
    254: "WRITE_ACK_TIMEOUT",
}

# eWalls 2.6.5 route-light timing (routeLightWireSeconds/-Flags): minutes
# become clamp(round(min*60), 1, 65534) seconds with flag 0x80 in byte 39;
# 0xffff (ROUTE_LIGHT_BOARD_DEFAULT) leaves the time to the board, no flag.
ROUTE_LIGHT_SECONDS_FLAG = 0x80
ROUTE_LIGHT_BOARD_DEFAULT = 0xFFFF
MAX_ROUTE_LIGHT_SECONDS = 0xFFFE
# eWalls 2.0.14's normal route-play path passes 0xffff, statically recovered.
EWALLS_ROUTE_DURATION_SECONDS = ROUTE_LIGHT_BOARD_DEFAULT
# 2.6.5 setHoldTypeHolds default speed (u16, bytes 5-6).
HOLD_TYPE_DEFAULT_SPEED = 1000


def route_light_wire_seconds(minutes: float) -> int:
    """eWalls 2.6.5 ``routeLightWireSeconds`` (JS Math.round)."""
    if not math.isfinite(minutes) or minutes >= ROUTE_LIGHT_BOARD_DEFAULT:
        return ROUTE_LIGHT_BOARD_DEFAULT
    return min(MAX_ROUTE_LIGHT_SECONDS, max(1, math.floor(minutes * 60 + 0.5)))


def route_light_wire_flags(minutes: float, enable_animation: int = 0) -> int:
    """eWalls 2.6.5 ``routeLightWireFlags``: byte 39 of 0x41/0x44."""
    if not math.isfinite(minutes) or minutes >= ROUTE_LIGHT_BOARD_DEFAULT:
        return enable_animation & 0xFF
    return (enable_animation | ROUTE_LIGHT_SECONDS_FLAG) & 0xFF


def chunk_limit(command: Command | int, wire: WireVersion) -> int | None:
    table = LEGACY_CHUNK_LIMITS if wire is WireVersion.EWALLS_1_44 else CHUNK_LIMITS
    return table.get(Command(command))


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


def uuid_to_bytes(value: str) -> bytes:
    compact = value.replace("-", "")
    if len(compact) != 32:
        raise ValueError("id must contain exactly 32 hexadecimal characters")
    try:
        return bytes.fromhex(compact)
    except ValueError as exc:
        raise ValueError("id must contain only hexadecimal characters") from exc


def uuid_from_bytes(value: bytes) -> str:
    if len(value) != 16:
        raise ValueError("UUID payload must contain 16 bytes")
    text = value.hex()
    return f"{text[:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:]}"


def _legacy_id16(value: str) -> bytes:
    return value.encode("utf-8")[:16].ljust(16, b"\0")


def _decode_legacy_id(value: bytes) -> str:
    return value.rstrip(b"\0").decode("utf-8", errors="replace")


def _rgb(value: str | tuple[int, int, int]) -> bytes:
    encoded = bytes(value) if isinstance(value, tuple) else bytes.fromhex(
        value.removeprefix("#"))
    if len(encoded) != 3:
        raise ValueError("color must contain exactly three RGB bytes")
    return encoded


def _with_crc(body: bytes, wire: WireVersion) -> bytes:
    order = "little" if wire is WireVersion.EWALLS_1_44 else "big"
    return body + crc16_modbus(body).to_bytes(2, order)


def encode(command: Command | int, *, route_id: str = "", user_id: str = "",
           color: str | tuple[int, int, int] = "#000000", duration: int = 0,
           enable_animation: int = 0, seconds: bool = False,
           animation_speed: int | None = None,
           diodes: Iterable[int] = (), row_number: int = 0,
           internal_index: int = 1, count_of_routes: int = 61,
           wire: WireVersion = WireVersion.CURRENT) -> bytes:
    """Encode one frame; long diode lists must be chunked separately.

    ``seconds`` sets 2.6.5's flag 0x80 in byte 39 of 0x41/0x44/0x48.
    """
    cmd = Command(command)
    legacy = wire is WireVersion.EWALLS_1_44
    if not legacy and cmd not in CURRENT_COMMANDS:
        raise ValueError(f"{cmd.name} is not emitted by eWalls 2.0.14 or 2.6.5")
    values = list(diodes)
    limit = chunk_limit(cmd, wire)
    if limit is not None and len(values) > limit:
        raise ValueError(f"{cmd.name} allows at most {limit} diodes per frame")
    id16 = _legacy_id16 if legacy else uuid_to_bytes
    flags = (enable_animation | (ROUTE_LIGHT_SECONDS_FLAG if seconds else 0)) & 0xFF
    if cmd in HOLD_TYPE_COMMANDS:
        speed = animation_speed if animation_speed is not None else (
            1 if legacy else HOLD_TYPE_DEFAULT_SPEED)
        payload = (_rgb(color) + struct.pack(">H", speed)
                   + bytes((2 * len(values),))
                   + b"".join(struct.pack(">H", d) for d in values))
    elif cmd == Command.TURN_ON_ALL:
        payload = _rgb(color) + struct.pack(">H", duration)
    elif cmd == Command.ACTIVATE_WALL_LED_ID:
        payload = id16(route_id) + id16(user_id) + _rgb(color)
        payload += struct.pack(">HBB", duration, flags, 4 * len(values))
        payload += b"".join(struct.pack(">I", d) for d in values)
    elif cmd == Command.REQUEST_USER_ROUTE_LIST:
        payload = (struct.pack(">HH", internal_index, count_of_routes) if legacy
                   else bytes((row_number & 0xFF,)))
    elif cmd == Command.CHANGE_ROUTE_PARAMS:
        payload = id16(route_id) + _rgb(color) + struct.pack(">H", duration)
    elif cmd == Command.TURN_OFF_ALL:
        payload = struct.pack(">HH", 1, 0)
    elif cmd == Command.TURN_OFF_BY_USER:
        payload = id16(user_id) + b"\0"
    elif cmd == Command.TURN_OFF_BY_ROUTE:
        payload = id16(route_id) + b"\0"
    else:
        payload = id16(route_id) + id16(user_id) + _rgb(color)
        payload += struct.pack(">HBB", duration, flags, 2 * len(values))
        payload += b"".join(struct.pack(">H", d) for d in values)
    return _with_crc(bytes((1, cmd)) + payload, wire)


def encode_chunks(command: Command | int, *, diodes: Iterable[int] = (),
                  **kwargs) -> list[bytes]:
    cmd = Command(command)
    values = list(diodes)
    limit = chunk_limit(cmd, kwargs.get("wire", WireVersion.CURRENT))
    groups = [values] if limit is None else [
        values[i:i + limit] for i in range(0, len(values), limit)]
    return [encode(cmd, diodes=group, **kwargs) for group in (groups or [[]])]


@dataclass(frozen=True)
class QuantumAction:
    command: Command
    route_id: str = ""
    user_id: str = ""
    color: tuple[int, int, int] = (0, 0, 0)
    duration: int = 0
    animation: int = 0
    diodes: tuple[int, ...] = ()
    replace: bool = True
    legacy: bool = False
    wire: WireVersion = WireVersion.CURRENT
    # 2.6.5: duration counts seconds (flag 0x80 of byte 39; always for 0x46).
    seconds: bool = False


@dataclass(frozen=True)
class ProtocolEvent:
    ok: bool
    code: str
    command: Command | None = None
    detail: str = ""


def encode_exception(command: Command | int, code: int) -> bytes:
    if code not in EXCEPTION_CODES:
        raise ValueError(f"unknown Quantum exception code {code}")
    return bytes((1, int(command) | 0x80, code))


def _roster(cmd: Command, players: list[QuantumAction]) -> bytes:
    payload = b"".join(
        uuid_to_bytes(player.route_id) + uuid_to_bytes(player.user_id)
        + struct.pack(">H", player.duration) + bytes(player.color)
        for player in players)
    return bytes((1, cmd, len(players) & 0xFF, 0)) + payload


def encode_broadcast(action: QuantumAction,
                     players: Iterable[QuantumAction] | None = None) -> bytes | None:
    """Encode state matching the eWalls 2.x ``parseBroadcast`` handlers.

    The app parses 41/43/44/45/47/64 only; 0x46 and 0x65-0x67 have no
    handler there (a notification would parse to null), so none is sent.
    """
    cmd = action.command
    if cmd in (Command.ACTIVATE_WALL, Command.BOARD_SWIPE):
        return _roster(cmd, list(players) if players is not None else [action])
    if cmd == Command.REQUEST_USER_ROUTE_LIST:
        return _roster(cmd, list(players or ()))
    if cmd == Command.TURN_OFF_BY_USER:
        return bytes((1, cmd)) + uuid_to_bytes(action.user_id) + b"\0\0\0"
    if cmd == Command.TURN_OFF_ALL:
        return bytes((1, cmd, 0, 0, 0, 0))
    if cmd == Command.TURN_ON_ALL:
        return bytes((1, cmd, 0xFF))
    return None


class QuantumProtocol:
    """Streaming auto-detecting decoder with diagnostic events/replies.

    ``on_roster(action, players)`` follows every roster change (2.x wire,
    stateful policy) right after it; route expiry hangs off it.
    """

    MAX_BUFFER = 4096

    def __init__(self, on_action: Callable[[QuantumAction], None],
                 on_event: Callable[[ProtocolEvent], None] | None = None,
                 reject_commands: set[Command] | None = None,
                 reject_code: int = 4,
                 response_policy: ResponsePolicy = ResponsePolicy.STATEFUL,
                 on_roster: Callable[[QuantumAction, Mapping[str, QuantumAction]],
                                     None] | None = None) -> None:
        self.on_action = on_action
        self.on_event = on_event
        self.on_roster = on_roster
        self.reject_commands = reject_commands or set()
        if reject_code not in EXCEPTION_CODES:
            raise ValueError("unknown reject_code")
        self.reject_code = reject_code
        self.response_policy = response_policy
        self._buffer = bytearray()
        self._json_buffer = ""
        self._continuation: tuple[Command, str, str, WireVersion] | None = None
        self._players: dict[str, QuantumAction] = {}

    @property
    def players(self) -> Mapping[str, QuantumAction]:
        """The route roster (route id -> latest action), read-only."""
        return MappingProxyType(self._players)

    def remove_player(self, route_id: str) -> QuantumAction | None:
        """Drop one roster entry without a write (route expiry)."""
        return self._players.pop(route_id, None)

    def reset_transport(self) -> None:
        self._buffer.clear()
        self._json_buffer = ""
        self._continuation = None

    def _event(self, ok: bool, code: str, command: Command | None = None,
               detail: str = "") -> None:
        if self.on_event:
            self.on_event(ProtocolEvent(ok, code, command, detail))
        (logger.debug if ok else logger.warning)(
            "Quantum %s %s", code, detail or (command.name if command else ""))

    def feed(self, data: bytes | bytearray) -> list[GattUpdate | bytes]:
        replies: list[GattUpdate | bytes] = []
        if not data:
            return replies
        # JSON only starts between binary frames: a write that splits a frame
        # may begin with a 0x5b/0x7b diode or CRC byte.
        if self._json_buffer or (not self._buffer and bytes(data).lstrip()
                                 .startswith((b"{", b"["))):
            self._feed_json(bytes(data))
            return replies
        self._buffer.extend(data)
        if len(self._buffer) > self.MAX_BUFFER:
            self._buffer.clear()
            self._event(False, "OVERFLOW", detail="binary buffer limit exceeded")
            return replies
        while self._buffer:
            if self._buffer[0] != 1:
                del self._buffer[0]
                self._event(False, "PREFIX", detail="discarded byte before frame")
                continue
            if len(self._buffer) < 2:
                break
            try:
                command = Command(self._buffer[1])
            except ValueError:
                bad = self._buffer[1]
                del self._buffer[:2]
                self._event(False, "COMMAND", detail=f"unknown 0x{bad:02x}")
                continue
            candidate = self._candidate(command)
            if candidate is None:
                break
            length, wire = candidate
            frame = bytes(self._buffer[:length])
            del self._buffer[:length]
            if wire is None:
                self._continuation = None
                self._event(False, "CRC", command, (
                    "no 1.44 little-endian CRC verifies"
                    if command in LEGACY_ONLY_COMMANDS else
                    "neither 2.x big-endian nor 1.44 little-endian CRC verifies"))
                replies.append(encode_exception(command, 3))
                continue
            if command in self.reject_commands:
                self._event(False, EXCEPTION_CODES[self.reject_code], command,
                            "fault profile")
                replies.append(encode_exception(command, self.reject_code))
                continue
            try:
                action = self._decode(frame, command, wire)
            except (ValueError, struct.error) as exc:
                self._continuation = None
                self._event(False, "PAYLOAD", command, str(exc))
                replies.append(encode_exception(command, 3))
                continue
            self.on_action(action)
            self._event(True, "ACK", command)
            if (wire is WireVersion.CURRENT and
                    self.response_policy is ResponsePolicy.STATEFUL):
                self._track_players(action)
                if self.on_roster is not None:
                    self.on_roster(action, self.players)
                # 0x42/0x46/0x65-0x67: fff1 stays silent, fff4 is refreshed.
                notification = encode_broadcast(action, self._players.values())
                snapshot = encode_broadcast(
                    QuantumAction(Command.REQUEST_USER_ROUTE_LIST),
                    self._players.values())
                replies.append(GattUpdate(notification, snapshot))
        return replies

    def _track_players(self, action: QuantumAction) -> None:
        if action.command in (Command.ACTIVATE_WALL, Command.BOARD_SWIPE):
            if action.command == Command.BOARD_SWIPE:
                self._players = {
                    route: player for route, player in self._players.items()
                    if player.user_id != action.user_id or route == action.route_id}
            self._players[action.route_id] = action
        elif action.command == Command.TURN_OFF_BY_ROUTE:
            self._players.pop(action.route_id, None)
        elif action.command == Command.TURN_OFF_BY_USER:
            self._players = {
                route: player for route, player in self._players.items()
                if player.user_id != action.user_id}
        elif action.command == Command.TURN_OFF_ALL:
            self._players.clear()
        elif (action.command == Command.CHANGE_ROUTE_PARAMS
              and action.route_id in self._players):
            # Assumption: the roster reports the changed colour and time.
            self._players[action.route_id] = replace_fields(
                self._players[action.route_id], color=action.color,
                duration=action.duration, seconds=action.seconds)

    @staticmethod
    def _crc_ok(frame: bytes, wire: WireVersion) -> bool:
        order = "little" if wire is WireVersion.EWALLS_1_44 else "big"
        return int.from_bytes(frame[-2:], order) == crc16_modbus(frame[:-2])

    def _verified_wire(self, frame: bytes, command: Command) -> WireVersion | None:
        """The wire whose CRC verifies: 2.x big-endian first, then 1.44.

        Both byte orders verify only when the CRC's two bytes are equal; the
        current 2.x reading wins then.
        """
        if command in CURRENT_COMMANDS and self._crc_ok(frame, WireVersion.CURRENT):
            return WireVersion.CURRENT
        if self._crc_ok(frame, WireVersion.EWALLS_1_44):
            return WireVersion.EWALLS_1_44
        return None

    def _candidate(self, command: Command) -> tuple[int, WireVersion | None] | None:
        """Frame length and verified wire, or None while bytes are missing."""
        if command == Command.REQUEST_USER_ROUTE_LIST:
            # 2.x: 5 bytes (row number); 1.44: 8 bytes (index, count).
            if len(self._buffer) < 5:
                return None
            if self._crc_ok(bytes(self._buffer[:5]), WireVersion.CURRENT):
                return 5, WireVersion.CURRENT
            if len(self._buffer) < 8:
                if len(self._buffer) > 5 and self._buffer[5] == 1:
                    return 5, None
                return None
            legacy = bytes(self._buffer[:8])
            return 8, (WireVersion.EWALLS_1_44 if self._crc_ok(
                legacy, WireVersion.EWALLS_1_44) else None)

        length = FIXED_LENGTHS.get(command)
        if command in ROUTE_COMMANDS:
            if len(self._buffer) <= 40:
                return None
            length = 43 + self._buffer[40]
        elif command in HOLD_TYPE_COMMANDS:
            # Same 10+2N layout on both wires; only the CRC order differs.
            if len(self._buffer) <= 7:
                return None
            length = 10 + self._buffer[7]
        if length is None or len(self._buffer) < length:
            return None
        return length, self._verified_wire(bytes(self._buffer[:length]), command)

    def _decode(self, frame: bytes, command: Command,
                wire: WireVersion) -> QuantumAction:
        body = frame[:-2]
        legacy = wire is WireVersion.EWALLS_1_44
        decode_id = _decode_legacy_id if legacy else uuid_from_bytes
        route_id = user_id = ""
        color = (0, 0, 0)
        duration = animation = 0
        seconds = False
        diodes: tuple[int, ...] = ()
        key = (command, "", "", wire)
        if command in ROUTE_COMMANDS:
            route_id, user_id = decode_id(body[2:18]), decode_id(body[18:34])
            color = tuple(body[34:37])  # type: ignore[assignment]
            duration, flags, count = int.from_bytes(body[37:39], "big"), body[39], body[40]
            # 1.44 byte 39 is enableAnimation; 2.6.5 adds the seconds flag.
            animation = flags if legacy else flags & 0x7F
            seconds = not legacy and bool(flags & ROUTE_LIGHT_SECONDS_FLAG)
            width = 4 if command == Command.ACTIVATE_WALL_LED_ID else 2
            if count % width or len(body) != 41 + count:
                raise ValueError("invalid diode byte count")
            diodes = tuple(int.from_bytes(body[i:i + width], "big")
                           for i in range(41, len(body), width))
            key = (command, route_id, user_id, wire)
        elif command == Command.TURN_OFF_BY_ROUTE:
            route_id = decode_id(body[2:18])
        elif command == Command.TURN_OFF_BY_USER:
            user_id = decode_id(body[2:18])
        elif command == Command.CHANGE_ROUTE_PARAMS:
            route_id = decode_id(body[2:18])
            color, duration = tuple(body[18:21]), int.from_bytes(body[21:23], "big")
            # 2.6.5 passes 0x46's time through routeLightWireSeconds too.
            seconds = not legacy and duration != ROUTE_LIGHT_BOARD_DEFAULT
        elif command == Command.TURN_ON_ALL:
            color, duration = tuple(body[2:5]), int.from_bytes(body[5:7], "big")
        elif command in HOLD_TYPE_COMMANDS:
            # duration carries the u16 speed (2.6.5 default 1000).
            color, duration, count = tuple(body[2:5]), int.from_bytes(body[5:7], "big"), body[7]
            if count % 2 or len(body) != 8 + count:
                raise ValueError("invalid hold-type diode byte count")
            diodes = tuple(int.from_bytes(body[i:i + 2], "big")
                           for i in range(8, len(body), 2))
        replace = self._continuation != key
        limit = chunk_limit(command, wire)
        self._continuation = key if limit and len(diodes) == limit else None
        return QuantumAction(command, route_id, user_id, color, duration,
                             animation, diodes, replace, legacy, wire, seconds)

    def _feed_json(self, data: bytes) -> None:
        try:
            self._json_buffer += data.decode("utf-8")
        except UnicodeDecodeError as exc:
            self._json_buffer = ""
            self._event(False, "JSON_UTF8", detail=str(exc))
            return
        decoder = json.JSONDecoder()
        while self._json_buffer.strip():
            source = self._json_buffer.lstrip()
            try:
                value, end = decoder.raw_decode(source)
            except json.JSONDecodeError:
                return
            self._json_buffer = source[end:]
            if not isinstance(value, dict):
                self._event(False, "JSON_SHAPE", detail="expected object")
                continue
            try:
                action = self._decode_json(value)
            except (KeyError, TypeError, ValueError) as exc:
                self._event(False, "JSON_PAYLOAD", detail=str(exc))
                continue
            self.on_action(action)
            self._event(True, "LEGACY_ACK", action.command)

    @staticmethod
    def _decode_json(value: dict) -> QuantumAction:
        raw = value.get("command", value.get("cmd", Command.ACTIVATE_WALL))
        command = Command[raw.upper()] if isinstance(raw, str) else Command(int(raw))
        addresses = []
        for diode in value.get("diodes", []):
            if isinstance(diode, dict):
                diode = diode.get("autocadId", diode.get("idLedNode", diode.get("id")))
            addresses.append(int(diode, 0) if isinstance(diode, str) else int(diode))
        return QuantumAction(
            command, str(value.get("routeId", value.get("id", "")))[:16],
            str(value.get("userId", ""))[:16], tuple(_rgb(value.get("color", "#000000"))),
            int(value.get("duration", 0)), int(value.get("enableAnimation", 0)),
            tuple(addresses), legacy=True, wire=WireVersion.EWALLS_1_44)
