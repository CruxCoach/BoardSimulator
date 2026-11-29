"""eWalls 2.6.5 against the simulator: captured frames, hold types, timing.

Frames 1, 3 and 4 are the exact bytes eWalls 2.6.5 on a phone exchanged with
``--board quantum --layout xl --att-log`` on 29 Nov 2026 while playing the
benchmark route "Vector 1" (2 start, 9 other, 1 finish hold). The log cut
frame 2 (0x44, 67 bytes) after its first 24 bytes; the tests rebuild it from
that prefix with the 2.x encoder.
"""

from __future__ import annotations

import pytest

import config
from ble.gatt import GattUpdate
from board_state import QuantumBoardState
from boards import board_for
from protocols.quantum import (CHUNK_LIMITS, Command, ProtocolEvent,
                               QuantumProtocol, ResponsePolicy, WireVersion,
                               ROUTE_LIGHT_BOARD_DEFAULT, crc16_modbus, encode,
                               encode_chunks, encode_exception,
                               route_light_wire_flags, route_light_wire_seconds,
                               uuid_to_bytes)
from protocols.session import create_session
from render.quantum_headless import render_holds_text

STATE_READ = bytes.fromhex("01470000")  # 1: fff4 read before playing
SWIPE_PREFIX = bytes.fromhex(  # 2: 0x44 as far as the log kept it
    "0144d44b3cc3ab864ed58509640b252a17c26f9394da8bd2")
START = bytes.fromhex("016500ff0003e80407da0bc43cc0")  # 3: start holds
FINISH = bytes.fromhex("0167ff000003e80217f3217f")  # 4: finish hold
NOTIFIED_PREFIX = bytes.fromhex("01440100d44b")  # what the simulator notified

ROUTE = "d44b3cc3-ab86-4ed5-8509-640b252a17c2"
# The log kept 6 bytes of the user UUID; the rest is a placeholder.
USER = "6f9394da-8bd2-4000-8000-000000000000"
OTHER_USER = "10213243-5465-7687-98a9-bacbdcedfe0f"
OTHER_ROUTE = "00112233-4455-6677-8899-aabbccddeeff"
# 2.6.5 plays a single-mode route in SINGLE_MODE_PLAYER_COLOR #005694,
# 00ffff on the wire (COLOR_TO_BLE); the log cut the colour off.
USER_RGB = (0x00, 0xFF, 0xFF)
# Vector 1 in the app's order: start 0x07da/0x0bc4 ... finish 0x17f3.
VECTOR1 = (0x07DA, 0x0BC4, 0x0416, 0x0418, 0x07F7, 0x07FD, 0x0BCF, 0x0BD9,
           0x17DE, 0x17EA, 0x0BEC, 0x17F3)
STARTS, FINISHES = {0x07DA, 0x0BC4}, {0x17F3}


def swipe(color="#00ffff", route=ROUTE, user=USER, diodes=VECTOR1, **kwargs):
    kwargs.setdefault("duration", ROUTE_LIGHT_BOARD_DEFAULT)
    return encode(Command.BOARD_SWIPE, route_id=route, user_id=user,
                  color=color, diodes=diodes, **kwargs)


def make_protocol(addresses=tuple(range(8000)), **kwargs):
    state = QuantumBoardState(addresses)
    events: list[ProtocolEvent] = []
    actions = []

    def on_action(action):
        actions.append(action)
        state.apply(action)

    protocol = QuantumProtocol(on_action, events.append, **kwargs)
    return protocol, state, events, actions


def colors(state) -> dict[int, tuple[tuple[int, int, int], str]]:
    return {a: ((l.r, l.g, l.b), l.role) for a, l in state.get_holds().items()}


def play_vector1(protocol) -> list:
    return [protocol.feed(frame) for frame in (swipe(), START, FINISH)]


def roster(*players: tuple[str, str, int, tuple[int, int, int]], cmd=0x47) -> bytes:
    return bytes((1, cmd, len(players), 0)) + b"".join(
        uuid_to_bytes(r) + uuid_to_bytes(u) + d.to_bytes(2, "big") + bytes(c)
        for r, u, d, c in players)


VECTOR1_PLAYER = (ROUTE, USER, ROUTE_LIGHT_BOARD_DEFAULT, USER_RGB)


def test_captured_frames_are_byte_identical_to_the_2x_encoder() -> None:
    assert encode(Command.SET_START_HOLDS, color="#00ff00",
                  diodes=[0x07DA, 0x0BC4]) == START
    assert encode(Command.SET_FINISH_HOLDS, color="#ff0000",
                  diodes=[0x17F3]) == FINISH
    frame = swipe()
    assert frame[:24] == SWIPE_PREFIX and len(frame) == 67  # 43 + 2 * 12
    # Big-endian CRC-16/MODBUS over everything before it.
    assert START[-2:] == crc16_modbus(START[:-2]).to_bytes(2, "big")


def test_vector1_on_the_xl_session_lights_12_diodes_and_acks() -> None:
    board = board_for("quantum")
    session = create_session(board, board.variant_for("xl"), None, None, None)
    (state_char,) = [c for c in session.gatt_profile.services[0].characteristics
                     if c.uuid == config.QUANTUM_STATE_UUID]
    assert state_char.initial_value == STATE_READ

    (swiped,) = session.feed(swipe())
    assert swiped.notification.startswith(NOTIFIED_PREFIX)
    assert swiped.notification == roster(VECTOR1_PLAYER, cmd=0x44)
    one_player = roster(VECTOR1_PLAYER)
    # Hold types: no fff1 notification (no app handler), fff4 refreshed.
    assert session.feed(START) == [GattUpdate(None, one_player)]
    assert session.feed(FINISH) == [GattUpdate(None, one_player)]
    assert [(e.ok, e.code, e.command) for e in session.events] == [
        (True, "ACK", Command.BOARD_SWIPE), (True, "ACK", Command.SET_START_HOLDS),
        (True, "ACK", Command.SET_FINISH_HOLDS)]

    lit = colors(session.state)
    assert sorted(lit) == sorted(VECTOR1)
    assert {a for a, v in lit.items() if v == ((0, 255, 0), "start")} == STARTS
    assert {a for a, v in lit.items() if v == ((255, 0, 0), "finish")} == FINISHES
    assert sum(v == (USER_RGB, "route") for v in lit.values()) == 9
    # Every diode exists on the XL and shows up in the rendered board.
    holds = session.state.get_holds()
    assert all(session.geometry.diode(a) is not None for a in holds)
    text = render_holds_text(session.geometry, holds, width=400, height=400)
    assert (text.count("S"), text.count("F"), text.count("R")) == (2, 1, 9)


def test_hold_type_crc_prefers_the_order_that_verifies() -> None:
    protocol, state, events, actions = make_protocol()
    legacy = START[:-2] + crc16_modbus(START[:-2]).to_bytes(2, "little")
    assert protocol.feed(legacy) == []  # 1.44 frames get no stateful reply
    assert actions[-1].wire is WireVersion.EWALLS_1_44 and actions[-1].legacy
    protocol.feed(START)
    assert actions[-1].wire is WireVersion.CURRENT and not actions[-1].legacy
    # 0xa4a4 verifies in both orders: the current 2.x reading wins.
    both = bytes.fromhex("016500ff0000cc0207daa4a4")
    protocol.feed(both)
    assert actions[-1].wire is WireVersion.CURRENT and actions[-1].duration == 204
    before = state.get_holds()
    damaged = bytearray(START)
    damaged[-1] ^= 1
    assert protocol.feed(bytes(damaged)) == [encode_exception(0x65, 3)]
    assert events[-1] == ProtocolEvent(
        False, "CRC", Command.SET_START_HOLDS,
        "neither 2.x big-endian nor 1.44 little-endian CRC verifies")
    assert state.get_holds() == before


def test_genuine_144_frames_still_decode() -> None:
    protocol, state, events, actions = make_protocol()
    golden_editor = bytes.fromhex("016500ff0000010403e9181a9992")
    golden_activate = bytes.fromhex(
        "0141726f7574652d31323334353637383930757365722d3132333435363738393031"
        "102030012c0104000101025773")
    assert protocol.feed(golden_activate) == []
    assert protocol.feed(golden_editor) == []
    assert [a.wire for a in actions] == [WireVersion.EWALLS_1_44] * 2
    assert actions[0].route_id == "route-1234567890" and actions[0].animation == 1
    assert not actions[0].seconds  # 1.44 byte 39 is enableAnimation only
    assert colors(state)[1001] == ((0, 255, 0), "start")
    frames = encode_chunks(Command.SET_START_HOLDS, wire=WireVersion.EWALLS_1_44,
                           diodes=range(150))
    assert [len(f) for f in frames] == [10 + 240, 10 + 60]  # 1.44 chunks at 120
    for frame in frames:
        protocol.feed(frame)
    assert sum(v[1] == "start" for v in colors(state).values()) == 150


def test_2014_play_flow_is_unchanged() -> None:
    protocol, state, _events, actions = make_protocol()
    protocol.feed(encode(Command.TURN_OFF_BY_USER, user_id=USER))
    (reply,) = protocol.feed(encode(
        Command.ACTIVATE_WALL, route_id=ROUTE, user_id=USER, color="#00ffff",
        duration=0xFFFF, diodes=VECTOR1))
    assert reply.notification == roster(VECTOR1_PLAYER, cmd=0x41)
    assert reply.read_value == roster(VECTOR1_PLAYER)
    assert not actions[-1].seconds and actions[-1].animation == 0
    assert len(state.get_holds()) == 12


def test_hold_types_chunk_at_92_on_the_2x_wire() -> None:
    assert CHUNK_LIMITS[Command.SET_STEP_HOLDS] == 92
    with pytest.raises(ValueError, match="at most 92"):
        encode(Command.SET_START_HOLDS, diodes=range(93))
    frames = encode_chunks(Command.SET_START_HOLDS, color="#00ff00",
                           diodes=range(150))
    assert [len(f) for f in frames] == [10 + 184, 10 + 116]
    protocol, state, events, _actions = make_protocol()
    for frame in frames:
        protocol.feed(frame)
    assert sum(v[1] == "start" for v in colors(state).values()) == 150
    assert [e.code for e in events] == ["ACK", "ACK"]
    # Below 92 the next frame is a new set, not a continuation.
    protocol.feed(encode(Command.SET_START_HOLDS, diodes=range(91)))
    protocol.feed(encode(Command.SET_START_HOLDS, diodes=[500]))
    assert [a for a, v in colors(state).items() if v[1] == "start"] == [500]


def test_route_light_seconds_flag_matches_265() -> None:
    assert (route_light_wire_seconds(31), route_light_wire_flags(31)) == (1860, 0x80)
    assert route_light_wire_flags(31, 1) == 0x81
    assert route_light_wire_seconds(float("inf")) == ROUTE_LIGHT_BOARD_DEFAULT
    assert route_light_wire_flags(float("inf"), 1) == 1
    assert route_light_wire_seconds(0.001) == 1
    assert route_light_wire_seconds(5000) == 0xFFFE
    frame = swipe(duration=1860, enable_animation=1, seconds=True)
    assert frame[37:40] == bytes.fromhex("074481")
    protocol, _state, _events, actions = make_protocol()
    (reply,) = protocol.feed(frame)
    action = actions[-1]
    assert (action.duration, action.seconds, action.animation) == (1860, True, 1)
    assert reply.read_value == roster((ROUTE, USER, 1860, USER_RGB))
    protocol.feed(swipe())
    assert not actions[-1].seconds


def test_change_route_color_recolours_the_route_and_roster_only() -> None:
    protocol, state, _events, actions = make_protocol()
    play_vector1(protocol)
    seconds = route_light_wire_seconds(10)
    frame = encode(Command.CHANGE_ROUTE_COLOR, route_id=ROUTE,
                   color="#ff00ff", duration=seconds)
    assert len(frame) == 25
    (reply,) = protocol.feed(frame)
    assert actions[-1].seconds and actions[-1].duration == 600
    assert reply == GattUpdate(None, roster((ROUTE, USER, 600, (255, 0, 255))))
    lit = colors(state)
    assert sum(v == ((255, 0, 255), "route") for v in lit.values()) == 9
    assert {a for a, v in lit.items() if v[1] == "start"} == STARTS


def test_silent_policy_keeps_hold_type_frames_silent() -> None:
    protocol, state, _events, _actions = make_protocol(
        response_policy=ResponsePolicy.SILENT)
    assert play_vector1(protocol) == [[], [], []]
    assert len(state.get_holds()) == 12


# Hold-type clearing (docs/quantum-e2e.md, "Hold-type layers").

def test_turn_off_all_clears_hold_types() -> None:
    protocol, state, _events, _actions = make_protocol()
    play_vector1(protocol)
    protocol.feed(encode(Command.TURN_OFF_ALL))
    assert state.get_holds() == {}


def test_black_swipe_turns_the_route_and_its_hold_types_off() -> None:
    protocol, state, _events, _actions = make_protocol()
    play_vector1(protocol)
    protocol.feed(swipe(color="#000000"))
    assert set(colors(state).values()) == {((0, 0, 0), "route")}


def test_next_route_of_the_same_user_takes_the_old_hold_types_along() -> None:
    protocol, state, _events, _actions = make_protocol()
    play_vector1(protocol)
    protocol.feed(swipe(route=OTHER_ROUTE, diodes=(1, 2, 3)))
    assert colors(state) == {a: (USER_RGB, "route") for a in (1, 2, 3)}


def test_replaying_the_route_clears_its_hold_types_until_resent() -> None:
    protocol, state, _events, _actions = make_protocol()
    play_vector1(protocol)
    protocol.feed(swipe())
    assert {v[1] for v in colors(state).values()} == {"route"}
    protocol.feed(START)
    assert {a for a, v in colors(state).items() if v[1] == "start"} == STARTS


@pytest.mark.parametrize("command", [Command.ACTIVATE_WALL, Command.BOARD_SWIPE])
def test_another_players_route_keeps_hold_types_except_where_it_paints(command) -> None:
    protocol, state, _events, _actions = make_protocol()
    play_vector1(protocol)
    (reply,) = protocol.feed(encode(
        command, route_id=OTHER_ROUTE, user_id=OTHER_USER, color="#123456",
        duration=0xFFFF, diodes=[1, 0x07DA]))
    assert reply.read_value[2] == 2
    lit = colors(state)
    assert lit[0x07DA] == ((0x12, 0x34, 0x56), "route")  # last paint wins
    assert lit[0x0BC4] == ((0, 255, 0), "start")
    assert lit[0x17F3] == ((255, 0, 0), "finish")
    protocol.feed(encode(Command.TURN_OFF_BY_USER, user_id=OTHER_USER))
    assert lit[0x0BC4] == colors(state)[0x0BC4] and 1 not in colors(state)


@pytest.mark.parametrize("off", [
    encode(Command.TURN_OFF_BY_ROUTE, route_id=ROUTE),
    encode(Command.TURN_OFF_BY_USER, user_id=USER)])
def test_turning_the_owning_route_off_clears_its_hold_types(off: bytes) -> None:
    protocol, state, _events, _actions = make_protocol()
    play_vector1(protocol)
    protocol.feed(encode(Command.ACTIVATE_WALL, route_id=OTHER_ROUTE,
                         user_id=OTHER_USER, diodes=[1]))
    # Hold types belong to the route painted last before them: Vector 1.
    protocol.feed(off)
    assert list(state.get_holds()) == [1]


def test_hold_types_without_a_route_stay_until_turn_off_all() -> None:
    protocol, state, _events, _actions = make_protocol()
    protocol.feed(encode(Command.SET_STEP_HOLDS, color="#0000ff", diodes=[5, 6]))
    protocol.feed(encode(Command.SET_FINISH_HOLDS, color="#ff0000", diodes=[6]))
    assert colors(state) == {5: ((0, 0, 255), "step"), 6: ((255, 0, 0), "finish")}
    protocol.feed(encode(Command.TURN_OFF_BY_USER, user_id=OTHER_USER))
    assert len(state.get_holds()) == 2
    protocol.feed(encode(Command.TURN_OFF_ALL))
    assert state.get_holds() == {}


def test_split_write_starting_with_a_bracket_byte_stays_binary() -> None:
    # A 20-byte ATT split can start a write with a 0x5b/0x7b diode byte.
    protocol, state, events, _actions = make_protocol(addresses=())
    frame = encode(Command.SET_START_HOLDS, color="#00ff00", diodes=[0x5B7B])
    cut = frame.index(0x5B)
    protocol.feed(frame[:cut])
    protocol.feed(frame[cut:])
    assert colors(state) == {0x5B7B: ((0, 255, 0), "start")}
    assert [e.code for e in events] == ["ACK"]
