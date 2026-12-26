"""BLE peripheral that emulates a climbing board over BlueZ.

GATT services via the BlueZ D-Bus API (dbus_fast), shaped by the
protocol family's :class:`~ble.gatt.GattProfile`. Advertising via
Adapter.Discoverable + Extended Advertising HCI commands to inject the
family's service UUID into the advertising data; the board identity
travels in the advertised name.

Fail-fast: :func:`preflight_check` verifies that BlueZ (``org.bluez``)
is reachable and the requested adapter exists BEFORE the peripheral
thread starts — a box without Bluetooth aborts with a clear error
instead of hanging silently (a known wart of the predecessor
simulators). ``--list`` and the test suite never touch this module's
runtime path.

Everything here is scoped to ONE adapter (``--adapter``, default
``hci0``): the BlueZ object path, the centrals counted, the D-Bus
signals subscribed to and every HCI command sent. Two processes on
``hci0`` and ``hci1`` therefore form two independent BLE realms on one
host — neither sees the other's centrals, and neither can silence or
reprogram the other's advertising. (The GATT objects are exported on
each process's own bus connection, so their identical object paths do
not collide either — BlueZ keys applications by sender.)

Must be run as root (sudo venv/bin/python main.py).
"""

import asyncio
import logging
import os
import subprocess
import threading
from typing import Callable

from dbus_fast.aio import MessageBus
from dbus_fast import BusType, Message, MessageType, Variant

from ble.adapter import (
    DEFAULT_ADAPTER,
    adapter_path,
    device_path_prefix,
    device_signal_match_rule,
    hci_args,
    normalize_adapter,
)
from ble.advertising import disable_extended_adv, set_extended_adv_data
from ble.connection_mode import (MULTI, SINGLE, CentralOrder, describe,
                                 keeps_advertising, takeover_victims,
                                 validate_mode)
from ble.gatt import GattProfile, GattUpdate, build_application
from ble.legacy_advertising import (disable_legacy_adv,
                                    needs_legacy_advertising,
                                    set_legacy_adv_data)

logger = logging.getLogger(__name__)

# BlueZ D-Bus constants
BLUEZ_SERVICE = "org.bluez"
GATT_MANAGER_IFACE = "org.bluez.GattManager1"
DEVICE_IFACE = "org.bluez.Device1"
# Device1.Disconnect replies once the link is down; a phone that stops
# answering is only declared gone after its supervision timeout.
DISCONNECT_TIMEOUT_S = 30.0
# Path of the DEFAULT adapter — kept for callers that predate --adapter.
# Anything adapter-aware derives its path with ble.adapter.adapter_path().
ADAPTER_PATH = adapter_path(DEFAULT_ADAPTER)


class BlueZUnavailableError(RuntimeError):
    """BlueZ or a Bluetooth adapter is missing — live BLE cannot work."""


def should_advertise(link_count: int, keep_advertising: bool) -> bool:
    """Whether the board should be advertising right now.

    A peripheral is connectable only WHILE it advertises, so this single
    predicate is what separates the controller characters the simulator
    can play (``keep_advertising`` comes from
    :func:`ble.connection_mode.keeps_advertising`):

    * ``multi`` and ``takeover`` keep advertising regardless of who is
      already connected — for more clients, or for the next phone that
      takes the board over;
    * exclusive (``single``) goes quiet as soon as a central is on, which
      is what real Aurora hardware does and what CruxRelay exists for.
    """
    return keep_advertising or link_count == 0


def readvertise_delay(link_count: int, keep_advertising: bool,
                      configured_s: float) -> float:
    """Extra silence before advertising again after the last central left.

    Real Aurora boxes often take more than 4 s to re-advertise after a link
    ends (Boardsesh #3609). Apps that grab the first board they see then
    connect to a neighbouring wall; ``--readvertise-delay`` reproduces that.
    Boards that keep advertising (multi, takeover) never stop, so they
    never wait.
    """
    if keep_advertising or link_count != 0:
        return 0.0
    return max(0.0, configured_s)


def device_address(path: str | None) -> str:
    """``AA:BB:…`` from a ``…/dev_AA_BB_…`` D-Bus device path (for logs)."""
    if not path:
        return "?"
    tail = path.rsplit("/", 1)[-1]
    return tail.removeprefix("dev_").replace("_", ":")


async def disconnect_device(bus, adapter: str, path: str,
                            timeout_s: float = DISCONNECT_TIMEOUT_S) -> bool:
    """Ask BlueZ to drop one central: ``org.bluez.Device1.Disconnect``.

    BlueZ (possibly after its ~2 s disconnect timer) terminates the LE link
    through the kernel's management interface, which sends HCI Disconnect
    with reason 0x13 (Remote User Terminated) — what the phone sees; the
    local Disconnection Complete reads 0x16 (Terminated by Local Host).
    BlueZ replies once the link is down. Returns whether the central is
    gone; a failure is logged.
    """
    address = device_address(path)
    try:
        reply = await asyncio.wait_for(bus.call(Message(
            destination=BLUEZ_SERVICE, path=path,
            interface=DEVICE_IFACE, member="Disconnect")), timeout_s)
    except Exception as exc:
        logger.warning("[%s] TAKEOVER: could not drop %s (%s) — it stays "
                       "connected", adapter, address, str(exc) or type(exc).__name__)
        return False
    if reply is not None and reply.message_type == MessageType.ERROR:
        if reply.error_name == "org.bluez.Error.NotConnected":
            logger.info("[%s] TAKEOVER: %s had already left", adapter, address)
            return True
        logger.warning("[%s] TAKEOVER: could not drop %s (%s %s) — it stays "
                       "connected", adapter, address, reply.error_name,
                       reply.body)
        return False
    logger.info("[%s] TAKEOVER: %s disconnected (Device1.Disconnect)",
                adapter, address)
    return True


async def _async_preflight(adapter: str = DEFAULT_ADAPTER) -> None:
    """Verify org.bluez is on the system bus and THIS adapter exists."""
    wanted = adapter_path(adapter)
    try:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    except Exception as exc:
        raise BlueZUnavailableError(
            "cannot connect to the system D-Bus — is this a Linux box "
            f"with D-Bus running? ({exc})"
        ) from exc
    try:
        reply = await bus.call(Message(
            destination=BLUEZ_SERVICE,
            path="/",
            interface="org.freedesktop.DBus.ObjectManager",
            member="GetManagedObjects",
        ))
        if reply is None or reply.message_type == MessageType.ERROR:
            error = reply.error_name if reply else "no reply"
            raise BlueZUnavailableError(
                f"BlueZ (org.bluez) is not available on the system bus "
                f"({error}) — install/start the bluetooth service"
            )
        managed = reply.body[0]
        adapters = [path for path, ifaces in managed.items()
                    if "org.bluez.Adapter1" in ifaces]
        if not adapters:
            raise BlueZUnavailableError(
                "BlueZ is running but no Bluetooth adapter was found "
                "(expected org.bluez.Adapter1 under /org/bluez) — this "
                "machine has no usable Bluetooth hardware"
            )
        if wanted not in adapters:
            raise BlueZUnavailableError(
                f"no adapter at {wanted} (found: {sorted(adapters)}) — "
                "pass --adapter with one of those, or plug in the "
                "controller this realm is meant to drive"
            )
    finally:
        bus.disconnect()


def preflight_check(adapter: str = DEFAULT_ADAPTER) -> None:
    """Raise :class:`BlueZUnavailableError` unless live BLE can work.

    Called synchronously from main BEFORE the peripheral thread starts,
    so a machine without BlueZ — or without the *requested* adapter —
    aborts immediately with a clear message instead of advertising into
    the void or, worse, quietly taking over another realm's controller.
    """
    asyncio.run(_async_preflight(adapter))


class BLEPeripheral:
    """BLE peripheral emulating one climbing board on one adapter.

    GATT shape and advertised service UUID come from the protocol
    family's :class:`GattProfile`; the advertised name carries the
    board identity; ``adapter`` decides which controller — and therefore
    which BLE realm — all of it happens on.
    """

    def __init__(self, ble_name: str, profile: GattProfile,
                 on_data: Callable[
                     [bytes], list[GattUpdate | bytes] | bytes | None],
                 on_connect: Callable[[], None] | None = None,
                 on_disconnect: Callable[[], None] | None = None,
                 on_fatal: Callable[[BaseException], None] | None = None,
                 multi_connect: bool = False,
                 adapter: str = DEFAULT_ADAPTER,
                 readvertise_delay_s: float = 0.0,
                 att_log: bool = False,
                 connection_mode: str | None = None,
                 on_central_dropped: Callable[[str], None] | None = None,
                 ) -> None:
        # Validate here rather than in the thread: a typo'd adapter is a
        # startup error, not a mysterious dead peripheral 50 ms later.
        self._adapter = normalize_adapter(adapter)
        self._adapter_path = adapter_path(self._adapter)
        self._device_prefix = device_path_prefix(self._adapter)
        self._ble_name = ble_name
        self._profile = profile
        self._on_data = on_data
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._on_fatal = on_fatal
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._bus: MessageBus | None = None
        self._app = None
        # "BlueZ reports a connected Device1" — one of two link-state sources,
        # reconciled in _serve(). BlueZ does not create a Device1 object for
        # every central (random resolvable addresses), so this can stay False
        # for the whole lifetime of a real connection.
        self._connected = False
        # "The controller reports an LE connection" — a last-resort source,
        # polled via hcitool. Independent of BlueZ's device bookkeeping, but
        # unreliable in the negative, so it may only ever add a link.
        self._hci_link = False
        # Last known number of connected centrals; the simulator supports
        # several at once, so the count is worth seeing when it changes.
        self._link_count = 0
        # A D-Bus signal and the 2 s poll can land together. Without these,
        # both would see the same change and start two overlapping HCI
        # advertising sequences on the same set.
        self._link_lock = asyncio.Lock()
        self._adv_lock = asyncio.Lock()
        # Which controller character to play — see ble.connection_mode. Real
        # Aurora hardware is exclusive, so that is the default; multi is for
        # testing the app against a board that takes several clients, and
        # takeover is the Shiny Wall's newest-phone-wins. ``multi_connect``
        # is the older boolean spelling of single/multi.
        self._mode = validate_mode(
            connection_mode or (MULTI if multi_connect else SINGLE))
        # Takeover bookkeeping: arrival order of the connected centrals (D-Bus
        # paths) and the ones already asked to disconnect, so a poll landing
        # before BlueZ reports them gone does not ask twice.
        self._centrals = CentralOrder()
        self._dropping: set[str] = set()
        self._on_central_dropped = on_central_dropped
        self._readvertise_delay_s = readvertise_delay_s
        # Set once _serve() knows them, so a runtime mode change can act.
        self._adv_context: tuple | None = None
        # Set once the adapter is powered: a Raspberry Pi's built-in
        # controller takes the Bluetooth 4.x advertising commands only.
        self._legacy_adv = False
        # --att-log: sniff the HCI monitor channel and log every ATT PDU.
        self._att_log = att_log
        self._addresses: set[str] = set()

    @property
    def adapter(self) -> str:
        """The controller this peripheral drives, e.g. ``hci1``."""
        return self._adapter

    @property
    def adapter_path(self) -> str:
        """BlueZ object path of this peripheral's adapter."""
        return self._adapter_path

    @property
    def multi_connect(self) -> bool:
        return self._mode == MULTI

    @property
    def connection_mode(self) -> str:
        return self._mode

    def set_multi_connect(self, enabled: bool) -> None:
        """Older boolean spelling of :meth:`set_connection_mode`."""
        self.set_connection_mode(MULTI if enabled else SINGLE)

    def set_connection_mode(self, mode: str) -> None:
        """Switch the connection character while running.

        Takes effect immediately: ``single`` silences a board that is
        already connected (nobody else gets in, nobody is evicted),
        ``multi``/``takeover`` bring the advertisement back for the next
        client, and ``takeover`` drops all but the newest central at once.
        """
        mode = validate_mode(mode)
        if mode == self._mode:
            return
        self._mode = mode
        logger.info("Connection mode → %s", describe(mode))
        loop, ctx = self._loop, self._adv_context
        if loop is None or ctx is None:
            return
        asyncio.run_coroutine_threadsafe(self._apply_advertising_mode(*ctx), loop)

    def _enforce_takeover(self) -> list[asyncio.Task]:
        """Takeover: drop every central but the newest (no-op otherwise).

        Each drop runs as its own task so a slow Device1.Disconnect never
        stalls the link poll; the dropped central's Connected=False signal
        then triggers the usual recount. Returns the tasks (for tests).
        """
        victims = [path for path in takeover_victims(self._centrals.order,
                                                     self._mode)
                   if path not in self._dropping]
        if not victims or self._bus is None:
            return []
        newest = device_address(self._centrals.newest)
        tasks = []
        for path in victims:
            self._dropping.add(path)
            logger.info("[%s] TAKEOVER: %s connected, dropping %s",
                        self._adapter, newest, device_address(path))
            tasks.append(asyncio.ensure_future(self._drop_central(path)))
        return tasks

    async def _drop_central(self, path: str) -> bool:
        dropped = await disconnect_device(self._bus, self._adapter, path)
        if dropped and self._on_central_dropped is not None:
            self._on_central_dropped(path)
        return dropped

    async def _apply_advertising_mode(self, adapter_props, uuid: str,
                                      name: str) -> None:
        self._enforce_takeover()
        if should_advertise(self._link_count, keeps_advertising(self._mode)):
            await self._restart_advertising(adapter_props, uuid, name,
                                            reason="mode change")
        else:
            async with self._adv_lock:
                logger.info("[%s] Going quiet — exclusive mode with a client "
                            "connected", self._adapter)
                self._stop_advertising()

    def _handle_gatt_write(self, data: bytes, device: str | None = None) -> None:
        """Pass a GATT write through to the session decoder."""
        self._publish_replies(self._on_data(data))

    def _publish_replies(self, replies) -> None:
        if self._app is None or not replies:
            return
        if isinstance(replies, (bytes, bytearray)):
            replies = [bytes(replies)]
        for reply in replies:
            self._app.publish(reply)

    def run_on_loop(self, task: Callable[[], list[GattUpdate | bytes] | None]) -> bool:
        """Run ``task`` on the BLE loop and publish its replies like a write's.

        Thread-safe, for state that changes without a write (a Quantum route
        running out). False, and the task is dropped, unless serving.
        """
        loop = self._loop
        if not self._running or loop is None or loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(self._run_task, task)
        except RuntimeError:  # the loop closed in between
            return False
        return True

    def _run_task(self, task) -> None:
        try:
            self._publish_replies(task())
        except Exception:
            logger.exception("[%s] Board task failed", self._adapter)

    def _owns_device_path(self, path: str) -> bool:
        """Whether this D-Bus path is a central on THIS peripheral's adapter.

        The single gate between two realms on one host: a Device1 under
        another adapter's path belongs to the other simulator, and counting
        it here would let its centrals drive this board's advertising and
        connect/disconnect callbacks.
        """
        return path.startswith(self._device_prefix)

    async def _count_dbus_connections(self) -> int:
        """Number of centrals BlueZ reports as connected to this adapter.

        Asks BlueZ itself (ObjectManager) rather than parsing ``hcitool``,
        which is deprecated and on current kernels prints no LE links at all.
        A silent "no links" from that tool used to read as a disconnect while
        a central was actively writing.

        ObjectManager returns EVERY adapter's devices, so the per-adapter
        filter is what keeps the count local to this realm.
        """
        if self._bus is None:
            return 0
        try:
            reply = await self._bus.call(Message(
                destination=BLUEZ_SERVICE,
                path="/",
                interface="org.freedesktop.DBus.ObjectManager",
                member="GetManagedObjects",
            ))
            if reply is None or reply.message_type == MessageType.ERROR:
                return 0
            managed = reply.body[0]
            connected = {
                path for path, ifaces in managed.items()
                if self._owns_device_path(path)
                and ifaces.get("org.bluez.Device1", {}).get("Connected")
                and ifaces["org.bluez.Device1"]["Connected"].value
            }
            self._log_addresses(connected)
            # Arrival order for takeover: BlueZ only reports the set, so the
            # order is what successive counts observed. A dropped central is
            # forgotten only once a count no longer lists it (the recount its
            # Connected=False signal triggers) — never on the Disconnect
            # reply, which a count already in flight could contradict and
            # so re-add the dropped phone as the newest.
            self._centrals.update(connected)
            self._dropping &= connected
            return len(connected)
        except Exception as exc:
            logger.debug("D-Bus connection count failed: %s", exc)
            return 0

    def _log_addresses(self, paths: set[str]) -> None:
        """Log each central that joins or leaves, by Bluetooth address."""
        addresses = {path.rsplit("/", 1)[-1].removeprefix("dev_").replace("_", ":")
                     for path in paths}
        for address in sorted(addresses - self._addresses):
            logger.info("[%s] Central %s connected", self._adapter, address)
        for address in sorted(self._addresses - addresses):
            logger.info("[%s] Central %s disconnected", self._adapter, address)
        self._addresses = addresses

    async def _start_att_log(self) -> asyncio.Task | None:
        """Start the HCI-monitor ATT log, or warn and carry on without it."""
        if not self._att_log:
            return None
        from ble.att_log import AttMonitor

        quiet = [char.uuid for service in self._profile.services
                 for char in service.characteristics if char.receives_writes]
        monitor = AttMonitor(int(self._adapter.removeprefix("hci")), quiet)
        try:
            monitor.open()
        except OSError as exc:
            logger.warning("[%s] ATT log unavailable (HCI monitor socket: %s); "
                           "needs root", self._adapter, exc)
            return None
        logger.info("[%s] ATT log active (HCI monitor channel)", self._adapter)
        return asyncio.ensure_future(monitor.run())

    async def _check_hci_connections(self) -> bool:
        """Whether the controller reports an LE link, via hcitool.

        Kept as a THIRD opinion only. It cannot distinguish "no link" from
        "this tool does not report LE links on this kernel", so it may only
        ever add a link, never take one away.

        ``-i`` matters as much here as it does for the advertising commands:
        an unpinned ``hcitool con`` lists the FIRST controller's links, so
        the second realm would mistake its neighbour's central for its own
        and report a phantom connection.
        """
        cmd = ["hcitool"] + hci_args(self._adapter) + ["con"]
        try:
            result = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: subprocess.run(
                    cmd, capture_output=True, text=True, timeout=3
                )
            )
            return "< LE" in result.stdout
        except Exception as e:
            logger.debug("hcitool con check failed: %s", e)
            return False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True,
            name=f"ble-peripheral-{self._adapter}")
        self._thread.start()
        logger.info("[%s] BLE peripheral thread started", self._adapter)

    def stop(self) -> None:
        # Cooperative shutdown: _serve()'s poll loop checks self._running and
        # returns on its own, so run_until_complete() finishes normally and
        # the bus/loop close cleanly. A forced loop.stop() here interrupted
        # run_until_complete mid-await and raised "Event loop stopped before
        # Future completed" — harmless, but logged as a scary traceback on
        # every board switch.
        self._running = False
        if self._thread:
            self._thread.join(timeout=5.0)
        logger.info("[%s] BLE peripheral stopped", self._adapter)

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except Exception as exc:
            logger.exception("BLE peripheral event loop error")
            # Fail fast: surface the error to the host instead of leaving
            # a dead peripheral thread behind a live-looking GUI.
            if self._on_fatal is not None and self._running:
                self._on_fatal(exc)
        finally:
            self._loop.close()

    async def _serve(self) -> None:
        board_name = self._ble_name
        logger.info("[%s] Starting BLE server as '%s' (%s)",
                    self._adapter, board_name, self._profile.description)

        if os.geteuid() != 0:
            logger.warning(
                "Not running as root! Run with: sudo venv/bin/python main.py")

        # -- Connect to system D-Bus -----------------------------------
        self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()

        # -- Configure adapter -----------------------------------------
        # Every call below goes through THIS adapter's proxy, so a second
        # simulator on another controller keeps its own power state, alias
        # and discoverability.
        introspection = await self._bus.introspect(
            BLUEZ_SERVICE, self._adapter_path)
        adapter = self._bus.get_proxy_object(
            BLUEZ_SERVICE, self._adapter_path, introspection)
        adapter_props = adapter.get_interface("org.freedesktop.DBus.Properties")

        try:
            await adapter_props.call_set(
                "org.bluez.Adapter1", "Powered", Variant("b", True))
            logger.info("[%s] Adapter powered on", self._adapter)
        except Exception as e:
            logger.warning("Could not power on adapter: %s", e)

        try:
            await adapter_props.call_set(
                "org.bluez.Adapter1", "Alias", Variant("s", board_name))
            logger.info("[%s] Adapter alias set to '%s'",
                        self._adapter, board_name)
        except Exception as e:
            logger.warning("Could not set Adapter.Alias: %s", e)

        self._legacy_adv = needs_legacy_advertising(self._adapter)

        # -- ATT log (before registering, so discovery is captured) -----
        att_task = await self._start_att_log()

        # -- Register GATT application ---------------------------------
        app = build_application(self._profile, self._handle_gatt_write)
        self._app = app

        # Export all GATT objects on D-Bus
        self._bus.export(app.path, app)
        for svc in app.services:
            self._bus.export(svc.path, svc)
            for char in svc.characteristics:
                self._bus.export(char.path, char)

        gatt_mgr = adapter.get_interface(GATT_MANAGER_IFACE)
        await gatt_mgr.call_register_application(app.path, {})  # type: ignore
        logger.info("GATT application registered (%s)", self._profile.description)

        # -- Start advertising -----------------------------------------
        # Step 1: Set Discoverable (starts legacy advertising on handle 0x00)
        try:
            await adapter_props.call_set(
                "org.bluez.Adapter1", "DiscoverableTimeout", Variant("u", 0))
            await adapter_props.call_set(
                "org.bluez.Adapter1", "Discoverable", Variant("b", True))
            logger.info("Adapter.Discoverable set")
        except Exception as e:
            logger.warning("Could not set Discoverable: %s", e)

        # Step 2: Wait for BlueZ to finish programming the controller
        await asyncio.sleep(1.0)

        # Step 3: Overwrite handle 0x00's advertising data via (Extended)
        # Advertising HCI commands so the advertised service UUID is the
        # family's discovery UUID (Aurora: the 4488B571 discovery service;
        # MoonBoard: the Nordic UART Service itself).
        uuid = self._profile.advertised_uuid
        if self._program_advertising(uuid, board_name):
            logger.info("[%s] %s", self._adapter,
                        "Service UUID injected into advertising data!" if uuid
                        else "Advertising data set (no service UUID)")
        else:
            logger.warning(
                "Could not inject UUID. Device visible as '%s' "
                "but apps that filter on the UUID may not discover it.",
                board_name)

        logger.info("[%s] Advertising UUID: %s", self._adapter,
                    uuid or "(none)")
        logger.info("[%s] Connection mode: %s", self._adapter,
                    describe(self._mode))
        # Lets set_connection_mode() act on a running peripheral.
        self._adv_context = (adapter_props, uuid, board_name)
        logger.info("[%s] BLE peripheral ready — waiting for connections",
                    self._adapter)

        # -- Monitor connection state ----------------------------------
        # Every signal and every poll leads to the same question — how many
        # centrals does BlueZ currently see? — because the answer drives two
        # different things: the connect/disconnect callbacks (an edge) and
        # advertising (a count).
        #
        # Counting rather than tracking one device matters for the multi-client
        # case: a single Device1 going Connected=False says nothing about the
        # OTHER centrals still on the adapter, and treating it as "the link is
        # down" cleared the board state under a client that was still there.
        #
        # hcitool remains only as a last resort for a central BlueZ never
        # created a Device1 for. It cannot tell "no LE link" from "this kernel's
        # hcitool does not print LE links", so it may only ever ADD a link.
        link_up = False

        def _reconcile_link(now_up: bool, source: str) -> None:
            nonlocal link_up
            if now_up == link_up:
                return
            link_up = now_up
            if now_up:
                logger.info("Central connected (%s)", source)
                if self._on_connect:
                    self._on_connect()
            else:
                logger.info("Central disconnected (%s)", source)
                if self._on_disconnect:
                    self._on_disconnect()

        async def _recount(source: str) -> None:
            async with self._link_lock:
                count = await self._count_dbus_connections()
                self._hci_link = (
                    await self._check_hci_connections() if count == 0 else False
                )
                self._connected = count > 0
                effective = count if count else (1 if self._hci_link else 0)
                changed = effective != self._link_count
                self._link_count = effective
                _reconcile_link(self._connected or self._hci_link, source)
                # Takeover: the newcomer stays, everyone before it goes. The
                # board never stands without a central, so no disconnect
                # callback fires (LEDs stay; the session only forgets the
                # dropped central's partial data via on_central_dropped).
                self._enforce_takeover()
                if not changed:
                    return
                logger.info("[%s] %d central(s) connected (%s)",
                            self._adapter, effective, source)
                # A connection ends the advertisement that carried it (a legacy
                # ADV_IND is consumed by the CONNECT_IND), and a peripheral can
                # only be connected to WHILE it advertises. So in multi and
                # takeover mode EVERY change puts it back up — otherwise the
                # board goes silent after the first central and no second
                # one can join (or take over), however many slots the
                # controller has free. In exclusive mode only the last
                # disconnect does, which is what real Aurora hardware looks
                # like from the outside.
                keep = keeps_advertising(self._mode)
                if should_advertise(effective, keep):
                    asyncio.ensure_future(self._restart_advertising(
                        adapter_props, uuid, board_name, reason=source,
                        delay_s=readvertise_delay(
                            effective, keep, self._readvertise_delay_s)))

        def _on_properties_changed(msg: Message) -> None:
            if msg.message_type != MessageType.SIGNAL:
                return
            if msg.member != "PropertiesChanged":
                return
            path = msg.path or ""
            # The AddMatch below already narrows to this adapter, but the
            # handler sees every signal delivered to the bus connection —
            # so filter again rather than trust the daemon's routing.
            if not self._owns_device_path(path):
                return

            args = msg.body
            if not args or len(args) < 2:
                return
            iface = args[0]
            changed = args[1]
            if iface != "org.bluez.Device1":
                return
            if "Connected" not in changed:
                return

            # Re-ask instead of trusting this one device's new value — see
            # the multi-client note above.
            asyncio.ensure_future(_recount(f"D-Bus {path}"))

        self._bus.add_message_handler(_on_properties_changed)

        # Subscribe to PropertiesChanged signals from BlueZ — narrowed to
        # this adapter's path namespace, so the other realm's centrals are
        # not even delivered here.
        await self._bus.call(Message(
            destination="org.freedesktop.DBus",
            path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus",
            member="AddMatch",
            signature="s",
            body=[device_signal_match_rule(self._adapter)],
        ))
        logger.info("[%s] D-Bus signal monitoring active (connect/disconnect)",
                    self._adapter)

        # -- Keep running ----------------------------------------------
        try:
            poll_ticks = 0
            while self._running:
                await asyncio.sleep(0.5)
                poll_ticks += 1

                # Every 2s, unconditionally: a signal can be missed, and gating
                # the poll on prior activity is what let a silent connect /
                # disconnect slip through unnoticed.
                if poll_ticks >= 4:
                    poll_ticks = 0
                    await _recount("poll")
        finally:
            if att_task is not None:
                att_task.cancel()
            # Explicitly tear the GATT app + advertising down on this loop so a
            # board switch leaves NO stale application registered with BlueZ.
            # (Relying on the dropped D-Bus socket alone left the old app live:
            # BlueZ then served two UART services, and the phone's writes went
            # to the previous board's RX characteristic — climbs silently lost.)
            await self._unregister(gatt_mgr, app, adapter_props)

    async def _unregister(self, gatt_mgr, app, adapter_props) -> None:
        """Best-effort GATT/advertising teardown, all on the serve loop.

        Every step targets this peripheral's own adapter, so tearing one
        realm down — on shutdown or on a GUI board switch — leaves the
        other realm advertising and connected.
        """
        try:
            await gatt_mgr.call_unregister_application(app.path)  # type: ignore
            logger.info("[%s] GATT application unregistered", self._adapter)
        except Exception as exc:
            logger.debug("unregister_application failed: %s", exc)
        try:
            await adapter_props.call_set(
                "org.bluez.Adapter1", "Discoverable", Variant("b", False))
        except Exception as exc:
            logger.debug("clearing Discoverable failed: %s", exc)
        try:
            # Stop the advertising set we programmed ourselves. Clearing
            # Discoverable alone leaves the HCI set enabled, so the old
            # board name kept being advertised after teardown.
            self._stop_advertising()
        except Exception as exc:
            logger.debug("disabling advertising failed: %s", exc)
        try:
            self._bus.unexport(app.path)
            for svc in app.services:
                self._bus.unexport(svc.path)
                for char in svc.characteristics:
                    self._bus.unexport(char.path)
        except Exception as exc:
            logger.debug("unexport failed: %s", exc)
        try:
            self._bus.disconnect()
            logger.info("D-Bus connection closed")
        except Exception as exc:
            logger.debug("bus disconnect failed: %s", exc)

    def _program_advertising(self, uuid: str | None, name: str) -> bool:
        """Advertise with the commands this controller understands."""
        program = (set_legacy_adv_data if self._legacy_adv
                   else set_extended_adv_data)
        return program(uuid, name, self._adapter)

    def _stop_advertising(self) -> bool:
        stop = disable_legacy_adv if self._legacy_adv else disable_extended_adv
        return stop(self._adapter)

    async def _restart_advertising(self, adapter_props, uuid: str, name: str,
                                   reason: str = "", delay_s: float = 0.0) -> None:
        """Put advertising back up on THIS adapter so (further) clients can
        connect — the other realm's advertising set is untouched."""
        async with self._adv_lock:
            if delay_s:
                logger.info("[%s] Silent for %.1f s before re-advertising "
                            "(--readvertise-delay)", self._adapter, delay_s)
            logger.info("[%s] Restarting advertising (%s)...",
                        self._adapter, reason or "link change")
            await asyncio.sleep(1.0 + delay_s)  # BlueZ cleanup + emulated box

            # Re-enable Discoverable (BlueZ may have turned it off)
            try:
                await adapter_props.call_set(
                    "org.bluez.Adapter1", "Discoverable", Variant("b", True))
                logger.info("[%s] Adapter.Discoverable re-enabled",
                            self._adapter)
            except Exception as e:
                logger.warning("Could not re-enable Discoverable: %s", e)

            await asyncio.sleep(0.5)

            # Re-inject UUID into advertising data. On a controller that is out
            # of connection slots the enable command fails — that is a correct
            # refusal, not an error to work around.
            if self._program_advertising(uuid, name):
                logger.info("[%s] Advertising restarted with UUID",
                            self._adapter)
            else:
                logger.warning("Could not re-inject UUID into advertising")
