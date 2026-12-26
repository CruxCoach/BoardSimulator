"""Controllers without Extended Advertising (Raspberry Pi) — and proof that
every other controller still gets exactly the commands it got before."""

import asyncio
import subprocess

import pytest

from ble import advertising, legacy_advertising, multiplex, peripheral
from ble.gatt import GattProfile

UUID = "4488b571-7806-4df6-bcff-a2897e4953ff"
NAME = "Kilter Board#0001@3"
# LE Read Local Supported Features as hcitool prints it. The first feature
# byte differs per chip; bit 4 of the second one is Extended Advertising.
WITH_EXT = "  01 03 20 00 FF 59 01 08 00 00 00 00 "
WITHOUT_EXT = "  01 03 20 00 3F 00 00 08 00 00 00 00 "


def _answer(payload: str) -> str:
    return ("< HCI Command: ogf 0x08, ocf 0x0003, plen 0\n"
            f"> HCI Event: 0x0e plen 12\n{payload}\n")


class FakeController:
    """hcitool stand-in: records every command, answers the feature query."""

    def __init__(self, features: str = WITH_EXT, status: str = "00") -> None:
        self.commands: list[list[str]] = []
        self._features = features
        self._status = status

    def __call__(self, cmd, **kwargs) -> subprocess.CompletedProcess:
        assert cmd[:4] == ["hcitool", "-i", "hci1", "cmd"]
        self.commands.append(cmd[5:])
        ocf = int(cmd[5], 16)
        out = _answer(self._features) if ocf == 0x03 else (
            f"> HCI Event: 0x0e plen 4\n  01 {ocf:02X} 20 {self._status} \n")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    @property
    def opcodes(self) -> list[str]:
        return [command[0] for command in self.commands]


@pytest.fixture
def controller(monkeypatch):
    def install(*args, **kwargs) -> FakeController:
        fake = FakeController(*args, **kwargs)
        monkeypatch.setattr(subprocess, "run", fake)
        return fake
    return install


class TestDetection:
    def test_reads_the_feature_bit(self, controller) -> None:
        controller(WITH_EXT)
        assert legacy_advertising.supports_extended_advertising("hci1") is True
        assert not legacy_advertising.needs_legacy_advertising("hci1")
        controller(WITHOUT_EXT)
        assert legacy_advertising.supports_extended_advertising("hci1") is False
        assert legacy_advertising.needs_legacy_advertising("hci1")

    @pytest.mark.parametrize("result", [
        subprocess.CompletedProcess([], 1, "", "Network is down"),
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 0, _answer("  01 03 20 0C"), ""),
        FileNotFoundError("hcitool"),
        PermissionError("hcitool"),
        subprocess.TimeoutExpired("hcitool", 5),
    ])
    def test_no_answer_keeps_the_extended_path(self, monkeypatch, result) -> None:
        def run(*args, **kwargs):
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(subprocess, "run", run)

        assert legacy_advertising.supports_extended_advertising("hci1") is None
        assert not legacy_advertising.needs_legacy_advertising("hci1")


class TestLegacyCommands:
    def test_same_packets_as_the_extended_path(self, controller) -> None:
        fake = controller()
        assert legacy_advertising.set_legacy_adv_data(UUID, NAME, "hci1")

        assert fake.opcodes == ["0x000a", "0x0006", "0x0008", "0x0009", "0x000a"]
        off, params, adv, scan, on = (
            bytes(int(octet, 16) for octet in command[1:])
            for command in fake.commands)
        assert off == b"\x00" and on == b"\x01"
        # 100-160 ms, ADV_IND, public address, all channels, no filter.
        assert params == bytes.fromhex("a0000001000000" + "00" * 6 + "0700")
        for block, data in ((adv, advertising.build_adv_data(UUID, NAME)),
                            (scan, advertising.build_scan_response(NAME))):
            assert len(block) == 32
            assert block[0] == len(data)
            assert block[1:] == data.ljust(31, b"\x00")

    def test_rejected_commands_are_reported(self, controller) -> None:
        controller(status="0C")
        assert not legacy_advertising.set_legacy_adv_data(UUID, NAME, "hci1")
        assert not legacy_advertising.disable_legacy_adv("hci1")

    def test_a_name_that_does_not_fit_is_never_sent(self, controller) -> None:
        fake = controller()
        assert not legacy_advertising.set_legacy_adv_data(UUID, "x" * 30, "hci1")
        assert fake.commands == []


class TestPeripheral:
    @staticmethod
    def _peripheral() -> peripheral.BLEPeripheral:
        profile = GattProfile(description="test profile", advertised_uuid=UUID)
        return peripheral.BLEPeripheral(NAME, profile, lambda data: None,
                                        adapter="hci1")

    def test_other_controllers_get_the_same_commands_as_before(
            self, controller) -> None:
        ble = self._peripheral()
        now = controller()
        assert ble._program_advertising(UUID, NAME)
        assert ble._stop_advertising()
        before = controller()
        advertising.set_extended_adv_data(UUID, NAME, "hci1")
        advertising.disable_extended_adv("hci1")
        assert now.commands == before.commands
        assert set(now.opcodes) == {"0x0039", "0x0036", "0x0037", "0x0038"}

    def test_command_families_are_never_mixed(self, controller) -> None:
        ble = self._peripheral()
        ble._legacy_adv = True
        fake = controller(WITHOUT_EXT)
        assert ble._program_advertising(UUID, NAME)
        assert ble._stop_advertising()
        assert set(fake.opcodes) == {"0x0006", "0x0008", "0x0009", "0x000a"}


def test_two_boards_need_extended_advertising(monkeypatch) -> None:
    class Props:
        async def call_set(self, *args) -> None:
            pass

    class Proxy:
        def get_interface(self, name: str) -> Props:
            return Props()

    class Bus:
        def __init__(self, **kwargs) -> None:
            pass

        async def connect(self) -> "Bus":
            return self

        async def introspect(self, *args) -> None:
            pass

        def get_proxy_object(self, *args) -> Proxy:
            return Proxy()

    monkeypatch.setattr(multiplex, "MessageBus", Bus)
    monkeypatch.setattr(multiplex, "read_supported_adv_sets", lambda _: None)
    monkeypatch.setattr(multiplex, "needs_legacy_advertising", lambda _: True)
    boards = [multiplex.VirtualBoard(
        key, f"Board {key}", GattProfile(description=key, advertised_uuid=UUID),
        lambda data: None) for key in ("a", "b")]

    with pytest.raises(RuntimeError, match="only be one board"):
        asyncio.run(multiplex.MultiplexedBLEPeripheral(boards)._serve())
