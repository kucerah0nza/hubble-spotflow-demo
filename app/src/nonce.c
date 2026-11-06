/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Keeps Hubble's AES-CTR nonces unique across reboots.
 *
 * Each payload is encrypted under the pair (EID counter, sequence number). With the
 * DEVICE_UPTIME counter source the SDK computes the counter as the hubble_init() argument
 * plus whole days of uptime, and by default the sequence number restarts at 0 on every
 * boot, so every reboot reuses nonces with different plaintext. This file supplies the
 * sequence number instead (CONFIG_HUBBLE_NETWORK_SEQUENCE_NONCE_CUSTOM) and persists the
 * pair, so the nonce space is consumed in one direction only:
 *
 *  - sequence numbers are reserved in blocks of SEQ_RESERVE, and the end of the reserved
 *    block is written to flash before any number in it is handed out. A reboot resumes at
 *    the end of the block, skipping at most SEQ_RESERVE numbers.
 *  - a boot continues the last counter only if enough sequence numbers remain in it for
 *    a full EID period of payloads. Otherwise it starts the next counter at sequence 0.
 *  - after a reflash, the state comes from a backup tools/flash.sh read while the old
 *    firmware ran on. Reading it reset the board, and in that last boot the old
 *    firmware reserved more numbers, possibly under the next counter. Skipping two
 *    counters steps past anything it can have used. The skip is written to flash at
 *    once, because the restore marker that triggers it counts for one boot only.
 *  - with no stored state (a new board, or storage lost), there is no telling which
 *    counters the device used before, so it starts at a random one and says so.
 *
 * The SDK reduces the counter modulo its pool of 128 before use, so after 128 counters
 * the nonces repeat regardless. That is a property of the DEVICE_UPTIME scheme, reached
 * after 128 days without reboots or far sooner in a reboot loop: a boot continues a
 * counter only while a full period of sequence numbers is left, so a counter lasts
 * about (1024 - SEQ_PER_PERIOD) / SEQ_RESERVE + 1 boots, 38 at the defaults.
 */

#include <hubble/port/crypto.h>
#include <hubble/port/sys.h>

#include <zephyr/bluetooth/crypto.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/util.h>

#include "nonce.h"
#include "store.h"

LOG_MODULE_REGISTER(nonce, CONFIG_APP_LOG_LEVEL);

#define SEQ_COUNT   (HUBBLE_MAX_SEQ_COUNTER + 1U)
#define SEQ_RESERVE 8U

#define EID_PERIOD_MS ((uint64_t)CONFIG_HUBBLE_EID_ROTATION_PERIOD_SEC * MSEC_PER_SEC)

/* Payloads one EID period can need: one per payload period, plus the one sent at boot. */
#define SEQ_PER_PERIOD                                                                       \
	(DIV_ROUND_UP(CONFIG_HUBBLE_EID_ROTATION_PERIOD_SEC, CONFIG_APP_PAYLOAD_PERIOD_S) + 1U)

BUILD_ASSERT(SEQ_PER_PERIOD + SEQ_RESERVE <= SEQ_COUNT,
	     "payload period too short for the 10-bit sequence counter");

#define POOL_SIZE    128U
#define RESTORE_SKIP 2U

/*
 * The SDK reads the EID counter from uptime, then calls hubble_sequence_counter_get(),
 * which reads uptime again. A period boundary between the two reads would pair the old
 * counter with sequence 0, so no payload is encoded this close before a boundary.
 */
#define BOUNDARY_GUARD_MS 1000U

struct nonce_state {
	uint32_t counter;  /* not reduced modulo the pool */
	uint16_t seq_next; /* first sequence number not yet reserved under counter */
};

static uint32_t base_counter;
static uint32_t counter;
static uint16_t seq_next;
static uint16_t seq_end;

static uint32_t random_counter(void)
{
	uint32_t r;

	if (bt_rand(&r, sizeof(r)) != 0) {
		r = k_cycle_get_32();
	}

	return r % POOL_SIZE;
}

uint32_t nonce_init(void)
{
	struct nonce_state st;

	if (store_read(STORE_NONCE, &st, sizeof(st)) != sizeof(st)) {
		st.counter = random_counter();
		st.seq_next = 0U;
		/*
		 * A warning, so it goes on air: if this device sent before, its earlier
		 * counters are unknown and nonces may repeat. Re-register it with Hubble.
		 */
		LOG_WRN("no nonce state, starting at random counter %u", st.counter);
	}

	if (store_restored()) {
		LOG_INF("storage restored after reflash, skipping from counter %u", st.counter);
		st.counter += RESTORE_SKIP;
		st.seq_next = 0U;
	} else if (st.seq_next + SEQ_PER_PERIOD > SEQ_COUNT) {
		st.counter++;
		st.seq_next = 0U;
	}

	/*
	 * Persist the starting point now rather than at the first payload: the restore
	 * marker is already gone, so a reset before then would resume from the backup.
	 */
	if (store_write(STORE_NONCE, &st, sizeof(st)) != 0) {
		LOG_ERR("nonce state not saved at boot");
	}

	base_counter = st.counter;
	counter = st.counter;
	seq_next = st.seq_next;
	seq_end = st.seq_next; /* nothing reserved yet in this boot */

	LOG_INF("EID counter %u (pool %u), sequence from %u", counter, counter % 128U, seq_next);

	return base_counter;
}

void nonce_wait_for_boundary(void)
{
	uint64_t into = hubble_uptime_get() % EID_PERIOD_MS;

	if (EID_PERIOD_MS - into <= BOUNDARY_GUARD_MS) {
		k_msleep((int32_t)(EID_PERIOD_MS - into) + 10);
	}
}

/*
 * Called by the SDK under its lock, once per payload, right after it computed the EID
 * counter from uptime. nonce_wait_for_boundary() before each payload keeps both reads
 * in the same period.
 */
uint16_t hubble_sequence_counter_get(void)
{
	uint32_t now = base_counter + (uint32_t)(hubble_uptime_get() / EID_PERIOD_MS);

	if (now != counter) {
		counter = now;
		seq_next = 0U;
		seq_end = 0U;
	}

	if (seq_next >= SEQ_COUNT) {
		/* Out of numbers under this counter. Out of range makes the SDK refuse to send. */
		return SEQ_COUNT;
	}

	if (seq_next >= seq_end) {
		struct nonce_state st = {
			.counter = counter,
			.seq_next = MIN(seq_next + SEQ_RESERVE, SEQ_COUNT),
		};

		if (store_write(STORE_NONCE, &st, sizeof(st)) != 0) {
			/* Unpersisted numbers could be reused after a reboot: send nothing. */
			LOG_ERR("nonce state not saved, payload withheld");
			return SEQ_COUNT;
		}
		seq_end = st.seq_next;
	}

	return seq_next++;
}
