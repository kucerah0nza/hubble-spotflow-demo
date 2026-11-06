/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log_backend.h>
#include <zephyr/logging/log_core.h>
#include <zephyr/logging/log_msg.h>
#include <zephyr/sys/atomic.h>

#include "health.h"

static atomic_t errors;

/*
 * A log backend that prints nothing and counts error-level messages. Every LOG_ERR in
 * the image, Zephyr's and Hubble's included, then shows up in the heartbeat without the
 * call sites knowing about it.
 */
static void count_process(const struct log_backend *const backend, union log_msg_generic *msg)
{
	ARG_UNUSED(backend);

	if (log_msg_get_level(&msg->log) == LOG_LEVEL_ERR) {
		atomic_inc(&errors);
	}
}

static void count_panic(const struct log_backend *const backend)
{
	ARG_UNUSED(backend);
}

static const struct log_backend_api count_api = {
	.process = count_process,
	.panic = count_panic,
};

LOG_BACKEND_DEFINE(log_backend_error_count, count_api, true);

uint32_t health_error_count(void)
{
	return (uint32_t)atomic_get(&errors);
}

struct headroom {
	size_t min;
	const char *name;
};

static void headroom_cb(const struct k_thread *thread, void *user_data)
{
	struct headroom *h = user_data;
	size_t unused;

	/* The idle thread's stack is minimal by design and its use never changes. */
	if (k_thread_priority_get((k_tid_t)thread) == K_IDLE_PRIO) {
		return;
	}

	if (k_thread_stack_space_get(thread, &unused) == 0 && unused < h->min) {
		h->min = unused;
		h->name = k_thread_name_get((k_tid_t)thread);
	}
}

uint16_t health_stack_headroom(const char **thread)
{
	struct headroom h = {.min = SIZE_MAX, .name = NULL};

	/*
	 * Unlocked: scanning every stack takes a while, and the locked variant keeps
	 * interrupts off for all of it. This application's threads never exit.
	 */
	k_thread_foreach_unlocked(headroom_cb, &h);

	if (thread != NULL) {
		*thread = (h.name != NULL) ? h.name : "?";
	}

	if (h.min == SIZE_MAX) {
		return UINT16_MAX; /* nothing measured */
	}

	return (uint16_t)MIN(h.min, UINT16_MAX - 1U);
}
