/*
 * Copyright (c) 2026 Spotflow s.r.o.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/util.h>

#include "beacon.h"
#include "boot_info.h"
#include "build_id.h"
#include "crash.h"
#include "demo_faults.h"
#include "health.h"
#include "log_relay.h"
#include "nonce.h"
#include "store.h"
#include "telemetry.h"

LOG_MODULE_REGISTER(main, CONFIG_APP_LOG_LEVEL);

#define PAYLOAD_PERIOD_MS ((int64_t)CONFIG_APP_PAYLOAD_PERIOD_S * MSEC_PER_SEC)

/* A short green blink this often says the firmware is alive between payloads. */
#define ALIVE_PERIOD_MS 5000

/*
 * Delivery is opportunistic, so a crash report is repeated: every other payload for a
 * day after the crash, then every CRASH_REPEAT_EVERY-th payload for as long as the device
 * runs. The heartbeat's crash count says a crash happened even when no report got through.
 * Queued errors and warnings (log_relay.c) take half of the remaining payloads, the
 * heartbeat the rest.
 */
#define CRASH_BURST_MS     (24LL * 60 * 60 * MSEC_PER_SEC)
#define CRASH_REPEAT_EVERY 10U

#define DEBOUNCE_MS 300

#define EV_CRASH BIT(0)
#define EV_ERROR BIT(1)

static const struct gpio_dt_spec led_green = GPIO_DT_SPEC_GET(DT_ALIAS(led0), gpios);
static const struct gpio_dt_spec led_red = GPIO_DT_SPEC_GET(DT_ALIAS(led1), gpios);
static const struct gpio_dt_spec btn_crash = GPIO_DT_SPEC_GET(DT_ALIAS(sw0), gpios);
static const struct gpio_dt_spec btn_error = GPIO_DT_SPEC_GET(DT_ALIAS(sw1), gpios);

BUILD_ASSERT(DT_SAME_NODE(DT_GPIO_CTLR(DT_ALIAS(sw0), gpios), DT_GPIO_CTLR(DT_ALIAS(sw1), gpios)),
	     "both buttons are served by one callback on one port");

static K_EVENT_DEFINE(buttons);
static struct gpio_callback button_cb;
static bool crashed_this_boot;

/*
 * Fault injection for the demo, on button 1: a calibration lookup through a corrupted
 * pointer. The unaligned word load is a HardFault on Cortex-M0+, and the crash report's
 * PC symbolicates to this function.
 */
struct calibration {
	int32_t offset;
	int32_t gain;
};

static struct calibration *volatile calibration = (struct calibration *)0x20000003;

static __noinline int32_t sensor_apply_calibration(int32_t raw)
{
	return (raw * calibration->gain) + calibration->offset;
}

static void log_build_id(void)
{
	char hex[2U * BUILD_ID_LEN + 1U];

	(void)bin2hex(build_id_get(), BUILD_ID_LEN, hex, sizeof(hex));
	LOG_INF("build id %s", hex);
}

static void flash_led(const struct gpio_dt_spec *led, int32_t ms)
{
	(void)gpio_pin_set_dt(led, 1);
	k_msleep(ms);
	(void)gpio_pin_set_dt(led, 0);
}

static void button_pressed(const struct device *port, struct gpio_callback *cb, uint32_t pins)
{
	static int64_t last_press;
	int64_t now = k_uptime_get();

	ARG_UNUSED(port);
	ARG_UNUSED(cb);

	if (now - last_press < DEBOUNCE_MS) {
		return;
	}
	last_press = now;

	if (pins & BIT(btn_crash.pin)) {
		k_event_post(&buttons, EV_CRASH);
	}
	if (pins & BIT(btn_error.pin)) {
		k_event_post(&buttons, EV_ERROR);
	}
}

static void io_init(void)
{
	(void)gpio_pin_configure_dt(&led_green, GPIO_OUTPUT_INACTIVE);
	(void)gpio_pin_configure_dt(&led_red, GPIO_OUTPUT_INACTIVE);

	(void)gpio_pin_configure_dt(&btn_crash, GPIO_INPUT);
	(void)gpio_pin_configure_dt(&btn_error, GPIO_INPUT);
	(void)gpio_pin_interrupt_configure_dt(&btn_crash, GPIO_INT_EDGE_TO_ACTIVE);
	(void)gpio_pin_interrupt_configure_dt(&btn_error, GPIO_INT_EDGE_TO_ACTIVE);

	gpio_init_callback(&button_cb, button_pressed, BIT(btn_crash.pin) | BIT(btn_error.pin));
	(void)gpio_add_callback(btn_crash.port, &button_cb);
}

static void handle_buttons(uint32_t events)
{
	if (events & EV_ERROR) {
		demo_faults_trigger();
		flash_led(&led_red, 50);
	}

	if (events & EV_CRASH) {
		LOG_WRN("injecting a fault from button 1");
		(void)gpio_pin_set_dt(&led_red, 1);
		/* The red LED stays on until the reboot. */
		LOG_INF("calibrated: %d", sensor_apply_calibration(42));
	}
}

enum slot {
	SLOT_HEARTBEAT,
	SLOT_CRASH,
	SLOT_LOG,
};

/* What payload n carries. */
static enum slot slot_for(uint32_t n)
{
	struct telemetry_crash crash;
	bool burst = crashed_this_boot && k_uptime_get() < CRASH_BURST_MS;

	if (crash_last(&crash)) {
		if (burst && (n % 2U) == 0U) {
			return SLOT_CRASH;
		}
		if (!burst && (n % CRASH_REPEAT_EVERY) == (CRASH_REPEAT_EVERY - 1U)) {
			return SLOT_CRASH;
		}
	}

	/* During a burst the odd payloads remain; logs get every other one of those. */
	if (log_relay_pending() && (n % (burst ? 4U : 2U)) == 1U) {
		return SLOT_LOG;
	}

	return SLOT_HEARTBEAT;
}

static void send_crash_report(void)
{
	struct telemetry_crash crash;
	uint8_t buf[TELEMETRY_MAX_LEN];

	(void)crash_last(&crash);

	if (beacon_broadcast(buf, telemetry_encode_crash(&crash, buf)) == 0) {
		LOG_INF("crash report: boot %u build %u reason %u pc 0x%08x lr 0x%08x",
			crash.boot_count, crash.fw_build, crash.reason, crash.pc, crash.lr);
		flash_led(&led_red, 200);
	}
}

static void send_log(void)
{
	struct telemetry_log log;
	uint8_t buf[TELEMETRY_MAX_LEN];

	if (!log_relay_next(&log)) {
		return;
	}

	if (beacon_broadcast(buf, telemetry_encode_log(&log, buf)) == 0) {
		LOG_INF("log: %s at log_strings+0x%04x, boot %u mod 4, %u min",
			log.severity == TELEMETRY_LOG_ERR ? "error" : "warning", log.fmt_offset,
			log.boot_mod4, log.uptime_min);
		flash_led(&led_red, 20);
	}
}

static void send_heartbeat(void)
{
	const char *tightest;
	struct telemetry_heartbeat hb = {
		.uptime_s = (uint32_t)(k_uptime_get() / MSEC_PER_SEC),
		.boot_count = boot_info_count(),
		.reset_cause = boot_info_reset_cause(),
		.battery_mv = boot_info_battery_mv(),
		.temperature_c = boot_info_temperature_c(),
		.stack_headroom_b = health_stack_headroom(&tightest),
		.error_count = (uint8_t)MIN(health_error_count(), UINT8_MAX),
		.crash_count = (uint8_t)MIN(crash_count(), UINT8_MAX),
		.fw_build = CONFIG_APP_FW_BUILD_ID,
	};
	uint8_t buf[TELEMETRY_MAX_LEN];
	size_t len = telemetry_encode_heartbeat(&hb, buf);

	if (beacon_broadcast(buf, len) == 0) {
		LOG_INF("heartbeat: up %us boot %u bat %umV temp %dC stack %uB (%s) err %u crash %u",
			hb.uptime_s, hb.boot_count, hb.battery_mv, hb.temperature_c,
			hb.stack_headroom_b, tightest, hb.error_count, hb.crash_count);
		LOG_HEXDUMP_DBG(buf, len, "payload");
		flash_led(&led_green, 200);
	}
}

int main(void)
{
	int64_t next_payload;
	int64_t next_alive;
	int64_t wait_ms = 0;
	uint32_t n = 0U;
	int err;

	err = store_init();
	if (err != 0) {
		/* nonce.c then withholds every payload rather than risk reusing a nonce. */
		LOG_ERR("storage unavailable (err %d)", err);
	}

	crashed_this_boot = crash_init();
	log_relay_restore();
	boot_info_init(crashed_this_boot);
	io_init();
	if (IS_ENABLED(CONFIG_APP_DEMO_FAULTS)) {
		demo_faults_init();
	}

	LOG_INF("%s build %u, boot %u, reset: %s, crashes %u", CONFIG_APP_DEVICE_NAME,
		CONFIG_APP_FW_BUILD_ID, boot_info_count(), boot_info_reset_cause_str(),
		crash_count());
	LOG_INF("hubble device %s", CONFIG_APP_HUBBLE_DEVICE_ID);
	log_build_id();

	if (beacon_init() != 0) {
		LOG_ERR("beacon init failed, nothing will be sent");
		return 0;
	}

	next_payload = k_uptime_get();
	next_alive = next_payload + ALIVE_PERIOD_MS;

	for (;;) {
		uint32_t events = k_event_wait(&buttons, EV_CRASH | EV_ERROR, false,
					       K_MSEC(wait_ms));
		int64_t now;

		if (events != 0U) {
			k_event_clear(&buttons, events);
			handle_buttons(events);
		}

		now = k_uptime_get();
		if (now >= next_payload) {
			switch (slot_for(n)) {
			case SLOT_CRASH:
				send_crash_report();
				break;
			case SLOT_LOG:
				send_log();
				break;
			default:
				send_heartbeat();
				break;
			}
			log_relay_save();
			n++;
			next_payload += PAYLOAD_PERIOD_MS;
			next_alive = now + ALIVE_PERIOD_MS;
		} else if (now >= next_alive) {
			flash_led(&led_green, 20);
			next_alive += ALIVE_PERIOD_MS;
		}

		wait_ms = MAX(MIN(next_payload, next_alive) - k_uptime_get(), 0);
	}

	return 0;
}
