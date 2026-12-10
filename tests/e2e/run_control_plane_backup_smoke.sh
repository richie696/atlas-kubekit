#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Run a read-only etcd/configuration backup check on the isolated source CP.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly SSH_HOST="ubuntu@10.20.1.23"
cd "$REPO_ROOT"

fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"
atlas_e0_pin_ssh_host 10.20.1.23 "${ATLAS_E0_CP_HOSTKEY_SHA256:-}" || exit $?

workdir=""
cleanup() {
  local status=$? cleanup_failed=0
  trap - EXIT
  set +e
  if [ -n "$workdir" ]; then
    if [[ "$workdir" =~ ^/tmp/atlas-kubekit-cp-e2e\.[A-Za-z0-9]+$ ]]; then
      atlas_e0_ssh "$SSH_HOST" \
        "if [ -e '$workdir' ]; then sudo -n python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' '$workdir'; fi; test ! -e '$workdir'" \
        >/dev/null 2>&1 || cleanup_failed=1
    else
      cleanup_failed=1
    fi
  fi
  atlas_e0_clear_ssh_pin
  if [ "$cleanup_failed" -eq 1 ]; then
    printf '[FAIL] Could not verify cleanup of the isolated C1 temporary directory.\n' >&2
    [ "$status" -ne 0 ] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT
workdir="$(atlas_e0_ssh -o ConnectTimeout=10 "$SSH_HOST" 'mktemp -d /tmp/atlas-kubekit-cp-e2e.XXXXXX')"
[[ "$workdir" =~ ^/tmp/atlas-kubekit-cp-e2e\.[A-Za-z0-9]+$ ]] || fail "remote temporary path is unexpected"

COPYFILE_DISABLE=1 tar --format=ustar --exclude='__pycache__' --exclude='*.pyc' -czf - \
  scripts/operations scripts/lib tests/e2e/control_plane_backup_smoke.py \
  | atlas_e0_ssh "$SSH_HOST" "tar -xzf - -C '$workdir'"

atlas_e0_ssh "$SSH_HOST" "sudo -n bash -s -- '$workdir'" <<'REMOTE'
set -Eeuo pipefail
workdir="$1"
[ "$(hostname -s)" = cp1 ] || { printf 'Wrong source control-plane host.\n' >&2; exit 1; }
hostname -I | tr ' ' '\n' | grep -Fxq '10.20.1.23' || {
  printf 'Source control-plane address check failed.\n' >&2
  exit 1
}
cd "$workdir"
exec env PYTHONPATH="$workdir" python3 tests/e2e/control_plane_backup_smoke.py
REMOTE
