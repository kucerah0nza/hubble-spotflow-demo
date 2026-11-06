#!/usr/bin/env python3
# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
Measure how well Hubble's production network hears the device: follow the organization's
packet stream, keep this device's packets, decode them and log every one.

    tools/coverage.py                       # follow live, append to logs/packets.jsonl
    tools/coverage.py --report              # summarise logs/packets.jsonl and exit

Three numbers answer "can this demo run live here?":

  delivery   distinct heartbeats received / heartbeats sent. Each heartbeat payload is
             broadcast for CONFIG_APP_PAYLOAD_PERIOD_S, so one gateway pass inside that
             window is enough to count it.
  detection  how long after a heartbeat was first broadcast a gateway heard it, using
             the boot times tools/console.py logged, and the uptime the payload carries.
  pipeline   how long after detection the packet appeared in the API (our poll time
             minus the gateway timestamp). Bounded below by the poll interval.

The stream position is kept in logs/coverage_state.json, so restarting resumes rather
than replaying.
"""

import argparse
import base64
import datetime
import json
import os
import re
import statistics
import sys
import time

from hubble_api import REPO_DIR, HubbleApi, load_env
from protocol import DecodeError, decode

LOGS = REPO_DIR / "logs"
PACKETS = LOGS / "packets.jsonl"
STATE = LOGS / "coverage_state.json"
CONSOLE = LOGS / "console.log"

BOOT_LINE = re.compile(r"^(\S+) \*\*\* Booting Zephyr")


def packet_source(packet):
    """'self' for packets this organization submitted (our laptop as gateway), else 'network'.

    The API attaches a `gateway` block only to self-provided packets. Hubble's own CLI
    ingests with a placeholder location at the North Pole and no gateway context, so that
    is caught by location instead.
    """
    if "gateway" in packet:
        return "self"
    if (packet.get("location") or {}).get("latitude") == 90:
        return "self"
    return "network"


def load_device(name):
    path = REPO_DIR / "devices" / f"{name}.json"
    if not path.exists():
        sys.exit(f"{path} missing - run tools/register_device.py {name}")
    return json.loads(path.read_text())


def boot_times():
    """Host epoch timestamps of every boot seen on the console, oldest first."""
    if not CONSOLE.exists():
        return []
    times = []
    for line in CONSOLE.read_text(errors="replace").splitlines():
        m = BOOT_LINE.match(line)
        if m:
            times.append(datetime.datetime.fromisoformat(m.group(1)).timestamp())
    return times


def sent_at(uptime_s, detected, boots):
    """Best estimate of when a heartbeat was first broadcast, or None if unknown."""
    candidates = [b + uptime_s for b in boots if b + uptime_s <= detected + 60]
    return max(candidates) if candidates else None


def follow(device, poll_floor):
    api = HubbleApi()
    LOGS.mkdir(exist_ok=True)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    token = state.get("token")
    start = state.get("start", time.time() - 3600)
    print(f"# following packets for {device['name']} ({device['device_id']})", file=sys.stderr)

    while True:
        try:
            packets, token_next, retry_after = api.packets(continuation_token=token,
                                                           start=None if token else start)
        except Exception as e:  # network blips must not end a multi-hour measurement
            print(f"# poll failed: {e}", file=sys.stderr)
            time.sleep(30)
            continue

        polled = time.time()
        boots = boot_times()
        for p in packets:
            dev = p.get("device", {})
            if dev.get("id") != device["device_id"]:
                continue
            raw = base64.b64decode(dev.get("payload") or "")
            try:
                msg = decode(raw)
            except DecodeError as e:
                msg = {"type": "undecodable", "error": str(e)}
            detected = float(dev.get("timestamp") or 0)
            record = {
                "source": packet_source(p),
                "detected": detected,
                "polled": polled,
                "rssi": dev.get("rssi"),
                "counter": dev.get("counter"),
                "sequence": dev.get("sequence_number"),
                "network": p.get("network_type"),
                "location": p.get("location"),
                "payload_hex": raw.hex(),
                "msg": msg,
            }
            if msg.get("type") == "heartbeat":
                s = sent_at(msg["uptime_s"], detected, boots)
                record["sent_estimate"] = s
            with PACKETS.open("a") as f:
                f.write(json.dumps(record) + "\n")
            when = datetime.datetime.fromtimestamp(detected).strftime("%H:%M:%S")
            print(f"{when} [{record['source']}] rssi {record['rssi']} seq {record['sequence']} "
                  f"pipeline {polled - detected:.0f}s {json.dumps(msg)}", flush=True)

        if token_next:
            token = token_next
        STATE.write_text(json.dumps({"token": token, "start": start}))
        time.sleep(max(retry_after or 0, poll_floor) if not packets else 1)


def report(device, period_s):
    if not PACKETS.exists():
        sys.exit("no packets logged yet")
    records = [json.loads(line) for line in PACKETS.read_text().splitlines() if line]
    # Our own gateways: the CLI's North Pole placeholder, and where bridge.py --gateway
    # says it is (BRIDGE_LOCATION).
    load_env()
    own_latitudes = {90}
    if os.environ.get("BRIDGE_LOCATION"):
        own_latitudes.add(float(os.environ["BRIDGE_LOCATION"].split(",")[0]))
    own = [r for r in records if r.get("source", "network") == "self"
           or (r.get("location") or {}).get("latitude") in own_latitudes]
    records = [r for r in records if r not in own]
    print(f"excluded     {len(own)} self-provided packets (our laptop as gateway)")
    hbs = [r for r in records if r["msg"].get("type") == "heartbeat"]
    if not hbs:
        sys.exit(f"{len(records)} packets logged, none decodable as heartbeats")

    distinct = {(r["msg"]["boot_count"], r["msg"]["uptime_s"]) for r in hbs}
    first, last = min(r["detected"] for r in hbs), max(r["detected"] for r in hbs)
    span = max(last - first, period_s)
    expected = span / period_s + 1

    detection = [r["detected"] - r["sent_estimate"] for r in hbs if r.get("sent_estimate")]
    pipeline = [r["polled"] - r["detected"] for r in hbs]
    rssi = [r["rssi"] for r in hbs if r.get("rssi") is not None]
    gateways = {(round(r["location"]["latitude"], 3), round(r["location"]["longitude"], 3))
                for r in hbs if r.get("location") and r["location"].get("latitude") is not None}

    def stats(xs):
        if not xs:
            return "n/a"
        xs = sorted(xs)
        return (f"median {statistics.median(xs):.0f}s, p90 {xs[int(len(xs) * 0.9)]:.0f}s, "
                f"max {xs[-1]:.0f}s")

    fmt = "%Y-%m-%d %H:%M"
    print(f"device       {device['name']}")
    print(f"window       {datetime.datetime.fromtimestamp(first).strftime(fmt)} .. "
          f"{datetime.datetime.fromtimestamp(last).strftime(fmt)} ({span / 3600:.1f} h)")
    print(f"packets      {len(records)} received, {len(distinct)} distinct heartbeats")
    print(f"delivery     {len(distinct)}/{expected:.0f} heartbeats "
          f"({100 * len(distinct) / expected:.0f}%) at one per {period_s}s")
    print(f"per hour     {len(distinct) / (span / 3600):.1f} distinct heartbeats")
    print(f"detection    {stats(detection)}  (heartbeat first broadcast -> gateway)")
    print(f"pipeline     {stats(pipeline)}  (gateway -> visible in API)")
    print(f"rssi         {min(rssi)}..{max(rssi)} dBm" if rssi else "rssi         n/a")
    print(f"gateway locs {len(gateways)} distinct (rounded to ~100 m)")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--device", default="hubble-obs-01")
    parser.add_argument("--report", action="store_true", help="summarise and exit")
    parser.add_argument("--period", type=int, default=120,
                        help="CONFIG_APP_PAYLOAD_PERIOD_S the firmware was built with")
    parser.add_argument("--poll", type=int, default=15, help="minimum seconds between polls")
    args = parser.parse_args()

    device = load_device(args.device)
    if args.report:
        report(device, args.period)
    else:
        follow(device, args.poll)


if __name__ == "__main__":
    main()
