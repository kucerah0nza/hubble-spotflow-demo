# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
Spotflow ingestion as the Spotflow device SDK does it: CBOR messages published over MQTT
to topic ingest-cbor, with the device ID as MQTT username and an ingest key as password.

The device behind the bridge cannot run the SDK, so this module produces the messages
the SDK would have sent for it. Keys and encodings follow the SDK sources (Zephyr module
spotflow-io/device-sdk, zephyr/src): logging/spotflow_log_cbor.c,
metrics/spotflow_metrics_cbor.c, net/spotflow_session_metadata.c and
coredumps/spotflow_coredumps_cbor.c. Like the SDK's zcbor output, every map is
indefinite-length and every float is float64.
"""

import ssl
import struct
import threading

import paho.mqtt.client as mqtt

MQTT_HOST = "mqtt.spotflow.io"
MQTT_PORT = 8883
TOPIC_INGEST = "ingest-cbor"

# Key 0, the message type, is the only key every message has.
KEY_TYPE = 0x00
TYPE_LOG = 0
TYPE_SESSION_METADATA = 1
TYPE_COREDUMP_CHUNK = 2
TYPE_METRIC = 5

KEY_BODY = 0x01
KEY_BODY_TEMPLATE = 0x02
KEY_BODY_TEMPLATE_VALUES = 0x03
KEY_SEVERITY = 0x04
KEY_LABELS = 0x05
KEY_UPTIME_MS = 0x06
KEY_DEVICE_TIMESTAMP_MS = 0x07
KEY_COREDUMP_ID = 0x09
KEY_CHUNK_ORDINAL = 0x0A
KEY_CONTENT = 0x0B
KEY_IS_LAST_CHUNK = 0x0C
KEY_SEQUENCE = 0x0D
KEY_BUILD_ID = 0x0E
KEY_OS = 0x0F
KEY_METRIC_NAME = 0x15
KEY_AGGREGATION_INTERVAL = 0x16
KEY_SUM = 0x18
KEY_DEVICE_RUN_ID = 0x1E
KEY_COMPACT_BODY_TEMPLATE = 0x2E
KEY_COMPACT_BODY_TEMPLATE_VALUES = 0x2F
KEY_COMPACT_EMBEDDED_STRINGS = 0x30
KEY_COMPACT_LABELS = 0x31

OS_ZEPHYR = 1
AGGREGATION_NONE = 0

SEVERITY_DEBUG = 30
SEVERITY_INFO = 40
SEVERITY_WARNING = 50
SEVERITY_ERROR = 60

COREDUMP_CHUNK_SIZE = 1024


# ---------------------------------------------------------------------------
# CBOR, the subset the SDK emits
# ---------------------------------------------------------------------------

def _head(major, value):
    if value < 24:
        return bytes([major << 5 | value])
    for info, fmt in ((24, ">B"), (25, ">H"), (26, ">I"), (27, ">Q")):
        if value < 1 << (8 * struct.calcsize(fmt)):
            return bytes([major << 5 | info]) + struct.pack(fmt, value)
    raise ValueError(f"integer {value} does not fit CBOR")


def cbor(value):
    if value is True:
        return b"\xf5"
    if value is False:
        return b"\xf4"
    if value is None:
        return b"\xf6"
    if isinstance(value, int):
        return _head(0, value) if value >= 0 else _head(1, -1 - value)
    if isinstance(value, float):
        return b"\xfb" + struct.pack(">d", value)
    if isinstance(value, (bytes, bytearray)):
        return _head(2, len(value)) + bytes(value)
    if isinstance(value, str):
        raw = value.encode()
        return _head(3, len(raw)) + raw
    if isinstance(value, dict):
        return b"\xbf" + b"".join(cbor(k) + cbor(v) for k, v in value.items()) + b"\xff"
    if isinstance(value, (list, tuple)):
        return b"\x9f" + b"".join(cbor(v) for v in value) + b"\xff"
    raise TypeError(f"cannot encode {type(value).__name__} as CBOR")


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def session_metadata(device_run_id, labels=None, build_id=None):
    """First message of every session. device_run_id must stay the same for one boot."""
    msg = {KEY_TYPE: TYPE_SESSION_METADATA, KEY_DEVICE_RUN_ID: device_run_id}
    if labels:
        msg[KEY_LABELS] = labels
    if build_id:
        msg[KEY_BUILD_ID] = build_id
    return cbor(msg)


def log(sequence, severity, uptime_ms, labels, body, template=None, values=None,
        timestamp_ms=None):
    """
    A log with its text, and optionally the printf template and the values it was made
    from (strings, ints, floats or None), which Spotflow shows and groups by.

    timestamp_ms (Unix epoch) is when the log happened. Spotflow stores it as the event's
    deviceTimestampMs, but still files the event under the time it was ingested. Only logs
    take it: metrics and coredumps are always timed by ingestion.
    """
    msg = {
        KEY_TYPE: TYPE_LOG,
        KEY_SEQUENCE: sequence,
        KEY_SEVERITY: severity,
        KEY_UPTIME_MS: uptime_ms,
    }
    if timestamp_ms is not None:
        msg[KEY_DEVICE_TIMESTAMP_MS] = timestamp_ms
    msg[KEY_LABELS] = labels
    msg[KEY_BODY] = body
    if template is not None:
        msg[KEY_BODY_TEMPLATE] = template
        msg[KEY_BODY_TEMPLATE_VALUES] = list(values or [])
    return cbor(msg)


def compact_log(sequence, severity, uptime_ms, labels, fmt_address, args, embedded=None,
                timestamp_ms=None):
    """
    A log as its format string's address in the ELF plus the raw argument bytes, as the
    SDK sends with CONFIG_SPOTFLOW_COMPACT_LOGS. Spotflow formats the text from the ELF of
    the session's build ID. Arguments follow the default layout: 4-byte slots,
    little-endian, starting right after the format string pointer. embedded maps the
    byte offset of a %s slot to its text, for strings that are not in the ELF.
    """
    msg = {
        KEY_TYPE: TYPE_LOG,
        KEY_SEQUENCE: sequence,
        KEY_SEVERITY: severity,
        KEY_UPTIME_MS: uptime_ms,
    }
    if timestamp_ms is not None:
        msg[KEY_DEVICE_TIMESTAMP_MS] = timestamp_ms
    msg[KEY_COMPACT_LABELS] = labels
    msg[KEY_COMPACT_BODY_TEMPLATE] = fmt_address
    if args:
        msg[KEY_COMPACT_BODY_TEMPLATE_VALUES] = args
    if embedded:
        msg[KEY_COMPACT_EMBEDDED_STRINGS] = embedded
    return cbor(msg)


def metric(name, sequence, uptime_ms, value, labels=None):
    """A single sample, as the SDK sends metrics registered without aggregation."""
    msg = {
        KEY_TYPE: TYPE_METRIC,
        KEY_METRIC_NAME: name,
        KEY_AGGREGATION_INTERVAL: AGGREGATION_NONE,
        KEY_UPTIME_MS: uptime_ms,
        KEY_SEQUENCE: sequence,
    }
    if labels:
        msg[KEY_LABELS] = labels
    msg[KEY_SUM] = value
    return cbor(msg)


def heartbeat(uptime_ms):
    """The SDK's liveness message: metric uptime_ms, no interval and no sequence."""
    return cbor({KEY_TYPE: TYPE_METRIC, KEY_METRIC_NAME: "uptime_ms",
                 KEY_UPTIME_MS: uptime_ms, KEY_SUM: uptime_ms})


def coredump_chunks(coredump_id, content, build_id, uptime_ms, chunk_size=COREDUMP_CHUNK_SIZE):
    """A coredump split into chunk messages; the build ID rides on the first one only."""
    chunks = [content[i:i + chunk_size] for i in range(0, len(content), chunk_size)] or [b""]
    for ordinal, chunk in enumerate(chunks):
        msg = {
            KEY_TYPE: TYPE_COREDUMP_CHUNK,
            KEY_COREDUMP_ID: coredump_id,
            KEY_CHUNK_ORDINAL: ordinal,
            KEY_CONTENT: chunk,
            KEY_IS_LAST_CHUNK: ordinal == len(chunks) - 1,
        }
        if ordinal == 0 and build_id:
            msg[KEY_BUILD_ID] = build_id
        msg[KEY_OS] = OS_ZEPHYR
        msg[KEY_UPTIME_MS] = uptime_ms
        yield cbor(msg)


def zephyr_coredump_cortex_m(reason, pc, lr, sp=0):
    """
    A Zephyr coredump (CONFIG_DEBUG_COREDUMP binary format) holding only what fits a
    13-byte crash report: the fatal error reason and the PC and LR at the fault.

    File header: 'Z' 'E', header version 1, target ARM Cortex-M (3), 32-bit pointers
    (2^5), flags 0, reason. Then the architecture block, version 2: 17 registers in the
    order r0 r1 r2 r3 r12 lr pc xpsr sp r4..r11. Registers the device did not report are
    zero. No memory blocks: there is no stack to unwind, so a symbolicated dump shows the
    faulting function (PC) and its caller (LR).
    """
    header = struct.pack("<2sHHBBI", b"ZE", 1, 3, 5, 0, reason)
    regs = [0, 0, 0, 0, 0, lr, pc, 0x01000000, sp] + [0] * 8  # xpsr: Thumb bit set
    arch = struct.pack("<cHH", b"A", 2, 4 * len(regs)) + struct.pack(f"<{len(regs)}I", *regs)
    return header + arch


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

class Uplink:
    """One MQTT connection per device, as the SDK has: the username is the device ID."""

    def __init__(self, device_id, ingest_key, on_state=None):
        self.device_id = device_id
        self._on_state = on_state or (lambda text: None)
        self._connected = threading.Event()
        # MQTT 3.1.1 with clean session, like the SDK. A fixed client ID makes the broker
        # drop a stale connection when the bridge restarts.
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                   client_id=f"hubble-bridge-{device_id}",
                                   protocol=mqtt.MQTTv311, clean_session=True)
        self._client.username_pw_set(device_id, ingest_key)
        self._client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        self._client.on_connect = self._handle_connect
        self._client.on_disconnect = self._handle_disconnect
        self._session = None  # the session metadata the current session started with

    def _handle_connect(self, client, userdata, flags, reason_code, properties=None):
        if reason_code != 0:
            self._on_state(f"  ! Spotflow refused {self.device_id}: {reason_code}")
            return
        self._on_state(f"Spotflow connected as {self.device_id}")
        # A new connection is a new session, and it must start with session metadata.
        # paho runs this before it resends what was queued while disconnected, and sends
        # a message published here at once, so the metadata goes first.
        session = self._session
        if session is not None:
            client.publish(TOPIC_INGEST, session, qos=1)
        self._connected.set()

    def _handle_disconnect(self, client, userdata, flags, reason_code, properties=None):
        self._connected.clear()
        self._on_state(f"Spotflow disconnected ({reason_code})")

    def start(self, timeout=30):
        self._client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        self._client.loop_start()
        if not self._connected.wait(timeout):
            # paho keeps trying in the background, and queues what is published meanwhile.
            self._on_state(f"  ! no MQTT connection to {MQTT_HOST} within {timeout} s for "
                           f"{self.device_id} (check SPOTFLOW_INGEST_KEY), still trying")

    def stop(self):
        self._client.disconnect()
        self._client.loop_stop()

    def publish_session(self, payload):
        """Publish session metadata, and send it again first after every reconnect."""
        self._session = payload
        return self.publish(payload)

    def publish(self, payload):
        """
        True once the broker has the message, or while paho still holds it to send: QoS 1
        (the SDK itself uses QoS 0), so paho keeps an unacknowledged or unsent message
        and sends it after a reconnect. What it holds is lost if the bridge exits.
        """
        info = self._client.publish(TOPIC_INGEST, payload, qos=1)
        if info.rc == mqtt.MQTT_ERR_NO_CONN:
            return True  # queued until the connection is back
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            return False
        try:
            info.wait_for_publish(timeout=10)
        except (RuntimeError, ValueError):
            return False
        return True
