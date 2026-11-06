/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <errno.h>
#include <string.h>

#include <hubble/ble.h>
#include <hubble/hubble.h>

#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/base64.h>

#include "beacon.h"
#include "nonce.h"

LOG_MODULE_REGISTER(beacon, CONFIG_APP_LOG_LEVEL);

BUILD_ASSERT(sizeof(CONFIG_APP_HUBBLE_DEVICE_KEY) > 1,
	     "No Hubble device key. Run tools/register_device.py <name> to create app/device.conf");

/* Converts milliseconds to advertising interval units of 0.625 ms. */
#define MS_TO_ADV_INTERVAL(_ms) ((_ms) * 8U / 5U)

#define ADV_INTERVAL_MIN MS_TO_ADV_INTERVAL(CONFIG_APP_ADV_INTERVAL_MS)
#define ADV_INTERVAL_MAX MS_TO_ADV_INTERVAL(CONFIG_APP_ADV_INTERVAL_MS * 11U / 10U)

/*
 * TI's link-layer API for the radio TX power (ti/ble/controller/ll/ll.h), exported by the
 * prebuilt ble_controller.a. Declared here rather than including ll.h, which drags in
 * the whole TI stack's type headers. llStatus_t is a uint8.
 *
 * The HCI route does not work in this release, measured on hardware: the controller
 * answers both opcodes hci_tl.h lists for HCI_EXT_SetTxPowerDbmCmd (0xFC2F, and the
 * "deprecated" 0xFC01) with Unknown HCI Command. Its HCI decoder simply leaves the
 * vendor TX-power commands out.
 */
extern uint8_t LL_EXT_SetTxPowerDbm(int8_t txPowerDbm, uint8_t fraction, uint8_t *cmdComplete);

#define LL_STATUS_SUCCESS 0x00

static uint8_t master_key[CONFIG_HUBBLE_KEY_SIZE];

/* Hubble advertisement: service UUID list plus service data carrying the encrypted payload. */
static uint8_t adv_buf[HUBBLE_BLE_ADV_HEADER_SIZE + HUBBLE_BLE_MAX_DATA_LEN];
static const uint16_t adv_uuids[] = {HUBBLE_BLE_UUID};
static struct bt_data adv_data[] = {
	BT_DATA(BT_DATA_UUID16_ALL, adv_uuids, sizeof(adv_uuids)),
	{.type = BT_DATA_SVC_DATA16},
};

static bool advertising;

static int decode_key(void)
{
	static const char key_b64[] = CONFIG_APP_HUBBLE_DEVICE_KEY;
	size_t olen = 0;
	int err;

	err = base64_decode(master_key, sizeof(master_key), &olen, key_b64,
			    sizeof(key_b64) - 1U);
	if (err != 0 || olen != sizeof(master_key)) {
		LOG_ERR("Device key must be %u bytes of base64 (got %u, err %d)",
			sizeof(master_key), olen, err);
		return -EINVAL;
	}

	return 0;
}

/*
 * The controller defaults to 0 dBm. A crowdsourced gateway is a phone walking past,
 * often outside the building, so every dB of link budget is more gateways in range.
 */
static int set_tx_power(int8_t dbm)
{
	uint8_t cmd_complete = 0U;

	/* Called before any advertising starts, while the link layer is idle. */
	if (LL_EXT_SetTxPowerDbm(dbm, 0U /* fraction: unused on CC23xx */, &cmd_complete) !=
	    LL_STATUS_SUCCESS) {
		return -EIO;
	}

	return 0;
}

int beacon_init(void)
{
	int err;

	err = decode_key();
	if (err != 0) {
		return err;
	}

	err = bt_enable(NULL);
	if (err != 0) {
		LOG_ERR("Bluetooth init failed (err %d)", err);
		return err;
	}

	err = set_tx_power(CONFIG_APP_TX_POWER_DBM);
	if (err != 0) {
		/* Not fatal: the device still works at the controller's default. */
		LOG_WRN("TX power %d dBm not applied (err %d)", CONFIG_APP_TX_POWER_DBM, err);
	} else {
		LOG_INF("TX power %d dBm, adv interval %u ms", CONFIG_APP_TX_POWER_DBM,
			CONFIG_APP_ADV_INTERVAL_MS);
	}

	/*
	 * DEVICE_UPTIME counter source: the first argument is the starting EID counter,
	 * not a time. nonce.c picks it so that no nonce is used twice across reboots.
	 */
	err = hubble_init(nonce_init(), master_key);
	if (err != 0) {
		LOG_ERR("Hubble init failed (err %d)", err);
		return err;
	}

	return 0;
}

int beacon_broadcast(const uint8_t *payload, size_t len)
{
	size_t out_len = sizeof(adv_buf);
	int err;

	if (len > HUBBLE_BLE_MAX_DATA_LEN) {
		return -EMSGSIZE;
	}

	nonce_wait_for_boundary();

	err = hubble_ble_advertise_get(payload, len, adv_buf, &out_len);
	if (err != 0) {
		LOG_ERR("Hubble advertisement encode failed (err %d)", err);
		return err;
	}

	adv_data[1].data = adv_buf;
	adv_data[1].data_len = (uint8_t)out_len;

	if (advertising) {
		(void)bt_le_adv_stop();
		advertising = false;
	}

	/*
	 * Non-connectable, with a fresh non-resolvable private address for every payload,
	 * as Hubble's own samples do: the encrypted EID is the identity, not the MAC.
	 */
	err = bt_le_adv_start(BT_LE_ADV_PARAM(BT_LE_ADV_OPT_USE_NRPA, ADV_INTERVAL_MIN,
					      ADV_INTERVAL_MAX, NULL),
			      adv_data, ARRAY_SIZE(adv_data), NULL, 0);
	if (err != 0) {
		LOG_ERR("Advertising start failed (err %d)", err);
		return err;
	}

	advertising = true;
	LOG_DBG("Advertising %u B payload in %u B service data", len, out_len);

	return 0;
}
