#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Remove the legacy Proxmox ciuser override from the verified KubeKit template.
set -euo pipefail

VMID="${1:-}"
EXPECTED_NAME="k8s-template"

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

[[ "$(id -u)" -eq 0 ]] || fail 'Run as root on the Proxmox host.'
[[ "$VMID" == 100 ]] || fail 'This helper only accepts the verified template VMID 100.'

config="$(qm config "$VMID")" || fail "VM ${VMID} does not exist."
grep -Fxq "name: ${EXPECTED_NAME}" <<<"$config" || fail "VM ${VMID} name does not match ${EXPECTED_NAME}."
grep -Fxq 'template: 1' <<<"$config" || fail 'VM 100 must already be a Proxmox template.'
grep -Fxq 'agent: enabled=1' <<<"$config" || fail 'QEMU Guest Agent must remain enabled.'
[[ "$(qm status "$VMID" | awk '{print $2}')" == stopped ]] || fail 'VM 100 must remain stopped.'

if grep -q '^ciuser:' <<<"$config"; then
  qm set "$VMID" --delete ciuser
  info 'Removed the ciuser override so Cloud-Init uses the Ubuntu image default user.'
else
  info 'No ciuser override is present.'
fi

qm cloudinit update "$VMID"
user_data="$(qm cloudinit dump "$VMID" user)"
! grep -q '^user:' <<<"$user_data" || fail 'Generated Cloud-Init user data still contains the deprecated user field.'
grep -q '^users:' <<<"$user_data" || fail 'Generated Cloud-Init user list is missing.'
info 'Generated Cloud-Init user data uses the non-deprecated users list.'
