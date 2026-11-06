#!/usr/bin/env bash
# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0

#
# Flash the Hubble observability demo onto an LP-EM-CC2340R53.
#
# The .ccxml follows from the board recorded in the build, not from an argument: each part
# needs its own (the <platform> block names the device), and flashing an image through
# another part's config is a mistake worth making impossible.
#
# The board has no onboard debugger, so this goes through a TI XDS110 probe and DSLite,
# which ships with UniFlash. `west flash` is not an option here: the board's runner wants
# TI's OpenOCD build, homebrew OpenOCD has no cc23x0 flash driver, and pyOCD has no CMSIS
# pack for this part.
#
# Two things about the .ccxml next to this script, both of which cost real time to learn:
#
#   - SWD Mode Settings must be 2. The CC2340R5x parts are SWD-only and a config left at
#     the JTAG default fails to connect with "Error -1170".
#   - It was exported from the UniFlash GUI. Hand-writing one is not worth the afternoon.
#
# Usage:
#   tools/flash.sh [build-dir]            # default: build/obs
#   DSLITE=/path/to/dslite.sh tools/flash.sh
#   CCXML=/path/to/target.ccxml tools/flash.sh
#   NO_SYMBOLS=1 tools/flash.sh           # skip the symbol file upload to Spotflow

set -euo pipefail

BUILD_DIR="${1:-build/obs}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE="$(cd "$HERE/../.." && pwd)"

cd "$WORKSPACE"

HEX="$BUILD_DIR/zephyr/zephyr.hex"

if [[ ! -f "$HEX" ]]; then
	echo "No build at $BUILD_DIR. Build first:" >&2
	echo "  west build -b lp_em_cc2340r53 hubble_demo/app -d $BUILD_DIR" >&2
	exit 1
fi

# crc_tool patches CRC32s into the CCFG region as a post-link step and the boot ROM
# verifies them, so an image built without it links fine and then does not run.
if ! grep -q "CRC_CCFG" "$BUILD_DIR/zephyr/zephyr.map" 2>/dev/null; then
	echo "warning: no CCFG CRC symbols in the map - is crc_tool installed?" >&2
	echo "         pip install lief && pip install --no-deps ti-simplelink-crc-tool" >&2
fi

if [[ -z "${DSLITE:-}" ]]; then
	DSLITE=$(ls -1 "$HOME"/ti/uniflash_*/dslite.sh /Applications/ti/uniflash_*/dslite.sh \
		2>/dev/null | head -1 || true)
fi

if [[ -z "$DSLITE" || ! -x "$DSLITE" ]]; then
	echo "dslite.sh not found. Install TI UniFlash, or point DSLITE at it:" >&2
	echo "  DSLITE=~/ti/uniflash_<version>/dslite.sh tools/flash.sh" >&2
	exit 1
fi

# The board target is recorded in the build, so the right .ccxml follows from the build
# rather than from whoever is typing. Board names are lp_em_<soc>; the files are <soc>_*.
if [[ -z "${CCXML:-}" ]]; then
	BOARD=$(sed -n 's/^CONFIG_BOARD="\(.*\)"$/\1/p' "$BUILD_DIR/zephyr/.config" 2>/dev/null || true)

	if [[ -z "$BOARD" ]]; then
		echo "Could not read CONFIG_BOARD from $BUILD_DIR/zephyr/.config." >&2
		echo "Name the target config directly: CCXML=... tools/flash.sh" >&2
		exit 1
	fi

	CCXML="$HERE/${BOARD#lp_em_}_xds110.ccxml"
fi

if [[ ! -f "$CCXML" ]]; then
	echo "No target config at $CCXML." >&2
	echo "Export one from UniFlash > Standalone Command Line > [download ccxml]." >&2
	exit 1
fi

# Archive the ELF under the build number the image reports in every heartbeat and crash
# report (CONFIG_APP_FW_BUILD_ID): the bridge symbolicates crashes with it, so a number
# must never stand for two different images. A rebuilt image under an archived number is
# refused until the number is bumped.
FW_BUILD=$(sed -n 's/^CONFIG_APP_FW_BUILD_ID=//p' "$BUILD_DIR/zephyr/.config")
ELF="$BUILD_DIR/zephyr/zephyr.elf"
ARCHIVE="$HERE/../firmware/build-$FW_BUILD"
# build_id.py needs pyelftools, which the workspace venv has.
PYTHON="${PYTHON:-$WORKSPACE/.venv/bin/python}"
[[ -x "$PYTHON" ]] || PYTHON=python3
BUILD_ID=$("$PYTHON" "$HERE/build_id.py" read "$ELF")

if [[ -z "$FW_BUILD" || "$BUILD_ID" == 0000000000000000000000000000000000000000 ]]; then
	echo "No build number or no build ID in $BUILD_DIR - was it built from hubble_demo/app?" >&2
	exit 1
fi

if [[ -f "$ARCHIVE/build_id" && "$(cat "$ARCHIVE/build_id")" != "$BUILD_ID" ]]; then
	echo "Build $FW_BUILD is already archived as a different image ($(cat "$ARCHIVE/build_id"))." >&2
	echo "Bump CONFIG_APP_FW_BUILD_ID in app/Kconfig and rebuild." >&2
	exit 1
fi

mkdir -p "$ARCHIVE"
cp "$ELF" "$ARCHIVE/zephyr.elf"
echo "$BUILD_ID" >"$ARCHIVE/build_id"
echo "Build $FW_BUILD, build ID $BUILD_ID, ELF archived in firmware/build-$FW_BUILD"

# Spotflow runs its GDB analysis when a coredump arrives, so the symbol file has to be there
# before the new image can crash. Not being able to upload is no reason not to flash.
if [[ -z "${NO_SYMBOLS:-}" ]]; then
	"$PYTHON" "$HERE/spotflow_symbols.py" "$FW_BUILD" ||
		echo "warning: symbols not in Spotflow; retry with tools/spotflow_symbols.py $FW_BUILD" >&2
fi

# The bridge on the always-on host (BRIDGE_HOST, environment or .env) needs the ELF too:
# without it a crash is published unsymbolicated and without a coredump.
BRIDGE_HOST="${BRIDGE_HOST:-$({ cat "$WORKSPACE/.env" "$HERE/../.env" 2>/dev/null || true; } |
	sed -n 's/^BRIDGE_HOST=//p' | head -n 1 | tr -d "\"'")}"
if [[ -n "$BRIDGE_HOST" ]]; then
	"$HERE/deploy_bridge.sh" "$BRIDGE_HOST" firmware ||
		echo "warning: ELF not on $BRIDGE_HOST; retry with tools/deploy_bridge.sh $BRIDGE_HOST firmware" >&2
fi

# Every flash starts with a chip erase. DSLite's "retain sectors specified in CCFG" mode
# would spare the storage partition, but on this part it fails every time with "Timeout
# when waiting for SEC-AP RX data". So the storage partition is read back first and
# programmed again with the image, together with a marker that tells the firmware its
# storage came from a backup (src/store.c, src/nonce.c). That keeps the boot count, the
# last crash and above all the nonce state across firmware updates.
#
# If the backup cannot be made, nothing is flashed: losing the nonce state means
# re-registering the device. NO_RESTORE=1 tools/flash.sh wipes the storage on purpose;
# re-register the device with Hubble afterwards (tools/register_device.py).
partition() {
	sed -n "/$1: partition@/,/reg =/s/.*reg = < *\(0x[0-9a-f]*\) \(0x[0-9a-f]*\) *>.*/\1 \2/p" \
		"$BUILD_DIR/zephyr/zephyr.dts"
}

IMAGE="$HEX"
STORAGE=$(partition storage_partition)
MARKER=$(partition restore_marker_partition)

if [[ -z "${NO_RESTORE:-}" && ( -z "$STORAGE" || -z "$MARKER" ) ]]; then
	echo "No storage or restore-marker partition in $BUILD_DIR/zephyr/zephyr.dts, so the" >&2
	echo "storage cannot be kept. Flash with NO_RESTORE=1 to wipe it (then re-register)." >&2
	exit 1
fi

if [[ -z "${NO_RESTORE:-}" ]]; then
	read -r STORAGE_ADDR STORAGE_SIZE <<<"$STORAGE"
	MARKER_ADDR=${MARKER%% *}
	BACKUP="$BUILD_DIR/storage-backup.bin"
	OBJCOPY=$(sed -n 's/^CMAKE_OBJCOPY:FILEPATH=//p' "$BUILD_DIR/CMakeCache.txt")

	# DSLite's --range length counts 32-bit words, whatever --size says.
	echo "Backing up storage ($STORAGE_SIZE bytes at $STORAGE_ADDR)"
	rm -f "$BACKUP"
	"$DSLITE" --mode memory --config="$CCXML" --range="$STORAGE_ADDR,$((STORAGE_SIZE / 4))" \
		--size=32 --output="$BACKUP" >/dev/null 2>&1 || true

	if [[ ! -s "$BACKUP" || $(wc -c <"$BACKUP") -ne $((STORAGE_SIZE)) ]]; then
		echo "Storage backup failed, nothing flashed. Check the probe and retry, or flash" >&2
		echo "with NO_RESTORE=1 to wipe the storage (then re-register the device)." >&2
		exit 1
	elif [[ -z $(LC_ALL=C tr -d '\377' <"$BACKUP" | head -c 1) ]]; then
		echo "Storage is blank, nothing to restore"
	else
		{ printf 'RSTR'; head -c 12 /dev/zero | LC_ALL=C tr '\0' '\377'; } >"$BUILD_DIR/restore-marker.bin"
		"$OBJCOPY" -I binary -O ihex --change-addresses "$STORAGE_ADDR" \
			"$BACKUP" "$BUILD_DIR/storage-backup.hex"
		"$OBJCOPY" -I binary -O ihex --change-addresses "$MARKER_ADDR" \
			"$BUILD_DIR/restore-marker.bin" "$BUILD_DIR/restore-marker.hex"

		# One Intel HEX file, with a single end-of-file record at the end.
		IMAGE="$BUILD_DIR/zephyr-with-storage.hex"
		{
			grep -v -E '^:00000001FF' "$HEX"
			grep -v -E '^:00000001FF' "$BUILD_DIR/storage-backup.hex"
			cat "$BUILD_DIR/restore-marker.hex"
		} >"$IMAGE"
		echo "Storage will be restored"
	fi
fi

# --verbose is not optional: without it DSLite prints nothing at all, success included.
echo "Flashing $IMAGE via $(basename "$CCXML")"
"$DSLITE" --mode flash --config="$CCXML" --verbose -u "$IMAGE"
