# Over-the-air observability protocol

What the device puts inside a Hubble BLE advertisement. Encoder: `app/src/telemetry.c`.
Decoder: `tools/protocol.py`. Change both together, and this file with them.

## Constraints that shape it

| Constraint | Consequence |
| --- | --- |
| **13 bytes** of user payload per advertisement (`HUBBLE_BLE_MAX_DATA_LEN`) | Fixed binary layouts, no field names, scaled units |
| **One-way**: no downlink, no acknowledgement | Every message stands alone. Counters are cumulative, so a lost message costs resolution, never information |
| **Opportunistic delivery**: only when a Hubble gateway happens to be in range | Important messages are repeated; nothing assumes order or completeness |
| **1024 sequence numbers per 24 h EID period** (10-bit counter) | A new payload at most every ~84 s. The firmware uses 120 s (`CONFIG_APP_PAYLOAD_PERIOD_S`) |
| **Crowdsourced delivery, about one payload an hour** (the demo relies on it alone) | Whatever a passing gateway hears is a sample of what is on air. One-off data must stay on air for hours to get through |

Hubble adds its own 12 bytes of framing: service UUID prefix, ephemeral device address,
sequence number and a 4-byte authentication tag. The payload is AES-256-CTR encrypted with
a key derived from the device key and the EID counter. Hubble decrypts it in the cloud, and
the packet API returns the 13 bytes below in `device.payload` (base64).

## Header (byte 0)

```
bit  7 6 5   4 3 2 1 0
     version  type
```

`version` is 1. A decoder rejects other versions rather than guessing.

## Type 0x01: heartbeat

Sent every payload period. Multi-byte fields are little-endian.

| Byte | Field | Encoding |
| --- | --- | --- |
| 0 | header | `0x21` |
| 1–3 | uptime | minutes, u24 (~31 years) |
| 4–5 | boot count | u16, kept in flash: counts power cycles too |
| 6 | last reset cause | 0 unknown, 1 power-on, 2 pin, 3 software, 4 watchdog, 5 brownout, 6 lockup, 7 debug, 8 other, 9 crash |
| 7 | supply voltage | 20 mV units, 0 = unknown |
| 8 | die temperature | °C, i8, −128 = unknown |
| 9 | minimum stack headroom | 16-byte units, 0xFE = 4064 B or more, 0xFF = unknown. Smallest unused stack across all threads except idle |
| 10 | error count | u8, saturating. Error-level log messages since boot, from any module |
| 11 | crash count | u8, saturating. All crashes recorded in flash, across boots and firmware updates |
| 12 | firmware build id | u8, selects the ELF used for symbolication |

Example, decoded from the first real packet: `21 000000 0100 07 a5 18 ff 00 00 01` is
uptime 0 min, boot 1, reset by debugger, 3.30 V, 24 °C, build 1.

## Type 0x02: crash report

The last fatal error the device recorded. The fault handler leaves it in RAM that the
reset does not clear, and the next boot moves it to flash. Delivery is not guaranteed, so
it is repeated: every other payload for 24 h after the crash, then every 10th payload
for as long as the device runs. The heartbeat's crash count shows a crash happened even
when no report gets through.

| Byte | Field | Encoding |
| --- | --- | --- |
| 0 | header | `0x22` |
| 1–4 | PC at the fault | u32 |
| 5–8 | LR at the fault | u32 |
| 9 | fatal error reason | Zephyr `k_fatal_error_reason`: 0 CPU exception, 1 spurious IRQ, 2 stack overflow, 3 kernel oops, 4 kernel panic |
| 10–11 | boot count of the crashed boot | u16 |
| 12 | firmware build id of the crashed image | u8, selects the ELF used for symbolication |

PC and LR are symbolicated against the ELF of the build named in byte 12.

## Type 0x03: log line

One error or warning logged on the device, by any module except the kernel's fatal error
dump, in the form of a [Spotflow compact log](https://docs.spotflow.io/guides/mqtt/compact-logs-protocol-format):
where the format string sits in the ELF, plus the raw arguments. No text goes on air;
Spotflow formats the line from the ELF uploaded for the build. Encoder: `app/src/log_relay.c`.

| Byte | Field | Encoding |
| --- | --- | --- |
| 0 | header | `0x23` |
| 1–4 | packed u32 | bits 0–13: format string offset from the start of the `log_strings_area` section (`CONFIG_LOG_FMT_SECTION`); 14–15: severity, 0 error, 1 warning; 16–17: boot count of the boot that logged it, modulo 4; 18–31: uptime when logged, minutes, modulo 2^14 (about 11 days) |
| 5–12 | arguments | the first 8 bytes of the arguments as Zephyr's cbprintf packaged them: 4-byte little-endian slots, zero-padded |

The message carries no build: the bridge takes it from the heartbeats of the boot named by
bytes 16–17, the latest boot it knows with that remainder, and unwraps the uptime against
that boot's last heartbeat. A line whose arguments need more than 8 bytes, or 8-byte
arguments, is formatted by the bridge with `?` for what is missing and sent as text.

Lines wait in a queue of 8 in RAM that a reset does not clear, so the lines logged just
before a crash go out after it. A copy in flash, updated after each payload, covers a
power cut; it keeps broadcast counts rounded down to 10, so a line may get up to 9 extra
broadcasts after one, and a line logged less than one payload period before the cut is
lost. A repeated line (same format and arguments) is queued once.
Queued lines take every other payload (every fourth during a crash report burst),
round-robin, and each retires after `CONFIG_APP_LOG_RELAY_BROADCASTS` broadcasts (72,
about a 90% chance of delivery at one crowdsourced delivery an hour). That makes the
relay good for a handful of lines a day. When the queue is full, a new line replaces the
one broadcast most often.
