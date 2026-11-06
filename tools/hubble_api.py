# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0
"""
Minimal client for the Hubble Platform API (https://api.hubble.com), standard library only.

Credentials come from the environment, or from a .env file in the repository or the west
workspace above it (first one found wins):

    HUBBLE_ORG_ID=<uuid>
    HUBBLE_API_TOKEN=<token>

The API is not uniform about its path prefix: the v2 device routes live under /api/v2,
the v1 routes directly under /v1. Both are spelled out here rather than guessed.
"""

import base64
import json
import os
import pathlib
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://api.hubble.com"

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent


class HubbleApiError(RuntimeError):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


def load_env():
    """Fill os.environ from the first .env found, without overriding what is set."""
    for candidate in (REPO_DIR / ".env", REPO_DIR.parent / ".env"):
        if not candidate.is_file():
            continue
        for line in candidate.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
        break


class HubbleApi:
    def __init__(self, org_id=None, token=None):
        load_env()
        self.org_id = org_id or os.environ.get("HUBBLE_ORG_ID")
        self.token = token or os.environ.get("HUBBLE_API_TOKEN")
        if not self.org_id or not self.token:
            raise SystemExit("HUBBLE_ORG_ID and HUBBLE_API_TOKEN must be set (env or .env)")

    def _request(self, method, path, query=None, body=None, headers=None):
        url = BASE_URL + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = resp.read()
                return json.loads(payload) if payload else None, dict(resp.headers)
        except urllib.error.HTTPError as e:
            raise HubbleApiError(e.code, e.read().decode(errors="replace")) from None

    def check(self):
        return self._request("GET", f"/v1/org/{self.org_id}/check")[0]

    def list_devices(self):
        return self._request("GET", f"/api/v2/org/{self.org_id}/devices",
                             query={"limit": 100})[0]["devices"]

    def register_device(self, name, encryption="AES-256-CTR", counter_source="DEVICE_UPTIME",
                        tags=None):
        body = {
            "n_devices": 1,
            "encryption": encryption,
            "names": [name],
            "eid_rotation": {"counter_source": counter_source},
        }
        if tags:
            body["tags"] = [tags]
        return self._request("POST", f"/api/v2/org/{self.org_id}/devices", body=body)[0][
            "devices"][0]

    def packets(self, continuation_token=None, start=None, end=None, device_id=None):
        """One page of the packet stream. Returns (packets, continuation_token, retry_after)."""
        query = {}
        headers = {}
        if continuation_token:
            headers["Continuation-Token"] = continuation_token
        else:
            if start is not None:
                query["start"] = int(start)
            if end is not None:
                query["end"] = int(end)
            if device_id:
                query["device_id"] = device_id
        body, resp_headers = self._request("GET", f"/v1/org/{self.org_id}/packets",
                                           query=query or None, headers=headers)
        # Header names are case-insensitive on the wire; normalise before looking up.
        lower = {k.lower(): v for k, v in resp_headers.items()}
        retry_after = lower.get("retry-after")
        return ((body or {}).get("packets", []), lower.get("continuation-token"),
                int(retry_after) if retry_after else None)

    def decode(self, advertisements, platform_version="hubble_demo"):
        """
        Act as a gateway: submit raw advertisements this host heard, get them back decoded.

        Each advertisement is {"payload": raw service data (bytes), "rssi": dBm,
        "timestamp": epoch s, "location": {...}}. Hubble decrypts the ones it recognises,
        returns them in the packet stream's format, and also stores them, so they show up
        in the stream (with a `gateway` block) and in Hubble Dash. A real location matters:
        Hubble's own CLI ingests with a placeholder at the North Pole, and those packets
        never appear in the stream.
        """
        body = {
            "advertisements": [dict(adv, payload=base64.b64encode(adv["payload"]).decode())
                               for adv in advertisements],
            "metadata": {"platform": "macos", "platform_version": platform_version},
        }
        resp, _ = self._request("POST", f"/v1/org/{self.org_id}/packets/decode", body=body)
        return (resp or {}).get("packets", [])
