# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
Decoder for the over-the-air observability protocol. Mirror of app/src/telemetry.c;
the two must change in step. PROTOCOL.md is the reference for both.
"""

import struct

PROTO_VERSION = 1

TYPE_HEARTBEAT = 0x01
TYPE_CRASH = 0x02
TYPE_LOG = 0x03

RESET_CAUSES = {
    0: "unknown", 1: "power-on", 2: "pin", 3: "software", 4: "watchdog",
    5: "brownout", 6: "lockup", 7: "debug", 8: "other", 9: "crash",
}

# Zephyr's enum k_fatal_error_reason.
FATAL_REASONS = {
    0: "cpu-exception", 1: "spurious-irq", 2: "stack-overflow", 3: "kernel-oops",
    4: "kernel-panic",
}


LOG_SEVERITIES = {0: "error", 1: "warning", 2: "info", 3: "debug"}

LOG_UPTIME_WRAP_MIN = 1 << 14


class DecodeError(ValueError):
    pass


def _heartbeat(buf):
    if len(buf) != 13:
        raise DecodeError(f"heartbeat is 13 bytes, got {len(buf)}")
    uptime_min = int.from_bytes(buf[1:4], "little")
    boot_count, = struct.unpack_from("<H", buf, 4)
    reset, battery, temp, headroom, errors, crashes, fw = struct.unpack_from("<BBbBBBB", buf, 6)
    return {
        "type": "heartbeat",
        "uptime_s": uptime_min * 60,
        "boot_count": boot_count,
        "reset_cause": RESET_CAUSES.get(reset, f"code-{reset}"),
        "battery_mv": battery * 20 if battery else None,
        "temperature_c": None if temp == -128 else temp,
        "stack_headroom_b": None if headroom == 0xFF else headroom * 16,
        "error_count": errors,
        "crash_count": crashes,
        "fw_build": fw,
    }


def _crash(buf):
    if len(buf) != 13:
        raise DecodeError(f"crash report is 13 bytes, got {len(buf)}")
    pc, lr, reason, boot_count, fw = struct.unpack_from("<IIBHB", buf, 1)
    return {
        "type": "crash",
        "pc": f"0x{pc:08x}",
        "lr": f"0x{lr:08x}",
        "reason": FATAL_REASONS.get(reason, f"code-{reason}"),
        "boot_count": boot_count,
        "fw_build": fw,
    }


def _log(buf):
    if len(buf) != 13:
        raise DecodeError(f"log is 13 bytes, got {len(buf)}")
    packed, = struct.unpack_from("<I", buf, 1)
    return {
        "type": "log",
        "fmt_offset": packed & 0x3FFF,
        "severity": LOG_SEVERITIES[(packed >> 14) & 0x3],
        "boot_mod4": (packed >> 16) & 0x3,
        "uptime_min_wrapped": packed >> 18,  # modulo LOG_UPTIME_WRAP_MIN
        "args": bytes(buf[5:13]),
    }


DECODERS = {
    TYPE_HEARTBEAT: _heartbeat,
    TYPE_CRASH: _crash,
    TYPE_LOG: _log,
}


def decode(buf):
    """Decode one payload into a dict with at least 'type'. Raises DecodeError."""
    if not buf:
        raise DecodeError("empty payload")
    version, msg_type = buf[0] >> 5, buf[0] & 0x1F
    if version != PROTO_VERSION:
        raise DecodeError(f"protocol version {version}, expected {PROTO_VERSION}")
    decoder = DECODERS.get(msg_type)
    if decoder is None:
        raise DecodeError(f"unknown message type 0x{msg_type:02x}")
    return decoder(bytes(buf))
