/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <stdint.h>

#include <zephyr/drivers/hwinfo.h>
#include <zephyr/kernel.h>
#include <zephyr/toolchain.h>

#if defined(CONFIG_SOC_SERIES_CC23X0)
/* Same include style the SoC's own ccfg.c uses; the HAL puts these on the path. */
#include <inc/hw_memmap.h>
#include <inc/hw_pmud.h>
#include <inc/hw_types.h>
#define HAVE_PMUD 1
#endif

#include "boot_info.h"
#include "store.h"

static uint32_t boot_count;

static enum telemetry_reset_cause reset_cause = RESET_CAUSE_UNKNOWN;

static const char *const cause_names[] = {
	[RESET_CAUSE_UNKNOWN] = "unknown", [RESET_CAUSE_POWER_ON] = "power-on",
	[RESET_CAUSE_PIN] = "pin",         [RESET_CAUSE_SOFTWARE] = "software",
	[RESET_CAUSE_WATCHDOG] = "watchdog", [RESET_CAUSE_BROWNOUT] = "brownout",
	[RESET_CAUSE_LOCKUP] = "lockup",   [RESET_CAUSE_DEBUG] = "debug",
	[RESET_CAUSE_OTHER] = "other",     [RESET_CAUSE_CRASH] = "crash",
};

static enum telemetry_reset_cause classify(uint32_t cause)
{
	if (cause & RESET_WATCHDOG) {
		return RESET_CAUSE_WATCHDOG;
	} else if (cause & RESET_CPU_LOCKUP) {
		return RESET_CAUSE_LOCKUP;
	} else if (cause & RESET_BROWNOUT) {
		return RESET_CAUSE_BROWNOUT;
	} else if (cause & RESET_SOFTWARE) {
		return RESET_CAUSE_SOFTWARE;
	} else if (cause & RESET_POR) {
		return RESET_CAUSE_POWER_ON;
	} else if (cause & RESET_PIN) {
		return RESET_CAUSE_PIN;
	} else if (cause & RESET_DEBUG) {
		return RESET_CAUSE_DEBUG;
	} else if (cause != 0U) {
		return RESET_CAUSE_OTHER;
	}

	return RESET_CAUSE_UNKNOWN;
}

void boot_info_init(bool crashed)
{
	uint32_t cause = 0U;

	/* Counts every boot, power cycles included. Without storage it stays at 1. */
	if (store_read(STORE_BOOT_COUNT, &boot_count, sizeof(boot_count)) != sizeof(boot_count)) {
		boot_count = 0U;
	}
	boot_count++;
	(void)store_write(STORE_BOOT_COUNT, &boot_count, sizeof(boot_count));

	if (hwinfo_get_reset_cause(&cause) == 0) {
		reset_cause = classify(cause);
		(void)hwinfo_clear_reset_cause();
	}

	/* The hardware sees the reboot that followed the crash; the crash is the news. */
	if (crashed) {
		reset_cause = RESET_CAUSE_CRASH;
	}
}

uint16_t boot_info_count(void)
{
	return (uint16_t)MIN(boot_count, UINT16_MAX);
}

enum telemetry_reset_cause boot_info_reset_cause(void)
{
	return reset_cause;
}

const char *boot_info_reset_cause_str(void)
{
	return cause_names[reset_cause];
}

uint16_t boot_info_battery_mv(void)
{
#ifdef HAVE_PMUD
	/*
	 * PMUD.BAT holds the supply as a 3-bit integer and 8-bit fractional part of a volt,
	 * kept current by the always-on battery monitor. Same arithmetic as TI's
	 * BatteryMonitor_getVoltage(), without the notification driver.
	 */
	uint32_t raw = HWREG(PMUD_BASE + PMUD_O_BAT) & (PMUD_BAT_INT_M | PMUD_BAT_FRAC_M);
	uint32_t mv = ((raw * 1000U) + (1U << (PMUD_BAT_INT_S - 1U))) >> PMUD_BAT_INT_S;

	/* Below the SoC's own minimum, the monitor has not converted yet. */
	return (mv < 1700U) ? TELEMETRY_BATTERY_UNKNOWN : (uint16_t)mv;
#else
	return TELEMETRY_BATTERY_UNKNOWN;
#endif
}

int8_t boot_info_temperature_c(void)
{
#ifdef HAVE_PMUD
	/*
	 * PMUD.TEMP is a 9-bit signed integer with two fractional bits. TI's
	 * Temperature_getTemperature() then corrects for the sensor's non-linearity with
	 * T = 1.04348435 * t - 6.71741627, in 2^20 fixed point; the same is done here.
	 */
	int32_t t = (int32_t)HWREG(PMUD_BASE + PMUD_O_TEMP);

	t = (t & (PMUD_TEMP_INT_M | PMUD_TEMP_FRAC_M)) >> PMUD_TEMP_FRAC_S;
	t = (int32_t)((uint32_t)t << (32 - (PMUD_TEMP_INT_W + PMUD_TEMP_FRAC_W))) >>
	    (32 - (PMUD_TEMP_INT_W + PMUD_TEMP_FRAC_W));
	t = (t * 1094172) - 7043721;
	t = (t + ((t >= 0) ? (1 << 21) : -(1 << 21))) / (1 << 22);

	return (int8_t)CLAMP(t, -127, 127);
#else
	return TELEMETRY_TEMP_UNKNOWN;
#endif
}
