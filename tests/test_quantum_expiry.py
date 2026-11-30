"""Quantum route expiry, the fff5 auto-off value and --quantum-time-scale.

Every test runs on an injected clock and timer factory: nothing sleeps.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

import pytest

import config
from ble.gatt import GattUpdate, build_application
from boards import board_for
from protocols.quantum import (ROUTE_LIGHT_BOARD_DEFAULT, Command, encode,
                               encode_chunks, uuid_to_bytes)
from protocols.quantum_timing import QuantumOptions, light_seconds
from protocols.session import QuantumSession, create_session

ROUTE_A = "d44b3cc3-ab86-4ed5-8509-640b252a17c2"
USER_A = "6f9394da-8bd2-4000-8000-000000000000"
ROUTE_B = "00112233-4455-6677-8899-aabbccddeeff"
USER_B = "10213243-5465-7687-98a9-bacbdcedfe0f"
ROUTE_C = "a0a1a2a3-a4a5-a6a7-a8a9-aaabacadaeaf"
CYAN, RED = (0x00, 0xFF, 0xFF), (0xFF, 0x00, 0x00)
DIODES_A, DIODES_B, DIODES_C = (1003, 1004, 1005), (2001, 2002), (3001,)
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTimers:
    """timer_factory stand-in: records wake-ups instead of starting threads."""

    def __init__(self) -> None:
        self.started: list[FakeTimers.Timer] = []

    class Timer:
        def __init__(self, delay, callback) -> None:
            self.delay, self.callback = delay, callback
            self.cancelled = self.fired = False

        def cancel(self) -> None:
            self.cancelled = True

        def fire(self) -> None:
            self.fired = True
            self.callback()

    def __call__(self, delay, callback):
        timer = self.Timer(delay, callback)
        self.started.append(timer)
        return timer

    @property
    def pending(self) -> list[Timer]:
        return [t for t in self.started if not (t.cancelled or t.fired)]


class FakeLoop:
    """An event loop that runs call_soon_threadsafe callbacks at once."""

    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, callback, *args) -> None:
        callback(*args)


def make_session(layout: str = "xl", clock: FakeClock | None = None,
                 timers: FakeTimers | None = None, **options) -> QuantumSession:
    board = board_for("quantum")
    return QuantumSession(
        board, board.variant_for(layout),
        QuantumOptions(**options) if options else None,
        clock=clock or FakeClock(), timer_factory=timers)


def play(session, route=ROUTE_A, user=USER_A, diodes=DIODES_A, duration=31,
         seconds=False, command=Command.BOARD_SWIPE, color="#00ffff"):
    return session.feed(encode(command, route_id=route, user_id=user,
                               color=color, duration=duration,
                               seconds=seconds, diodes=diodes))


def roster(*players: tuple[str, str, int, tuple[int, int, int]]) -> bytes:
    return bytes((1, 0x47, len(players), 0)) + b"".join(
        uuid_to_bytes(r) + uuid_to_bytes(u) + d.to_bytes(2, "big") + bytes(c)
        for r, u, d, c in players)


def user_off(user: str) -> bytes:
    return b"\x01\x43" + uuid_to_bytes(user) + b"\0\0\0"


def lit(session) -> set[int]:
    return set(session.state.get_holds())


# -- light time on the wire ------------------------------------------------

@pytest.mark.parametrize(("duration", "seconds", "expected"), [
    (31, False, 1860), (1, False, 60), (90, True, 90), (1, True, 1),
    (0xFFFE, True, 0xFFFE), (ROUTE_LIGHT_BOARD_DEFAULT, False, None),
    (ROUTE_LIGHT_BOARD_DEFAULT, True, None), (0, False, None),
])
def test_light_seconds_minutes_seconds_and_until_removed(
        duration, seconds, expected) -> None:
    assert light_seconds(duration, seconds) == expected


def test_minutes_route_expires_after_duration_times_60() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, duration=31)  # CruxCoach's default play: 31 min, no flag
    clock.advance(1859.9)
    assert session.expire_due() == []
    assert lit(session) == set(DIODES_A)
    clock.advance(0.1)
    assert session.expire_due() == [GattUpdate(user_off(USER_A), roster())]
    assert lit(session) == set()
    assert session.expire_due() == []  # once only


def test_seconds_flag_route_expires_after_duration_seconds() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, duration=90, seconds=True)  # 2.6.5: 1.5 min, flag 0x80
    clock.advance(89)
    assert session.expire_due() == []
    clock.advance(1)
    assert len(session.expire_due()) == 1
    assert lit(session) == set()


@pytest.mark.parametrize("seconds", [False, True])
def test_until_removed_never_expires(seconds) -> None:
    clock = FakeClock()
    session = make_session(clock=clock, time_scale=1000)
    play(session, duration=ROUTE_LIGHT_BOARD_DEFAULT, seconds=seconds)
    assert session.expiry.next_deadline() is None
    clock.advance(10 ** 9)
    assert session.expire_due() == []
    assert lit(session) == set(DIODES_A)


def test_time_scale_shortens_expiry_and_logs_effective_time(caplog) -> None:
    clock = FakeClock()
    session = make_session(clock=clock, time_scale=30)
    with caplog.at_level(logging.INFO):
        play(session, duration=31)
    assert ("Quantum route d44b3cc3 expires in 62s (31 min = 1860s, time "
            "scale 30) (user 6f9394da)") in caplog.messages
    assert session.expiry.next_deadline() == pytest.approx(clock.now + 62)
    clock.advance(61.9)
    assert session.expire_due() == []
    clock.advance(0.1)
    with caplog.at_level(logging.INFO):
        assert len(session.expire_due()) == 1
    assert ("Quantum route d44b3cc3 expired after 62s (user 6f9394da), "
            "1860s at time scale 30") in caplog.messages


def test_expiry_logs_route_and_user(caplog) -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, duration=1)
    clock.advance(60)
    with caplog.at_level(logging.INFO):
        session.expire_due()
    assert ("Quantum route d44b3cc3 expired after 60s (user 6f9394da)"
            in caplog.messages)


# -- what goes out, what stays ---------------------------------------------

def test_expiry_keeps_other_routes_lit_and_refreshes_fff4_and_fff1() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, ROUTE_A, USER_A, DIODES_A, duration=2)
    play(session, ROUTE_B, USER_B, DIODES_B, duration=60, seconds=True,
         color="#ff0000")
    clock.advance(60)
    (update,) = session.expire_due()
    # fff1: what removing the user's route sends today (0x43 user-off).
    assert update.notification == user_off(USER_B)
    assert update.notification == session.feed(encode(
        Command.TURN_OFF_BY_USER, user_id=USER_B))[0].notification
    # fff4: the 0x47 snapshot without the expired route.
    assert update.read_value == roster((ROUTE_A, USER_A, 2, CYAN))
    assert lit(session) == set(DIODES_A)
    assert {l.route_id for l in session.state.get_holds().values()} == {ROUTE_A}
    # A later 0x47 request reads the same roster.
    assert session.feed(encode(Command.REQUEST_USER_ROUTE_LIST)) == [
        GattUpdate(update.read_value, update.read_value)]


def test_expiry_of_one_of_a_users_routes_sends_no_user_off() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    # 0x41 lets one user hold two routes; a user-off would report both gone.
    play(session, ROUTE_A, USER_A, DIODES_A, duration=1,
         command=Command.ACTIVATE_WALL)
    play(session, ROUTE_C, USER_A, DIODES_C, duration=5,
         command=Command.ACTIVATE_WALL)
    clock.advance(60)
    assert session.expire_due() == [
        GattUpdate(None, roster((ROUTE_C, USER_A, 5, CYAN)))]
    assert lit(session) == set(DIODES_C)
    clock.advance(240)
    assert session.expire_due() == [GattUpdate(user_off(USER_A), roster())]


def test_expiry_clears_the_hold_types_the_route_owns() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, ROUTE_B, USER_B, DIODES_B, duration=1, color="#ff0000")
    # 2.6.5's play: 0x44 in the player colour, then 0x65 start, 0x67 finish.
    play(session, ROUTE_A, USER_A, DIODES_A, duration=2)
    session.feed(encode(Command.SET_START_HOLDS, color="#00ff00",
                        diodes=[1003]))
    session.feed(encode(Command.SET_FINISH_HOLDS, color="#ff0000",
                        diodes=[1005]))
    roles = {a: l.role for a, l in session.state.get_holds().items()}
    assert (roles[1003], roles[1004], roles[1005]) == ("start", "route", "finish")

    clock.advance(60)  # B (another player) goes out: A's hold types stay.
    session.expire_due()
    roles = {a: l.role for a, l in session.state.get_holds().items()}
    assert roles == {1003: "start", 1004: "route", 1005: "finish"}

    clock.advance(60)  # A goes out: its hold types go with it, as on 0x42.
    session.expire_due()
    assert session.state.get_holds() == {}


def test_removed_or_replaced_route_does_not_expire_later(caplog) -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, ROUTE_A, USER_A, duration=1)
    play(session, ROUTE_B, USER_B, DIODES_B, duration=1)
    session.feed(encode(Command.TURN_OFF_BY_ROUTE, route_id=ROUTE_A))
    play(session, ROUTE_C, USER_B, DIODES_C, duration=10)  # replaces B (0x44)
    clock.advance(60)
    with caplog.at_level(logging.INFO):
        assert session.expire_due() == []
    assert not [m for m in caplog.messages if "expired" in m]
    assert lit(session) == set(DIODES_C)


def test_fresh_paint_restarts_time_but_continuation_chunk_keeps_it() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    first, second = encode_chunks(
        Command.BOARD_SWIPE, route_id=ROUTE_A, user_id=USER_A,
        color="#00ffff", duration=1, diodes=range(4000, 4100))
    session.feed(first)
    clock.advance(10)
    session.feed(second)  # chunk 2 of 2 (92 + 8 diodes)
    assert session.expiry.next_deadline() == pytest.approx(clock.now + 50)
    clock.advance(20)
    play(session, duration=1)  # a fresh paint restarts the minute
    clock.advance(59)
    assert session.expire_due() == []
    clock.advance(1)
    assert len(session.expire_due()) == 1


def test_change_route_params_restarts_with_its_new_duration() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, duration=1)
    clock.advance(30)
    # 0x46's duration counts seconds on the 2.x wire (routeLightWireSeconds).
    session.feed(encode(Command.CHANGE_ROUTE_PARAMS, route_id=ROUTE_A,
                        color="#ff0000", duration=120))
    clock.advance(119)
    assert session.expire_due() == []
    clock.advance(1)
    (update,) = session.expire_due()
    assert update.read_value == roster()


def test_route_list_request_does_not_touch_the_time() -> None:
    clock = FakeClock()
    session = make_session(clock=clock)
    play(session, duration=1)
    clock.advance(59)
    session.feed(encode(Command.REQUEST_USER_ROUTE_LIST))
    clock.advance(1)
    assert len(session.expire_due()) == 1


# -- fff5: auto-off where CruxCoach reads it --------------------------------

def parse_like_cruxcoach(identity: bytes) -> dict | None:
    """CruxCoach's parseQuantumControllerMetadata (BoardBleConnection.kt)."""
    if len(identity) != 41:
        return None
    models = {0: "XL", 1: "M", 2: "S", 3: "BELAY", 4: "L"}
    if identity[34] not in models:
        return None

    def u16(offset: int) -> int:
        return (identity[offset] << 8) | identity[offset + 1]
    return {"model": models[identity[34]], "columns": u16(35),
            "rows": u16(37), "autoOffSeconds": u16(39)}


def play_minutes(auto_off_seconds: int) -> int:
    """CruxCoach's QuantumBoardPacketEncoder.playMinutes."""
    return (auto_off_seconds + 59) // 60 if auto_off_seconds > 0 else 31


def identity_of(session) -> bytes:
    (char,) = [c for c in session.gatt_profile.services[0].characteristics
               if c.uuid == config.QUANTUM_CONFIG_UUID]
    return char.initial_value


@pytest.mark.parametrize(("auto_off", "minutes"), [
    (None, 31), (0, 31), (60, 1), (61, 2), (1860, 31), (0xFFFF, 1093)])
def test_fff5_auto_off_sits_where_cruxcoach_reads_it(auto_off, minutes) -> None:
    options = {} if auto_off is None else {"auto_off_seconds": auto_off}
    session = make_session("l", **options)
    identity = identity_of(session)
    assert identity[39:41] == (auto_off or 0).to_bytes(2, "big")
    parsed = parse_like_cruxcoach(identity)
    assert parsed == {"model": "L", "columns": session.variant.columns,
                      "rows": session.variant.rows,
                      "autoOffSeconds": auto_off or 0}
    assert play_minutes(parsed["autoOffSeconds"]) == minutes
    # The rest of the record is the one without the option.
    plain = identity_of(make_session("l"))
    assert identity[:39] == plain[:39]


def test_cruxcoach_route_with_auto_off_60_goes_out_after_a_minute() -> None:
    clock = FakeClock()
    session = make_session(clock=clock, auto_off_seconds=60)
    minutes = play_minutes(parse_like_cruxcoach(identity_of(session))
                           ["autoOffSeconds"])
    # CruxCoach's play(): one 0x44, duration = minutes, animation byte 0.
    play(session, duration=minutes)
    clock.advance(59)
    assert session.expire_due() == []
    clock.advance(1)
    assert session.expire_due() == [GattUpdate(user_off(USER_A), roster())]


@pytest.mark.parametrize("options", [
    {"auto_off_seconds": -1}, {"auto_off_seconds": 0x10000},
    {"auto_off_seconds": True}, {"auto_off_seconds": 1.5},
    {"time_scale": 0}, {"time_scale": -2}, {"time_scale": float("inf")},
    {"time_scale": float("nan")},
])
def test_invalid_options_are_rejected(options) -> None:
    with pytest.raises(ValueError, match="--quantum-"):
        make_session(**options)


def test_quantum_options_only_apply_to_the_quantum_board() -> None:
    board = board_for("kilter")
    with pytest.raises(ValueError, match="--quantum-"):
        create_session(board, board.variant_for(None), None, None, None,
                       quantum=QuantumOptions(auto_off_seconds=60))


# -- waking the BLE loop ----------------------------------------------------

def test_timer_wakes_the_ble_loop_at_the_next_deadline() -> None:
    clock, timers, published = FakeClock(), FakeTimers(), []
    session = make_session(clock=clock, timers=timers, time_scale=30)

    def run_on_loop(task) -> bool:
        published.extend(task())
        return True

    session.attach_runner(run_on_loop)
    assert timers.started == []  # nothing timed yet
    play(session, ROUTE_A, USER_A, duration=31)  # 62 s
    play(session, ROUTE_B, USER_B, DIODES_B, duration=1)  # 2 s
    (wake,) = timers.pending
    assert wake.delay == pytest.approx(2)
    clock.advance(2)
    wake.fire()
    assert published == [GattUpdate(user_off(USER_B),
                                    roster((ROUTE_A, USER_A, 31, CYAN)))]
    (wake,) = timers.pending  # rescheduled for A
    assert wake.delay == pytest.approx(60)
    session.feed(encode(Command.TURN_OFF_ALL))
    assert timers.pending == []  # nothing left to wait for


def test_without_a_runner_nothing_is_scheduled() -> None:
    timers = FakeTimers()
    session = make_session(timers=timers)
    play(session, duration=1)
    assert timers.started == []


def test_a_stopped_peripheral_or_detach_ends_the_chain() -> None:
    clock, timers, calls = FakeClock(), FakeTimers(), []
    session = make_session(clock=clock, timers=timers)
    session.attach_runner(lambda task: calls.append(task) or False)
    play(session, duration=1)
    clock.advance(60)
    timers.pending[0].fire()
    assert len(calls) == 1 and timers.pending == []  # dropped, not retried
    assert lit(session) == set(DIODES_A)  # never ran on the stopped loop

    session.attach_runner(lambda task: True)
    (wake,) = timers.pending  # re-attached: due at once
    assert wake.delay == 0
    session.attach_runner(None)
    assert wake.cancelled and timers.pending == []
    wake.callback()  # a timer that fired anyway does nothing
    assert len(calls) == 1


def test_peripheral_publishes_the_expiry_on_fff1_and_fff4() -> None:
    from ble.peripheral import BLEPeripheral

    clock, timers = FakeClock(), FakeTimers()
    session = make_session(clock=clock, timers=timers)
    peripheral = BLEPeripheral(session.ble_name, session.gatt_profile,
                               session.feed)
    assert peripheral.run_on_loop(lambda: []) is False  # not serving
    app = build_application(session.gatt_profile, peripheral._handle_gatt_write)
    peripheral._app, peripheral._loop, peripheral._running = app, FakeLoop(), True
    chars = {c._uuid: c for s in app.services for c in s.characteristics}
    session.attach_runner(peripheral.run_on_loop)

    peripheral._handle_gatt_write(encode(
        Command.BOARD_SWIPE, route_id=ROUTE_A, user_id=USER_A,
        color="#00ffff", duration=1, diodes=DIODES_A))
    assert bytes(chars[config.QUANTUM_STATE_UUID].Value) == roster(
        (ROUTE_A, USER_A, 1, CYAN))
    clock.advance(60)
    timers.pending[0].fire()
    assert bytes(chars[config.QUANTUM_NOTIFY_UUID].Value) == user_off(USER_A)
    assert bytes(chars[config.QUANTUM_STATE_UUID].Value) == roster()
    assert lit(session) == set()


def test_multiplexer_publishes_the_expiry_on_its_own_slot() -> None:
    from ble.multiplex import MultiplexedBLEPeripheral, VirtualBoard
    from main import _attach_runners

    clock, timers = FakeClock(), FakeTimers()
    sessions = [make_session(layout, clock, timers) for layout in ("xl", "s")]
    mux = MultiplexedBLEPeripheral([
        VirtualBoard(s.variant.key, s.ble_name, s.gatt_profile, s.feed)
        for s in sessions])
    mux._app = build_application(mux._profile, mux._handle_gatt_write)
    mux._loop, mux._running = FakeLoop(), True
    _attach_runners(sessions, mux)
    state_uuid = config.QUANTUM_STATE_UUID.lower()

    play(sessions[1], ROUTE_B, USER_B, DIODES_B, duration=1)
    mux._slot_read_values[1][state_uuid] = roster((ROUTE_B, USER_B, 1, CYAN))
    clock.advance(60)
    timers.pending[0].fire()
    assert mux._slot_read_values[1][state_uuid] == roster()
    assert mux._slot_read_values[0][state_uuid] == bytes((1, 0x47, 0, 0))


# -- CLI ---------------------------------------------------------------------

def run_main(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, "main.py"), *args],
        capture_output=True, text=True, timeout=60, cwd=REPO_ROOT)


def test_cli_parses_quantum_options(monkeypatch) -> None:
    import main

    monkeypatch.setattr(sys, "argv", [
        "main.py", "--board", "quantum", "--quantum-auto-off", "60",
        "--quantum-time-scale", "30"])
    options, flags = main._quantum_options(main._parse_args())
    assert options == QuantumOptions(auto_off_seconds=60, time_scale=30)
    assert flags == ["--quantum-auto-off", "--quantum-time-scale"]
    monkeypatch.setattr(sys, "argv", ["main.py", "--board", "quantum"])
    assert main._quantum_options(main._parse_args()) == (None, [])


@pytest.mark.parametrize(("args", "message"), [
    (("--board", "kilter", "--quantum-auto-off", "60"),
     "only applies to the Quantum Board"),
    (("--board", "quantum", "--quantum-time-scale", "0"),
     "--quantum-time-scale must be a positive number"),
    (("--board", "quantum", "--quantum-auto-off", "70000"),
     "--quantum-auto-off must be 0-65535 seconds"),
])
def test_cli_rejects_misused_quantum_options(args, message) -> None:
    result = run_main(*args, "--headless")
    assert result.returncode == 2
    assert message in result.stderr
