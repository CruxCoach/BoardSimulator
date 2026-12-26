"""Advertising for controllers without LE Extended Advertising.

The built-in Bluetooth of a Raspberry Pi (and most pre-5.0 adapters) knows
only the original advertising commands of Bluetooth 4.x. The boards are
simulated with legacy ADV_IND packets on every controller, so what goes on
air is the same — only the HCI commands that program it differ.

The two command families must not be mixed: once a controller has seen one
of them it answers the other with Command Disallowed (0x0C). The kernel
picks its family from the same feature bit that is read here, so BlueZ and
the simulator always agree.
"""

from __future__ import annotations

import logging
import subprocess

from ble.adapter import DEFAULT_ADAPTER, hci_args
from ble.advertising import (LEGACY_ADV_LIMIT, _hcitool_cmd, build_adv_data,
                             build_scan_response)

logger = logging.getLogger(__name__)

# LE Read Local Supported Features: bit 12 = LE Extended Advertising.
_EXT_ADV_BYTE, _EXT_ADV_MASK = 1, 0x10


def supports_extended_advertising(adapter: str = DEFAULT_ADAPTER) -> bool | None:
    """Whether the controller has Extended Advertising (HCI 0x2003).

    ``None`` means the controller could not be asked (no hcitool, no root, an
    unexpected answer) — not that it lacks the feature.
    """
    cmd = ["hcitool", *hci_args(adapter), "cmd", "0x08", "0x0003"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        try:
            values = [int(value, 16) for value in line.split()]
        except ValueError:
            continue
        # Command Complete payload: ncmd, opcode lo/hi, status, 8 feature bytes.
        if len(values) >= 12 and values[1:4] == [0x03, 0x20, 0x00]:
            return bool(values[4 + _EXT_ADV_BYTE] & _EXT_ADV_MASK)
    return None


def needs_legacy_advertising(adapter: str = DEFAULT_ADAPTER) -> bool:
    """Whether to program this controller with the Bluetooth 4.x commands.

    Only a controller that clearly answers "no Extended Advertising" does. An
    unanswered question keeps the Extended Advertising path.
    """
    supported = supports_extended_advertising(adapter)
    if supported is None:
        logger.debug("[%s] Controller features unreadable, assuming Extended "
                     "Advertising", adapter)
    elif not supported:
        logger.info("[%s] Controller has no Extended Advertising (e.g. a "
                    "Raspberry Pi), using the Bluetooth 4.x commands", adapter)
    return supported is False


def disable_legacy_adv(adapter: str = DEFAULT_ADAPTER) -> bool:
    """Stop advertising on ONE adapter (LE Set Advertising Enable: off)."""
    return _hcitool_cmd("adv disable", "0x08 0x000a", ["00"], adapter=adapter)


def _payload(data: bytes) -> list[str]:
    """Length octet plus the data, zero-padded to the fixed 31 octets."""
    padded = data.ljust(LEGACY_ADV_LIMIT, b"\x00")
    return [f"{octet:02x}" for octet in bytes([len(data)]) + padded]


def set_legacy_adv_data(uuid_str: str | None, name: str,
                        adapter: str = DEFAULT_ADAPTER) -> bool:
    """Advertise as one connectable board: same packets, 4.x commands.

    Parameters and data may only change while advertising is off, hence the
    same disable -> parameters -> data -> scan response -> enable sequence as
    ``set_extended_adv_data``.
    """
    adv_data = build_adv_data(uuid_str, name)
    scan_rsp = build_scan_response(name)
    if len(scan_rsp) > LEGACY_ADV_LIMIT:
        logger.error("[%s] BLE name %r needs a %d-byte scan response; it holds "
                     "%d", adapter, name, len(scan_rsp), LEGACY_ADV_LIMIT)
        return False

    logger.info("[%s] Configuring legacy advertising", adapter)
    logger.info("  Adv data (%d bytes): %s", len(adv_data), adv_data.hex(" "))
    logger.info("  Scan rsp (%d bytes): %s", len(scan_rsp), scan_rsp.hex(" "))

    # A controller that is not advertising may refuse to stop (0x0C): harmless.
    disable_legacy_adv(adapter)
    params_ok = _hcitool_cmd("adv params", "0x08 0x0006", [
        "a0", "00",        # Min interval: 0x00A0 = 160 * 0.625ms = 100ms
        "00", "01",        # Max interval: 0x0100 = 256 * 0.625ms = 160ms
        "00",              # Type: ADV_IND (connectable + scannable)
        "00",              # Own address type: Public
        "00",              # Peer address type: Public
        "00", "00", "00", "00", "00", "00",  # Peer address: unused
        "07",              # Channel map: 37, 38, 39 (all)
        "00",              # Filter policy: Allow all
    ], adapter=adapter)
    adv_ok = _hcitool_cmd("adv data", "0x08 0x0008", _payload(adv_data),
                          adapter=adapter)
    scan_ok = _hcitool_cmd("scan rsp", "0x08 0x0009", _payload(scan_rsp),
                           adapter=adapter)
    enable_ok = _hcitool_cmd("adv enable", "0x08 0x000a", ["01"],
                             adapter=adapter)

    if params_ok and adv_ok and scan_ok and enable_ok:
        logger.info("[%s] Legacy advertising setup complete", adapter)
        return True
    if enable_ok and adv_ok:
        logger.warning("Advertising active with data, but some steps failed")
        return True
    return False
