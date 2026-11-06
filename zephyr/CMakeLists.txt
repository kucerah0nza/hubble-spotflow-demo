# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0

# Patch the Spotflow build ID into the ELF before any other post-build step: on the
# cc23x0 the CCFG CRC step that follows regenerates zephyr.hex from the ELF, so the
# flashed image carries the ID too. See tools/build_id.py.
#
# This lives in a module, not in app/CMakeLists.txt, because Zephyr collects the
# post-build commands while find_package(Zephyr) runs, before the rest of the app's
# CMakeLists.txt is read. It is prepended for the same reason the Spotflow device SDK
# prepends its own: extra post-build commands otherwise run after hex generation.
get_property(hubble_demo_post_build GLOBAL PROPERTY extra_post_build_commands)
set_property(GLOBAL PROPERTY extra_post_build_commands
  COMMAND ${PYTHON_EXECUTABLE} ${CMAKE_CURRENT_LIST_DIR}/../tools/build_id.py
          patch ${CMAKE_BINARY_DIR}/zephyr/${CONFIG_KERNEL_BIN_NAME}.elf
  ${hubble_demo_post_build}
)
