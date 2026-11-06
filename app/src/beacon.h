/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef APP_BEACON_H_
#define APP_BEACON_H_

#include <stddef.h>
#include <stdint.h>

/*
 * Bring up Bluetooth and the Hubble SDK with the provisioned key, starting at the EID
 * counter nonce_init() chooses. Call after store_init().
 */
int beacon_init(void);

/*
 * Encrypt payload (at most HUBBLE_BLE_MAX_DATA_LEN bytes) into a fresh Hubble
 * advertisement and broadcast it until the next call. Each call spends one value of
 * the SDK's per-EID-period sequence counter; see CONFIG_APP_PAYLOAD_PERIOD_S.
 */
int beacon_broadcast(const uint8_t *payload, size_t len);

#endif /* APP_BEACON_H_ */
