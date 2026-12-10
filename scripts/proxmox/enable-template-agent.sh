#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Enable the Proxmox virtio channel needed by the Ubuntu QEMU Guest Agent.
set -euo pipefail

VMID="${1:-}"
ACTION="${2:---check}"
EXPECTED_NAME="k8s-template"

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

[[ "$(id -u)" -eq 0 ]] || fail 'Run as root on the Proxmox host.'
[[ "$VMID" == 100 ]] || fail 'This guarded helper only accepts the verified template VMID 100.'
[[ "$ACTION" == --check || "$ACTION" == --configure ]] || fail 'Usage: enable-template-agent.sh 100 [--check|--configure]'

config="$(qm config "$VMID")" || fail "VM ${VMID} does not exist."
grep -Fxq "name: ${EXPECTED_NAME}" <<<"$config" || fail "VM ${VMID} name does not match ${EXPECTED_NAME}."
grep -Fxq 'cores: 2' <<<"$config" || fail 'Expected the approved 2-core base VM.'
grep -Fxq 'memory: 4096' <<<"$config" || fail 'Expected the approved 4 GiB base VM.'
! grep -Eq '^template: 1$' <<<"$config" || fail 'VM is already a template.'

if grep -Fxq 'agent: enabled=1' <<<"$config"; then
  info 'Proxmox QEMU Guest Agent channel is already enabled.'
else
  [[ "$ACTION" == --configure ]] || fail 'Agent channel is disabled; rerun with --configure.'
  qm set "$VMID" --agent enabled=1
  info 'Enabled the Proxmox QEMU Guest Agent channel.'
fi

if [[ "$(qm status "$VMID" | awk '{print $2}')" == running ]]; then
  [[ "$ACTION" == --configure ]] || { info 'Guest is running; reboot is required to expose the virtio agent port.'; exit 0; }
  info 'Rebooting the guest so systemd can see the QEMU Guest Agent virtio port.'
  qm reboot "$VMID" --timeout 60
  for _ in $(seq 1 60); do
    if qm agent "$VMID" ping >/dev/null 2>&1; then
      info 'QEMU Guest Agent is responding.'
      exit 0
    fi
    sleep 2
  done
  fail 'Guest Agent did not respond within 120 seconds; inspect the guest before continuing.'
fi

info 'Agent channel is configured. Start the VM to initialize and verify the guest agent.'
