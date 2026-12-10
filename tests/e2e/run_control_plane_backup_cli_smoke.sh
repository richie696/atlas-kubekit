#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Exercise the legacy 06 backup-create/backup-verify path with private temporary artifacts.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly CP_HOST="ubuntu@10.20.1.23"
cd "$REPO_ROOT"
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"

remote_dir=""
cleanup() {
  local status=$? cleanup_failed=0
  trap - EXIT
  set +e
  if [ -n "$remote_dir" ]; then
    if [[ "$remote_dir" =~ ^/tmp/atlas-kubekit-cp-cli-e2e\.[A-Za-z0-9]+$ ]]; then
      atlas_e0_ssh "$CP_HOST" \
        "sudo -n python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' '$remote_dir' && test ! -e '$remote_dir'" \
        >/dev/null 2>&1 || cleanup_failed=1
    else
      cleanup_failed=1
    fi
  fi
  atlas_e0_clear_ssh_pin
  if [ "$cleanup_failed" -eq 1 ]; then
    printf '[FAIL] Could not verify cleanup of the legacy C1 CLI temporary directory.\n' >&2
    [ "$status" -ne 0 ] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT

atlas_e0_pin_ssh_host 10.20.1.23 "${ATLAS_E0_CP_HOSTKEY_SHA256:-}" || exit $?
remote_dir="$(atlas_e0_ssh "$CP_HOST" 'mktemp -d /tmp/atlas-kubekit-cp-cli-e2e.XXXXXX')"
[[ "$remote_dir" =~ ^/tmp/atlas-kubekit-cp-cli-e2e\.[A-Za-z0-9]+$ ]] || {
  printf 'Remote temporary path is unexpected.\n' >&2
  exit 1
}

COPYFILE_DISABLE=1 tar --format=ustar --exclude='__pycache__' --exclude='*.pyc' -czf - \
  06-maintain-cluster.sh VERSION scripts/operations scripts/lib locales \
  tests/e2e/control_plane_backup_cli_smoke.py \
  | atlas_e0_ssh "$CP_HOST" "tar -xzf - -C '$remote_dir'"

atlas_e0_ssh "$CP_HOST" "sudo -n bash -s -- '$remote_dir'" <<'REMOTE'
set -Eeuo pipefail
workdir="$1"
[ "$(hostname -s)" = cp1 ] || { printf 'Wrong source control-plane host.\n' >&2; exit 1; }
hostname -I | tr ' ' '\n' | grep -Fxq '10.20.1.23' || {
  printf 'Source control-plane address check failed.\n' >&2
  exit 1
}
cd "$workdir"
exec env PYTHONPATH="$workdir" python3 tests/e2e/control_plane_backup_cli_smoke.py
REMOTE
