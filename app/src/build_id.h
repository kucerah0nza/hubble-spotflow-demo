/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_BUILD_ID_H_
#define APP_BUILD_ID_H_

#include <stdint.h>

#define BUILD_ID_LEN 20U

/* This image's Spotflow build ID; all zeros if the post-build patch did not run. */
const uint8_t *build_id_get(void);

#endif /* APP_BUILD_ID_H_ */
