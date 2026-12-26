# BoardSimulator — Consolidated BLE simulator for all CruxCoach boards

## Project Overview

Pure-software simulation of ALL seven interactive CruxCoach 0.2.0 boards
on Linux via BLE (BlueZ), in one codebase, selectable per CLI. One
process simulates exactly ONE board. The PC acts as a BLE peripheral;
the official apps and CruxCoach connect, write climb frames, and the
simulator decodes and visualizes them — Tkinter GUI or headless ASCII
grid.

Four protocol families behind one session abstraction:

- **aurora** — Kilter, Tension, Grasshopper, Decoy, So iLL, Touchstone.
  Binary packets, placement/LED model, SQLite geometry.
- **moonboard** — MoonBoard (5 variants). NUS-only GATT, ASCII frames,
  photo/coordinate-map rendering.
- **quantum** — Quantum Board (fff2 CRC16/MODBUS commands).
- **shinywall** — Shiny Wall (st1/st4/st2/st5/st0). One ESP32 write
  characteristic, ASCII messages `-` / `+<digit per hold>.`, schematic
  rendering by hold index (see "Shiny Wall specifics").

This repo SUPERSEDES the three sibling simulators (`KilterSimulator`,
`AuroraSimulator`, `MoonSimulator`) — those are read-only references
now. KilterSimulator's `get_board_details.py` / `led_position_parser.py`
are replaced by `--list` / `board_geometry.py`.

## Project Structure

```
BoardSimulator/
├── setup.sh              # apt deps + venv + requirements (Debian/Ubuntu/Mint)
├── main.py               # CLI + preflight + BLE + renderer wiring
├── config.py             # Both families' protocol constants, name builders
├── boards.py             # Registry: 7 boards, AuroraVariant/MoonVariant
├── board_geometry.py     # LED->hole coords, edges, roles (Aurora SQLite)
├── board_state.py        # Shared base + AuroraBoardState/MoonBoardState
├── role_colors.py        # decoded RGB -> board-local role (per API level)
├── selection.py          # Tk-free (board,layout,size) model for the switcher
├── protocols/
│   ├── session.py        # GattProfiles + AuroraSession/MoonSession factory
│   ├── aurora_decoder.py # Aurora packet decoder (API level 2 + 3)
│   ├── aurora_encoder.py # Reference encoder (BoardPacketEncoder port) + frames
│   ├── moonboard.py      # MoonBoard ASCII frame decoder + serpentine math
│   ├── shinywall.py      # Shiny Wall decoder (byte state machine) + encoder
│   └── shinywall_session.py # Shiny Wall session: write context, limits, logs
├── ble/
│   ├── peripheral.py     # BlueZ D-Bus peripheral + preflight_check()
│   ├── connection_mode.py # single/multi/takeover/auto rules (pure)
│   ├── gatt.py           # GattProfile spec -> D-Bus GATT objects
│   ├── advertising.py    # Extended-Advertising HCI helpers
│   └── legacy_advertising.py # same packets, 4.x commands (Raspberry Pi)
├── render/               # aurora_gui/aurora_headless/moon_gui/moon_headless
│                         # + switching.py (BoardBar dropdown widget)
├── data/<brand>.sqlite3  # Trimmed official board DBs (geometry tables only)
├── assets/<brand>/       # Board images (aurora) / photos + JSON maps (moon)
├── tools/                # build_data.py (5 aurora brands), trim_kilter_db.py
└── tests/                # 269-test pytest suite + manual BLE mock client
```

## Build / Run Commands

```bash
# Quick setup (Debian/Ubuntu/Mint): apt deps + venv + requirements + smoke test
./setup.sh
# …or manually:
python3 -m venv venv
venv/bin/pip install -r requirements.txt

# Run (live BLE needs root + adapter; --list needs neither)
sudo venv/bin/python main.py --board kilter
sudo venv/bin/python main.py --board kilter --layout homewall
sudo venv/bin/python main.py --board tension --layout tb2
sudo venv/bin/python main.py --board moonboard --layout mini-2020 --headless
python main.py --list

# Tests (no root, no adapter)
venv/bin/python -m pytest tests/ -q

# Manual BLE integration check (separate terminal, needs bleak)
venv/bin/python tests/test_ble_mock_client.py kilter
```

## Key Technical Details

### Session abstraction — THE seam

`protocols/session.py` is where the families plug into the shared BLE
peripheral. A session owns ble_name, GattProfile, decoder and state and
builds the family's renderer. Adding a board = registry entry (same
family) or a new Session class + GattProfile (new family); CLI and BLE
layers don't change. Aurora-only CLI options (--size/--api-level/
--serial) raise ValueError on the MoonBoard.

### Fail-fast BlueZ preflight (fixes a predecessor wart)

`ble.peripheral.preflight_check()` runs BEFORE the peripheral thread
starts: connects to the system bus, calls GetManagedObjects on
org.bluez, requires an org.bluez.Adapter1 at /org/bluez/hci0. Raises
`BlueZUnavailableError` with a human-readable reason → main exits 1.
A fatal error inside the peripheral thread triggers shutdown via the
on_fatal callback instead of leaving a dead thread behind a live GUI.
--list and the whole test suite never touch this path.

### Connection modes (`--connections`, ble/connection_mode.py)

`single` (exclusive: no advertising while a central is on — real Aurora
hardware, the CruxRelay case), `multi` (keeps advertising, serves several),
`takeover` (keeps advertising; when another central connects the older one
gets `Device1.Disconnect` and `TAKEOVER: <new> connected, dropping <old>` is
logged — one central at a time, newest wins). `auto` (default) =
`takeover` for `--board shinywall` (official app 1.1.7: "If another device
is already connected, it will be disconnected"), `single` otherwise; the
startup line `Connection mode: <mode> (<reason>)` says which. The pure
rules (resolve, keeps_advertising, takeover_victims, CentralOrder) carry
the unit tests; the BlueZ calls are faked in tests/test_takeover.py and
untested on hardware. Arrival order comes only from successive D-Bus
counts, and a dropped central is forgotten only when a count no longer
lists it. A takeover is not a `connection_lost()` (the board never stands
without a central): sessions get `central_dropped(peer)` instead, and the
Shiny Wall keeps its LEDs. Mobile apps have no takeover (docs/mobile-parity.md).

### dbus_fast gotcha

`ble/gatt.py` must NOT use `from __future__ import annotations` —
dbus_fast reads D-Bus signatures from live method annotations at
decoration time and breaks with postponed evaluation.

### Board-local roles & colours — THE gotcha

Role ids in climb frames (`p{placement}r{role}`) are board-local:
Kilter Original 12-15, Kilter Homewall 42-45, Aurora-family boards 1-4,
Tension Board 2 (product 5) 5-8. Colours come from each board's own
`placement_roles.led_color`; Kilter deviates from the Aurora-family
default (middle=cyan `00FFFF`, finish=magenta `FF00FF`, foot=orange
`FFA500`), So iLL too (middle=magenta, finish=white, foot=cyan).
`role_colors.RoleColorResolver` inverts the wire colour back to a role
per board and API level.

### Kilter specifics

Two layouts: original (layout 1, product 1, default size 10 = 12x12
with kickboard) and homewall (layout 8, product 7, default size 21 =
10x10) — ids mirror CruxCoach's `BoardConstants.KILTER_*`.
`leds_per_hold=2` (only board with 2; affects API-level-2 power budget).
Advertised name `Kilter Board#0001@3` parses under both scanner schemes;
CruxCoach treats kilter as the fallback brand for unmatched Aurora names.
Only size 10 has a board image (composited from the KilterSimulator's
bolt-ons + screw-ons layers); other sizes fall back to hold dots.

### MoonBoard specifics

NUS-only GATT (no discovery service), advertised name is the bare
"MoonBoard". ASCII frames `l#S0,P1,E197#`; serpentine strip arithmetic
is generalised over grid_rows (18 standard, 12 Mini 2020 — Mini wiring
is the BoardSesh-extrapolated assumption, real-hardware capture still
pending). `MoonSession.switch_variant` still does an in-place decoder
swap + state clear (kept and unit-tested), but the GUI no longer drives it
directly — runtime switching goes through the unified board bar (below).

### Live board switching (GUI) — ONE persistent root

Both GUI panels show a `render/switching.BoardBar` (Board / Layout / Size
dropdowns); `selection.py` holds the Tk-free cascade rules (board→default
layout+size, layout→default size, MoonBoard carries no size). A pick can
change the BLE name, GATT profile AND renderer type, so there is no
in-place swap.

`main._run_gui` is the controller: it creates a **single `tk.Tk()` root**
for the whole session and runs ONE `mainloop()`. The GUIs are *panels*
(`session.create_panel(parent, …)`) built into that root, not windows.
A board-bar pick calls the controller's `switch()`, which `teardown()`s
(stop the BLE peripheral — joins its thread so no more `root.after()`
updates are queued — then destroys the root's child widgets) and
`build()`s the new session + panel + `BLEPeripheral`. The root and its
interpreter survive every switch.

This replaced an earlier per-switch `tk.Tk()` recreate that crashed Tcl
(`async handler deleted by the wrong thread`): the BLE thread queues canvas
updates via `root.after()`, and destroying the root underneath them frees
Tcl handlers off-thread. `_apply_holds` also guards `tk.TclError` for any
update racing a teardown. `--headless` has no bar (single board per
process; `create_renderer` builds the stdout renderer). The cascade logic
is unit-tested (`tests/test_selection.py`); the live BLE/Tk path is
manual-only (no adapter/display in CI).

### LED map semantics (aurora)

Decode side: `leds JOIN holes` per `product_size_id` (layout-independent,
like the physical controller). Encode side (tests/mock client):
`placements JOIN leds ON hole_id` filtered by layout + size — the same
join as CruxCoach's `getPlacementLedMap`.

### Shiny Wall specifics

Protocol source: the official app's BLE code (CruxCoach run folder,
APP-BEHAVIOUR-REPORT / CONTRACTS §3), confirmed by a capture of the official
app 1.1.7 against this simulator (28/29 Nov 2026); no wall or firmware exists
to capture. The earlier draft `.c0+c1+….` was wrong — the vector is `+` + one
digit per hold + `.`, after a separate `-`. Vector codes: `--shiny-scheme
official` (default) 1 start, 2 hand, 3 foot, 4 top, as captured and matched
hold by hold against the catalogue (tests/test_shinywall_scheme.py);
`legacy` 2/4/6/8 is the older app-1.1.4 reading that CruxCoach 0.2.5 sends.
The decoded state is index -> role in both schemes (accepted unknown digit d
= 10 + d), so colours/letters never depend on the digit. `ble/gatt.py` sets a `CURRENT_WRITE`
context var (type/MTU/offset/peer) around the write callback; the session
reads it for its `RX …` lines. `ble/att_log.py` sniffs the HCI monitor
channel (`--att-log`, default on for Shiny) because BlueZ answers MTU,
discovery and requests for missing attributes without D-Bus. Firmware
assumptions with a flag: lenient length, unknown codes, LEDs kept after
disconnect, MTU, processing delay, "OK" notify. Without a flag: a partial
message is kept across writes and `-` always clears (aborting it). The
mobile `ShinyWall` decoder in `mobile/shared/protocols.js` must stay
byte-identical in behaviour (conformance traces from `tools/mobile_fixtures.py`).
Hold positions and counts come from `data/shinywall_geometry_v1.json`
(derived number table CruxCoach's Shiny Wall support uses; keep registry hold counts
equal to it — a test checks); indices without a hold are not drawn and log
`ABSENT` when lit. `*<r><id>.` (route editor: role 0 off, 1 start, 2 hand,
3 foot, 4 top) changes the wall shared by all centrals; `*@.` (disco) and
`*a/b/….` (games) are logged only. Connection mode defaults to `takeover`
(see "Connection modes"); `--shiny-on-disconnect` only acts when the last
central leaves, which a takeover never causes.

### Decoder details

An empty Aurora ONLY packet (CruxCoach `encodeClear()`) fires
`on_message([])` so the board clears. API level 2 = 2 bytes/LED, 10-bit
position, 2-bit channels, 18 W power budget; keep @3 the default.
MoonBoard frames may arrive split across ≤20-byte writes; the parser
state machine mirrors BoardSesh's C++ (`~D` config = aux LEDs above
holds, skipped for finish holds).

## Data provenance

- `data/shinywall_geometry_v1.json`: copied byte-identical from the CruxCoach
  Shiny Wall work (derived from the official app's rendering code + public
  catalogue; numbers and hold names only, no images/routes/user data).

- `data/{tension,grasshopper,decoy,soill,touchstone}.sqlite3` + their
  assets: generated by `tools/build_data.py <source-root>` from a local
  RE workspace (official per-brand APK extracts). Copied verbatim from
  AuroraSimulator.
- `data/kilter.sqlite3`: `tools/trim_kilter_db.py <full-kilter-db>`
  (source: KilterSimulator's data/db.sqlite3), restricted to products
  1+7 / layouts 1+8. Kilter's older schema lacks `placements.set_id`;
  the trim derives it via `holds.set_id`.
- `assets/moonboard/`: photos + coordinate maps. MUST stay byte-identical
  to CruxCoach's bundled `board_images/moonboard_*.{webp,json}` — the app
  renders the overlay against those exact coord maps, so an out-of-sync map
  here misplaces the simulator's hold circles even though decoding is
  correct. (A stale MoonSimulator-era map for 2017/2019/mini caused exactly
  that; re-synced from the CruxCoach 0.2.0 assets.)
- Test fixture values (LED counts, placement->LED samples, role tables,
  edges) were verified against those DBs and CruxCoach 0.2.0's
  BoardConstants. Do NOT commit absolute paths to any workspace.

## Conventions

- Code + comments English; README English.
- Single responsibility per module; max ~500 lines per file; thread
  safety via `threading.Lock`.
- Type hints throughout; Python 3.10+.
- Conventional commits; published at
  codeberg.org/CruxCoach/BoardSimulator (SSH remote `origin`, branch
  `main`).
- Unit tests must run without root/adapter; real-device BLE verification
  is manual and must not be claimed as tested.
