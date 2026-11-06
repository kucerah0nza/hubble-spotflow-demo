/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Errors and warnings, relayed over the air as Spotflow compact logs. A log backend
 * takes every error- and warning-level message from any module and queues where its
 * format string sits in the log_strings section plus its first argument bytes. Spotflow
 * formats the text from the ELF, so no string goes on air and the bridge needs no table.
 *
 * Delivery is opportunistic, about one payload an hour over the crowdsourced network, so
 * a line is broadcast CONFIG_APP_LOG_RELAY_BROADCASTS times before it retires. That puts
 * the relay at a handful of lines a day: enough for faults, never a log stream.
 *
 * The queue lives in no-init RAM, so the lines logged just before a crash survive the
 * reset and go out after it. A copy in flash covers a power cut: it rounds the broadcast
 * counts down to SAVE_EVERY, so it is rewritten only when a line comes or goes and every
 * SAVE_EVERY broadcasts, and a line gets at most that many extra broadcasts after one.
 *
 * Offsets point into one build's log_strings, so both copies carry the build ID and a
 * firmware update starts with an empty queue.
 */

#include <string.h>

#include <zephyr/init.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log_backend.h>
#include <zephyr/logging/log_core.h>
#include <zephyr/logging/log_ctrl.h>
#include <zephyr/logging/log_msg.h>
#include <zephyr/sys/cbprintf.h>
#include <zephyr/sys/crc.h>
#include <zephyr/sys/iterable_sections.h>

#include "boot_info.h"
#include "build_id.h"
#include "log_relay.h"
#include "store.h"

BUILD_ASSERT(IS_ENABLED(CONFIG_LOG_FMT_SECTION),
	     "format strings must be in log_strings to be sent as an offset");

#define QUEUE_LEN   8
#define QUEUE_MAGIC 0x4C4F4751U /* "LOGQ" */
#define SAVE_EVERY  10U

TYPE_SECTION_START_EXTERN(char, log_strings);
TYPE_SECTION_END_EXTERN(char, log_strings);

struct entry {
	struct telemetry_log rec;
	uint16_t sent;
	bool used;
};

struct queue {
	uint32_t magic;
	uint32_t crc; /* over everything after it */
	uint8_t build_id[BUILD_ID_LEN];
	uint8_t cursor;
	struct entry e[QUEUE_LEN];
};

/* The copy in flash. */
struct saved_queue {
	uint8_t build_id[BUILD_ID_LEN];
	struct entry e[QUEUE_LEN];
};

static __noinit struct queue q;

static struct k_spinlock lock;

/* The queue in RAM came through the reset, and is newer than the copy in flash. */
static bool kept;

static uint32_t queue_crc(void)
{
	return crc32_ieee(q.build_id, sizeof(q) - offsetof(struct queue, build_id));
}

static void seal(void)
{
	q.crc = queue_crc();
	q.magic = QUEUE_MAGIC;
}

/*
 * Before any log message is processed: keep a queue sealed before a reset, or start
 * empty. After power-on the RAM holds noise.
 */
static int log_relay_init(void)
{
	kept = (q.magic == QUEUE_MAGIC && q.crc == queue_crc() &&
		memcmp(q.build_id, build_id_get(), BUILD_ID_LEN) == 0);
	if (!kept) {
		memset(&q, 0, sizeof(q));
		memcpy(q.build_id, build_id_get(), BUILD_ID_LEN);
		seal();
	}

	return 0;
}

SYS_INIT(log_relay_init, PRE_KERNEL_1, 0);

static void enqueue(const struct telemetry_log *rec, uint16_t sent)
{
	struct entry *slot = NULL;

	for (size_t i = 0; i < QUEUE_LEN; i++) {
		struct entry *e = &q.e[i];

		if (!e->used) {
			slot = (slot != NULL) ? slot : e;
			continue;
		}
		/* The same line again: the queued one already says it. */
		if (e->rec.fmt_offset == rec->fmt_offset && e->rec.boot_mod4 == rec->boot_mod4 &&
		    memcmp(e->rec.args, rec->args, sizeof(rec->args)) == 0) {
			return;
		}
	}

	/* Full: the entry broadcast most often is the likeliest to have got through. */
	if (slot == NULL) {
		slot = &q.e[0];
		for (size_t i = 1; i < QUEUE_LEN; i++) {
			if (q.e[i].sent > slot->sent) {
				slot = &q.e[i];
			}
		}
	}

	*slot = (struct entry){.rec = *rec, .sent = sent, .used = true};
}

static void relay_process(const struct log_backend *const backend, union log_msg_generic *msg)
{
	uint8_t level = log_msg_get_level(&msg->log);
	const char *source;
	struct telemetry_log rec = {0};
	const union cbprintf_package_hdr *hdr;
	const char *fmt;
	uint8_t *pkg;
	size_t len;
	size_t args_len;

	ARG_UNUSED(backend);

	if (level != LOG_LEVEL_ERR && level != LOG_LEVEL_WRN) {
		return;
	}

	/* The kernel's fatal error dump is a dozen lines; the crash report carries it. */
	source = log_source_name_get(log_msg_get_domain(&msg->log),
				     log_msg_get_source_id(&msg->log));
	if (source != NULL && strcmp(source, "os") == 0) {
		return;
	}

	/* A cbprintf package: header, format string pointer, then the arguments. */
	pkg = log_msg_get_package(&msg->log, &len);
	if (pkg == NULL || len < sizeof(*hdr) + sizeof(fmt)) {
		return;
	}
	hdr = (const union cbprintf_package_hdr *)pkg;
	memcpy(&fmt, pkg + sizeof(*hdr), sizeof(fmt));

	if (fmt < TYPE_SECTION_START(log_strings) || fmt >= TYPE_SECTION_END(log_strings) ||
	    (size_t)(fmt - TYPE_SECTION_START(log_strings)) > TELEMETRY_LOG_OFFSET_MAX) {
		return;
	}

	args_len = MIN(len, (size_t)hdr->desc.len * sizeof(int));
	args_len = (args_len > sizeof(*hdr) + sizeof(fmt)) ? args_len - sizeof(*hdr) - sizeof(fmt)
							     : 0U;

	rec.fmt_offset = (uint16_t)(fmt - TYPE_SECTION_START(log_strings));
	rec.severity = (level == LOG_LEVEL_ERR) ? TELEMETRY_LOG_ERR : TELEMETRY_LOG_WRN;
	rec.boot_mod4 = (uint8_t)(boot_info_count() & 0x3U);
	rec.uptime_min = (uint16_t)((k_uptime_get() / (60 * MSEC_PER_SEC)) & 0x3FFF);
	memcpy(rec.args, pkg + sizeof(*hdr) + sizeof(fmt), MIN(args_len, sizeof(rec.args)));

	K_SPINLOCK(&lock) {
		enqueue(&rec, 0U);
		seal();
	}
}

static void relay_panic(const struct log_backend *const backend)
{
	ARG_UNUSED(backend);
}

static const struct log_backend_api relay_api = {
	.process = relay_process,
	.panic = relay_panic,
};

LOG_BACKEND_DEFINE(log_backend_relay, relay_api, true);

void log_relay_restore(void)
{
	struct saved_queue saved;

	if (kept || store_read(STORE_LOG_QUEUE, &saved, sizeof(saved)) != sizeof(saved) ||
	    memcmp(saved.build_id, build_id_get(), BUILD_ID_LEN) != 0) {
		return;
	}

	K_SPINLOCK(&lock) {
		for (size_t i = 0; i < QUEUE_LEN; i++) {
			if (saved.e[i].used && saved.e[i].sent < CONFIG_APP_LOG_RELAY_BROADCASTS) {
				enqueue(&saved.e[i].rec, saved.e[i].sent);
			}
		}
		seal();
	}
}

void log_relay_save(void)
{
	struct saved_queue snap;

	/* Zeroed padding included: store_write() compares bytes to skip unchanged records. */
	memset(&snap, 0, sizeof(snap));
	memcpy(snap.build_id, build_id_get(), BUILD_ID_LEN);

	K_SPINLOCK(&lock) {
		for (size_t i = 0; i < QUEUE_LEN; i++) {
			if (q.e[i].used) {
				snap.e[i].rec = q.e[i].rec;
				snap.e[i].sent = q.e[i].sent - (q.e[i].sent % SAVE_EVERY);
				snap.e[i].used = true;
			}
		}
	}

	(void)store_write(STORE_LOG_QUEUE, &snap, sizeof(snap));
}

bool log_relay_pending(void)
{
	bool pending = false;

	K_SPINLOCK(&lock) {
		for (size_t i = 0; i < QUEUE_LEN; i++) {
			pending = pending || q.e[i].used;
		}
	}

	return pending;
}

bool log_relay_next(struct telemetry_log *out)
{
	bool found = false;

	K_SPINLOCK(&lock) {
		for (size_t n = 1; n <= QUEUE_LEN && !found; n++) {
			uint8_t i = (uint8_t)((q.cursor + n) % QUEUE_LEN);
			struct entry *e = &q.e[i];

			if (!e->used) {
				continue;
			}

			*out = e->rec;
			found = true;
			q.cursor = i;
			if (++e->sent >= CONFIG_APP_LOG_RELAY_BROADCASTS) {
				e->used = false;
			}
		}
		seal();
	}

	return found;
}
