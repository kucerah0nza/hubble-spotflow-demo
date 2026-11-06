/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_HEALTH_H_
#define APP_HEALTH_H_

#include <stdint.h>

/* Error-level log messages since boot, from any module, Zephyr's own included. */
uint32_t health_error_count(void);

/*
 * Smallest unused stack, in bytes, across all threads but idle. Optionally reports
 * which thread it was. Scans every stack, so call it once per heartbeat, not more often.
 */
uint16_t health_stack_headroom(const char **thread);

#endif /* APP_HEALTH_H_ */
