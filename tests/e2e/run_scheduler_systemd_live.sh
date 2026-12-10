#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Deploy the current P3 candidate to VM116 and verify systemd loads its unit.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly MANAGER_HOST="ubuntu@10.20.1.20"
readonly MANAGER_FINGERPRINT="${ATLAS_E0_MANAGER_HOSTKEY_SHA256:-}"
readonly CANDIDATE_DIR="/home/ubuntu/.local/share/atlas-kubekit/0.5.0-candidate"
readonly STATE_ROOT="/home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204"
readonly UNIT="atlas-kubekit-backup-scheduler.service"
readonly EXPECTED_TIMEOUT="2h 15min"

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

# Refuse to update an unexpected host or an absent/foreign candidate install.
atlas_e0_ssh "$MANAGER_HOST" bash -s <<'REMOTE'
set -eu
test "$(hostname)" = atlas-050-manager
test -d /home/ubuntu/.local/share/atlas-kubekit/0.5.0-candidate
test ! -L /home/ubuntu/.local/share/atlas-kubekit/0.5.0-candidate
test -f "$HOME/.config/systemd/user/atlas-kubekit-backup-scheduler.service"
grep -Fqx '# Atlas KubeKit managed backup scheduler' "$HOME/.config/systemd/user/atlas-kubekit-backup-scheduler.service"
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/policies
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/history
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/profiles
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/artifacts
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/schedules
test ! -L /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/policies
test ! -L /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/history
test ! -L /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/profiles
test ! -L /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/artifacts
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
    raise SystemExit("refusing live unit restart with persisted schedules")
PY
REMOTE

# Replace only shipped program files in the already-established candidate tree.
COPYFILE_DISABLE=1 tar --format=ustar --exclude='__pycache__' -czf - \
  06-maintain-cluster.sh VERSION scripts locales \
  | atlas_e0_ssh "$MANAGER_HOST" "tar --touch -xzf - -C '$CANDIDATE_DIR'"

# Use the supported 06 installation entrypoint and retain the dedicated empty
# acceptance state paths. This performs the systemd daemon-reload and restart.
atlas_e0_ssh "$MANAGER_HOST" "cd '$CANDIDATE_DIR' && ./06-maintain-cluster.sh --protection-scheduler-service-install --policy-dir '$STATE_ROOT/policies' --protection-history-dir '$STATE_ROOT/history' --profile-dir '$STATE_ROOT/profiles' --protection-artifact-dir '$STATE_ROOT/artifacts' --schedule-dir '$STATE_ROOT/schedules'"

report="$(atlas_e0_ssh "$MANAGER_HOST" bash -s <<'REMOTE'
set -eu
unit="$HOME/.config/systemd/user/atlas-kubekit-backup-scheduler.service"
grep -Fqx 'TimeoutStopSec=2h 15min' "$unit"
systemctl --user is-active --quiet atlas-kubekit-backup-scheduler.service
systemctl --user is-enabled --quiet atlas-kubekit-backup-scheduler.service
systemctl --user show atlas-kubekit-backup-scheduler.service -p ActiveState -p SubState -p MainPID -p NRestarts -p ExecMainStatus -p TimeoutStopUSec --no-pager
REMOTE
)"
printf '%s\n' "$report"
grep -Fqx "TimeoutStopUSec=$EXPECTED_TIMEOUT" <<<"$report" || {
  printf 'systemd loaded an unexpected scheduler stop timeout.\n' >&2
  exit 1
}
grep -Fqx 'ActiveState=active' <<<"$report"
grep -Fqx 'SubState=running' <<<"$report"
grep -Fqx 'NRestarts=0' <<<"$report"
grep -Fqx 'ExecMainStatus=0' <<<"$report"

sleep 10
stable="$(atlas_e0_ssh "$MANAGER_HOST" systemctl --user show "$UNIT" -p ActiveState -p MainPID -p NRestarts -p ExecMainStatus --no-pager)"
printf '%s\n' "$stable"
grep -Fqx 'ActiveState=active' <<<"$stable"
grep -Fqx 'NRestarts=0' <<<"$stable"
grep -Fqx 'ExecMainStatus=0' <<<"$stable"
printf 'P3 Linux systemd candidate install: PASS\n'
