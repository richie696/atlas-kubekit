#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Run C1 -> P2 -> K1-P against the real cp1 and the isolated RustFS test bucket.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly TMP_BASE="${TMPDIR:-/tmp}"
readonly S3_HOST="ubuntu@10.20.1.21"
readonly CP_HOST="ubuntu@10.20.1.23"
cd "$REPO_ROOT"
runtime_cli_option=""
if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != "--protection-runtime-cli" ]; }; then
  printf 'Usage: %s [--protection-runtime-cli]\n' "$0" >&2
  exit 2
fi
if [ "${1:-}" = "--protection-runtime-cli" ]; then
  runtime_cli_option=" --protection-runtime-cli"
fi
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"

work_dir=""
remote_dir=""
cleanup() {
  local status=$? cleanup_failed=0
  trap - EXIT
  set +e
  if [ -n "$remote_dir" ]; then
    if [[ "$remote_dir" =~ ^/tmp/atlas-kubekit-cp-s3-e2e\.[A-Za-z0-9]+$ ]]; then
      atlas_e0_ssh "$CP_HOST" \
        "sudo -n python3 -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' '$remote_dir' && test ! -e '$remote_dir'" \
        >/dev/null 2>&1 || cleanup_failed=1
    else
      cleanup_failed=1
    fi
  fi
  atlas_e0_clear_ssh_pin
  if [ -n "$work_dir" ]; then
    if [[ "$work_dir" == "$TMP_BASE"/atlas-cp-s3-e2e.* \
          && "$work_dir" =~ /atlas-cp-s3-e2e\.[A-Za-z0-9]+$ ]]; then
      python3 -c 'import pathlib,shutil,sys; p=pathlib.Path(sys.argv[1]); p.is_symlink() and sys.exit(1); shutil.rmtree(p); p.exists() and sys.exit(1)' \
        "$work_dir" || cleanup_failed=1
    else
      cleanup_failed=1
    fi
  fi
  if [ "$cleanup_failed" -eq 1 ]; then
    printf '[FAIL] Could not verify cleanup of the control-plane/S3 smoke files.\n' >&2
    [ "$status" -ne 0 ] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT

work_dir="$(mktemp -d "$TMP_BASE/atlas-cp-s3-e2e.XXXXXX")"
chmod 0700 "$work_dir"
s3_config="$work_dir/s3-config.json"
umask 077
: > "$s3_config"
chmod 0600 "$s3_config"

# Pull the dedicated lab credential from its root-owned source over a verified
# SSH session. The secret is saved only in a private, short-lived local file.
atlas_e0_pin_ssh_host 10.20.1.21 "${ATLAS_E0_S3_HOSTKEY_SHA256:-}"
atlas_e0_ssh "$S3_HOST" 'sudo -n python3 -' > "$s3_config" <<'PY'
import json, pathlib, re, stat
p = pathlib.Path("/etc/default/rustfs")
s = p.stat()
if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or stat.S_IMODE(s.st_mode) != 0o600:
    raise SystemExit("RustFS credentials have unsafe ownership or mode")
values = {}
for line in p.read_text(encoding="utf-8").splitlines():
    if line.startswith("RUSTFS_ACCESS_KEY="):
        values["accessKey"] = line.split("=", 1)[1]
    elif line.startswith("RUSTFS_SECRET_KEY="):
        values["secretKey"] = line.split("=", 1)[1]
if not re.fullmatch(r"[A-F0-9]{32}", values.get("accessKey", "")):
    raise SystemExit("Unexpected RustFS access key format")
if not re.fullmatch(r"[a-f0-9]{64}", values.get("secretKey", "")):
    raise SystemExit("Unexpected RustFS secret key format")
values.update(endpoint="http://10.20.1.21:9000", bucket="atlas-e0-temporary",
              targetId="e0-rustfs", insecureLabHttp=True)
print(json.dumps(values, separators=(",", ":")))
PY
python3 - "$s3_config" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
if p.stat().st_mode & 0o077:
    raise SystemExit("S3 test credential file is not private")
value = json.loads(p.read_text(encoding="utf-8"))
if value.get("endpoint") != "http://10.20.1.21:9000" or value.get("bucket") != "atlas-e0-temporary":
    raise SystemExit("S3 test target does not match the dedicated E0 endpoint and bucket")
PY
atlas_e0_clear_ssh_pin

atlas_e0_pin_ssh_host 10.20.1.23 "${ATLAS_E0_CP_HOSTKEY_SHA256:-}"
remote_dir="$(atlas_e0_ssh "$CP_HOST" 'mktemp -d /tmp/atlas-kubekit-cp-s3-e2e.XXXXXX')"
[[ "$remote_dir" =~ ^/tmp/atlas-kubekit-cp-s3-e2e\.[A-Za-z0-9]+$ ]] || {
  printf 'Remote temporary path is unexpected.\n' >&2
  exit 1
}

COPYFILE_DISABLE=1 tar --format=ustar --exclude='__pycache__' --exclude='*.pyc' -czf - \
  06-maintain-cluster.sh VERSION locales scripts/operations scripts/lib \
  tests/e2e/control_plane_s3_backup_smoke.py \
  | atlas_e0_ssh "$CP_HOST" "tar -xzf - -C '$remote_dir'"

# Credentials travel through SSH stdin directly into the remote process; they
# are never placed in command arguments, shell history, or a remote file.
remote_command="sudo -n env PYTHONPATH='$remote_dir' python3 '$remote_dir/tests/e2e/control_plane_s3_backup_smoke.py'${runtime_cli_option}"
cat "$s3_config" | atlas_e0_ssh "$CP_HOST" "$remote_command"
