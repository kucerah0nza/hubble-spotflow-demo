/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_STORE_H_
#define APP_STORE_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>

/* Records kept in the storage partition. IDs are on flash: never renumber them. */
enum store_id {
	STORE_FORMAT = 1,
	STORE_BOOT_COUNT = 2,
	STORE_NONCE = 3,
	STORE_CRASH_COUNT = 4,
	STORE_LAST_CRASH = 5,
	STORE_LOG_QUEUE = 6,
};

/*
 * Mount the storage partition. A partition holding anything other than this
 * application's records (another firmware's NVS, or garbage) is erased first; an
 * older format of this application's keeps only its nonce state. Call before
 * Bluetooth is enabled, so this full erase does not stall the radio. NVS still erases
 * single sectors at run time when it collects garbage.
 */
int store_init(void);

/*
 * True if tools/flash.sh restored the storage partition from a backup in this boot's
 * flash. The backup was read while the old firmware was still running, so the records
 * may be slightly older than what that firmware last wrote.
 */
bool store_restored(void);

/* Returns the record length, or a negative error if the record does not exist. */
ssize_t store_read(enum store_id id, void *data, size_t len);

/* Writes only if the value changed, so repeated writes cost no flash wear. */
int store_write(enum store_id id, const void *data, size_t len);

#endif /* APP_STORE_H_ */
