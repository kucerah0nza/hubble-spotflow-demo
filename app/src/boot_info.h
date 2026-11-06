/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_BOOT_INFO_H_
#define APP_BOOT_INFO_H_

#include <stdbool.h>
#include <stdint.h>

#include "telemetry.h"

/*
 * Call once, early in main, after store_init() and crash_init(). Counts this boot in
 * flash and reads and clears the hardware reset cause; crashed overrides it.
 */
void boot_info_init(bool crashed);

uint16_t boot_info_count(void);
enum telemetry_reset_cause boot_info_reset_cause(void);
const char *boot_info_reset_cause_str(void);

/* Supply voltage in mV from the always-on battery monitor, 0 if implausible. */
uint16_t boot_info_battery_mv(void);

/* Die temperature in whole degrees C, TELEMETRY_TEMP_UNKNOWN if unavailable. */
int8_t boot_info_temperature_c(void);

#endif /* APP_BOOT_INFO_H_ */
