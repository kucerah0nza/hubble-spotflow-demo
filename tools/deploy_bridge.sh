#!/usr/bin/env bash
# Copyright (c) 2026 Spotflow s.r.o.
# SPDX-License-Identifier: Apache-2.0

#
# Run the Hubble -> Spotflow bridge as a systemd service on a Debian/Ubuntu host that stays
# online, so Spotflow gets the device's data while no laptop is around (the device
# travelling).
#
# Usage:
#   tools/deploy_bridge.sh admin@bridge-host            # install or update, then (re)start
#   tools/deploy_bridge.sh admin@bridge-host firmware   # only copy archived ELFs (flash.sh)
#
#   ssh admin@bridge-host journalctl -u hubble-bridge -f    # what it is doing
#
# The host gets only what the bridge needs: its four modules, the archived ELFs, the device
# list without the device keys, and from .env the Hubble API token and the Spotflow ingest
# key. It runs without --gateway: it reads Hubble's packet stream and is no gateway itself.
#
# The service runs as its own system user, in /opt/hubble-bridge. A system user also keeps
# its output in the system journal: journald files a regular user's (UID >= 1000) output
# in a per-user journal, which log collectors reading only the system journal (spotflowd)
# never see.
#
# The bridge state (what has been published, per-boot sequence numbers, the stream
# position) moves to the host on the first deploy; from then on the host's copy is the one
# that counts. Do not run another bridge (other than --dry-run) while this one runs: both
# would publish the same packets, and with the same MQTT client ID they would keep
# disconnecting each other.
#
# Needs ssh access to the host with passwordless sudo.

set -euo pipefail

HOST="${1:?usage: tools/deploy_bridge.sh <ssh-host> [firmware]}"
WHAT="${2:-all}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
SERVICE=hubble-bridge
SVC_USER=hubble-bridge
DIR=/opt/hubble-bridge

# Everything lands owned by the service user.
copy() {
	rsync -rlptz --rsync-path="sudo -u $SVC_USER rsync" "$@"
}

if [[ "$WHAT" == firmware ]]; then
	copy "$REPO/firmware/" "$HOST:$DIR/firmware/"
	echo "ELFs copied to $HOST"
	exit 0
fi

ENV_FILE=""
for candidate in "$REPO/.env" "$REPO/../.env"; do
	[[ -f "$candidate" ]] && ENV_FILE="$candidate" && break
done
KEYS='^(HUBBLE_ORG_ID|HUBBLE_API_TOKEN|SPOTFLOW_INGEST_KEY)='
if [[ -z "$ENV_FILE" || $(grep -c -E "$KEYS" "$ENV_FILE") -ne 3 ]]; then
	echo "Need HUBBLE_ORG_ID, HUBBLE_API_TOKEN and SPOTFLOW_INGEST_KEY in .env" >&2
	exit 1
fi

echo "Installing packages on $HOST"
ssh "$HOST" "sudo apt-get update -qq &&
	sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv binutils-arm-none-eabi rsync >/dev/null &&
	{ id -u $SVC_USER >/dev/null 2>&1 ||
	  sudo useradd --system --home-dir $DIR --shell /usr/sbin/nologin $SVC_USER; } &&
	sudo install -d -o $SVC_USER -g $SVC_USER -m 750 $DIR &&
	sudo -u $SVC_USER mkdir -p $DIR/tools $DIR/devices $DIR/firmware $DIR/logs"

copy "$HERE/bridge.py" "$HERE/hubble_api.py" "$HERE/protocol.py" "$HERE/spotflow.py" \
	"$HOST:$DIR/tools/"
copy "$REPO/firmware/" "$HOST:$DIR/firmware/"

# Device files carry the device's key; the bridge needs only the ID and the name.
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
for f in "$REPO"/devices/*.json; do
	python3 -c 'import json, sys; d = json.load(open(sys.argv[1]))
print(json.dumps({"device_id": d["device_id"], "name": d["name"]}))' "$f" >"$STAGE/$(basename "$f")"
done
copy --delete "$STAGE/" "$HOST:$DIR/devices/"

grep -E "$KEYS" "$ENV_FILE" | ssh "$HOST" "sudo -u $SVC_USER sh -c 'umask 077 && cat >$DIR/.env'"

if ssh "$HOST" "sudo test -f $DIR/logs/bridge_state.json"; then
	echo "Keeping the bridge state on $HOST"
elif [[ -f "$REPO/logs/bridge_state.json" ]]; then
	echo "Moving the bridge state to $HOST"
	copy "$REPO/logs/bridge_state.json" "$HOST:$DIR/logs/"
fi

ssh "$HOST" "sudo -H -u $SVC_USER sh -c 'cd $DIR && python3 -m venv .venv &&
	.venv/bin/pip install -q --disable-pip-version-check \"paho-mqtt>=2,<3\"'"

ssh "$HOST" "sudo tee /etc/systemd/system/$SERVICE.service >/dev/null" <<EOF
[Unit]
Description=Hubble to Spotflow bridge
Wants=network-online.target
After=network-online.target

[Service]
User=$SVC_USER
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python -u tools/bridge.py
Restart=always
RestartSec=30
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF

ssh "$HOST" "sudo systemctl daemon-reload && sudo systemctl enable -q $SERVICE &&
	sudo systemctl restart $SERVICE && sleep 8 && systemctl is-active $SERVICE &&
	journalctl -u $SERVICE -n 15 --no-pager -o cat"
