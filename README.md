# Embedded observability over Hubble Network

A TI **LP-EM-CC2340R53** running Zephyr reports its own health (uptime, reboots and their
causes, supply voltage, temperature, stack headroom), its crashes and its error and
warning logs through
[Hubble Network](https://hubble.com)'s production BLE network. There is no connection,
no pairing, no phone and no IP. The device broadcasts 13 encrypted bytes, any Hubble
gateway that passes by forwards them, and the data arrives in Hubble's cloud.

The point: observability still works when the link is one-way, opportunistic and
13 bytes wide.

```
CC2340R53 (Zephyr)              Hubble                          this repo                 viewers
13 B encrypted BLE adverts ──►  production gateways ─► cloud ─► tools/ (decode,      ─►  Hubble Dash (raw)
heartbeat / crash / log         (crowdsourced)                  symbolicate, bridge)      Spotflow (logs, metrics)
```

**Status: working end to end over the crowdsourced network (verified with build 6).** Heartbeats, crash
reports and error and warning logs reach Spotflow as metrics, symbolicated coredumps and
compact logs, through a bridge running around the clock on an always-on host. In Prague, passing
gateways deliver roughly one payload an hour, more in busy places. Still to do: power
management back on, and the demo script and a multi-hour soak. See [PLAN.md](PLAN.md).

## Layout

```
app/            Zephyr application
  src/telemetry.c   the 13-byte protocol encoder (see PROTOCOL.md)
  src/beacon.c      Hubble SDK + Bluetooth advertising
  src/boot_info.c   boot count, reset cause, supply voltage, die temperature
  src/crash.c       fault capture, kept through the reset and moved to flash
  src/nonce.c       persisted EID counter and sequence: no AES-CTR nonce reuse
  src/store.c       NVS records in the storage partition
  src/health.c      error-log count and stack headroom
  src/log_relay.c   errors and warnings queued for the air as Spotflow compact logs
  src/demo_faults.c simulated sensor faults, so the demo has errors and warnings to show
  src/build_id.c    Spotflow build ID descriptor, patched after linking
  boards/           per-board resources and flash layout
tools/
  register_device.py  register a device with Hubble, write its key for the build
  flash.sh            flash through the XDS110 with TI DSLite, keeping the storage
  cc2340r53_xds110.ccxml  DSLite target configuration for flash.sh
  build_id.py         patch or read an image's Spotflow build ID
  spotflow_symbols.py upload a build's ELF to Spotflow as a symbol file
  bridge.py           Hubble -> Spotflow: logs, metrics, coredumps; optional gateway
  spotflow.py         Spotflow ingestion: CBOR messages and MQTT, as the device SDK sends
  deploy_bridge.sh    install the bridge as a systemd service on an always-on host
  console.py          device console with host timestamps
  coverage.py         follow Hubble's packet stream, log and report delivery
  protocol.py         decoder for the over-the-air protocol
  hubble_api.py       minimal Hubble Platform API client (stdlib only)
zephyr/         makes this repository a Zephyr module, to hook the build ID patch in
west.yml        pins TI's simplelink-zephyr and the Hubble Device SDK
```

## Prerequisites

- An **LP-EM-CC2340R53** LaunchPad and a TI **XDS110** debug probe (for example the
  LP-XDS110): the board has no onboard debugger.
- **Zephyr SDK 0.16.8** (the Zephyr 3.7 tree pins it).
- **`crc_tool`**: the cc23x0 build has a mandatory post-link step that writes CRCs into
  CCFG; the boot ROM refuses an image without them.
  `pip install lief && pip install --no-deps ti-simplelink-crc-tool`
- **TI UniFlash** for flashing (provides DSLite).
- A **Hubble** organization ID and API token.
- For the bridge, a **Spotflow** workspace: its ID, a device ingest key, and a workspace
  API key with the Firmwares and Symbol files write scopes (for the symbol upload
  `flash.sh` runs; `NO_SYMBOLS=1` skips it).

## Set up

This repository is a west manifest repository; its parent directory is the workspace.

```sh
mkdir hubble-ws && cd hubble-ws
git clone <this repo> hubble_demo
python3 -m venv .venv && .venv/bin/pip install west
.venv/bin/west init -l hubble_demo && .venv/bin/west update
.venv/bin/pip install -r zephyr/scripts/requirements-base.txt pyhubblenetwork lief "paho-mqtt>=2,<3"
.venv/bin/pip install --no-deps ti-simplelink-crc-tool
export PATH="$PWD/.venv/bin:$PATH" ZEPHYR_SDK_INSTALL_DIR=~/zephyr-sdk-0.16.8
```

Put the Hubble credentials in `.env`, either in the workspace or in this repository. It is
gitignored:

```
HUBBLE_ORG_ID=...
HUBBLE_API_TOKEN=...
SPOTFLOW_INGEST_KEY=sf_ikv1_...    # for tools/bridge.py
SPOTFLOW_API_KEY=sf_wkv1_...       # for tools/spotflow_symbols.py
SPOTFLOW_WORKSPACE_ID=...
BRIDGE_HOST=admin@...              # optional: tools/flash.sh copies ELFs to the bridge host
BRIDGE_LOCATION=lat,lon            # optional: where bridge.py --gateway reports itself
```

`BRIDGE_HOST` also means the bridge runs there: a local `bridge.py` then refuses to
publish (`--dry-run` still works), since two bridges would publish everything twice.

## Register, build, flash

```sh
cd hubble_demo
python tools/register_device.py hubble-obs-01     # once per physical board
cd ..
west build -b lp_em_cc2340r53 hubble_demo/app -d build/obs
hubble_demo/tools/flash.sh build/obs
```

`flash.sh` keeps the device's storage (boot count, nonce state, last crash) across the
chip erase, and flashes nothing if it cannot back the storage up first (`NO_RESTORE=1`
wipes it instead; re-register the device afterwards). It also archives the ELF under `firmware/build-<n>/` by the build number in
`app/Kconfig` (`CONFIG_APP_FW_BUILD_ID`). Bump that number for every image you flash:
crash reports name it, and the bridge symbolicates with the ELF archived under it.

Registration creates the device in Hubble as AES-256-CTR with the `DEVICE_UPTIME` counter
source, so the device needs no clock and no time sync. It writes the key to
`app/device.conf` and `devices/<name>.json`, both gitignored, and the build picks it up
automatically.

## Watch it

```sh
python hubble_demo/tools/console.py --log hubble_demo/logs/console.log   # device console
hubblenetwork ble scan --key <base64 key> --counter-mode device_uptime  # decode locally
python hubble_demo/tools/coverage.py                                    # cloud packets, live
python hubble_demo/tools/coverage.py --report                           # delivery summary
```

## Bridge to Spotflow

```sh
python hubble_demo/tools/bridge.py              # whatever Hubble's network delivers
python hubble_demo/tools/bridge.py --gateway    # and this Mac as a gateway: seconds, not hours
```

As a gateway, the bridge reports a location with each advertisement it forwards: give it
with `--location lat,lon` or `BRIDGE_LOCATION` in `.env`.

The bridge turns each payload into what the Spotflow device SDK would have sent: one
Spotflow session per device boot, heartbeat fields as metrics (`battery_mv`,
`temperature_c`, `stack_headroom_bytes`, `error_count`, `crash_count`, `hubble_rssi_dbm`)
plus logs, and each crash as a coredump with the PC and LR. The Spotflow device ID is the
Hubble device name.

To symbolicate a crash, Spotflow needs the image's ELF as a symbol file. It matches the
file to the coredump by the build ID that `tools/build_id.py` patches into every image.
`tools/flash.sh` uploads the ELF before flashing (`tools/spotflow_symbols.py <n>` does it
by hand, under firmware "Hubble observability demo", version `build-<n>`). Spotflow then
analyses each coredump as it arrives: a stack trace from the PC and LR, plus an AI
summary. That summary has no memory to look at, only the code, so it can guess wrong
about the cause: for the button 1 fault it blames a NULL pointer. `--dry-run` decodes
and prints without publishing.

## Logs

A log line costs a whole 13-byte payload, and the crowdsourced network delivers about
one payload an hour, so the device sends only its errors and warnings, and sends no
text. It sends Spotflow **compact logs**: where the format string sits in the ELF, plus
the raw arguments. Spotflow formats the line from the ELF that `tools/flash.sh` uploads,
picked by the build ID the bridge sends at the start of each session.

| Log | From | In Spotflow as |
| --- | --- | --- |
| Errors and warnings from any module (`src/log_relay.c`) | device, payload type 0x03 | compact, the device's own format string and arguments |
| Boot line `%s build %u, boot %u, reset: %s, crashes %u` | rebuilt by the bridge from the first heartbeat of a boot | compact, the device's own format string |
| Heartbeat line `heartbeat: up %us boot %u bat %umV …` | rebuilt from each heartbeat; label `gateway` | compact, the device's own format string |
| Crash report line `crash report: boot %u build %u reason %u pc … lr …` | rebuilt from each new crash report | compact, the device's own format string |
| Symbolicated crash, error count going up | the bridge | text with its printf template and values |

The rest stays on the device's console: info and debug lines, and the kernel's fatal error
dump, which the crash report and coredump carry instead.

A line goes as text with template and values instead of compact when Spotflow could not
format it from the ELF: arguments beyond the 8 bytes a payload carries (shown as `?`), a
value the payload lacks (the heartbeat's thread name shows as `?`), or a `%s` string built
at run time.

Each error or warning waits in a queue of 8 that survives a crash (in RAM a reset keeps)
and a power cut (copied to flash). It takes every other payload and goes out 72 times,
for about a 90% chance of delivery at one payload an hour: a handful of lines a day,
typically an hour or more after they happened. Spotflow shows both times: Device
Timestamp is when the line was logged, Timestamp when it arrived.

For the demo, `src/demo_faults.c` logs a random fault of a simulated sensor subsystem
(an SHT4x that does not ACK, a CRC mismatch, crystal drift, a supply sag…) every 2 to 6
hours, and on **button 2**. `CONFIG_APP_DEMO_FAULTS=n` turns it off. Payload layout:
[PROTOCOL.md](PROTOCOL.md).

`--replay 14d` sends what Hubble's network delivered while the bridge was not running,
for example while the device travelled. Hubble keeps 30 days, and anything already
published is skipped. Spotflow files replayed data under the time of the replay: each
log still carries when it happened (as `deviceTimestampMs`, and in the text of the
bridge's own lines when they are late), but metric charts show the whole trip at once. For charts that follow the
trip, keep the bridge running on a machine that stays online:

```sh
hubble_demo/tools/deploy_bridge.sh admin@bridge-host      # Debian: systemd service hubble-bridge
ssh admin@bridge-host journalctl -u hubble-bridge -f      # follow it
```

The deployed bridge runs as system user `hubble-bridge` from `/opt/hubble-bridge`, reads
Hubble's packet stream (no `--gateway`) and takes over the bridge state, so no other
bridge should publish while it runs. Its output goes to the system journal, failures
(`!` lines) as warnings, where a log collector such as spotflowd picks it up. With `BRIDGE_HOST` in
`.env`, `tools/flash.sh` copies each new build's ELF to it before flashing.
