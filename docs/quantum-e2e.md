# Quantum Board simulator E2E

The simulator is an independent target for CruxCoach's Quantum scanner,
transport and renderer, and for the official eWalls app (2.0.14 from static
analysis, 2.6.5 also on a phone). It renders the five original model images
bundled in eWalls 2.0.14.

## Start and connect

```bash
sudo venv/bin/python main.py --board quantum --layout xl
```

CruxCoach should discover `QB_020000000001` (`QBB_…` for Belay), inspect GATT,
select `0000fff2-0000-1000-8000-00805f9b34fb`, subscribe to `fff1`, read state
at `fff4` and parse the 41-byte model identity from `fff5`, all below the
current `ffe0` service (`fff0` remains the app's legacy fallback). The
characteristic properties and payload formats come from the eWalls 2.0.14
application, not from a capture of physical Quantum hardware.

From a second BLE adapter or host:

```bash
venv/bin/pip install bleak
venv/bin/python tests/test_ble_mock_client.py quantum
```

The GUI uses model-specific public diode metadata (XL 657, L 549, M 432,
S Fitness 252, Belay 1264) on the corresponding original square image. Its
overlay transform is bytecode-recovered from eWalls 2.0.14 rather than inferred
from the pixels. Catalog types are XL=`big`, L=`medium`, M=`small`, S
Fitness=`xsmall`, Belay=`belay`.

## Automated contract

```bash
venv/bin/python -m pytest \
  tests/test_quantum_protocol.py \
  tests/test_quantum_ewalls265.py \
  tests/test_quantum_expiry.py \
  tests/test_quantum_geometry.py \
  tests/test_session.py \
  tests/test_multi_board.py -q
```

This covers byte-identical eWalls 2.0.14 vectors (raw UUID, CRC big-endian,
five-byte route-list request), every current command, one-byte fragmentation,
92-diode multi-chunk messages, CRC rejection/recovery, Modbus exceptions,
reconnect during a partial frame and isolation between sessions. The eWalls
2.6.5 tests pin the captured frames byte for byte (see "Evidence boundary"),
the hold-type layers, the seconds flag, 0x46 and the CRC-order choice. Separate
regressions pin 1.44's CRC little-endian, its 120-diode hold-type chunks, 0x48
and legacy JSON. The expiry tests (see "Route expiry") run on an injected clock
and timer, without sleeping.

By default successful writes update the rendered LEDs and the simulated route
roster. The protocol returns a parser-compatible `fff1` event and an
authoritative `0x47` snapshot for `fff4`; the BLE layer publishes both. A route
uses eWalls' normal-play duration `0xffff`, which is statically recovered from
the application. This is a compatibility model for the app contract, not a
claim that every physical controller emits the same event or timing.

CRC/payload failures and an explicit reject fault profile produce Modbus
exception notifications without changing LED state. Those are deterministic
fault-injection contracts, not claims about malformed-frame firmware behaviour.

## eWalls 2.6.5

Recovered from the Hermes bytecode of eWalls 2.6.5 (`BleProtocolService`,
`singleMode*`) and checked against the capture below.

**Wire.** 2.6.5 keeps 2.0.14's single binary encoder: `01`, command, payload,
big-endian CRC-16/MODBUS (poly `0xA001`) over everything before it, no length
field, raw 16-byte UUIDs. Its `BleCommand` enum is `41`–`47` and `64`–`67`
(`46` CHANGE_ROUTE_COLOR, `66` SET_STEP_HOLDS, the app's middle holds); `48`
stays 1.44-only. On that wire:

| Command | Length | Layout |
|---|---|---|
| `65`/`66`/`67` hold types (`setHoldTypeHolds`) | 10+2N | RGB 2–4, speed u16 BE 5–6 (default 1000), 2N at 7, diodes u16 BE, no UUIDs |
| `41`/`44` (`buildActivate`) | 43+2N | route UUID 2–17, user UUID 18–33, RGB 34–36, duration u16 BE 37–38, flags 39, 2N at 40, diodes |
| `46` (`changeRouteColor`) | 25 | route UUID 2–17, RGB 18–20, duration u16 BE 21–22 |

Every diode list is chunked at 92 (`BLE_MAX_DIODES` for `41`, `44`, `65`–`67`;
the simulator used to assume 1.44's 120 for the hold types). Flag `0x80` in
byte 39 means the duration counts seconds: `routeLightWireSeconds` sends
`clamp(round(minutes·60), 1, 65534)` with the flag, or `0xffff`
(`ROUTE_LIGHT_BOARD_DEFAULT`) without it; the low bits stay enableAnimation.
`46` passes its duration through the same function but has no flag byte.
Decoded actions carry `seconds`; the roster echoes the u16 unchanged.

Hold-type frames have the same layout in 1.44, so only the CRC order tells the
dialects apart. The decoder takes the order that verifies, 2.x first; if both
do (the two CRC bytes are equal), 2.x wins. If neither does, the reply is
exception `03`.

**Play sequence.** In single mode (the roster shows no other user), 2.6.5
plays a route as `44` in `SINGLE_MODE_PLAYER_COLOR` (`#005694`, `00ffff` on
the wire), then `65` with the start holds in `00ff00` and `67` with the finish
holds in `ff0000` (`buildHoldTypeGroups`). For a player with another colour a
`41` first repaints the middle holds in the single-mode colour
(`buildResetGroups`). A route is turned off with `44` in `#000000`. When the
roster shows another user, the single-mode effect repaints the route that
carries its hold types (`holdTypesRouteId`, `needsSolidRepaint`) solid with a
`41` over all its holds (`buildSolidGroups`).

**Replies.** `parseBroadcast` has handlers for `41`/`43`/`44`/`45`/`47`/`64`
and reads `cmd|0x80` as an exception; a `46`/`65`–`67` notification would parse
to null. The simulator ACKs them (state changes, `Quantum ACK` diagnostic),
sends nothing on `fff1` and refreshes the `fff4` `0x47` snapshot, which the
hold types do not change. Whether firmware echoes them is unknown; no echo is
invented. Until 29 Nov 2026 the simulator answered them with exception `03`,
which the app receives as `EXCEPTION_RECEIVED`.

### Hold-type layers

The roster on `fff1`/`fff4` lists route, user, duration and colour per player
and no diodes, so Vector 1 appears there as one player; its 12 diodes (2 green
start, 1 red finish, 9 in the player colour) are on the rendered board. The
layers follow these rules; "code" means the 2.6.5 code shows it, "assumption"
marks the conservative reading where it does not:

| Rule | Basis |
|---|---|
| Hold types are board-wide: one set per type, no player or UUID. | code: the frames carry no UUID |
| A new `65`/`66`/`67` frame replaces that type's set; a full 92-diode frame continues into the next one. A diode has one hold type at a time. | assumption ("SET_…_HOLDS") |
| Each diode shows its last paint: a route paint (`41`/`44`/`48`, any player, any colour) takes its diodes back from the hold types. | code: the solid repaint relies on it |
| Hence `44` in `#000000`, eWalls' turn-off, clears the hold types on that route. | code + rule above |
| `45` clears everything. | code (turn off all) |
| Hold types belong to the route painted last before them; a fresh paint of that route (not a chunk continuation), `42`, `43`, the user's next route in `44` or the route's light time running out clears them. | assumption, following `holdTypesRouteId`: 2.6.5 repaints only the route its hold types are on, so it treats them as gone with that route |
| Another player's route leaves them alone, except on diodes it paints. | code: 2.6.5 repaints its own route when another user appears and has no command that clears them |
| `46` recolours only the route layer; the roster reports the new colour and duration. | assumption |
| Without a route on the board (setter use), hold types stay until `45`, a paint over them or the next set of that type. | assumption |

**Sharing the board with CruxCoach.** Nothing in 2.6.5 makes the board, or
another app's `41`/`44`, clear eWalls' hold types: there is no clear command
for them and the frames name no player. eWalls clears its own: once its roster
view shows the other user, it repaints its route solid with `41` (only when
its colour is the single-mode colour; otherwise it logs "keeps own colour" and
sends nothing). Until then the green/red holds stay lit, and the simulator
keeps them, except on diodes the other route paints.

## Route expiry

A `41`/`44` route carries its light time as u16 big-endian in bytes 37–38:
seconds when flag `0x80` of byte 39 is set (2.6.5 sends
`clamp(round(min·60), 1, 65534)` with it), minutes otherwise (CruxCoach sends
whole minutes without the flag). The simulator turns a roster entry off when
that time is up (`protocols/quantum_timing.py`):

| Case | Simulator |
|---|---|
| Duration `0xffff` (eWalls 2.0.14's normal play, CruxCoach's `activate` default) | Stays lit until removed |
| Duration `0` (sent by neither app) | Stays lit (assumption) |
| Fresh paint `41`/`44` of the route | Starts the time again |
| Chunk continuation (after a full 92-diode frame) | Keeps the first chunk's time |
| `46` | Starts again with its duration, in seconds (assumption) |
| `42`, `43`, `45`, the user's next route in `44` | Forgets the time with the route |
| `47` request, hold types `65`–`67` | Leave the time alone |
| 1.44 frames and JSON | Never expire (no roster) |

When the time is up the route goes out as `42` removes it: its diodes go dark
with the hold types it carries (see "Hold-type layers"), other routes stay lit,
the roster drops it and `fff4` gets the new `0x47` snapshot. `fff1` gets what a
removal of that route sends today: the `43` user-off `01 43 <user> 00 00 00`
(CruxCoach removes its route with `43` and the simulator answers that way) when
it was the user's last route; while the user still has another route (possible
with `41`), `fff1` stays silent as after `42`, because a user-off would report
those routes off too. The log line is
`Quantum route <uuid8> expired after <n>s (user <uuid8>)`; every timed
activation logs `Quantum route <uuid8> expires in <n>s (…)`. The expiry runs on
the BLE event loop like a write, so it never races one. With two Quantum
boards each expires on its own; their shared `fff1` stays suppressed as for
writes. The mobile apps have no expiry (docs/mobile-parity.md).

**Testing against CruxCoach.** CruxCoach reads the controller's auto-off
seconds from `fff5` bytes 39–40 (`parseQuantumControllerMetadata`,
`autoOffSeconds = u16(39)`) and plays a route as one `44` for
`ceil(autoOff/60)` minutes, 31 when the value is 0. The simulator writes 0
there unless told otherwise:

```bash
# CruxCoach plays 1-minute routes; they go out after 60 s
sudo venv/bin/python main.py --board quantum --layout xl --quantum-auto-off 60

# Keep CruxCoach's 31 minutes, run the clock 30x: out after ~62 s
sudo venv/bin/python main.py --board quantum --layout xl --quantum-time-scale 30

# Both: a 1-minute route goes out after 6 s
sudo venv/bin/python main.py --board quantum --quantum-auto-off 60 \
    --quantum-time-scale 10
```

Connect CruxCoach, play a route and watch the log for the `expires in` and
`expired after` lines; CruxCoach should see the `43` on `fff1` or, at the
latest, the shorter roster on its next periodic `fff4` refresh. The time scale
only shortens the simulator's clock; `fff5` and the durations on the wire stay
as sent. eWalls 2.0.14 plays with `0xffff` (statically recovered), so its
routes stay lit; a 2.6.5 route expires when the app sends it a time in seconds
(flag `0x80`).

The roster's u16 per player echoes the duration as sent, not the time left
(CruxCoach names that field `remainingSeconds`); whether firmware counts it
down is unknown, so it is left unchanged.

## Evidence boundary

No physical Quantum Board capture is currently available in this repository.
The evidence is static analysis of eWalls 2.0.14 and 2.6.5 and captures of apps
talking to this simulator.

On 29 Nov 2026 eWalls 2.6.5 on a phone played the benchmark route "Vector 1"
(2 start, 1 finish, 9 other holds) on `--board quantum --layout xl --att-log`:

1. `fff4` read: `01470000`.
2. `fff2`, 67 bytes: `0144d44b3cc3ab864ed58509640b252a17c26f9394da8bd2…`
   (the log cut it there), `44` with 12 diodes; the simulator notified
   `01440100d44b…`.
3. `fff2`, 14 bytes: `016500ff0003e80407da0bc43cc0`: start holds `07da`,
   `0bc4` in `00ff00`, speed 1000.
4. `fff2`, 12 bytes: `0167ff000003e80217f3217f`: finish hold `17f3` in
   `ff0000`.

The simulator then rejected 3 and 4 (`Quantum CRC wire=1.44`, notifications
`01e503`/`01e703`) because it took `65`–`67` for 1.44-only commands with a
little-endian CRC. `tests/test_quantum_ewalls265.py` pins these bytes; frame 2
is rebuilt from its logged prefix. The capture shows what the app sends and
that it takes the simulator's `44` replies; it says nothing about firmware
replies or how firmware clears hold types.

The Nokia bug reports used during development captured traffic to this
simulator. In particular, an ATT `Invalid Handle` in one report describes a
stale simulator/BlueZ handle after its GATT database changed; it is not evidence
about Quantum firmware. Exact controller response choice, latency, expiry and
reconnect behaviour therefore remain unverified hardware details.

The implemented compatibility contract is limited to facts recovered from
eWalls 2.0.14 and 2.6.5: command encodings, the `0xffff` normal-play duration
and 2.6.5's seconds flag, the `fff1` broadcast parser, the readable
`fff4`/`fff5` roles and the frames captured above. The hold-type rules marked
"assumption", the silent `fff1` after hold types and everything about route
expiry (when, what goes out, which `fff1` event) are simulator choices; the
`fff5` auto-off offset comes from CruxCoach's parser, not from a capture.
Modbus exceptions are deterministic simulator fault injection, not a
firmware-behaviour claim.

The original multiplex implementation called the selected session but dropped
its returned GATT updates. That made successful commands illuminate the GUI
while leaving `fff4` at `01 47 00 00` and `fff1` silent. Multiplex mode now
publishes the returned update on the selected board's characteristics.

## Two isolated boards

```bash
sudo venv/bin/python main.py --instances 2 \
  --board quantum --layout xl \
  --second-board quantum --second-layout s
```

Every advertising handle owns a separate session, frame accumulator, route
state and editor state. A partial frame sent to one slot cannot complete in or
mutate the other. `fff4` state and `fff5` identity reads are selected using
BlueZ's requesting-device path, so two Quantum instances remain isolated even
though their UUIDs are identical. BlueZ cannot target one characteristic
notification at only one subscribed central. When both instances share
`fff1`, the simulator suppresses that ambiguous notification rather than leak
one board's roster to its neighbour; each device can still read its own
authoritative `fff4` snapshot. A Quantum board paired with a different profile
has a unique `fff1` and receives normal notifications.

After updating a running simulator, stop the old process completely before
starting the new one so BlueZ unregisters its previous GATT database. Reconnect
the client and rediscover services; toggle client Bluetooth only if its OS kept
stale attribute handles.

## Geometry regeneration

Given the public Quantum SQLite snapshot:

```bash
python tools/build_quantum_geometry.py \
  /path/to/quantum.sqlite3 data/quantum_geometry.json
```

The output must contain only `address16`, `address32`, `kind`, `x` and `y`.
Never add routes, setters, profile paths, images, JWTs or account snapshots.

The five files under `assets/quantum/` are the byte-identical eWalls 2.0.14
`board-small` resources. They are not generated by the geometry tool. Do not
crop or re-encode them without revalidating the overlay transform.
