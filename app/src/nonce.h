/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_NONCE_H_
#define APP_NONCE_H_

#include <stdint.h>

/*
 * Load the persisted nonce state, choose this boot's starting EID counter (what
 * hubble_init() takes as its first argument) and persist it. Call after store_init()
 * and bt_enable(): with no stored state it draws a random counter from the controller.
 */
uint32_t nonce_init(void);

/*
 * Sleep past an EID period boundary that is less than a second away, so the SDK's
 * counter and the sequence number of the next payload come from the same period.
 * Call right before encoding a payload.
 */
void nonce_wait_for_boundary(void);

#endif /* APP_NONCE_H_ */
