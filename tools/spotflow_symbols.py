#!/usr/bin/env python3
# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
Upload a flashed build's ELF to Spotflow as a symbol file, so Spotflow can symbolicate
the coredumps the bridge sends for it.

    tools/spotflow_symbols.py 4          # firmware/build-4/zephyr.elf
    tools/spotflow_symbols.py 4 --check  # only report what Spotflow has for build 4

Creates the firmware (FIRMWARE_SLUG) and a version "build-<n>" when missing, uploads the
ELF, then waits for Spotflow to read the build ID out of it and checks that it is the
one tools/build_id.py patched in: that ID is how Spotflow pairs a coredump with this
file. Uploading a build that is already there is a no-op.

Needs SPOTFLOW_API_KEY (a workspace API key with Firmwares and Symbol files write scopes)
and SPOTFLOW_WORKSPACE_ID, from the environment or .env. Management API reference:
https://docs.spotflow.io/api-reference
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

from hubble_api import REPO_DIR, load_env

API = "https://api.spotflow.io"
FIRMWARE_NAME = "Hubble observability demo"
FIRMWARE_SLUG = "hubble-obs"


class SpotflowApiError(RuntimeError):
    pass


class SpotflowApi:
    def __init__(self):
        load_env()
        try:
            self.key = os.environ["SPOTFLOW_API_KEY"]
            self.workspace = os.environ["SPOTFLOW_WORKSPACE_ID"]
        except KeyError as e:
            sys.exit(f"{e.args[0]} is not set (environment or .env)")

    def request(self, method, path, body=None, files=None):
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        data = None
        if files is not None:
            data, content_type = _multipart(files)
            headers["Content-Type"] = content_type
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{API}/workspaces/{self.workspace}{path}", data=data,
                                     method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise SpotflowApiError(f"{method} {path}: HTTP {e.code}: {e.read().decode()[:500]}")


def _multipart(files):
    """files: {field: (filename, bytes) or str}. Returns (body, content type)."""
    boundary = uuid.uuid4().hex
    parts = []
    for field, value in files.items():
        if isinstance(value, tuple):
            name, content = value
            head = (f'Content-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                    "Content-Type: application/octet-stream\r\n\r\n")
        else:
            head, content = f'Content-Disposition: form-data; name="{field}"\r\n\r\n', value.encode()
        parts.append(f"--{boundary}\r\n{head}".encode() + content + b"\r\n")
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def items(listing):
    """List endpoints wrap their results; accept the common shapes."""
    if isinstance(listing, list):
        return listing
    for key in ("items", "firmwares", "versions", "symbolFiles", "data"):
        if isinstance(listing, dict) and isinstance(listing.get(key), list):
            return listing[key]
    return []


def ensure_firmware(api):
    for fw in items(api.request("GET", "/firmwares")):
        if fw.get("slug") == FIRMWARE_SLUG:
            return fw
    print(f"creating firmware '{FIRMWARE_NAME}' ({FIRMWARE_SLUG})")
    return api.request("POST", "/firmwares", {"name": FIRMWARE_NAME, "slug": FIRMWARE_SLUG})


def ensure_version(api, firmware, name):
    for ver in items(api.request("GET", f"/firmwares/{firmware['id']}/versions")):
        if ver.get("name") == name:
            return ver
    print(f"creating version {name}")
    return api.request("POST", f"/firmwares/{firmware['id']}/versions", files={"name": name})


def symbol_metadata(api, build_id):
    try:
        return api.request("GET", f"/symbol-files/build-id/{build_id}/metadata")
    except SpotflowApiError as e:
        if "HTTP 404" in str(e):
            return None
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("build", type=int, help="firmware build number (CONFIG_APP_FW_BUILD_ID)")
    parser.add_argument("--check", action="store_true", help="report only, upload nothing")
    args = parser.parse_args()

    archive = REPO_DIR / "firmware" / f"build-{args.build}"
    elf, build_id_file = archive / "zephyr.elf", archive / "build_id"
    if not elf.exists():
        sys.exit(f"{elf} missing - tools/flash.sh archives it when flashing build {args.build}")
    build_id = build_id_file.read_text().strip()

    api = SpotflowApi()
    existing = symbol_metadata(api, build_id)
    if existing:
        print(f"build {args.build} ({build_id}) is in Spotflow: {json.dumps(existing)}")
        return
    if args.check:
        sys.exit(f"build {args.build} ({build_id}) has no symbol file in Spotflow")

    firmware = ensure_firmware(api)
    version = ensure_version(api, firmware, f"build-{args.build}")
    print(f"uploading {elf.relative_to(REPO_DIR)} ({elf.stat().st_size // 1024} KiB)")
    uploaded = api.request(
        "POST", f"/firmwares/{firmware['id']}/versions/{version['id']}/symbol-files",
        files={"file": ("zephyr.elf", elf.read_bytes()), "alias": f"hubble-obs-build-{args.build}"})

    # Spotflow reads the build ID out of the ELF asynchronously.
    for _ in range(30):
        meta = symbol_metadata(api, build_id)
        if meta:
            print(f"Spotflow matched build ID {build_id}: {json.dumps(meta)}")
            return
        time.sleep(2)
    sys.exit(f"uploaded ({json.dumps(uploaded)}), but Spotflow does not list build ID "
             f"{build_id} after 60 s - check the symbol file's build ID state in Spotflow")


if __name__ == "__main__":
    main()
