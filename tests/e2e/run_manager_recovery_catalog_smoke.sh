#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Run the shipped 06 list/fetch commands on VM116 without source-cluster access.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly S3_HOST="ubuntu@10.20.1.21"
readonly MANAGER_HOST="ubuntu@10.20.1.20"
readonly TMP_BASE="${TMPDIR:-/tmp}"
readonly S3_FINGERPRINT="${ATLAS_E0_S3_HOSTKEY_SHA256:-}"
readonly MANAGER_FINGERPRINT="${ATLAS_E0_MANAGER_HOSTKEY_SHA256:-}"
work_dir=""
manager_dir=""

cd "$REPO_ROOT"
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"

cleanup() {
  local status=$? cleanup_failed=0
  trap - EXIT
  set +e
  if [[ -n "$manager_dir" && -n "${ATLAS_E0_PIN_DIR:-}" ]]; then
    if [[ -n "$work_dir" && -s "$work_dir/s3-config.json" ]]; then
      python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"), end="")' \
        "$work_dir/s3-config.json" \
        | atlas_e0_ssh "$MANAGER_HOST" "cd '$manager_dir' && python3 tests/e2e/manager_recovery_catalog_fixture.py \\
            --action cleanup --s3-config-stdin \\
            --private-directory '$manager_dir/fixture-private' \\
            --state-file '$manager_dir/fixture-state.json'" >/dev/null 2>&1 || cleanup_failed=1
    fi
    atlas_e0_ssh "$MANAGER_HOST" "python3 -c 'import pathlib,shutil,sys; shutil.rmtree(sys.argv[1])' '$manager_dir' && test ! -e '$manager_dir'" \
      >/dev/null 2>&1 || cleanup_failed=1
  fi
  atlas_e0_clear_ssh_pin
  if [[ -n "$work_dir" ]]; then
    python3 -c 'import pathlib,shutil,sys; shutil.rmtree(sys.argv[1])' "$work_dir" \
      || cleanup_failed=1
  fi
  if [[ "$cleanup_failed" -eq 1 ]]; then
    printf 'Temporary-resource cleanup failed for the isolated S3/manager smoke test.\n' >&2
    [[ "$status" -ne 0 ]] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT

[[ "$S3_FINGERPRINT" =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || {
  printf 'Set ATLAS_E0_S3_HOSTKEY_SHA256 to the console-confirmed VM117 fingerprint.\n' >&2
  exit 2
}
[[ "$MANAGER_FINGERPRINT" =~ ^SHA256:[A-Za-z0-9+/]{43}$ ]] || {
  printf 'Set ATLAS_E0_MANAGER_HOSTKEY_SHA256 to the console-confirmed VM116 fingerprint.\n' >&2
  exit 2
}
[[ -r "${ATLAS_E0_SSH_CONFIG:-}" ]] || {
  printf 'Set ATLAS_E0_SSH_CONFIG to the SSH authentication config.\n' >&2
  exit 2
}

work_dir="$(mktemp -d "$TMP_BASE/atlas-manager-recovery-e2e.XXXXXX")"
chmod 0700 "$work_dir"
umask 077
: > "$work_dir/s3-config.json"
chmod 0600 "$work_dir/s3-config.json"

# The RustFS host key is pinned before reading its root-only, mode-0600 credential file.
atlas_e0_pin_ssh_host 10.20.1.21 "$S3_FINGERPRINT"
atlas_e0_ssh "$S3_HOST" 'sudo -n python3 -' >"$work_dir/s3-config.json" <<'PY'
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
atlas_e0_clear_ssh_pin

python3 - "$work_dir/s3-config.json" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
if p.is_symlink() or p.stat().st_mode & 0o077:
    raise SystemExit("S3 test credential file is not private")
config = json.loads(p.read_text(encoding="utf-8"))
if config.get("endpoint") != "http://10.20.1.21:9000" or config.get("bucket") != "atlas-e0-temporary":
    raise SystemExit("S3 test target is not the dedicated E0 RustFS endpoint and bucket")
PY

# Pin the manager, stage only the shipped CLI runtime, and pass S3 credentials via SSH stdin.
atlas_e0_pin_ssh_host 10.20.1.20 "$MANAGER_FINGERPRINT"
manager_dir="$(atlas_e0_ssh "$MANAGER_HOST" 'mktemp -d /tmp/atlas-kubekit-manager-recovery.XXXXXX')"
[[ "$manager_dir" =~ ^/tmp/atlas-kubekit-manager-recovery\.[A-Za-z0-9]+$ ]] || {
  printf 'Remote manager temporary path is unexpected.\n' >&2
  exit 1
}
atlas_e0_ssh "$MANAGER_HOST" "chmod 0700 '$manager_dir'"
COPYFILE_DISABLE=1 tar --format=ustar -czf - \
  06-maintain-cluster.sh VERSION scripts locales \
  tests/e2e/manager_recovery_catalog_fixture.py \
  tests/e2e/manager_recovery_catalog_runner.py \
  tests/e2e/manager_recovery_catalog_isolated.sh \
  | atlas_e0_ssh "$MANAGER_HOST" "tar -xzf - -C '$manager_dir'"

fixture_report="$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"), end="")' \
  "$work_dir/s3-config.json" \
  | atlas_e0_ssh "$MANAGER_HOST" "cd '$manager_dir' && python3 tests/e2e/manager_recovery_catalog_fixture.py \\
      --action publish --s3-config-stdin \\
      --private-directory '$manager_dir/fixture-private' \\
      --state-file '$manager_dir/fixture-state.json'")"
fixture_values=()
while IFS= read -r value; do
  fixture_values+=("$value")
done < <(python3 -c 'import json,sys; s=json.load(sys.stdin); [print(s[k]) for k in ("clusterIdentity","recoveryPointId","objectId","objectName","artifactSha256","artifactSize","plaintextSha256")]' \
  <<<"$fixture_report")
[[ "${#fixture_values[@]}" -eq 7 ]] || {
  printf 'Could not read isolated recovery-point fixture metadata.\n' >&2
  exit 1
}

remote_command="cd '$manager_dir' && bash tests/e2e/manager_recovery_catalog_isolated.sh -- \
  python3 tests/e2e/manager_recovery_catalog_runner.py \
  --cli '$manager_dir/06-maintain-cluster.sh' \
  --cluster-identity '${fixture_values[0]}' \
  --recovery-point-id '${fixture_values[1]}' \
  --object-id '${fixture_values[2]}' \
  --object-name '${fixture_values[3]}' \
  --artifact-sha256 '${fixture_values[4]}' \
  --artifact-size '${fixture_values[5]}' \
  --plaintext-sha256 '${fixture_values[6]}' \
  --identity-file '$manager_dir/fixture-private/age-identity.txt' \
  --s3-config-stdin"
python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"), end="")' \
  "$work_dir/s3-config.json" | atlas_e0_ssh "$MANAGER_HOST" "$remote_command"

printf '%s\n' "$fixture_report"
