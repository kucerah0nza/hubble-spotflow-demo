# Embedded observability over Hubble Network

A TI **LP-EM-CC2340R53** running Zephyr reports its health, crashes, and error and warning
logs through [Hubble Network](https://hubble.com)'s production BLE network. No connection,
no pairing, no phone, no IP: the device broadcasts 13 encrypted bytes, and any Hubble
gateway that passes by forwards them. A bridge then publishes them to
[Spotflow](https://spotflow.io) as logs, metrics and coredumps.

```mermaid
flowchart LR
    device["CC2340R53<br/>Zephyr + Hubble SDK"]

    subgraph hubble["Hubble Network"]
        gateways["Gateways<br/>crowdsourced or your own"]
        cloud["Hubble cloud<br/>decrypts, keeps 30 days"]
    end

    subgraph host["Bridge host"]
        scanner["--gateway<br/>this machine's Bluetooth"]
        bridge["tools/bridge.py<br/>decode, deduplicate, map"]
        firmware[("firmware/<br/>build-n/<br/>zephyr.elf<br/>build_id")]
    end

    spotflow["Spotflow<br/>logs, metrics, coredumps"]

    device -- "13 B encrypted BLE adverts" --> gateways
    gateways --> cloud
    cloud -- "packet stream" --> bridge
    bridge -- "CBOR over MQTT" --> spotflow
    firmware -- "format strings, symbols, build ID" --> bridge

    device -. "BLE, optional" .-> scanner
    scanner <-.->|decode endpoint| cloud
    scanner -.-> bridge
```

The dotted path is for testing: with `--gateway`, the bridge also listens over Bluetooth
itself, so packets arrive in seconds instead of whenever a gateway passes by.

**Status:** working end to end over the crowdsourced network (build 6). In Prague, passing
gateways deliver about one payload an hour. To do: power management, demo script, soak
test. See [PLAN.md](PLAN.md).

## What the device sends

Every 2 minutes, one 13-byte payload ([PROTOCOL.md](PROTOCOL.md)):

- **Heartbeat:** uptime, boot count, reset cause, supply voltage, die temperature, stack
  headroom, error count, crash count, firmware build.
- **Crash report:** PC, LR and reason of the last crash, repeated for as long as the
  device runs, so one gets through.
- **Log line:** an error or warning as a Spotflow compact log (format string offset plus
  8 bytes of arguments, no text). Each line is repeated 72 times, so expect a handful a
  day, an hour or more after they happened.

For the demo, **button 1** crashes the device, and `src/demo_faults.c` logs a simulated
sensor fault (an error or a warning) on **button 2** and every 2 to 6 hours.
`CONFIG_APP_DEMO_FAULTS=n` turns that off. The board has no real sensor.

## You need

- An LP-EM-CC2340R53 and a TI XDS110 probe (the board has no onboard debugger).
- Zephyr SDK 0.16.8 and TI UniFlash (for DSLite).
- A Hubble organization ID and API token; for the bridge, a Spotflow ingest key.

## Set up

This repository is a west manifest; its parent directory becomes the workspace.

```sh
mkdir hubble-ws && cd hubble-ws
git clone https://github.com/kucerah0nza/hubble-spotflow-demo.git hubble_demo
python3 -m venv .venv && .venv/bin/pip install west
.venv/bin/west init -l hubble_demo && .venv/bin/west update
.venv/bin/pip install -r zephyr/scripts/requirements-base.txt pyhubblenetwork lief "paho-mqtt>=2,<3"
.venv/bin/pip install --no-deps ti-simplelink-crc-tool    # writes the CCFG CRCs the boot ROM checks
export PATH="$PWD/.venv/bin:$PATH" ZEPHYR_SDK_INSTALL_DIR=~/zephyr-sdk-0.16.8
```

Put credentials in `.env`, in the workspace or this repository (gitignored):

```
HUBBLE_ORG_ID=...
HUBBLE_API_TOKEN=...
SPOTFLOW_INGEST_KEY=sf_ikv1_...
BRIDGE_HOST=admin@...        # optional: the server running the bridge
BRIDGE_LOCATION=lat,lon      # optional: where bridge.py --gateway reports itself
```

## Register, build, flash

```sh
python hubble_demo/tools/register_device.py hubble-obs-01   # once per board
west build -b lp_em_cc2340r53 hubble_demo/app -d build/obs
hubble_demo/tools/flash.sh build/obs
```

- Registration writes the device key to `app/device.conf` and `devices/<name>.json`
  (both gitignored); the build picks it up.
- `flash.sh` keeps the device's storage (boot count, nonce state, last crash) across the
  chip erase, and archives the ELF under `firmware/build-<n>/`. `NO_RESTORE=1` wipes the
  storage instead; re-register the device afterwards.
- Bump `CONFIG_APP_FW_BUILD_ID` in `app/Kconfig` for every image you flash, and upload
  `firmware/build-<n>/zephyr.elf` to Spotflow before it can crash
  ([Firmware Management](https://docs.spotflow.io/fundamentals/firmware-management)).

## Watch it

```sh
python hubble_demo/tools/console.py --log hubble_demo/logs/console.log   # device console
python hubble_demo/tools/coverage.py                                    # packets reaching Hubble
python hubble_demo/tools/coverage.py --report                           # delivery summary
```

## Bridge to Spotflow

```sh
python hubble_demo/tools/bridge.py --dry-run    # decode and print only
python hubble_demo/tools/bridge.py              # publish what Hubble delivers
python hubble_demo/tools/bridge.py --gateway    # also listen on this Mac: seconds, not hours
python hubble_demo/tools/bridge.py --replay 14d # catch up on what arrived while it was off
```

Spotflow files metrics under the time they arrive, so for charts that follow the device,
run the bridge on an always-on server:

```sh
hubble_demo/tools/deploy_bridge.sh admin@bridge-host      # systemd service hubble-bridge
ssh admin@bridge-host journalctl -u hubble-bridge -f
```

With `BRIDGE_HOST` set, `flash.sh` copies each new ELF to the server, and a local bridge
only runs with `--dry-run`, so nothing is published twice.

What Spotflow receives, in one Spotflow session per device boot:

| Payload | In Spotflow |
| --- | --- |
| Heartbeat | Metrics `battery_mv`, `temperature_c`, `stack_headroom_bytes`, `error_count`, `crash_count`, `hubble_rssi_dbm{path}`, `uptime_ms`, and `boot_reset{reason}` once per boot. Plus the device's boot and heartbeat log lines |
| Crash report | A coredump with PC and LR, which Spotflow symbolicates, and a crash log line |
| Log line | The device's error or warning as a [compact log](https://docs.spotflow.io/guides/mqtt/compact-logs-protocol-format), formatted by Spotflow from the ELF |

A packet heard by two gateways, or a report the device repeats, is published once.

## Layout

| Path | What |
| --- | --- |
| `app/src/telemetry.c` | Encodes the 13-byte payloads |
| `app/src/beacon.c` | Hubble SDK and BLE advertising |
| `app/src/crash.c` | Captures a fault and keeps it through the reset |
| `app/src/log_relay.c` | Queues errors and warnings for the air |
| `app/src/nonce.c` | Persists the EID counter so a reboot doesn't reuse encryption nonces |
| `app/src/boot_info.c`, `health.c` | Boot count, reset cause, voltage, temperature, stack, errors |
| `app/src/demo_faults.c` | Simulated sensor faults |
| `tools/` | Registration, flashing, console, coverage, and the bridge |
| `west.yml` | Pins TI's simplelink-zephyr and the Hubble Device SDK |
