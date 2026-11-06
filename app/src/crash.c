/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/arch/cpu.h>
#include <zephyr/fatal.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/logging/log_ctrl.h>
#include <zephyr/sys/reboot.h>

#include "boot_info.h"
#include "crash.h"
#include "store.h"

LOG_MODULE_REGISTER(crash, CONFIG_APP_LOG_LEVEL);

#define CRASH_MAGIC 0x43524153U /* "CRAS" */

/*
 * The fault handler cannot safely write flash (the fault may have happened with the flash
 * driver's lock held), so it leaves the record in RAM that the reset does not clear, and
 * crash_init() moves it to flash on the next boot. A power cycle in between loses it.
 */
static __noinit struct {
	uint32_t magic;
	struct telemetry_crash rec;
} crash_ram;

static uint32_t count;
static struct telemetry_crash last;
static bool have_last;

/*
 * Replaces Zephyr's default handler, which halts. The kernel has already logged the
 * exception frame; with deferred logging it is only queued, and LOG_PANIC() below
 * flushes it to the console.
 */
void k_sys_fatal_error_handler(unsigned int reason, const struct arch_esf *esf)
{
	crash_ram.rec = (struct telemetry_crash){
		.pc = (esf != NULL) ? esf->basic.pc : 0U,
		.lr = (esf != NULL) ? esf->basic.lr : 0U,
		.reason = (uint8_t)reason,
		.boot_count = boot_info_count(),
		.fw_build = CONFIG_APP_FW_BUILD_ID,
	};
	crash_ram.magic = CRASH_MAGIC;

	LOG_PANIC();
	LOG_ERR("fatal error %u at pc 0x%08x, rebooting", reason, crash_ram.rec.pc);

	/*
	 * WARM, not COLD: the cc23x0 SoC's sys_arch_reboot() maps WARM to Power_reset(), a
	 * full system reset, and silently does nothing for COLD.
	 */
	sys_reboot(SYS_REBOOT_WARM);
}

bool crash_init(void)
{
	if (store_read(STORE_CRASH_COUNT, &count, sizeof(count)) != sizeof(count)) {
		count = 0U;
	}
	have_last = (store_read(STORE_LAST_CRASH, &last, sizeof(last)) == sizeof(last));

	if (crash_ram.magic != CRASH_MAGIC) {
		return false;
	}

	crash_ram.magic = 0U;
	last = crash_ram.rec;
	have_last = true;
	count++;

	(void)store_write(STORE_LAST_CRASH, &last, sizeof(last));
	(void)store_write(STORE_CRASH_COUNT, &count, sizeof(count));

	LOG_INF("crash #%u in boot %u (build %u): reason %u, pc 0x%08x, lr 0x%08x", count,
		last.boot_count, last.fw_build, last.reason, last.pc, last.lr);

	return true;
}

uint32_t crash_count(void)
{
	return count;
}

bool crash_last(struct telemetry_crash *out)
{
	if (have_last) {
		*out = last;
	}

	return have_last;
}
