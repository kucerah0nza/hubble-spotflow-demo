/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

#include "boot_info.h"
#include "demo_faults.h"

LOG_MODULE_REGISTER(sensor, CONFIG_APP_LOG_LEVEL);

#define PERIOD_MS ((int64_t)CONFIG_APP_DEMO_FAULT_PERIOD_MIN * 60 * MSEC_PER_SEC)

/* SHT4x temperature and humidity sensor, the part this tag would carry. */
#define SHT4X_ADDR 0x44

/*
 * Each line has at most two 32-bit arguments: the over-the-air log carries the first
 * 8 argument bytes, and Spotflow formats the text from those and the ELF.
 */

static uint32_t rng_state;
static uint32_t measurement;

static struct k_work_delayable fault_work;

/* xorshift32: no entropy driver on this build, and a demo needs no more. */
static uint32_t rnd(void)
{
	rng_state ^= rng_state << 13;
	rng_state ^= rng_state >> 17;
	rng_state ^= rng_state << 5;
	return rng_state;
}

static uint32_t rnd_range(uint32_t lo, uint32_t hi)
{
	return lo + (rnd() % (hi - lo + 1U));
}

static void fire(void)
{
	measurement += rnd_range(3, 40);

	switch (rnd() % 7U) {
	case 0:
		LOG_ERR("SHT4x at 0x%02x did not ACK, measurement %u dropped", SHT4X_ADDR,
			measurement);
		break;
	case 1:
		LOG_ERR("SHT4x heater self-test failed (err %d), humidity readings suspended",
			(rnd() % 2U) ? -5 : -116);
		break;
	case 2:
		LOG_ERR("SHT4x measurement %u timed out after %u ms", measurement,
			rnd_range(120, 880));
		break;
	case 3: {
		uint32_t want = rnd() & 0xFFU;

		LOG_WRN("SHT4x humidity CRC mismatch (got 0x%02x, want 0x%02x)",
			(want ^ (1U << rnd_range(0, 7))) & 0xFFU, want);
		break;
	}
	case 4:
		LOG_WRN("LF crystal drift %d ppm, recalibrating RTC",
			(int32_t)rnd_range(40, 140) * ((rnd() % 2U) ? 1 : -1));
		break;
	case 5:
		LOG_WRN("supply sagged to %u mV during TX burst (limit %u mV)",
			rnd_range(2050, 2190), 2200);
		break;
	default:
		LOG_WRN("I2C bus recovered after SDA held low for %u us", rnd_range(200, 5000));
		break;
	}
}

static void fault_handler(struct k_work *work)
{
	ARG_UNUSED(work);

	fire();
	/* Anywhere from half to one and a half periods: regular enough, not clockwork. */
	k_work_schedule(&fault_work, K_MSEC(PERIOD_MS / 2 + (int64_t)(rnd() % PERIOD_MS)));
}

void demo_faults_init(void)
{
	rng_state = k_cycle_get_32() ^ ((uint32_t)boot_info_count() << 16) ^ 0x9E3779B9U;
	if (rng_state == 0U) {
		rng_state = 1U;
	}

	k_work_init_delayable(&fault_work, fault_handler);
	k_work_schedule(&fault_work, K_MSEC(PERIOD_MS / 2 + (int64_t)(rnd() % PERIOD_MS)));
}

void demo_faults_trigger(void)
{
	fire();
}
