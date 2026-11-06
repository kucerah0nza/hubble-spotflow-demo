#!/usr/bin/env python3
# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
Hubble -> Spotflow bridge: turn the device's 13-byte Hubble payloads into the logs,
metrics and coredumps the Spotflow device SDK would have sent, had the device been able
to run it.

    tools/bridge.py                   # packets delivered by Hubble's network
    tools/bridge.py --gateway         # and be a Hubble gateway on this Mac (live demo)
    tools/bridge.py --replay 6h       # start by replaying the last 6 h from Hubble
    tools/bridge.py --dry-run         # decode and print, publish nothing

Packets come from two places, both through Hubble: the organization's packet stream
(whatever any gateway delivered, crowdsourced or ours) and, with --gateway, this Mac's
own Bluetooth: each advertisement it hears goes to Hubble's decode endpoint, which
decrypts it and stores it like any gateway's. That path takes seconds instead of waiting
for a passer-by. A packet that arrives both ways is published once.

What Spotflow receives, per device boot (one Spotflow session per boot):

  session metadata  run ID derived from the boot, labels: boot, firmware build, transport
  heartbeat         metrics battery_mv, temperature_c, stack_headroom_bytes, error_count,
                    crash_count, hubble_rssi_dbm{path}; the SDK's uptime_ms heartbeat; the
                    device's own heartbeat log line; a warning when the error count went
                    up; boot_reset{reason} and the device's boot log line once per boot
  crash report      a coredump holding PC and LR, matched by Spotflow to the ELF of the
                    build that crashed through its build ID, the device's crash report log
                    line, and an error log symbolicated here. Sent once per crash, though
                    the device repeats the report.
  log line          an error or warning logged on the device, as a Spotflow compact log:
                    the format string's address in the ELF and the raw arguments, which
                    Spotflow formats. Sent once, though the device repeats it.

Logs the device itself would have printed go as Spotflow compact logs: the format
string's address in the ELF plus the arguments, rebuilt from the payload. What the bridge
adds (symbolication, error counts going up, late delivery) goes as text with its printf
template and values.

The ELF of every flashed build is archived by tools/flash.sh under firmware/build-<n>/.
Spotflow needs the same ELF uploaded as a symbol file to symbolicate the coredump and to
format compact logs.

Needs HUBBLE_ORG_ID, HUBBLE_API_TOKEN and SPOTFLOW_INGEST_KEY, from the environment or
the .env file next to the repository.
"""

import argparse
import asyncio
import base64
import concurrent.futures
import datetime
import glob
import hashlib
import json
import os
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import time
import traceback

import spotflow
from hubble_api import REPO_DIR, HubbleApi, load_env
from protocol import LOG_UPTIME_WRAP_MIN, DecodeError, decode

LOGS = REPO_DIR / "logs"
STATE = LOGS / "bridge_state.json"
FIRMWARE = REPO_DIR / "firmware"

HUBBLE_UUID = "0000fca6-0000-1000-8000-00805f9b34fb"
LOG_SOURCE = "hubble"
TRANSPORT = "hubble-ble"

# What the device reports maps onto the reset reasons the SDK's boot_reset metric uses. A
# crash reboots through software, as it does under the SDK; the crash itself is the
# coredump.
RESET_REASONS = {
    "power-on": "POWER_ON", "pin": "PIN", "software": "SOFTWARE", "watchdog": "WATCHDOG",
    "brownout": "BROWNOUT", "lockup": "CPU_LOCKUP", "debug": "DEBUG", "crash": "SOFTWARE",
}

FATAL_REASONS = {
    "cpu-exception": "CPU exception", "spurious-irq": "spurious interrupt",
    "stack-overflow": "stack overflow", "kernel-oops": "kernel oops",
    "kernel-panic": "kernel panic",
}

LOG_SEVERITIES = {"error": spotflow.SEVERITY_ERROR, "warning": spotflow.SEVERITY_WARNING,
                  "info": spotflow.SEVERITY_INFO, "debug": spotflow.SEVERITY_DEBUG}

# Where Zephyr's CONFIG_LOG_FMT_SECTION puts every log format string.
LOG_STRINGS_SECTION = "log_strings_area"
# printf conversions, as Zephyr's cbprintf packages them.
CONVERSION = re.compile(r"%([-+ #0]*)(\d+|\*)?(?:\.(\d+|\*))?(hh|h|ll|l|j|z|t|L)?([diouxXcspfFeEgGaAn%])")

# The device's own log lines for what its payloads report, copied from app/src/main.c.
# The bridge rebuilds them from the payloads and sends them as compact logs pointing at
# these strings in the ELF, so Spotflow shows what the device logged on its console.
FMT_BOOT = "%s build %u, boot %u, reset: %s, crashes %u"
FMT_HEARTBEAT = "heartbeat: up %us boot %u bat %umV temp %dC stack %uB (%s) err %u crash %u"
FMT_CRASH_REPORT = "crash report: boot %u build %u reason %u pc 0x%08x lr 0x%08x"

SEEN_LIMIT = 5000
LOGS_LIMIT = 2000
GATEWAY_REPEAT_S = 600
# Spotflow files every event under the time it was ingested. A packet published this long
# after a gateway heard it says in its log when and where that was.
LATE_S = 300
# Boot start times are estimated from heartbeats (minute resolution, gateway clocks).
BOOT_SLACK_MS = 5 * 60 * 1000


def reason_number(reason):
    """Zephyr's k_fatal_error_reason for a decoded reason name, or 'code-<n>'."""
    if reason in FATAL_REASONS:
        return list(FATAL_REASONS).index(reason)
    return int(reason[5:]) if reason.startswith("code-") else 0


def now_hms():
    return datetime.datetime.now().strftime("%H:%M:%S")


def say(text):
    # Under systemd, a "<4>" prefix makes journald (and the log collectors reading it) file
    # the line as a warning: failures are the lines starting with "!".
    level = "<4>" if os.environ.get("JOURNAL_STREAM") and text.lstrip().startswith("!") else ""
    print(f"{level}{now_hms()}  {text}", flush=True)


def stable_u64(*parts):
    return int.from_bytes(hashlib.sha256(":".join(map(str, parts)).encode()).digest()[:8], "big")


# ---------------------------------------------------------------------------
# Firmware builds: ELF, build ID, local symbolication
# ---------------------------------------------------------------------------

def addr2line():
    sdk = os.environ.get("ZEPHYR_SDK_INSTALL_DIR")
    candidates = ([f"{sdk}/arm-zephyr-eabi/bin/arm-zephyr-eabi-addr2line"] if sdk else []) + \
        sorted(glob.glob(os.path.expanduser("~/zephyr-sdk-*/arm-zephyr-eabi/bin/"
                                            "arm-zephyr-eabi-addr2line")), reverse=True)
    return next((c for c in candidates if os.path.exists(c)), shutil.which("arm-none-eabi-addr2line"))


def elf_sections(path):
    """
    {name: (address, bytes)} of the constant data sections of a 32-bit little-endian ELF:
    the sections Spotflow reads compact log strings from (allocated, file-backed, neither
    writable nor executable).
    """
    data = path.read_bytes()
    if data[:4] != b"\x7fELF" or data[4] != 1 or data[5] != 1:
        raise ValueError(f"{path} is not a 32-bit little-endian ELF")
    shoff, = struct.unpack_from("<I", data, 0x20)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", data, 0x2E)
    headers = [struct.unpack_from("<10I", data, shoff + i * shentsize) for i in range(shnum)]
    names = headers[shstrndx][4]
    sections = {}
    for name, sh_type, flags, addr, offset, size, *_ in headers:
        # SHT_PROGBITS, SHF_ALLOC set, SHF_WRITE and SHF_EXECINSTR clear
        if sh_type == 1 and flags & 0x7 == 0x2:
            end = data.index(b"\0", names + name)
            sections[data[names + name:end].decode()] = (addr, data[offset:offset + size])
    return sections


def conversions(fmt):
    """The printf conversions in fmt that consume an argument."""
    return [m for m in CONVERSION.finditer(fmt) if m.group(5) != "%"]


def arg_size(m):
    """Bytes a conversion takes in Zephyr's package, or None if it cannot be carried."""
    _, width, prec, length, conv = m.groups()
    if "*" in (width or "") + (prec or "") or conv == "n":
        return None
    return 8 if length in ("ll", "j", "L") or conv in "fFeEgGaA" else 4


def printf(fmt, values):
    """fmt formatted with values, one per conversion; None renders as '?'."""
    out, last, values = [], 0, iter(values)
    for m in CONVERSION.finditer(fmt):
        out.append(fmt[last:m.start()])
        last = m.end()
        flags, width, prec, _, conv = m.groups()
        if conv == "%":
            out.append("%")
            continue
        value = next(values, None)
        spec = "%" + flags + (width if width and width != "*" else "") + \
            (f".{prec}" if prec and prec != "*" else "")
        if value is None:
            out.append("?")
        elif conv == "s":
            out.append(str(value))
        elif conv == "p":
            out.append(f"0x{value:08x}")
        elif conv == "c":
            out.append(chr(value & 0xFF))
        elif conv in "fFeEgGaA":
            out.append((spec + ("g" if conv in "aA" else conv)) % value)
        else:
            out.append((spec + conv) % value)
    out.append(fmt[last:])
    return "".join(out)


def decode_args(fmt, args, read_string=None):
    """
    The values of a log line's packaged argument bytes, one per conversion (None where
    the bytes ran out), whether Spotflow can format them as a compact log (every argument
    a 4-byte slot, all within what the device sent), and how many bytes they took.
    """
    values, pos, compact = [], 0, True
    for m in conversions(fmt):
        size = arg_size(m)
        if size is None:
            values.append(None)
            compact = False
            continue
        if size == 8:
            compact = False
            pos = (pos + 7) & ~7  # cbprintf aligns 8-byte arguments
        chunk = args[pos:pos + size]
        pos += size
        if len(chunk) < size:
            values.append(None)
            compact = False
            continue
        length, conv = m.group(4), m.group(5)
        if conv in "fFeEgGaA":
            values.append(struct.unpack("<d", chunk)[0])
            continue
        value = int.from_bytes(chunk, "little")
        bits = {"hh": 8, "h": 16}.get(length, size * 8)
        value &= (1 << bits) - 1
        if conv in "di" and value >= 1 << (bits - 1):
            value -= 1 << bits
        if conv == "s":
            text = read_string(value) if read_string else None
            if text is None:
                # Built at run time, in RAM: Spotflow could not read it from the ELF either.
                compact = False
            value = text if text is not None else f"<string at 0x{value:08x}>"
        values.append(value)
    return values, compact, min(pos, len(args))


def pack_args(fmt, values):
    """
    values as compact log arguments: (4-byte slots, {slot offset: text} for strings), or
    None if a value is unknown or does not fit a 4-byte slot.
    """
    args, embedded = b"", {}
    for m, value in zip(conversions(fmt), values):
        if value is None or arg_size(m) != 4:
            return None
        if m.group(5) == "s":
            embedded[len(args)] = str(value)
            args += bytes(4)
        else:
            args += (int(value) & 0xFFFFFFFF).to_bytes(4, "little")
    return args, embedded


class Builds:
    def __init__(self):
        self._addr2line = addr2line()
        self._sections = {}

    @staticmethod
    def elf(fw_build):
        path = FIRMWARE / f"build-{fw_build}" / "zephyr.elf"
        return path if path.exists() else None

    @staticmethod
    def build_id(fw_build):
        path = FIRMWARE / f"build-{fw_build}" / "build_id"
        return bytes.fromhex(path.read_text().strip()) if path.exists() else None

    def sections(self, fw_build):
        # A missing ELF is looked for again next time: flash.sh may copy it in later.
        if fw_build not in self._sections:
            elf = self.elf(fw_build)
            if elf is None:
                return None
            self._sections[fw_build] = elf_sections(elf)
        return self._sections[fw_build]

    def read_string(self, fw_build, address):
        for base, data in (self.sections(fw_build) or {}).values():
            if base <= address < base + len(data):
                end = data.find(b"\0", address - base)
                return data[address - base:end].decode("latin-1") if end >= 0 else None
        return None

    def log_line(self, fw_build, fmt_offset, args):
        """(format address, format, values, compact, argument bytes used), or None."""
        section = (self.sections(fw_build) or {}).get(LOG_STRINGS_SECTION)
        if section is None:
            return None
        address = section[0] + fmt_offset
        fmt = self.read_string(fw_build, address)
        if fmt is None:
            return None
        values, compact, used = decode_args(fmt, args, lambda a: self.read_string(fw_build, a))
        return address, fmt, values, compact, used

    def format_address(self, fw_build, fmt):
        """Where a build keeps one of its log format strings, or None."""
        section = (self.sections(fw_build) or {}).get(LOG_STRINGS_SECTION)
        if section is None:
            return None
        offset = section[1].find(fmt.encode("latin-1") + b"\0")
        return section[0] + offset if offset >= 0 else None

    def symbolize(self, fw_build, address, is_return_address=False):
        """'function (file:line)' for an address in a build, or None."""
        elf = self.elf(fw_build)
        if elf is None or self._addr2line is None:
            return None
        addr = address & ~1
        if is_return_address:
            addr -= 2  # inside the call instruction, not after it
        out = subprocess.run([self._addr2line, "-f", "-e", str(elf), hex(addr)],
                             capture_output=True, text=True).stdout.split("\n")
        if len(out) < 2 or out[0] == "??":
            return None
        func = out[0].split(".")[0]  # drop GCC suffixes such as .constprop.0
        return f"{func} ({pathlib.Path(out[1].split(' ')[0]).name})"


# ---------------------------------------------------------------------------
# State that must survive a bridge restart
# ---------------------------------------------------------------------------

class State:
    def __init__(self, persist=True):
        LOGS.mkdir(exist_ok=True)
        self.persist = persist
        data = json.loads(STATE.read_text()) if STATE.exists() else {}
        self.stream = data.get("stream", {})
        self.seen = data.get("seen", [])
        self.crashes = set(data.get("crashes", []))
        self.logs = data.get("logs", [])  # relayed log lines already published
        self.runs = data.get("runs", {})  # "<device>:<boot>" -> per-boot counters
        self._seen_set = set(self.seen)

    def save(self):
        self.seen = self.seen[-SEEN_LIMIT:]
        self.logs = self.logs[-LOGS_LIMIT:]
        self._seen_set = set(self.seen)
        if not self.persist:  # a dry run must not mark anything as published
            return
        # Written aside and renamed over the old file, so a crash or power cut mid-write
        # never leaves a truncated state behind.
        tmp = STATE.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump({"stream": self.stream, "seen": self.seen,
                       "crashes": sorted(self.crashes), "logs": self.logs,
                       "runs": self.runs}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE)

    def first_sight(self, key):
        if key in self._seen_set:
            return False
        self.seen.append(key)
        self._seen_set.add(key)
        return True

    def boots(self, device_id):
        """The boots of a device that a heartbeat has described."""
        return sorted(int(key.split(":")[-1]) for key, run in self.runs.items()
                      if key.startswith(f"{device_id}:") and run["fw_build"] is not None)

    def run(self, device_id, boot):
        return self.runs.setdefault(f"{device_id}:{boot}", {
            "log_seq": 0, "metric_seq": {}, "errors": None, "boot_reset": False,
            "uptime_ms": 0, "fw_build": None,
        })


# ---------------------------------------------------------------------------
# One device's Spotflow side
# ---------------------------------------------------------------------------

class DryUplink:
    def __init__(self, device_id):
        self.device_id = device_id

    def start(self):
        pass

    def publish(self, payload):
        return True

    publish_session = publish


class Device:
    """Maps one Hubble device's packets onto one Spotflow device."""

    def __init__(self, name, state, builds, uplink):
        self.name = name
        self.state = state
        self.builds = builds
        self.uplink = uplink
        self.session_boot = None  # boot whose session metadata the connection last carried
        self.heard = None  # the packet being handled: when and where a gateway heard it
        self.sent = 0
        uplink.start()  # after a reconnect, the uplink sends the session metadata again

    def _publish(self, payload, session=False):
        if (self.uplink.publish_session if session else self.uplink.publish)(payload):
            self.sent += 1
        else:
            say(f"  ! publish to Spotflow failed for {self.name}")

    def _session(self, boot):
        if self.session_boot == boot:
            return
        run = self.state.run(self.name, boot)
        labels = {"boot": boot, "transport": TRANSPORT}
        build_id = None
        if run["fw_build"] is not None:
            labels["fw_build"] = run["fw_build"]
            build_id = self.builds.build_id(run["fw_build"])
        self._publish(spotflow.session_metadata(stable_u64(self.name, boot), labels, build_id),
                      session=True)
        self.session_boot = boot

    def _log(self, boot, severity, template, values=(), labels=None, uptime_ms=None,
             timestamp_ms=None):
        """A log as text, with the printf template and values it was made from."""
        run = self.state.run(self.name, boot)
        heard = self.heard or {}
        values = list(values)
        if heard.get("lag", 0) > LATE_S:
            where = heard.get("location") or {}
            template += " [heard %s UTC"
            values.append(f"{heard['time']:%Y-%m-%d %H:%M}")
            if where.get("latitude") is not None:
                template += " near %.3f, %.3f"
                values += [where["latitude"], where["longitude"]]
            template += "]"
        self._publish(spotflow.log(
            run["log_seq"], severity, run["uptime_ms"] if uptime_ms is None else uptime_ms,
            {"source": LOG_SOURCE, **(labels or {})}, printf(template, values), template, values,
            heard.get("timestamp_ms") if timestamp_ms is None else timestamp_ms))
        run["log_seq"] += 1

    def _device_log(self, boot, severity, fmt, values, labels=None):
        """
        One of the device's own log lines, rebuilt from a payload: a compact log when the
        boot's ELF holds the format string and every value is known, text otherwise.
        """
        run = self.state.run(self.name, boot)
        address = (self.builds.format_address(run["fw_build"], fmt)
                   if run["fw_build"] is not None else None)
        packed = pack_args(fmt, values) if address is not None else None
        if packed is None:
            self._log(boot, severity, fmt, values, labels)
            return
        args, embedded = packed
        self._publish(spotflow.compact_log(
            run["log_seq"], severity, run["uptime_ms"], {"source": LOG_SOURCE, **(labels or {})},
            address, args, embedded, (self.heard or {}).get("timestamp_ms")))
        run["log_seq"] += 1

    def _metric(self, boot, name, value, labels=None):
        run = self.state.run(self.name, boot)
        seq = run["metric_seq"].get(name, 0)
        self._publish(spotflow.metric(name, seq, run["uptime_ms"], value, labels))
        run["metric_seq"][name] = seq + 1

    def heartbeat(self, hb, path, rssi):
        boot = hb["boot_count"]
        run = self.state.run(self.name, boot)
        run["uptime_ms"] = max(run["uptime_ms"], hb["uptime_s"] * 1000)
        new_build = run["fw_build"] is None
        run["fw_build"] = hb["fw_build"]
        if new_build and self.session_boot == boot:
            self.session_boot = None  # resend with the build now known
        if self.heard and self.heard.get("timestamp_ms"):
            # When this boot started, for dating the log lines it relays.
            run["boot_epoch_ms"] = self.heard["timestamp_ms"] - hb["uptime_s"] * 1000
        self._session(boot)

        if not run["boot_reset"]:
            reason = RESET_REASONS.get(hb["reset_cause"], "UNKNOWN")
            self._metric(boot, "boot_reset", 1, {"reason": reason})
            self._device_log(boot, spotflow.SEVERITY_INFO, FMT_BOOT,
                             [self.name, hb["fw_build"], boot, hb["reset_cause"],
                              hb["crash_count"]])
            run["boot_reset"] = True

        self._publish(spotflow.heartbeat(run["uptime_ms"]))
        for name, key in (("battery_mv", "battery_mv"), ("temperature_c", "temperature_c"),
                          ("stack_headroom_bytes", "stack_headroom_b"),
                          ("error_count", "error_count"), ("crash_count", "crash_count")):
            if hb[key] is not None:
                self._metric(boot, name, hb[key])
        if rssi is not None:
            self._metric(boot, "hubble_rssi_dbm", rssi, {"path": path})

        if run["errors"] is not None and hb["error_count"] > run["errors"]:
            self._log(boot, spotflow.SEVERITY_WARNING,
                      "%u new error(s) logged on the device (total %u this boot)",
                      [hb["error_count"] - run["errors"], hb["error_count"]])
        run["errors"] = hb["error_count"]

        # The payload does not say which thread had the least stack left.
        self._device_log(boot, spotflow.SEVERITY_INFO, FMT_HEARTBEAT,
                         [hb["uptime_s"], boot, hb["battery_mv"], hb["temperature_c"],
                          hb["stack_headroom_b"], "?", hb["error_count"], hb["crash_count"]],
                         {"gateway": path})

    def crash(self, cr):
        key = f"{self.name}:{cr['boot_count']}:{cr['pc']}:{cr['lr']}:{cr['fw_build']}"
        if key in self.state.crashes:
            return "repeat, already published"

        # A crash report carries no boot of its own. The boot after the crash sends it, or
        # a later one: the latest a heartbeat has described, if not older than that.
        boot = max(self.state.boots(self.name) + [cr["boot_count"] + 1])
        self._session(boot)

        pc, lr = int(cr["pc"], 16), int(cr["lr"], 16)
        where = self.builds.symbolize(cr["fw_build"], pc)
        caller = self.builds.symbolize(cr["fw_build"], lr, is_return_address=True)
        reason_code = reason_number(cr["reason"])
        self._device_log(boot, spotflow.SEVERITY_INFO, FMT_CRASH_REPORT,
                         [cr["boot_count"], cr["fw_build"], reason_code, pc, lr])

        template = "crash in boot %u (firmware build %u): %s at pc %s"
        values = [cr["boot_count"], cr["fw_build"], FATAL_REASONS.get(cr["reason"], cr["reason"]),
                  cr["pc"]]
        if where:
            template += " in %s"
            values.append(where)
        if caller:
            template += ", called from %s"
            values.append(caller)
        self._log(boot, spotflow.SEVERITY_ERROR, template, values)

        build_id = self.builds.build_id(cr["fw_build"])
        if build_id is None:
            note = f"no ELF archived for build {cr['fw_build']}, no coredump"
        else:
            content = spotflow.zephyr_coredump_cortex_m(reason_code, pc, lr)
            coredump_id = stable_u64(key) & 0xFFFFFFFF
            uptime_ms = self.state.run(self.name, boot)["uptime_ms"]
            for chunk in spotflow.coredump_chunks(coredump_id, content, build_id, uptime_ms):
                self._publish(chunk)
            note = f"coredump {coredump_id:08x} with build ID {build_id.hex()[:12]}..."

        self.state.crashes.add(key)
        return (where or "unsymbolicated") + "; " + note


    def _log_boot(self, lg):
        """
        (boot, uptime_ms) a relayed log line came from, or None while that is uncertain.

        The line names its boot modulo 4. The likeliest boot is the latest the bridge
        knows with that remainder, but the line may come from a newer boot whose first
        heartbeat has not arrived yet. Rather than file it under the wrong boot, the
        bridge then waits: the device repeats the line for hours.
        """
        boots = self.state.boots(self.name)
        if not boots:
            return None
        boot = boots[-1] - (boots[-1] - lg["boot_mod4"]) % 4
        if boot not in boots:
            return None
        run = self.state.run(self.name, boot)

        # Uptime wraps every ~11 days: take the turn nearest the boot's last heartbeat.
        wrapped = lg["uptime_min_wrapped"]
        turns = max(0, round((run["uptime_ms"] // 60000 - wrapped) / LOG_UPTIME_WRAP_MIN))
        uptime_ms = (wrapped + turns * LOG_UPTIME_WRAP_MIN) * 60000

        # A line from an older boot must have been logged before the next boot started.
        later = [b for b in boots if b > boot]
        start = run.get("boot_epoch_ms")
        next_start = self.state.run(self.name, later[0]).get("boot_epoch_ms") if later else None
        if (start is not None and next_start is not None
                and start + uptime_ms > next_start + BOOT_SLACK_MS):
            return None
        return boot, uptime_ms

    def log(self, lg):
        found = self._log_boot(lg)
        if found is None:
            return "boot not known yet, not published (the device repeats it)"
        boot, uptime_ms = found
        run = self.state.run(self.name, boot)
        fw_build = run["fw_build"]

        key = f"{self.name}:{boot}:{lg['fmt_offset']}:{uptime_ms}:{lg['args'].hex()}"
        if key in self.state.logs:
            return "repeat, already published"
        line = self.builds.log_line(fw_build, lg["fmt_offset"], lg["args"]) \
            if fw_build is not None else None
        if line is None:
            return f"no ELF with log strings for build {fw_build}, not published"
        address, fmt, values, compact, used = line
        text = printf(fmt, values)

        self._session(boot)
        severity = LOG_SEVERITIES[lg["severity"]]
        timestamp_ms = (run["boot_epoch_ms"] + uptime_ms if run.get("boot_epoch_ms")
                        else (self.heard or {}).get("timestamp_ms"))
        if compact:
            self._publish(spotflow.compact_log(run["log_seq"], severity, uptime_ms,
                                               {"source": LOG_SOURCE}, address,
                                               lg["args"][:used], timestamp_ms=timestamp_ms))
            run["log_seq"] += 1
        else:
            # Arguments Spotflow's compact layout cannot describe: formatted here instead.
            self._log(boot, severity, fmt, values, uptime_ms=uptime_ms, timestamp_ms=timestamp_ms)
        self.state.logs.append(key)
        return f"boot {boot} +{uptime_ms // 60000} min: {text}" + ("" if compact else " (as text)")


# ---------------------------------------------------------------------------
# The bridge
# ---------------------------------------------------------------------------

class Bridge:
    def __init__(self, args):
        load_env()
        self.args = args
        self.api = HubbleApi()
        self.state = State(persist=not args.dry_run)
        self.builds = Builds()
        self.devices = {}  # Hubble device id -> Device
        self.known = {}    # Hubble device id -> name, for the devices this repo registered
        for path in (REPO_DIR / "devices").glob("*.json"):
            info = json.loads(path.read_text())
            self.known[info["device_id"]] = info["name"]
        if not self.known:
            sys.exit("no devices registered (devices/*.json) - run tools/register_device.py")
        self.ingest_key = os.environ.get("SPOTFLOW_INGEST_KEY")
        if not args.dry_run and not self.ingest_key:
            sys.exit("SPOTFLOW_INGEST_KEY is not set (environment or .env)")
        # One worker: packets are handled strictly in arrival order.
        self.worker = concurrent.futures.ThreadPoolExecutor(max_workers=1)

    def device(self, hubble_id):
        if hubble_id not in self.devices:
            name = self.known[hubble_id]
            uplink = (DryUplink(name) if self.args.dry_run
                      else spotflow.Uplink(name, self.ingest_key, on_state=say))
            self.devices[hubble_id] = Device(name, self.state, self.builds, uplink)
        return self.devices[hubble_id]

    def handle(self, packet, path):
        dev = packet.get("device") or {}
        hubble_id = dev.get("id")
        if hubble_id not in self.known:
            return
        key = f"{hubble_id}:{dev.get('counter')}:{dev.get('sequence_number')}"
        if not self.state.first_sight(key):
            return

        raw = base64.b64decode(dev.get("payload") or "")
        rssi = dev.get("rssi")
        detected = datetime.datetime.fromtimestamp(float(dev.get("timestamp") or time.time()))
        lag = time.time() - detected.timestamp()
        prefix = (f"{detected.strftime('%H:%M:%S')}  {self.known[hubble_id]}  {path:<5} "
                  f"RSSI {'?' if rssi is None else rssi:>4}  +{lag:3.0f}s  ")
        try:
            msg = decode(raw)
        except DecodeError as e:
            print(prefix + f"undecodable ({e}): {raw.hex()}", flush=True)
            self.state.save()
            return

        device = self.device(hubble_id)
        device.heard = {
            "timestamp_ms": round(detected.timestamp() * 1000), "lag": lag,
            "time": detected.astimezone(datetime.timezone.utc),
            "location": packet.get("location"),
        }
        before = device.sent
        if msg["type"] == "heartbeat":
            device.heartbeat(msg, path, rssi)
            summary = (f"heartbeat  boot {msg['boot_count']} up {msg['uptime_s'] // 60} min, "
                       f"{msg['battery_mv']} mV, {msg['temperature_c']} C, "
                       f"stack {msg['stack_headroom_b']} B, err {msg['error_count']}, "
                       f"crash {msg['crash_count']}, build {msg['fw_build']}")
        elif msg["type"] == "crash":
            summary = f"CRASH      boot {msg['boot_count']} pc {msg['pc']}: {device.crash(msg)}"
        elif msg["type"] == "log":
            summary = f"{msg['severity'].upper():<10} {device.log(msg)}"
        else:
            summary = f"{msg['type']} (not bridged)"
        self.state.save()
        print(prefix + summary + f"  -> {device.sent - before} msgs", flush=True)

    def handle_safely(self, packet, path):
        try:
            self.handle(packet, path)
        except Exception:  # one bad packet must not stop the bridge
            say(f"  ! failed on a packet from {path}: "
                + traceback.format_exc().strip().replace("\n", "\n    "))
            self.state.save()

    async def submit(self, packet, path):
        await asyncio.get_running_loop().run_in_executor(self.worker, self.handle_safely,
                                                         packet, path)

    # -- source 1: Hubble's packet stream -----------------------------------

    async def follow_stream(self):
        loop = asyncio.get_running_loop()
        token = None if self.args.replay else self.state.stream.get("token")
        start = time.time() - (self.args.replay or 0) if not token else None
        say("following Hubble's packet stream" +
            (f", replaying from {datetime.datetime.fromtimestamp(start):%Y-%m-%d %H:%M}" if start else ""))
        while True:
            try:
                packets, next_token, retry_after = await loop.run_in_executor(
                    None, lambda: self.api.packets(continuation_token=token, start=start))
            except Exception as e:  # network blips must not end a demo
                say(f"  ! Hubble poll failed: {e}")
                await asyncio.sleep(30)
                continue
            for packet in packets:
                await self.submit(packet, "self" if "gateway" in packet else "crowd")
            if next_token:
                token, start = next_token, None
                self.state.stream["token"] = token
            await asyncio.sleep(1 if packets else max(retry_after or 0, self.args.poll))

    # -- source 2: this Mac as a Hubble gateway ------------------------------

    async def gateway(self):
        from bleak import BleakScanner

        loop = asyncio.get_running_loop()
        heard = asyncio.Queue()
        last_submitted = {}
        lat, lon = self.args.location

        def on_detect(_device, adv):
            data = (adv.service_data or {}).get(HUBBLE_UUID)
            if data:
                loop.call_soon_threadsafe(heard.put_nowait, (bytes(data), adv.rssi, time.time()))

        say(f"gateway: listening for Hubble advertisements, reporting location {lat}, {lon}")
        async with BleakScanner(detection_callback=on_detect):
            while True:
                raw, rssi, ts = await heard.get()
                # The device re-advertises one payload for a whole period; submit it once.
                if ts - last_submitted.get(raw, 0) < GATEWAY_REPEAT_S:
                    continue
                last_submitted[raw] = ts
                adv = {"payload": raw, "rssi": rssi, "timestamp": ts,
                       "location": {"latitude": lat, "longitude": lon, "timestamp": ts,
                                    "horizontal_accuracy": 50, "vertical_accuracy": 50,
                                    "altitude": 250}}
                try:
                    packets = await loop.run_in_executor(None, self.api.decode, [adv])
                except Exception as e:
                    say(f"  ! Hubble decode failed: {e}")
                    last_submitted.pop(raw, None)
                    continue
                for packet in packets:
                    await self.submit(packet, "local")

    async def run(self):
        tasks = [self.follow_stream()]
        if self.args.gateway:
            tasks.append(self.gateway())
        await asyncio.gather(*tasks)


def duration(text):
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return float(text[:-1]) * units[text[-1]] if text[-1] in units else float(text)


def location(text):
    lat, lon = (float(x) for x in text.split(","))
    return lat, lon


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gateway", action="store_true",
                        help="also act as a Hubble gateway over this Mac's Bluetooth")
    parser.add_argument("--location", type=location,
                        help="lat,lon this gateway reports, needed with --gateway "
                             "(default: BRIDGE_LOCATION from the environment or .env)")
    parser.add_argument("--replay", type=duration, metavar="AGE",
                        help="start by replaying packets this old (e.g. 6h) from Hubble")
    parser.add_argument("--dry-run", action="store_true", help="decode and print only")
    parser.add_argument("--poll", type=int, default=15, help="seconds between stream polls")
    args = parser.parse_args()

    load_env()
    if args.gateway and args.location is None:
        if not os.environ.get("BRIDGE_LOCATION"):
            sys.exit("--gateway needs the gateway's location: --location lat,lon "
                     "or BRIDGE_LOCATION in .env")
        args.location = location(os.environ["BRIDGE_LOCATION"])

    # tools/deploy_bridge.sh moved the bridge and its state to BRIDGE_HOST. A second
    # bridge would publish everything again.
    if os.environ.get("BRIDGE_HOST") and not args.dry_run:
        sys.exit(f"the bridge runs on {os.environ['BRIDGE_HOST']} (BRIDGE_HOST in .env): "
                 "use --dry-run here, or stop it there first and unset BRIDGE_HOST")

    bridge = Bridge(args)
    say(f"bridging {', '.join(bridge.known.values())} to "
        f"{'nowhere (dry run)' if args.dry_run else 'Spotflow'}")
    try:
        asyncio.run(bridge.run())
    except KeyboardInterrupt:
        pass
    finally:
        bridge.state.save()


if __name__ == "__main__":
    main()
