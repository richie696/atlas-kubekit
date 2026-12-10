#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Run the repository's template-only guest script through Proxmox QEMU Guest Agent.
set -euo pipefail

VMID="${1:-}"
ACTION="${2:-}"
GUEST_SCRIPT="${3:-/root/prepare-pve-template.sh}"
EXPECTED_NAME="k8s-template"

fail() { printf '[ERROR] %s\n' "$*" >&2; exit 1; }
info() { printf '[INFO] %s\n' "$*"; }

[[ "$(id -u)" -eq 0 ]] || fail 'Run as root on the Proxmox host.'
[[ "$VMID" == 100 ]] || fail 'This guarded runner only accepts the verified template VMID 100.'
case "$ACTION" in --prepare|--check|--seal) ;; *) fail 'Usage: run-template-guest-script.sh 100 --prepare|--check|--seal [guest-script-path]' ;; esac
[[ -r "$GUEST_SCRIPT" ]] || fail "Guest script is not readable: ${GUEST_SCRIPT}"

config="$(qm config "$VMID")" || fail "VM ${VMID} does not exist."
grep -Fxq "name: ${EXPECTED_NAME}" <<<"$config" || fail "VM ${VMID} name does not match ${EXPECTED_NAME}."
grep -Fxq 'agent: enabled=1' <<<"$config" || fail 'Enable the QEMU Guest Agent channel before running guest preparation.'
! grep -Eq '^template: 1$' <<<"$config" || fail 'VM is already a template.'
[[ "$(qm status "$VMID" | awk '{print $2}')" == running ]] || fail 'VM must be running.'
qm agent "$VMID" ping >/dev/null 2>&1 || fail 'QEMU Guest Agent is not responding.'

info "Running guest preparation action ${ACTION} through QEMU Guest Agent."
response="$(qm guest exec "$VMID" --pass-stdin -- /bin/bash -s -- "$ACTION" <"$GUEST_SCRIPT")" \
  || fail 'Proxmox could not execute the guest preparation script.'
python3 - "$response" <<'PY'
import json
import sys

try:
    result = json.loads(sys.argv[1])
except (IndexError, json.JSONDecodeError) as exc:
    print(f'[ERROR] Invalid QEMU Guest Agent result: {exc}', file=sys.stderr)
    raise SystemExit(1)

sys.stdout.write(result.get('out-data', ''))
sys.stderr.write(result.get('err-data', ''))
if not result.get('exited', False):
    print('[ERROR] Guest preparation command did not finish synchronously.', file=sys.stderr)
    raise SystemExit(1)
raise SystemExit(int(result.get('exitcode', 1)))
PY

if [[ "$ACTION" == --seal ]]; then
  for _ in $(seq 1 60); do
    [[ "$(qm status "$VMID" | awk '{print $2}')" == stopped ]] && { info 'Guest sealed and stopped.'; exit 0; }
    sleep 2
  done
  fail 'Guest did not power off after sealing.'
fi
info 'Guest action completed successfully.'
