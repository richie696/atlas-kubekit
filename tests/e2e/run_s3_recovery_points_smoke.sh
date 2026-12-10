#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Transfer only the S3 adapter smoke fixture; execute it on the RustFS host so
# root-only credentials never cross SSH or appear in local command output.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SSH_HOST="ubuntu@10.20.1.21"
cd "$REPO_ROOT"
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"
atlas_e0_pin_ssh_host 10.20.1.21 "${ATLAS_E0_S3_HOSTKEY_SHA256:-}"

remote_dir=""
cleanup() {
  local status=$? cleanup_failed=0
  trap - EXIT
  set +e
  if [ -n "$remote_dir" ]; then
    if [[ "$remote_dir" =~ ^/tmp/atlas-kubekit-s3-e2e\.[A-Za-z0-9]+$ ]]; then
      atlas_e0_ssh "$SSH_HOST" \
        "sudo -n python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' '$remote_dir' && test ! -e '$remote_dir'" \
        >/dev/null 2>&1 || cleanup_failed=1
    else
      cleanup_failed=1
    fi
  fi
  atlas_e0_clear_ssh_pin
  if [ "$cleanup_failed" -eq 1 ]; then
    printf '[FAIL] Could not verify cleanup of the isolated S3 smoke temporary directory.\n' >&2
    [ "$status" -ne 0 ] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT
remote_dir="$(atlas_e0_ssh "$SSH_HOST" 'mktemp -d /tmp/atlas-kubekit-s3-e2e.XXXXXX')"
[[ "$remote_dir" =~ ^/tmp/atlas-kubekit-s3-e2e\.[A-Za-z0-9]+$ ]] || {
  printf 'Remote temporary path is unexpected.\n' >&2
  exit 1
}

COPYFILE_DISABLE=1 tar --format=ustar -czf - \
  -T tests/e2e/s3_recovery_points_payload.list \
| atlas_e0_ssh "$SSH_HOST" "tar -xzf - -C '$remote_dir'"

atlas_e0_ssh "$SSH_HOST" "sudo -n bash -s -- '$remote_dir'" <<'REMOTE'
set -Eeuo pipefail
workdir="$1"
config=/etc/default/rustfs
[ -f "$config" ] && [ "$(stat -c '%a:%U' "$config")" = "600:root" ] || {
  printf 'RustFS credential file is missing or has unsafe ownership/permissions.\n' >&2
  exit 1
}
RUSTFS_ACCESS_KEY="$(sed -n 's/^RUSTFS_ACCESS_KEY=//p' "$config")"
RUSTFS_SECRET_KEY="$(sed -n 's/^RUSTFS_SECRET_KEY=//p' "$config")"
[[ "$RUSTFS_ACCESS_KEY" =~ ^[A-F0-9]{32}$ ]] || {
  printf 'RustFS access key has an unexpected format.\n' >&2
  exit 1
}
[[ "$RUSTFS_SECRET_KEY" =~ ^[a-f0-9]{64}$ ]] || {
  printf 'RustFS secret key has an unexpected format.\n' >&2
  exit 1
}
export ATLAS_S3_ENDPOINT="http://10.20.1.21:9000"
export ATLAS_S3_INSECURE_LAB_HTTP=1
export ATLAS_S3_BUCKET="atlas-e0-temporary"
export ATLAS_S3_TARGET_ID="e0-rustfs"
export ATLAS_S3_ACCESS_KEY="$RUSTFS_ACCESS_KEY"
export ATLAS_S3_SECRET_KEY="$RUSTFS_SECRET_KEY"
cd "$workdir"
exec env PYTHONPATH="$workdir" python3 tests/e2e/s3_recovery_points_smoke.py
REMOTE
