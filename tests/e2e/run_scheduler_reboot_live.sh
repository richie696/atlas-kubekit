#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Reboot the isolated VM116 manager and prove its per-user scheduler returns.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly MANAGER_HOST="ubuntu@10.20.1.20"
readonly MANAGER_FINGERPRINT="${ATLAS_E0_MANAGER_HOSTKEY_SHA256:-}"
readonly UNIT="atlas-kubekit-backup-scheduler.service"
readonly EXPECTED_TIMEOUT="2h 15min"
readonly STATE_ROOT="/home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204"
readonly MAX_WAIT_SECONDS="240"
readonly MAX_ATTEMPTS="120"
readonly CONNECT_TIMEOUT_SECONDS="1"

cd "$REPO_ROOT"
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"

[[ "$MANAGER_FINGERPRINT" =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || {
  printf 'Set ATLAS_E0_MANAGER_HOSTKEY_SHA256 to the console-confirmed VM116 fingerprint.\n' >&2
  exit 2
}
[[ -r "${ATLAS_E0_SSH_CONFIG:-}" ]] || {
  printf 'Set ATLAS_E0_SSH_CONFIG to the SSH authentication config.\n' >&2
  exit 2
}

atlas_e0_pin_ssh_host 10.20.1.20 "$MANAGER_FINGERPRINT"
trap atlas_e0_clear_ssh_pin EXIT

before="$(atlas_e0_ssh "$MANAGER_HOST" bash -s <<'REMOTE'
set -eu
test "$(hostname)" = atlas-050-manager
unit="$HOME/.config/systemd/user/atlas-kubekit-backup-scheduler.service"
test -f "$unit"
grep -Fqx '# Atlas KubeKit managed backup scheduler' "$unit"
grep -Fqx 'TimeoutStopSec=2h 15min' "$unit"
systemctl --user is-active --quiet atlas-kubekit-backup-scheduler.service
systemctl --user is-enabled --quiet atlas-kubekit-backup-scheduler.service
test "$(loginctl show-user ubuntu --property=Linger --value)" = yes
sudo -n true
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/policies
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/schedules
test ! -L /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/policies
test ! -L /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/schedules
test -z "$(find /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/policies -mindepth 1 -maxdepth 1 -print -quit)"
python3 - <<'PY'
import sqlite3
path = "/home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/schedules/backup-schedules.sqlite"
connection = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
try:
    count = connection.execute("select count(*) from policy_schedules").fetchone()[0]
finally:
    connection.close()
if count:
    raise SystemExit("refusing manager reboot with persisted schedules")
PY
systemctl --user show atlas-kubekit-backup-scheduler.service -p ActiveState -p MainPID -p NRestarts -p ExecMainStatus -p TimeoutStopUSec --no-pager
uptime --since
REMOTE
)"
printf 'Before reboot:\n%s\n' "$before"
grep -Fqx "TimeoutStopUSec=$EXPECTED_TIMEOUT" <<<"$before"
grep -Fqx 'ActiveState=active' <<<"$before"
grep -Fqx 'NRestarts=0' <<<"$before"
grep -Fqx 'ExecMainStatus=0' <<<"$before"
before_boot="$(tail -n 1 <<<"$before")"

# The SSH session is expected to terminate while systemd reboots the VM.
atlas_e0_ssh "$MANAGER_HOST" sudo -n systemctl reboot >/dev/null 2>&1 || true

after=""
for ((attempt = 1; attempt <= MAX_ATTEMPTS; attempt++)); do
  if candidate="$(atlas_e0_ssh -o "ConnectTimeout=$CONNECT_TIMEOUT_SECONDS" "$MANAGER_HOST" bash -s 2>/dev/null <<'REMOTE'
set -eu
test "$(hostname)" = atlas-050-manager
test "$(loginctl show-user ubuntu --property=Linger --value)" = yes
systemctl --user is-enabled --quiet atlas-kubekit-backup-scheduler.service
systemctl --user is-active --quiet atlas-kubekit-backup-scheduler.service
unit="$HOME/.config/systemd/user/atlas-kubekit-backup-scheduler.service"
grep -Fqx 'TimeoutStopSec=2h 15min' "$unit"
systemctl --user show atlas-kubekit-backup-scheduler.service -p ActiveState -p SubState -p MainPID -p NRestarts -p ExecMainStatus -p TimeoutStopUSec --no-pager
uptime --since
REMOTE
  )"; then
    candidate_boot="$(tail -n 1 <<<"$candidate")"
    if [[ "$candidate_boot" != "$before_boot" ]]; then
      after="$candidate"
      break
    fi
  fi
  after=""
  sleep 1
done
[[ -n "$after" ]] || {
  printf 'VM116 SSH/service did not recover within %s seconds.\n' "$MAX_WAIT_SECONDS" >&2
  exit 1
}

printf 'After reboot:\n%s\n' "$after"
grep -Fqx "TimeoutStopUSec=$EXPECTED_TIMEOUT" <<<"$after"
grep -Fqx 'ActiveState=active' <<<"$after"
grep -Fqx 'SubState=running' <<<"$after"
grep -Fqx 'NRestarts=0' <<<"$after"
grep -Fqx 'ExecMainStatus=0' <<<"$after"
after_boot="$(tail -n 1 <<<"$after")"
[[ "$after_boot" != "$before_boot" ]] || {
  printf 'VM boot timestamp did not change; reboot was not proven.\n' >&2
  exit 1
}

sleep 10
stable="$(atlas_e0_ssh "$MANAGER_HOST" systemctl --user show "$UNIT" -p ActiveState -p MainPID -p NRestarts -p ExecMainStatus --no-pager)"
printf 'Stable after reboot:\n%s\n' "$stable"
grep -Fqx 'ActiveState=active' <<<"$stable"
grep -Fqx 'NRestarts=0' <<<"$stable"
grep -Fqx 'ExecMainStatus=0' <<<"$stable"
printf 'P3 VM reboot recovery: PASS\n'
