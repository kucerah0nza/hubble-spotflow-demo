# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0

cmake_minimum_required(VERSION 3.20.0)

# The device's Hubble identity and key live in app/device.conf, written by
# tools/register_device.py and never committed. Pick it up automatically so a plain
# `west build` produces a working image; without it the build stops with a message
# saying how to create one (the BUILD_ASSERT in src/beacon.c).
if(EXISTS ${CMAKE_CURRENT_LIST_DIR}/device.conf)
  list(APPEND EXTRA_CONF_FILE ${CMAKE_CURRENT_LIST_DIR}/device.conf)
endif()

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(hubble_observability)

target_sources(app PRIVATE
  src/main.c
  src/beacon.c
  src/boot_info.c
  src/build_id.c
  src/crash.c
  src/demo_faults.c
  src/health.c
  src/log_relay.c
  src/nonce.c
  src/store.c
  src/telemetry.c
)
