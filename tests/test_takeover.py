"""--connections takeover: the newest central wins, the previous one is dropped.

Evidence for the mode: the official Shiny Wall app 1.1.7 asks "Do you want
to connect to the wall? If another device is already connected, it will be
disconnected." and the dropped phone shows "You've been disconnected from
the wall". The BlueZ side is faked here (no adapter in CI): a bus that
answers GetManagedObjects from a list of connected device paths and records
every Device1.Disconnect it is asked for.
"""

import asyncio
import importlib
import logging
import sys
from types import ModuleType

import pytest
from dbus_fast import MessageType, Variant

import main
from ble import peripheral
from ble.gatt import GattProfile
from ble.multiplex import MultiplexedBLEPeripheral
from protocols.shinywall import ROLE_HAND, ROLE_START, encode_vector, state_vector
from selection import Selection
from tests.test_multi_board import make_board
from tests.test_shinywall_session import ROUTE, make, wire, write

PROFILE = GattProfile(description="test profile", advertised_uuid="1234")
OLD = "/org/bluez/hci0/dev_AA_AA_AA_AA_AA_AA"
NEW = "/org/bluez/hci0/dev_BB_BB_BB_BB_BB_BB"
THIRD = "/org/bluez/hci0/dev_CC_CC_CC_CC_CC_CC"


class _Reply:
    def __init__(self, body=None, error: str | None = None) -> None:
        self.body = body or []
        self.error_name = error
        self.message_type = (MessageType.ERROR if error
                             else MessageType.METHOD_RETURN)


class FakeBlueZ:
    """GetManagedObjects from ``connected``; Device1.Disconnect recorded."""

    def __init__(self, connected=(), disconnect_error: str | None = None,
                 drop_on_disconnect: bool = True) -> None:
        self.connected = list(connected)
        self.disconnects: list[tuple[str, str, str]] = []
        self._error = disconnect_error
        self._drop = drop_on_disconnect

    async def call(self, msg) -> _Reply:
        if msg.member == "GetManagedObjects":
            objs = {"/org/bluez/hci0": {"org.bluez.Adapter1": {}}}
            for path in self.connected:
                address = path.rsplit("dev_", 1)[1].replace("_", ":")
                objs[path] = {"org.bluez.Device1": {
                    "Connected": Variant("b", True),
                    "Address": Variant("s", address)}}
            return _Reply([objs])
        if msg.member == "Disconnect":
            self.disconnects.append((msg.path, msg.interface, msg.destination))
            if self._error:
                return _Reply(["boom"], error=self._error)
            if self._drop and msg.path in self.connected:
                self.connected.remove(msg.path)
            return _Reply()
        raise AssertionError(f"unexpected call {msg.member}")


def make_peripheral(mode: str, dropped: list | None = None,
                    **kwargs) -> peripheral.BLEPeripheral:
    return peripheral.BLEPeripheral(
        ble_name="ShinyWall_STP_0001", profile=PROFILE,
        on_data=lambda data: None, connection_mode=mode,
        on_central_dropped=(dropped.append if dropped is not None else None),
        **kwargs)


async def count_and_enforce(ble, bus) -> list:
    """One recount as _serve does it: count, then enforce, then let drops run."""
    await ble._count_dbus_connections()
    tasks = ble._enforce_takeover()
    return list(await asyncio.gather(*tasks)) if tasks else []


# ---------------------------------------------------------------------------
# Single-board peripheral
# ---------------------------------------------------------------------------

class TestPeripheralTakeover:
    def test_second_phone_drops_the_first(self, caplog) -> None:
        caplog.set_level(logging.INFO, logger="ble.peripheral")
        dropped: list[str] = []
        ble = make_peripheral("takeover", dropped)
        bus = FakeBlueZ([OLD])
        ble._bus = bus

        async def scenario():
            assert await count_and_enforce(ble, bus) == []
            bus.connected.append(NEW)
            return await count_and_enforce(ble, bus)

        assert asyncio.run(scenario()) == [True]
        assert bus.disconnects == [(OLD, "org.bluez.Device1", "org.bluez")]
        assert dropped == [OLD]
        assert ("TAKEOVER: BB:BB:BB:BB:BB:BB connected, dropping "
                "AA:AA:AA:AA:AA:AA") in caplog.text
        assert all(r.levelno == logging.INFO for r in caplog.records
                   if "TAKEOVER" in r.getMessage())

    def test_the_newest_keeps_the_wall_and_can_be_taken_over_in_turn(self) -> None:
        ble = make_peripheral("takeover")
        bus = FakeBlueZ([OLD])
        ble._bus = bus

        async def scenario():
            await count_and_enforce(ble, bus)
            bus.connected.append(NEW)
            await count_and_enforce(ble, bus)
            assert bus.connected == [NEW]
            # BlueZ signals Connected=False for the dropped phone; that
            # recount is what lets the order forget it.
            await count_and_enforce(ble, bus)
            bus.connected.append(OLD)  # the first phone takes it back
            await count_and_enforce(ble, bus)

        asyncio.run(scenario())
        assert [path for path, _, _ in bus.disconnects] == [OLD, NEW]
        assert bus.connected == [OLD]

    def test_a_drop_is_asked_once_while_bluez_still_lists_the_device(self) -> None:
        ble = make_peripheral("takeover")
        bus = FakeBlueZ([OLD], drop_on_disconnect=False)
        ble._bus = bus

        async def scenario():
            await count_and_enforce(ble, bus)
            bus.connected.append(NEW)
            await count_and_enforce(ble, bus)
            await count_and_enforce(ble, bus)  # 2 s poll, OLD not gone yet
            bus.connected.remove(OLD)
            await count_and_enforce(ble, bus)

        asyncio.run(scenario())
        assert [path for path, _, _ in bus.disconnects] == [OLD]
        assert ble._dropping == set()

    @pytest.mark.parametrize("mode", ["single", "multi"])
    def test_single_and_multi_never_disconnect_anyone(self, mode) -> None:
        ble = make_peripheral(mode)
        bus = FakeBlueZ([OLD])
        ble._bus = bus

        async def scenario():
            await count_and_enforce(ble, bus)
            bus.connected += [NEW, THIRD]
            await count_and_enforce(ble, bus)

        asyncio.run(scenario())
        assert bus.disconnects == []

    def test_a_failed_disconnect_is_a_warning_and_no_callback(self, caplog) -> None:
        caplog.set_level(logging.INFO, logger="ble.peripheral")
        dropped: list[str] = []
        ble = make_peripheral("takeover", dropped)
        bus = FakeBlueZ([OLD, NEW], disconnect_error="org.bluez.Error.Failed")
        ble._bus = bus
        ble._centrals.update([OLD])

        assert asyncio.run(count_and_enforce(ble, bus)) == [False]
        assert dropped == []
        assert any(r.levelno == logging.WARNING and "could not drop" in
                   r.getMessage() for r in caplog.records)

    def test_a_central_that_already_left_counts_as_dropped(self) -> None:
        dropped: list[str] = []
        ble = make_peripheral("takeover", dropped)
        bus = FakeBlueZ([OLD, NEW], disconnect_error="org.bluez.Error.NotConnected")
        ble._bus = bus
        ble._centrals.update([OLD])

        assert asyncio.run(count_and_enforce(ble, bus)) == [True]
        assert dropped == [OLD]

    def test_a_hung_disconnect_times_out(self) -> None:
        class Hung(FakeBlueZ):
            async def call(self, msg):
                if msg.member == "Disconnect":
                    await asyncio.sleep(10)
                return await super().call(msg)

        bus = Hung([OLD])
        assert asyncio.run(peripheral.disconnect_device(
            bus, "hci0", OLD, timeout_s=0.01)) is False

    def test_switching_to_takeover_drops_all_but_the_newest_at_once(
            self, monkeypatch) -> None:
        async def _no_sleep(_seconds: float) -> None:
            return None

        monkeypatch.setattr(peripheral.asyncio, "sleep", _no_sleep)
        restarted: list[str] = []
        monkeypatch.setattr(peripheral, "set_extended_adv_data",
                            lambda uuid, name, adapter: restarted.append(adapter)
                            or True)

        ble = make_peripheral("multi")
        bus = FakeBlueZ([OLD])
        ble._bus = bus

        class Props:
            async def call_set(self, *args) -> None:
                pass

        async def scenario():
            await ble._count_dbus_connections()
            bus.connected += [NEW, THIRD]
            await ble._count_dbus_connections()
            ble._link_count = 3
            ble.set_connection_mode("takeover")  # no BLE loop yet: sets only
            await ble._apply_advertising_mode(Props(), "1234", "Board")
            await asyncio.gather(*[t for t in asyncio.all_tasks()
                                   if t is not asyncio.current_task()])

        asyncio.run(scenario())
        assert [path for path, _, _ in bus.disconnects] == [OLD, NEW]
        assert bus.connected == [THIRD]
        assert restarted == ["hci0"], "takeover keeps advertising"

    def test_the_boolean_api_still_means_single_or_multi(self) -> None:
        ble = make_peripheral("takeover")
        ble.set_multi_connect(True)
        assert ble.connection_mode == "multi" and ble.multi_connect
        ble.set_multi_connect(False)
        assert ble.connection_mode == "single" and not ble.multi_connect
        legacy = peripheral.BLEPeripheral(
            ble_name="x", profile=PROFILE, on_data=lambda d: None,
            multi_connect=True)
        assert legacy.connection_mode == "multi"
        assert peripheral.BLEPeripheral(
            ble_name="x", profile=PROFILE,
            on_data=lambda d: None).connection_mode == "single"

    def test_an_unknown_mode_fails_at_construction(self) -> None:
        with pytest.raises(ValueError):
            make_peripheral("auto")
        with pytest.raises(ValueError):
            make_peripheral("takeover").set_connection_mode("bogus")


# ---------------------------------------------------------------------------
# Two virtual boards on one adapter
# ---------------------------------------------------------------------------

def make_mux(mode: str, dropped: list | None = None) -> MultiplexedBLEPeripheral:
    boards = [make_board("first", "ShinyWall_STP_0001"),
              make_board("second", "ShinyWall_STP_0002")]
    if dropped is not None:
        boards[0].on_central_dropped = dropped.append
    return MultiplexedBLEPeripheral(boards, connection_mode=mode)


class TestMultiplexTakeover:
    def test_takeover_is_per_board(self) -> None:
        dropped: list[str] = []
        mux = make_mux("takeover", dropped)
        bus = FakeBlueZ([OLD, NEW])
        mux._bus = bus
        mux._assign_device(OLD, 0)
        mux._assign_device(NEW, 1)

        async def scenario():
            assert mux._enforce_takeover() == [], "one phone per board"
            bus.connected.append(THIRD)
            mux._assign_device(THIRD, 0)  # a second phone on board 1
            await asyncio.gather(*mux._enforce_takeover())
            await mux._reconcile_connections()

        asyncio.run(scenario())
        assert [path for path, _, _ in bus.disconnects] == [OLD]
        assert dropped == [OLD]
        assert mux._connected == [{THIRD}, {NEW}]

    def test_takeover_boards_keep_advertising_while_connected(self) -> None:
        mux = make_mux("takeover")
        mux._assign_device(OLD, 0)
        assert mux._desired_enabled(0) and mux._desired_enabled(1)

    def test_single_board_still_goes_quiet(self) -> None:
        mux = make_mux("single")
        mux._assign_device(OLD, 0)
        assert not mux._desired_enabled(0) and mux._desired_enabled(1)

    def test_multi_keeps_both_phones(self) -> None:
        mux = make_mux("multi")
        bus = FakeBlueZ([OLD, NEW])
        mux._bus = bus
        mux._assign_device(OLD, 0)
        mux._assign_device(NEW, 0)
        assert mux._enforce_takeover() == []

    def test_runtime_switch(self) -> None:
        mux = make_mux("single")
        mux.set_connection_mode("takeover")
        assert mux.connection_mode == "takeover" and mux._sync_needed
        mux.set_multi_connect(False)
        assert mux.connection_mode == "single"


# ---------------------------------------------------------------------------
# Shiny Wall session: the wall stays lit, the dropped phone's bytes go
# ---------------------------------------------------------------------------

class TestShinySessionOnTakeover:
    @pytest.mark.parametrize("on_disconnect", ["keep", "clear"])
    def test_holds_stay_lit_until_the_new_phone_sends_its_route(
            self, on_disconnect, caplog) -> None:
        caplog.set_level(logging.INFO)
        session = make(on_disconnect=on_disconnect)
        char = wire(session)
        write(char, encode_vector(state_vector(ROUTE, 311)), peer=OLD)
        session.central_dropped(OLD)
        # The wall was never without a central: --shiny-on-disconnect, which
        # acts when the last central leaves, does not fire.
        assert session.state.get_holds() == ROUTE
        assert "Takeover: dropped AA:AA:AA:AA:AA:AA, 4 hold(s) stay lit" in caplog.text
        new_route = {5: ROLE_START, 6: ROLE_HAND}
        write(char, b"-", peer=NEW)
        write(char, encode_vector(state_vector(new_route, 311)), peer=NEW)
        assert session.state.get_holds() == new_route

    def test_the_dropped_phones_partial_message_is_discarded(self, caplog) -> None:
        caplog.set_level(logging.INFO)
        session = make()
        char = wire(session)
        message = encode_vector(state_vector(ROUTE, 311))
        write(char, message[:200], peer=OLD)
        session.central_dropped(OLD)
        assert "ABORT" in caplog.text
        # If the old phone takes the wall back, it starts on a clean parser.
        write(char, message, peer=OLD)
        assert session.state.get_holds() == ROUTE

    def test_other_sessions_ignore_the_hook(self) -> None:
        from boards import board_for
        from protocols.session import create_session

        board = board_for("kilter")
        session = create_session(board, board.variant_for(None), None, 3,
                                 "0001")
        session.central_dropped(OLD)  # base no-op, must not raise


# ---------------------------------------------------------------------------
# GUI: the Connections dropdown (Tk-free, no display in CI)
# ---------------------------------------------------------------------------

@pytest.fixture
def switching(monkeypatch):
    """render.switching imported against a stub tkinter; combos recorded."""
    combos = []

    class Widget:
        def __init__(self, *args, **kwargs) -> None:
            self.kwargs = kwargs

        def pack(self, **kwargs):
            return self

    class StringVar:
        def __init__(self, value: str = "") -> None:
            self._value = value

        def get(self) -> str:
            return self._value

        def set(self, value: str) -> None:
            self._value = value

    class Combobox(Widget):
        def __init__(self, parent, **kwargs) -> None:
            super().__init__(**kwargs)
            self.handlers = {}
            combos.append(self)

        def bind(self, event, handler) -> None:
            self.handlers[event] = handler

    tkinter = ModuleType("tkinter")
    tkinter.Frame = tkinter.Label = Widget
    tkinter.StringVar = StringVar
    tkinter.Misc = object
    tkinter.X, tkinter.LEFT = "x", "left"
    ttk = ModuleType("tkinter.ttk")
    ttk.Combobox = Combobox
    tkinter.ttk = ttk
    monkeypatch.setitem(sys.modules, "tkinter", tkinter)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", ttk)
    saved = sys.modules.pop("render.switching", None)
    try:
        yield importlib.import_module("render.switching"), combos
    finally:
        sys.modules.pop("render.switching", None)
        if saved is not None:
            sys.modules["render.switching"] = saved


class TestGuiSwitch:
    @staticmethod
    def connections_combo(combos):
        (combo,) = [c for c in combos if "takeover" in c.kwargs["values"]]
        return combo

    def test_takeover_is_offered_and_preselected(self, switching) -> None:
        module, combos = switching
        module.BoardBar(None, Selection("shinywall", "st1", None),
                        lambda _sel: None, "takeover", lambda _mode: None)
        combo = self.connections_combo(combos)
        assert combo.kwargs["values"] == ["single", "multi", "takeover"]
        assert combo.kwargs["textvariable"].get() == "takeover"

    def test_a_pick_hands_the_mode_string_to_the_controller(self, switching) -> None:
        module, combos = switching
        picked: list[str] = []
        module.BoardBar(None, Selection("kilter", "original", None),
                        lambda _sel: None, "single", picked.append)
        combo = self.connections_combo(combos)
        for mode in ("takeover", "multi", "single"):
            combo.kwargs["textvariable"].set(mode)
            combo.handlers["<<ComboboxSelected>>"]()
        assert picked == ["takeover", "multi", "single"]

    def test_auto_never_reaches_the_bar(self, switching) -> None:
        # main resolves auto before building panels; the bar only knows
        # effective modes.
        module, _combos = switching
        with pytest.raises(ValueError):
            module.BoardBar(None, Selection("kilter", "original", None),
                            lambda _sel: None, "auto", lambda _mode: None)


# ---------------------------------------------------------------------------
# CLI: --connections parsing and the auto default
# ---------------------------------------------------------------------------

class TestCli:
    def test_auto_is_the_default(self) -> None:
        assert main._parse_args([]).connections == "auto"

    @pytest.mark.parametrize("value", ["auto", "single", "multi", "takeover"])
    def test_every_mode_parses(self, value) -> None:
        assert main._parse_args(["--connections", value]).connections == value

    def test_an_unknown_mode_is_a_usage_error(self, capsys) -> None:
        with pytest.raises(SystemExit) as exc:
            main._parse_args(["--connections", "exclusive"])
        assert exc.value.code == 2
        assert "takeover" in capsys.readouterr().err

    def test_help_explains_takeover_and_auto(self, capsys) -> None:
        with pytest.raises(SystemExit):
            main._parse_args(["--help"])
        out = " ".join(capsys.readouterr().out.split())
        assert "'takeover' keeps advertising" in out
        assert "'auto' is takeover for" in out and "shinywall" in out

    @pytest.mark.parametrize("argv, expected", [
        (["--board", "shinywall"], "takeover"),
        (["--board", "kilter"], "single"),
        ([], "single"),
        (["--board", "moonboard"], "single"),
        (["--board", "shinywall", "--connections", "single"], "single"),
        (["--board", "shinywall", "--connections", "multi"], "multi"),
        (["--board", "kilter", "--connections", "takeover"], "takeover"),
    ])
    def test_effective_mode_per_board(self, argv, expected) -> None:
        args = main._parse_args(argv)
        mode, _reason = main.resolve_connection_mode(args.connections, args.board)
        assert mode == expected

    def test_startup_logs_the_effective_mode_and_why(self, monkeypatch,
                                                     caplog) -> None:
        # Stop right after the log line: the BlueZ preflight is the next step.
        class Stop(Exception):
            pass

        def no_bluez(_adapter):
            raise Stop

        monkeypatch.setattr("sys.argv", ["main.py", "--board", "shinywall",
                                         "--headless"])
        monkeypatch.setattr(peripheral, "preflight_check", no_bluez)
        caplog.set_level(logging.INFO, logger="main")
        with pytest.raises(Stop):
            main.main()
        assert ("Connection mode: takeover (auto: shinywall default, per "
                "official app 1.1.7)") in caplog.text
