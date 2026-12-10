#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Run a real PostgreSQL -> P2 -> RustFS flow with temporary, pinned credentials.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly SSH_HOST="ubuntu@10.20.1.21"
readonly TMP_BASE="${TMPDIR:-/tmp}"
work_dir=""

cd "$REPO_ROOT"
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"
atlas_e0_pin_ssh_host 10.20.1.21 "${ATLAS_E0_S3_HOSTKEY_SHA256:-}"

cleanup() {
  local status=$? cleanup_failed=0
  trap - EXIT
  set +e
  atlas_e0_clear_ssh_pin
  if [ -n "$work_dir" ]; then
    if [[ "$work_dir" == "$TMP_BASE"/atlas-pg-s3-e2e.* \
          && "$work_dir" =~ /atlas-pg-s3-e2e\.[A-Za-z0-9]+$ ]]; then
      rm -rf -- "$work_dir" && test ! -e "$work_dir" || cleanup_failed=1
    else
      cleanup_failed=1
    fi
  fi
  if [ "$cleanup_failed" -eq 1 ]; then
    printf '[FAIL] Could not verify cleanup of the isolated PostgreSQL/S3 smoke files.\n' >&2
    [ "$status" -ne 0 ] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT

work_dir="$(mktemp -d "$TMP_BASE/atlas-pg-s3-e2e.XXXXXX")"
chmod 0700 "$work_dir"
s3_config="$work_dir/s3-config.json"
umask 077
: > "$s3_config"
chmod 0600 "$s3_config"

# Read the root-owned lab credential file over the pinned SSH connection directly
# into a private local file. Secret values never enter shell arguments or logs.
atlas_e0_ssh "$SSH_HOST" 'sudo -n python3 -' > "$s3_config" <<'PY'
import json, os, pathlib, re, stat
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
              targetId="e0-rustfs", insecureLabHttp=True, createBucket=True)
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

python3 tests/e2e/postgresql_backup_restore_smoke.py \
  --confirm atlas-postgresql-e2e --s3-config-file "$s3_config" "$@"
