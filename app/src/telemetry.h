/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_TELEMETRY_H_
#define APP_TELEMETRY_H_

#include <stddef.h>
#include <stdint.h>

/*
 * The over-the-air observability protocol. Every message is at most 13 bytes, the
 * Hubble BLE payload limit, and stands alone: the link is one-way and lossy, so no
 * message may depend on another having arrived. Counters are cumulative for the same
 * reason - a missed heartbeat loses resolution, never information.
 *
 * Byte 0 is the header: protocol version in the top three bits, message type in the
 * low five. tools/protocol.py is the decoder and must change in step with this file;
 * PROTOCOL.md is the reference for both.
 */

#define TELEMETRY_PROTO_VERSION 1U
#define TELEMETRY_MAX_LEN       13U

enum telemetry_type {
	TELEMETRY_HEARTBEAT = 0x01,
	TELEMETRY_CRASH = 0x02,
	TELEMETRY_LOG = 0x03,
};

/* Reset causes as carried on the wire, ordered by what an engineer wants to hear first. */
enum telemetry_reset_cause {
	RESET_CAUSE_UNKNOWN = 0,
	RESET_CAUSE_POWER_ON = 1,
	RESET_CAUSE_PIN = 2,
	RESET_CAUSE_SOFTWARE = 3,
	RESET_CAUSE_WATCHDOG = 4,
	RESET_CAUSE_BROWNOUT = 5,
	RESET_CAUSE_LOCKUP = 6,
	RESET_CAUSE_DEBUG = 7,
	RESET_CAUSE_OTHER = 8,
	/* A fatal error, captured by crash.c and reported in a TELEMETRY_CRASH message. */
	RESET_CAUSE_CRASH = 9,
};

/* Sentinels for fields the device could not measure. */
#define TELEMETRY_BATTERY_UNKNOWN 0U
#define TELEMETRY_TEMP_UNKNOWN    INT8_MIN
#define TELEMETRY_HEADROOM_UNKNOWN 0xFFU

struct telemetry_heartbeat {
	uint32_t uptime_s;
	uint16_t boot_count;
	uint8_t reset_cause;
	uint16_t battery_mv;
	int8_t temperature_c;
	/* Smallest unused stack across monitored threads, in bytes. */
	uint16_t stack_headroom_b;
	uint8_t error_count;
	uint8_t crash_count;
	uint8_t fw_build;
};

/* The last fatal error: where it happened, and in which boot of which build. */
struct telemetry_crash {
	uint32_t pc;
	uint32_t lr;
	uint8_t reason; /* enum k_fatal_error_reason */
	uint16_t boot_count;
	uint8_t fw_build;
};

/* Log severities as carried on the wire. Only errors and warnings are relayed today. */
enum telemetry_log_severity {
	TELEMETRY_LOG_ERR = 0,
	TELEMETRY_LOG_WRN = 1,
	TELEMETRY_LOG_INF = 2,
	TELEMETRY_LOG_DBG = 3,
};

#define TELEMETRY_LOG_OFFSET_MAX 0x3FFFU /* 14 bits */
#define TELEMETRY_LOG_ARGS_LEN   8U

/*
 * One log line in Spotflow's compact form: where its format string sits in the ELF's
 * log_strings section, and the first argument bytes exactly as Zephyr packaged them.
 * Spotflow reads the string from the ELF, so the text never goes on air.
 */
struct telemetry_log {
	uint16_t fmt_offset; /* from the start of log_strings */
	uint8_t severity;    /* enum telemetry_log_severity */
	uint8_t boot_mod4;   /* boot count of the boot that logged it, modulo 4 */
	uint16_t uptime_min; /* uptime when logged, minutes, modulo 2^14 */
	uint8_t args[TELEMETRY_LOG_ARGS_LEN];
};

/* Encode into buf (at least TELEMETRY_MAX_LEN bytes). Returns the encoded length. */
size_t telemetry_encode_heartbeat(const struct telemetry_heartbeat *hb, uint8_t *buf);
size_t telemetry_encode_crash(const struct telemetry_crash *crash, uint8_t *buf);
size_t telemetry_encode_log(const struct telemetry_log *log, uint8_t *buf);

#endif /* APP_TELEMETRY_H_ */
