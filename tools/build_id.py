#!/usr/bin/env python3
# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
The Spotflow build ID of a firmware image: patch it into the ELF after linking, or read
it back out.

    tools/build_id.py patch build/obs/zephyr/zephyr.elf     # post-build step (CMake)
    tools/build_id.py read  build/obs/zephyr/zephyr.elf

Spotflow matches a coredump to the symbol file (ELF) it was produced by through a 20-byte
build ID. The device SDK computes it as a SHA-1 over every loaded section and patches it
into a binary descriptor (ID 0x5f0, type bytes, length 20) in the ELF. This firmware does
not run the SDK, but the bridge sends coredumps on its behalf, so the image carries the
same descriptor (app/src/build_id.c) and gets the same hash, computed the same way as the
SDK's scripts/patch_build_id.py.

Only the ELF is patched. On this SoC the post-build step that follows regenerates
zephyr.hex from the ELF (after patching the CCFG CRCs), so the hex carries it too.
"""

import hashlib
import sys

from elftools.elf.constants import SH_FLAGS
from elftools.elf.elffile import ELFFile

SYMBOL = "bindesc_entry_spotflow_build_id"
HEADER = b"\xf0\x25\x14\x00"  # descriptor ID 0x5f0, type bytes, length 20
LENGTH = 20


def _symbol_vaddr(elf):
    symtab = elf.get_section_by_name(".symtab")
    symbols = symtab.get_symbol_by_name(SYMBOL) if symtab else None
    if not symbols or len(symbols) != 1:
        raise RuntimeError(f"expected exactly one '{SYMBOL}' symbol in the ELF")
    if symbols[0]["st_size"] != len(HEADER) + LENGTH:
        raise RuntimeError(f"'{SYMBOL}' is {symbols[0]['st_size']} bytes, expected 24")
    return symbols[0]["st_value"]


def _section_of(elf, vaddr):
    for section in elf.iter_sections():
        start = section["sh_addr"]
        if section["sh_flags"] & SH_FLAGS.SHF_ALLOC and start <= vaddr < start + section["sh_size"]:
            return section
    raise RuntimeError(f"no loaded section contains 0x{vaddr:08x}")


def _file_offset(elf, vaddr):
    """File offset of the 20 build-ID bytes, after checking the descriptor header."""
    section = _section_of(elf, vaddr)
    offset = section["sh_offset"] + (vaddr - section["sh_addr"])
    elf.stream.seek(offset)
    header = elf.stream.read(len(HEADER))
    if header != HEADER:
        raise RuntimeError(f"bad build ID descriptor header {header.hex()} at 0x{offset:x}")
    return offset + len(HEADER)


def compute(elf, vaddr):
    """SHA-1 over each loaded section's address and contents, minus the build ID itself."""
    sha = hashlib.sha1()
    for section in elf.iter_sections():
        if not section["sh_flags"] & SH_FLAGS.SHF_ALLOC:
            continue
        start = section["sh_addr"]
        data = section.data()
        sha.update(start.to_bytes(8, "little"))
        if start <= vaddr < start + section["sh_size"]:
            begin = vaddr - start + len(HEADER)
            sha.update(data[:begin])
            sha.update(data[begin + LENGTH:])
        else:
            sha.update(data)
    return sha.digest()


def patch(path):
    with open(path, "rb+") as f:
        elf = ELFFile(f)
        vaddr = _symbol_vaddr(elf)
        build_id = compute(elf, vaddr)
        f.seek(_file_offset(elf, vaddr))
        f.write(build_id)
    return build_id


def read(path):
    """The build ID patched into an ELF. All zeros means it was never patched."""
    with open(path, "rb") as f:
        elf = ELFFile(f)
        f.seek(_file_offset(elf, _symbol_vaddr(elf)))
        return f.read(LENGTH)


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("patch", "read"):
        sys.exit(__doc__)
    if sys.argv[1] == "patch":
        print(f"build ID {patch(sys.argv[2]).hex()} patched into {sys.argv[2]}")
    else:
        print(read(sys.argv[2]).hex())


if __name__ == "__main__":
    main()
