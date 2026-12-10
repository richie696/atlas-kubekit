#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Deploy the M1 exporter to VM116 through the supported 06 CLI and verify it.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly MANAGER_HOST="ubuntu@10.20.1.20"
readonly MANAGER_FINGERPRINT="${ATLAS_E0_MANAGER_HOSTKEY_SHA256:-}"
readonly CANDIDATE_DIR="/home/ubuntu/.local/share/atlas-kubekit/0.5.0-candidate"
readonly STATE_ROOT="/home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204"
readonly UNIT="atlas-kubekit-protection-metrics.service"
readonly TOKEN_FILE="/home/ubuntu/.local/state/atlas-kubekit/monitoring/prometheus-bearer-token"
readonly BIND_ADDRESS="10.20.1.20"
readonly PORT="9811"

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

atlas_e0_ssh "$MANAGER_HOST" bash -s <<'REMOTE'
set -eu
test "$(hostname)" = atlas-050-manager
test -d /home/ubuntu/.local/share/atlas-kubekit/0.5.0-candidate
test ! -L /home/ubuntu/.local/share/atlas-kubekit/0.5.0-candidate
if test -e "$HOME/.config/systemd/user/atlas-kubekit-protection-metrics.service"; then
  test ! -L "$HOME/.config/systemd/user/atlas-kubekit-protection-metrics.service"
  grep -Fqx '# Atlas KubeKit managed protection metrics exporter' \
    "$HOME/.config/systemd/user/atlas-kubekit-protection-metrics.service"
fi
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/policies
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/history
test -d /home/ubuntu/.local/state/atlas-kubekit/p3-acceptance-20261204/profiles
REMOTE

COPYFILE_DISABLE=1 tar --format=ustar --exclude='__pycache__' -czf - \
  06-maintain-cluster.sh VERSION scripts locales \
  | atlas_e0_ssh "$MANAGER_HOST" "tar --touch -xzf - -C '$CANDIDATE_DIR'"

atlas_e0_ssh "$MANAGER_HOST" "cd '$CANDIDATE_DIR' && ./06-maintain-cluster.sh --protection-metrics-service-install --policy-dir '$STATE_ROOT/policies' --protection-history-dir '$STATE_ROOT/history' --profile-dir '$STATE_ROOT/profiles' --metrics-bind-address '$BIND_ADDRESS' --metrics-port '$PORT'"

result="$(atlas_e0_ssh "$MANAGER_HOST" bash -s <<REMOTE
set -eu
unit='$UNIT'
token_file='$TOKEN_FILE'
systemctl --user is-active --quiet "\$unit"
systemctl --user is-enabled --quiet "\$unit"
test -f "\$token_file"
test ! -L "\$token_file"
test "\$(stat -c '%a' "\$token_file")" = 600
test "\$(stat -c '%a' "\$(dirname "\$token_file")")" = 700
python3 - <<'PY'
import http.client
from pathlib import Path
import re
token_path = Path("$TOKEN_FILE")
token = token_path.read_text(encoding="ascii")
if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
    raise SystemExit("exporter bearer credential is invalid")
connection = http.client.HTTPConnection("$BIND_ADDRESS", int("$PORT"), timeout=5)
connection.request("GET", "/metrics")
unauthorized = connection.getresponse()
unauthorized.read()
if unauthorized.status != 401:
    raise SystemExit("missing bearer did not return 401")
connection.close()
connection = http.client.HTTPConnection("$BIND_ADDRESS", int("$PORT"), timeout=10)
connection.request("GET", "/metrics", headers={"Authorization": "Bearer " + token})
authorized = connection.getresponse()
body = authorized.read()
connection.close()
if authorized.status != 200 or b"# HELP atlas_kubekit_backup_policy_expected" not in body:
    raise SystemExit("authenticated scrape did not return the M1 exposition")
print("Missing bearer: 401; valid bearer: 200; token remains undisclosed")
PY
systemctl --user show "\$unit" -p ActiveState -p SubState -p MainPID -p NRestarts -p ExecMainStatus --no-pager
REMOTE
)"
printf '%s\n' "$result"
grep -Fqx 'ActiveState=active' <<<"$result"
grep -Fqx 'SubState=running' <<<"$result"
grep -Fqx 'NRestarts=0' <<<"$result"
grep -Fqx 'ExecMainStatus=0' <<<"$result"

sleep 10
stable="$(atlas_e0_ssh "$MANAGER_HOST" systemctl --user show "$UNIT" -p ActiveState -p MainPID -p NRestarts -p ExecMainStatus --no-pager)"
printf '%s\n' "$stable"
grep -Fqx 'ActiveState=active' <<<"$stable"
grep -Fqx 'NRestarts=0' <<<"$stable"
grep -Fqx 'ExecMainStatus=0' <<<"$stable"
printf 'M1 Linux systemd exporter install and authenticated scrape: PASS\n'
