/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_CRASH_H_
#define APP_CRASH_H_

#include <stdbool.h>
#include <stdint.h>

#include "telemetry.h"

/*
 * Move a crash captured before the last reset from no-init RAM to flash. Call after
 * store_init(). Returns true if the last reset was a crash.
 */
bool crash_init(void);

/* Crashes recorded since the storage partition was formatted. */
uint32_t crash_count(void);

/* The most recent crash, if any was ever recorded. */
bool crash_last(struct telemetry_crash *out);

#endif /* APP_CRASH_H_ */
