/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_LOG_RELAY_H_
#define APP_LOG_RELAY_H_

#include <stdbool.h>

#include "telemetry.h"

/*
 * After a power cut, merge the copy in flash into the queue. Call after store_init().
 * After a reset that kept RAM, the queue in RAM is newer and stays as it is.
 */
void log_relay_restore(void);

/* Update the copy in flash. Cheap when nothing changed: call it after every payload. */
void log_relay_save(void);

/* True if an error or warning is waiting to be broadcast. */
bool log_relay_pending(void);

/*
 * The next queued line to broadcast, round-robin. Each call counts one broadcast; a
 * line retires after CONFIG_APP_LOG_RELAY_BROADCASTS of them.
 */
bool log_relay_next(struct telemetry_log *out);

#endif /* APP_LOG_RELAY_H_ */
