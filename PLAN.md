# Plan

Goal: a technology demo for Hubble Network showing that embedded observability works over
a one-way, opportunistic, 13-byte link. Data goes to **Hubble Dash** (raw packets) and to
**Spotflow** (logs and metrics, through a bridge in this repo).

## Decisions

| Decision | Choice | Why |
| --- | --- | --- |
| Zephyr | TI `simplelink-zephyr` `v3.7.0-ti-9.10.04` | Only Zephyr with a BLE controller for cc23x0; proven on this board in earlier CC2340 work. The GA tag `v3.7.0-ti-1.00.00_ga` fixes a systimer wraparound bug that matters for a beacon running for days, and is evaluated as a separate measured step |
| Hubble SDK | `v3.1.0`, mbedtls backend | Current release; CI-tested on Zephyr 3.7 LTS |
| Network | Hubble **production** (trial org), no phone | Org has `limited_to_env_sandbox: false`, so crowdsourced gateways deliver payloads |
| Key and counter | AES-256-CTR, `DEVICE_UPTIME` | No clock and no time sync. The backend matches a pool of 128 EID counters |
| Payload cadence | 120 s | 1024 sequence numbers per 24 h EID period; 120 s uses 720 |
| Flashing | DSLite (UniFlash) + `.ccxml`, SWD mode 2 | Proven on this board; `west flash` needs TI's OpenOCD build |
| Bridge host | systemd service on an always-on Debian host (`tools/deploy_bridge.sh`) | Spotflow times metrics by ingestion, so data has to reach it when Hubble does, not after a trip |
| Delivery in the demo | Crowdsourced only | The demo must work over the real network. The Mac gateway (`bridge.py --gateway`) is for troubleshooting, never part of the demo |
| Device logs | Errors and warnings as Spotflow compact logs (format string offset + 8 argument bytes), every other payload, each repeated 72 times | Compact logs need no string table in the bridge: Spotflow formats from the ELF it already has. The crowdsourced rate allows a handful of lines a day, so nothing below warning |
| Bridge logs | The device's own boot, heartbeat and crash report lines rebuilt from the payloads as compact logs (labels `gateway` on heartbeats); what only the bridge knows (symbolication, error count going up, late delivery) as text with printf template and values | Spotflow then shows what the device's console printed, as the SDK would have sent it. A line with a value the payload lacks falls back to a template with that value null |
| Demo log content | Simulated sensor faults (`src/demo_faults.c`), random, mean 4 h, and on button 2 | The board has no sensor; the lines look like a field device's so the Spotflow UI has something real-looking to show |
| Fallback gateway | `hubblenetwork ble scan --ingest` on a laptop | Troubleshooting only. Not used while measuring coverage, because it would contaminate the numbers |

## Phases

| Phase | Work | Done when | Status |
| --- | --- | --- | --- |
| 0. Bring-up | Workspace, device registration, minimal heartbeat firmware, flash, local decode, coverage logger | Packet from production network visible in Hubble; a few hours of delivery and delay numbers | **done**: crowdsourced delivery confirmed, about one heartbeat an hour |
| 1. Firmware | Crash capture (fault context in RAM that survives a reset, re-sent after reboot), tokenized event logs, stack headroom, error counters, sequence/EID persistence in flash, button fault injection, LED, TX power, PM back on, RAM/flash report | All message types decode on the Mac | **in progress** (build 7): persistence, crash capture, stack headroom, error count, buttons and LED done; errors and warnings relayed as compact logs. PM to do |
| 2. Bridge | Follow Hubble packet stream, decode, symbolicate PC/LR with the ELF, publish to Spotflow (MQTT, CBOR as the device SDK would), terminal live view | Crash shows up symbolicated in Spotflow | **done**: `tools/bridge.py` publishes to Spotflow, with this Mac as an optional gateway. Spotflow symbolicates the button 1 crash to `sensor_apply_calibration` ← `handle_buttons` ← `main`; `tools/flash.sh` uploads the symbol file |
| 3. Polish | README, DEMO.md script, multi-hour soak | Demo runnable from the docs | |

## Open risks

- **Coverage.** Delivery depends on gateway density at the location. Phase 0 measured
  about one payload an hour in Prague, so the demo shows what arrived over hours rather
  than a crash triggered on stage.
- **Nonce reuse.** Builds 1 and 2 restarted the EID counter and sequence number at 0
  on every boot. From build 3, `src/nonce.c` persists both; from build 7 a device with no
  stored state starts at a random counter and logs a warning, and a reflash's counter
  skip is saved at boot. The SDK reduces the counter modulo 128, so nonces repeat after
  128 counters whatever the firmware does: 128 days without reboots, or sooner if the
  device reboots a lot (a counter lasts about 38 boots). A full wipe (`NO_RESTORE=1
  tools/flash.sh`) loses the state, so the device should be re-registered afterwards.
- **Sparse network delivery (2026-10-21).** Build 1 (0 dBm, 1000 ms) gave zero
  crowdsourced packets in about 16 h indoors by a window in Prague. Build 2
  (+8 dBm, 250 ms) was heard twice in about 2 h: once at the same spot (10:51, RSSI −101,
  gateway ~70 m away, reported by two gateways in the same second) and once in a busy
  public place (11:13, RSSI −64), the only one in about 45 min there. Gateway to API took
  42–47 s. With about one heartbeat an hour getting through, a crash sent live over the
  crowdsourced network may take an hour or more to show up.

## Measured

- **Flashing wipes the storage partition.** DSLite always does a chip erase first. Its
  "retain sectors specified in CCFG" mode fails on this part ("Timeout when waiting for
  SEC-AP RX data"), even with the retain bit already set in the CCFG on the chip. So
  `tools/flash.sh` reads the storage back first, programs it again with the image, and
  adds a marker that makes the firmware skip two EID counters. Reading the backup resets
  the board, and the old firmware's last boot can then use nonces the backup misses; two
  counters is the most it can get through. DSLite's memory `--range` length counts 32-bit
  words.
- **Live path latency.** With `tools/bridge.py --gateway`, a crash report reached the bridge
  0.2 s after the fault: the Mac hears the advertisement, Hubble's decode endpoint
  decrypts it, the bridge symbolicates and publishes. The crowdsourced path adds the wait
  for a passing gateway (about an hour in Prague) plus 42-47 s inside Hubble.
- **Synthetic coredump.** The bridge's coredump (Zephyr format, PC and LR, no memory) loads
  in Zephyr's `coredump_gdbserver.py`, and GDB unwinds it against the ELF to the faulting
  function and its caller.
- **Spotflow analysis** runs when a coredump arrives, and only if the symbol file is
  already there. A coredump that arrived first keeps a basic analysis (registers only)
  until an analysis is started again with the symbol file (`start-analysis` in the
  Management API).
- **Spotflow timestamps (2026-10-21).** Spotflow files every event and metric under the
  time it was ingested. A log can also carry `deviceTimestampMs` (CBOR key 7), which
  Spotflow stores on the event but does not file it under; metrics and coredumps have no
  such field, and a metric sent with key 7 still lands at ingestion time. The bridge
  sets key 7 to the time the gateway heard the packet, and a log published more than
  5 min late also says when and where in its text. So data replayed after a trip shows
  in Spotflow at replay time: logs keep the right time inside them, metric charts don't.
- **Hubble keeps packets for 30 days** (API docs), indexed by when the network received
  them, so a gateway's late batch upload still turns up in a replay. Pages hold up to
  1,000 packets. Crowdsourced packets reached the API up to 91 min after a gateway heard
  them (11:36 heartbeat on 2026-10-21), not only the 42–47 s measured first.
- **Compact logs over Hubble (2026-10-23, build 6).** A simulated fault logged on battery
  at 11:03, 2 min after boot, reached Spotflow over the crowdsourced network at 11:30
  (heard 11:30:11, the only log among 3 packets delivered while away). Spotflow resolved
  the body, the template and both values (including a negative `%d`) from the build-6 ELF
  via the session's build ID. It accepted the text label `source` in `compactLabels`
  (key 49), and shows the bridge's estimate of when the line was logged (boot start
  from the heartbeat, plus the line's uptime) as Device Timestamp.
- **TX power** goes through `LL_EXT_SetTxPowerDbm()` called directly. TI's controller
  answers both HCI opcodes for it (0xFC2F, 0xFC01) with Unknown HCI Command. Same
  position, Mac as receiver: −20 dBm gave a median RSSI of −63, +8 dBm gave −34.
- **Kconfig default changes need a pristine build** (`west build -p`). An incremental
  build keeps the old `.config` values.
