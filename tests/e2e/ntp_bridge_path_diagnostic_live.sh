#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Capture one authorized NTP request at the VM tap and Proxmox bridge.
set -Eeuo pipefail

readonly PVE="root@10.20.1.10"
readonly PVE_ADDRESS="10.20.1.10"
readonly VM="ubuntu@10.20.1.21"
readonly VM_ADDRESS="10.20.1.21"
readonly NTP_ADDRESS="119.28.206.193"
readonly BRIDGE="vmbr0"

if [[ ! -r "${ATLAS_E0_SSH_CONFIG:-}" ]]; then
  printf 'Set ATLAS_E0_SSH_CONFIG to the SSH authentication config.\n' >&2
  exit 2
fi

# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"
PVE_PIN_DIR=""
VM_PIN_DIR=""
capture_output=""
capture_pid=""
cleanup() {
  if [[ -n "$capture_pid" ]] && kill -0 "$capture_pid" 2>/dev/null; then
    kill "$capture_pid" 2>/dev/null || true
    wait "$capture_pid" 2>/dev/null || true
  fi
  [[ -z "$capture_output" ]] || rm -f -- "$capture_output"
  [[ -z "$PVE_PIN_DIR" ]] || rm -rf -- "$PVE_PIN_DIR"
  [[ -z "$VM_PIN_DIR" ]] || rm -rf -- "$VM_PIN_DIR"
}
trap cleanup EXIT

atlas_e0_pin_ssh_host "$PVE_ADDRESS" "${ATLAS_E0_PVE_HOSTKEY_SHA256:-}"
PVE_PIN_DIR="$ATLAS_E0_PIN_DIR"
PVE_KNOWN_HOSTS="$ATLAS_E0_PIN_KNOWN_HOSTS"
atlas_e0_pin_ssh_host "$VM_ADDRESS" "${ATLAS_E0_S3_HOSTKEY_SHA256:-}"
VM_PIN_DIR="$ATLAS_E0_PIN_DIR"
VM_KNOWN_HOSTS="$ATLAS_E0_PIN_KNOWN_HOSTS"

ssh_pve() {
  ATLAS_E0_PIN_KNOWN_HOSTS="$PVE_KNOWN_HOSTS" atlas_e0_ssh "$@"
}

ssh_vm() {
  ATLAS_E0_PIN_KNOWN_HOSTS="$VM_KNOWN_HOSTS" atlas_e0_ssh "$@"
}

bridge_port="$(ssh_pve -o ConnectTimeout=8 "$PVE" \
  "bridge link show master $BRIDGE | awk 'NR == 1 {gsub(/:/, \"\", \$2); print \$2}'")"
if [[ ! "$bridge_port" =~ ^[[:alnum:]_.-]+$ ]]; then
  printf 'Could not identify a safe bridge port for %s.\n' "$BRIDGE" >&2
  exit 1
fi

capture_output="$(mktemp "${TMPDIR:-/tmp}/atlas-ntp-bridge.XXXXXX")"

printf 'Capturing one VM117 UDP/123 probe on tap117i0 and %s (%s bridge port) for 10 seconds.\n' \
  "$bridge_port" "$BRIDGE"
ssh_pve -o ConnectTimeout=8 "$PVE" \
  "timeout -s INT 10 tcpdump -n -l -i any 'host $NTP_ADDRESS and udp port 123' 2>&1" \
  >"$capture_output" &
capture_pid=$!
sleep 1

ssh_vm -o ConnectTimeout=8 "$VM" bash -s <<'REMOTE'
python3 - <<'PY'
import socket
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
packet = bytes([0x1b]) + bytes(47)
sent = sock.sendto(packet, ("119.28.206.193", 123))
print("sent", sent, "bytes to 119.28.206.193:123")
PY
REMOTE

capture_status=0
wait "$capture_pid" || capture_status=$?
capture_pid=""
cat "$capture_output"

if ! grep -q 'listening on any' "$capture_output"; then
  printf 'PVE tcpdump did not start; bridge-path conclusion unavailable.\n' >&2
  exit 1
fi
if grep -Eq 'tap117i0[[:space:]]+(In|P)[[:space:]]+IP .* > .*\.123:' "$capture_output" \
    && grep -Eq "$bridge_port[[:space:]]+Out[[:space:]]+IP .* > .*\.123:" "$capture_output"; then
  printf 'RESULT: VM117 request crossed its PVE tap and left the host through %s.\n' \
    "$bridge_port"
  if grep -Eq "$bridge_port[[:space:]]+In[[:space:]]+IP .*\.123 > 10\.20\.1\.21" "$capture_output"; then
    printf 'RESULT: an NTP reply also reached the PVE bridge.\n'
  else
    printf 'RESULT: no UDP/123 reply was observed at the PVE bridge port during this capture.\n'
    printf 'NEXT: inspect the ASUS gateway/uplink or upstream return path; guest-to-PVE-port egress is proven for this probe only.\n'
  fi
else
  printf 'RESULT: probe did not appear on both VM tap ingress and PVE bridge egress; inspect capture above.\n' >&2
  exit 1
fi

[[ "$capture_status" == 124 || "$capture_status" == 0 || "$capture_status" == 130 ]]
