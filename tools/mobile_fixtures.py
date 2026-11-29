"""Generate independent mobile conformance traces using the production Python core.

Each trace contains BLE writes, emitted complete states and GATT replies. Tests
replay each trace with original, bytewise and merged write boundaries. Values
come from the original encoders/decoders, not the mobile implementation.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ble.gatt import GattUpdate
from boards import BOARDS
from protocols.aurora_encoder import encode_climb_v2, encode_climb_v3, hex_to_color_byte
from protocols.quantum import Command, WireVersion, encode, encode_chunks
from protocols.session import create_session
from protocols.shinywall import (ROLE_FOOT, ROLE_HAND, ROLE_RGB, ROLE_START,
                                 ROLE_TOP, UNKNOWN_RGB, ShinyWallOptions,
                                 encode_vector, route_writes, state_vector)


def normalize(session, state: dict) -> list:
    if session.board.protocol == "quantum":
        return sorted([p, v.r, v.g, v.b] for p, v in state.items())
    if session.board.protocol == "shinywall":
        return sorted([i, *ROLE_RGB.get(c, UNKNOWN_RGB)] for i, c in state.items())
    if session.board.protocol == "moonboard":
        return sorted([row * 11 + col + 1, *v[1:]] for (col, row), v in state.items())
    return sorted([p, *v] for p, v in state.items())


def trace(item: dict, writes: list[bytes | None], api: int = 3,
          shiny: dict | None = None) -> dict:
    board = BOARDS[item["board"]]
    options = None
    if shiny is not None:
        options = ShinyWallOptions(length_mode=shiny["length"],
                                   codes_mode=shiny["codes"],
                                   scheme=shiny["scheme"], ack=shiny["ack"])
    session = create_session(board, board.variant_for(item["layout"]), item["size"],
                             api if item["family"] == "aurora" else None, None,
                             shiny=options)
    states, replies, moon_details = [], [], []
    session.state.register_callback(lambda state: states.append(normalize(session, state)))
    for write in writes:
        if write is None:
            # Native mobile resets link transport for all families; Linux exposes
            # the session hook for Quantum only. Construct equivalent reset here.
            if item["family"] in ("quantum", "shinywall"): session.connection_lost()
            elif item["family"] == "moonboard": session._decoder.reset()
            else:
                from protocols.aurora_decoder import ProtocolDecoder
                session._decoder = ProtocolDecoder(api, session.state.update)
            continue
        old_count = len(states)
        for update in session.feed(write) or []:
            if isinstance(update, GattUpdate):
                reply = dict(notify=list(update.notification) if update.notification is not None else None)
                if update.read_value is not None:
                    reply["state"] = list(update.read_value)
                replies.append(reply)
            else:
                replies.append(dict(notify=list(update)))
        if item["family"] == "moonboard" and len(states) > old_count:
            problem = session._decoder.decoded_problem
            moon_details.append([list(x) for x in problem.led_commands])
    result = dict(id=item["id"], family=item["family"], api=api,
                  rows=item.get("rows"), addresses=item.get("addresses", []),
                  writes=[list(w) if w is not None else None for w in writes],
                  states=states, replies=replies, moonLEDs=moon_details)
    if item["family"] == "shinywall":
        result.update(holdCount=item["holdCount"], shiny=shiny,
                      events=[event.kind for event in session.events])
    return result


def shiny_writes(holds: int, scheme: str = "official") -> list[bytes | None]:
    """Every decoder path, as the official app and broken apps would send.

    The route is encoded in ``scheme``; the fixed vectors below hold digits
    that are unknown in one scheme or the other.
    """
    route = {0: ROLE_START, 1: ROLE_START, holds // 4: ROLE_HAND,
             holds // 2: ROLE_HAND, holds // 8: ROLE_FOOT, holds - 11: ROLE_TOP}
    vector = encode_vector(state_vector(route, holds, scheme))
    bad = bytearray(vector)
    bad[3], bad[4], bad[5] = ord("x"), ord("5"), ord("9")
    writes: list[bytes | None] = [b"\r\n "] + route_writes(route, holds, 23, scheme)
    writes += route_writes(route, holds, 517, scheme)
    writes += [vector[:40] + b"-" + vector[:60], vector[60:],      # '-' mid-vector
               b"+2468.", b"+1234.", encode_vector([2] * (holds + 3)),  # short / long
               bytes(bad), b"f3.", b"*12/4.", b"Z9.\x00",
               b"." + b"+".join(b"0" for _ in range(holds)) + b".",  # old format
               b"+" + b"4" * 5000 + b"." + vector[:30], None,      # overflow, link loss
               vector, b"*1" + str(holds - 1).encode() + b".",       # route editor
               b"*0" + str(holds // 4).encode() + b".*3", b"7.*9 1.", # split, off, bad
               b"*51.*1" + str(holds).encode() + b".*@.*3/5/7.*x.",  # unknown role, range
               b"*25/3" + str(holds // 3).encode() + b"/0" + str(holds // 4).encode() + b".",  # changes
               b"*25/71.",                                            # change with a bad part
               b"-"]
    return writes


def build(catalog: list[dict]) -> list[dict]:
    traces = []
    for item in catalog:
        family = item["family"]
        if family == "aurora":
            for api in (2, 3):
                encode_climb = encode_climb_v2 if api == 2 else encode_climb_v3
                # Exercise actual board-local palettes and physical positions.
                positions = [int(p) for p in item["points"] if api == 3 or int(p) <= 1023]
                colors = [hex_to_color_byte(r["led_color"]) for r in item["roles"]]
                holds = [(p, colors[i % len(colors)]) for i, p in enumerate(positions[:280])]
                frames = encode_climb(holds)
                bad = bytearray(b"".join(encode_climb(holds[:3]))); bad[2] ^= 0x80
                writes = frames + [bytes(bad)] + encode_climb(holds[:4]) + encode_climb([])
                traces.append(trace(item, writes, api))
        elif family == "shinywall":
            continue  # see build_shiny
        elif family == "moonboard":
            n = 11 * item["rows"] - 1
            writes = [b"ignored", b"l#S0,P1,", f"E{n},F17,L18,M35,R36#".encode(),
                      b"~D#l#S1,P18,E35#", b"l#X1,P999,S-1,P3junk#", b"l##",
                      b"l#S", None, b"l#P2#"]
            traces.append(trace(item, writes))
        else:
            ids = item["addresses"]
            route = "00112233-4455-6677-8899-aabbccddeeff"
            other = "ffeeddcc-bbaa-9988-7766-554433221100"
            user = "10213243-5465-7687-98a9-bacbdcedfe0f"
            kw = dict(route_id=route, user_id=user, color="#12abef", duration=65535)
            writes = encode_chunks(Command.ACTIVATE_WALL, diodes=ids[:110], **kw)
            writes += [encode(Command.REQUEST_USER_ROUTE_LIST),
                       encode(Command.ACTIVATE_WALL, diodes=ids[-3:], **dict(kw, route_id=other)),
                       encode(Command.BOARD_SWIPE, diodes=ids[:3], **kw),
                       encode(Command.TURN_OFF_BY_ROUTE, route_id=route),
                       encode(Command.TURN_ON_ALL, color="#123456"),
                       encode(Command.TURN_OFF_ALL)]
            bad = bytearray(encode(Command.ACTIVATE_WALL, diodes=ids[:2], **kw)); bad[-1] ^= 1
            writes += [bytes(bad), encode(Command.ACTIVATE_WALL, diodes=ids[:4], **kw),
                       encode(Command.TURN_OFF_BY_USER, user_id=user),
                       encode(Command.ACTIVATE_WALL, diodes=ids[:2], **kw)[:9], None,
                       encode(Command.REQUEST_USER_ROUTE_LIST)]
            # eWalls 2.6.5: single-mode play with hold types, the seconds flag,
            # 0x46, 92-diode hold-type chunks, a foreign paint and turn-offs.
            play = dict(kw, color="#00ffff", duration=1860, enable_animation=1,
                        seconds=True)
            writes += [encode(Command.BOARD_SWIPE, diodes=ids[:12], **play),
                       encode(Command.SET_START_HOLDS, color="#00ff00", diodes=ids[:2]),
                       encode(Command.SET_STEP_HOLDS, color="#0000ff", diodes=ids[5:7]),
                       encode(Command.SET_FINISH_HOLDS, color="#ff0000", diodes=ids[11:12]),
                       encode(Command.ACTIVATE_WALL, diodes=[ids[0], ids[30]],
                              **dict(kw, route_id=other, user_id=other, color="#123456")),
                       encode(Command.CHANGE_ROUTE_COLOR, route_id=route,
                              color="#ff00ff", duration=600)]
            writes += encode_chunks(Command.SET_START_HOLDS, color="#00ff00",
                                    diodes=ids[40:140])
            writes += [encode(Command.BOARD_SWIPE, diodes=ids[:12], **dict(play, color="#000000")),
                       encode(Command.TURN_OFF_BY_ROUTE, route_id=other),
                       encode(Command.REQUEST_USER_ROUTE_LIST)]
            for cmd in Command:
                writes.append(encode(cmd, wire=WireVersion.EWALLS_1_44,
                                     route_id="legacy", user_id="user", color="#00ff00", diodes=ids[:3]))
            addresses32 = [int(p) for p in item["points"] if int(p) > 65535]
            writes.append(encode(Command.ACTIVATE_WALL_LED_ID,
                                 wire=WireVersion.EWALLS_1_44, route_id="u32", user_id="user",
                                 color="#ff00ff", diodes=addresses32[:3]))
            writes += [b'{"command":"ACTIVATE_WALL","routeId":"json","diodes":[',
                       str(ids[0]).encode()+b'],"color":"#ff0033"}',
                       b'{"cmd":"TURN_OFF_ALL"}{"cmd":"TURN_ON_ALL","color":"#123456"}']
            traces.append(trace(item, writes))
    return traces


def build_shiny(catalog: list[dict]) -> list[dict]:
    traces = []
    for item in catalog:
        if item["family"] != "shinywall":
            continue
        writes = shiny_writes(item["holdCount"])
        traces.append(trace(item, writes, shiny=dict(
            length="lenient", codes="reject", scheme="official", ack=True)))
        if item["layout"] == "st1":
            traces.append(trace(item, writes, shiny=dict(
                length="strict", codes="accept", scheme="official", ack=False)))
            # CruxCoach 0.2.5's 2/4/6/8 vectors on a legacy-scheme wall.
            for codes in ("reject", "accept"):
                traces.append(trace(item, shiny_writes(item["holdCount"], "legacy"),
                                    shiny=dict(length="lenient", codes=codes,
                                               scheme="legacy", ack=True)))
    return traces


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    destination = ROOT / "mobile/shared/generated"
    catalog = json.loads((destination / "catalog.json").read_text())
    traces = build(catalog) + build_shiny(catalog)
    (ROOT / "mobile/tests/generated-fixtures.json").write_text(json.dumps(traces, separators=(",", ":")) + "\n")
    print(f"Generated {len(traces)} Python reference traces for {len(catalog)} selectable configurations")
