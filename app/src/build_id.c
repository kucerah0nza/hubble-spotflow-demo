/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include "build_id.h"

/*
 * Spotflow's build ID descriptor: header (ID 0x5f0, type bytes, length 20), then 20 bytes
 * that tools/build_id.py fills in after linking with a hash of the image. Spotflow uses it
 * to match a crash to this image's ELF; the bridge reads it from the archived ELF and sends
 * it with every coredump. Same layout and symbol name as the Spotflow device SDK.
 */
const uint8_t bindesc_entry_spotflow_build_id[4 + BUILD_ID_LEN] = {
	0xf0, 0x25, 0x14, 0x00,
};

const uint8_t *build_id_get(void)
{
	return &bindesc_entry_spotflow_build_id[4];
}
