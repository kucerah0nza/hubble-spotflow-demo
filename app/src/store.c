/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <errno.h>

#include <zephyr/drivers/flash.h>
#include <zephyr/fs/nvs.h>
#include <zephyr/logging/log.h>
#include <zephyr/storage/flash_map.h>

#include "store.h"

LOG_MODULE_REGISTER(store, CONFIG_APP_LOG_LEVEL);

/*
 * Bump the low byte when a record's layout changes; the partition is then wiped and
 * starts over, except for the nonce state, whose layout must never change.
 */
#define STORE_FORMAT_MAGIC  0x48554231U /* "HUB1" */
#define STORE_FORMAT_FAMILY 0x48554200U /* "HUB" with any version */

/* What tools/flash.sh writes at the start of the restore-marker partition. */
#define RESTORE_MARKER_MAGIC 0x52545352U /* "RSTR" */

static bool restored;

static struct nvs_fs fs = {
	.flash_device = FIXED_PARTITION_DEVICE(storage_partition),
	.offset = FIXED_PARTITION_OFFSET(storage_partition),
};

static int mount(void)
{
	struct flash_pages_info page;
	int err;

	err = flash_get_page_info_by_offs(fs.flash_device, fs.offset, &page);
	if (err != 0) {
		return err;
	}

	fs.sector_size = page.size;
	fs.sector_count = FIXED_PARTITION_SIZE(storage_partition) / page.size;

	return nvs_mount(&fs);
}

static int wipe(void)
{
	int err = flash_erase(fs.flash_device, fs.offset, FIXED_PARTITION_SIZE(storage_partition));

	if (err != 0) {
		return err;
	}

	return mount();
}

/* Reads and erases the marker, so it counts for exactly one boot. */
static bool take_restore_marker(void)
{
	const off_t offset = FIXED_PARTITION_OFFSET(restore_marker_partition);
	uint32_t magic = 0U;

	if (flash_read(fs.flash_device, offset, &magic, sizeof(magic)) != 0 ||
	    magic != RESTORE_MARKER_MAGIC) {
		return false;
	}

	(void)flash_erase(fs.flash_device, offset, FIXED_PARTITION_SIZE(restore_marker_partition));

	return true;
}

int store_init(void)
{
	uint8_t nonce[16];
	ssize_t nonce_len = -1;
	uint32_t magic = 0U;
	int err;

	if (!device_is_ready(fs.flash_device)) {
		return -ENODEV;
	}

	restored = take_restore_marker();

	err = mount();
	if (err == 0 && nvs_read(&fs, STORE_FORMAT, &magic, sizeof(magic)) == sizeof(magic) &&
	    magic == STORE_FORMAT_MAGIC) {
		return 0;
	}

	LOG_WRN("storage %s, formatting", (err != 0) ? "unreadable" : "not ours or empty");

	/* An older format of ours: carry the nonce state over, losing it would reuse nonces. */
	if (err == 0 && (magic & 0xFFFFFF00U) == STORE_FORMAT_FAMILY) {
		nonce_len = nvs_read(&fs, STORE_NONCE, nonce, sizeof(nonce));
	}

	err = wipe();
	if (err != 0) {
		LOG_ERR("storage format failed (err %d)", err);
		return err;
	}

	if (nonce_len > 0 && nonce_len <= (ssize_t)sizeof(nonce)) {
		(void)store_write(STORE_NONCE, nonce, (size_t)nonce_len);
	}

	magic = STORE_FORMAT_MAGIC;

	return store_write(STORE_FORMAT, &magic, sizeof(magic));
}

bool store_restored(void)
{
	return restored;
}

ssize_t store_read(enum store_id id, void *data, size_t len)
{
	return nvs_read(&fs, id, data, len);
}

int store_write(enum store_id id, const void *data, size_t len)
{
	ssize_t rc = nvs_write(&fs, id, data, len);

	/* nvs_write returns the bytes written, or 0 when the value was already stored. */
	return (rc < 0) ? (int)rc : 0;
}
