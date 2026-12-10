#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Convert the prepared, sealed Ubuntu guest into the KubeKit Proxmox template.
set -euo pipefail

VMID="${1:-}"
CONFIRM="${2:-}"
EXPECTED_NAME="k8s-template"

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

[[ "$(id -u)" -eq 0 ]] || fail 'Run as root on the Proxmox host.'
[[ "$VMID" == 100 ]] || fail 'This guarded finalizer only accepts the verified template VMID 100.'
[[ "$CONFIRM" == "CONVERT-VM-${VMID}-TO-TEMPLATE" ]] || fail "Explicit confirmation required: CONVERT-VM-${VMID}-TO-TEMPLATE"

config="$(qm config "$VMID")" || fail "VM ${VMID} does not exist."
grep -Fxq "name: ${EXPECTED_NAME}" <<<"$config" || fail "VM ${VMID} name does not match ${EXPECTED_NAME}."
grep -Fxq 'cores: 2' <<<"$config" || fail 'Expected the approved 2-core base template; refusing unexpected CPU changes.'
grep -Fxq 'memory: 4096' <<<"$config" || fail 'Expected the approved 4 GiB base template; refusing unexpected memory changes.'
grep -Eq '^scsi0: local-lvm:vm-100-disk-0([,]|$)' <<<"$config" || fail 'Expected VM 100 root disk on local-lvm; refusing unexpected disk topology.'
! grep -Eq '^template: 1$' <<<"$config" || fail 'VM is already a template.'
[[ "$(qm status "$VMID" | awk '{print $2}')" == stopped ]] || fail 'VM must be stopped after guest --seal.'
grep -Eq '^ide2: local:iso/ubuntu-24\.04\.5-live-server-amd64\.iso,' <<<"$config" || fail 'Expected installer ISO is not mounted; refusing an unexpected media configuration.'

pvesm status --storage local-lvm | awk '$1 == "local-lvm" && $3 == "active" { found=1 } END { exit !found }' \
  || fail 'local-lvm storage is not active.'

info 'Validated VM 100, its stopped state, 2C/4G base profile, disk, ISO, and local-lvm storage.'
info 'Replacing the installer ISO with a Proxmox Cloud-Init drive and enabling QEMU Guest Agent.'
qm set "$VMID" \
  --ide2 local-lvm:cloudinit \
  --boot order=scsi0 \
  --agent enabled=1 \
  --ipconfig0 ip=dhcp \
  --serial0 socket \
  --vga serial0

config="$(qm config "$VMID")"
grep -Eq '^ide2: local-lvm:vm-100-cloudinit,' <<<"$config" || fail 'Cloud-Init drive was not attached as expected.'
grep -Fxq 'agent: enabled=1' <<<"$config" || fail 'QEMU Guest Agent is not enabled in the VM configuration.'
grep -Fxq 'boot: order=scsi0' <<<"$config" || fail 'VM boot order is not limited to the system disk.'
! grep -q '^ciuser:' <<<"$config" || fail 'Do not override the Ubuntu cloud image default user; it creates deprecated Cloud-Init user data.'
grep -Fxq 'ipconfig0: ip=dhcp' <<<"$config" || fail 'Default clone network is not DHCP.'

qm template "$VMID"
config="$(qm config "$VMID")"
grep -Fxq 'template: 1' <<<"$config" || fail 'Proxmox did not mark VM 100 as a template.'
info 'VM 100 is now a Proxmox template. Clones use the Ubuntu image default user; set each clone IP and CPU/memory before first boot.'
