/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <string.h>

#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/util.h>

#include "telemetry.h"

BUILD_ASSERT(TELEMETRY_PROTO_VERSION < 8, "version must fit in three bits");

static uint8_t header(enum telemetry_type type)
{
	return (uint8_t)((TELEMETRY_PROTO_VERSION << 5) | (type & 0x1FU));
}

/*
 * Heartbeat, 13 bytes, all multi-byte fields little-endian:
 *
 *   0      header
 *   1..3   uptime, minutes (u24, ~31 years)
 *   4..5   boot count (u16)
 *   6      reset cause (enum telemetry_reset_cause)
 *   7      battery, 20 mV units (0 = unknown, max 5.1 V)
 *   8      die temperature, degrees C (i8, -128 = unknown)
 *   9      minimum stack headroom, 16-byte units (0xFE = 4064 B or more, 0xFF = unknown)
 *   10     error count (u8, saturating)
 *   11     crash count (u8, saturating)
 *   12     firmware build id
 */
size_t telemetry_encode_heartbeat(const struct telemetry_heartbeat *hb, uint8_t *buf)
{
	uint32_t uptime_min = MIN(hb->uptime_s / 60U, 0xFFFFFFU);
	uint32_t battery = MIN(hb->battery_mv / 20U, 0xFFU);
	uint32_t headroom = (hb->stack_headroom_b == UINT16_MAX)
				    ? TELEMETRY_HEADROOM_UNKNOWN
				    : MIN(hb->stack_headroom_b / 16U, 0xFEU);

	buf[0] = header(TELEMETRY_HEARTBEAT);
	sys_put_le24(uptime_min, &buf[1]);
	sys_put_le16(hb->boot_count, &buf[4]);
	buf[6] = hb->reset_cause;
	buf[7] = (uint8_t)battery;
	buf[8] = (uint8_t)hb->temperature_c;
	buf[9] = (uint8_t)headroom;
	buf[10] = hb->error_count;
	buf[11] = hb->crash_count;
	buf[12] = hb->fw_build;

	return 13U;
}

/*
 * Crash report, 13 bytes, little-endian:
 *
 *   0      header
 *   1..4   PC at the fault
 *   5..8   LR at the fault
 *   9      fatal error reason (enum k_fatal_error_reason)
 *   10..11 boot count of the boot that crashed (u16)
 *   12     firmware build id of the image that crashed
 */
size_t telemetry_encode_crash(const struct telemetry_crash *crash, uint8_t *buf)
{
	buf[0] = header(TELEMETRY_CRASH);
	sys_put_le32(crash->pc, &buf[1]);
	sys_put_le32(crash->lr, &buf[5]);
	buf[9] = crash->reason;
	sys_put_le16(crash->boot_count, &buf[10]);
	buf[12] = crash->fw_build;

	return 13U;
}

/*
 * Log line, 13 bytes, little-endian:
 *
 *   0      header
 *   1..4   u32: bits 0-13 format string offset in log_strings, 14-15 severity,
 *          16-17 boot count modulo 4, 18-31 uptime in minutes modulo 2^14 (~11 days)
 *   5..12  first 8 bytes of the arguments, as packaged by Zephyr (zero-padded)
 */
size_t telemetry_encode_log(const struct telemetry_log *log, uint8_t *buf)
{
	uint32_t packed = (log->fmt_offset & 0x3FFFU) | ((uint32_t)(log->severity & 0x3U) << 14) |
			  ((uint32_t)(log->boot_mod4 & 0x3U) << 16) |
			  ((uint32_t)(log->uptime_min & 0x3FFFU) << 18);

	buf[0] = header(TELEMETRY_LOG);
	sys_put_le32(packed, &buf[1]);
	memcpy(&buf[5], log->args, TELEMETRY_LOG_ARGS_LEN);

	return 13U;
}
