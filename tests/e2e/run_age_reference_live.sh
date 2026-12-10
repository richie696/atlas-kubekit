#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Exercise real age-backed profile encryption on VM116 using an isolated fixture.
set -Eeuo pipefail

readonly REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
readonly MANAGER_HOST="ubuntu@10.20.1.20"
readonly MANAGER_FINGERPRINT="${ATLAS_E0_MANAGER_HOSTKEY_SHA256:-}"
readonly REMOTE_TMP="/tmp/atlas-p4-age-e2e.$(uuidgen | tr '[:upper:]' '[:lower:]' | tr -d '-')"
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
cleanup() {
  local status=$?
  trap - EXIT
  set +e
  atlas_e0_ssh "$MANAGER_HOST" "case '$REMOTE_TMP' in /tmp/atlas-p4-age-e2e.[a-f0-9]*) rm -rf -- '$REMOTE_TMP';; *) exit 1;; esac"
  local cleanup_status=$?
  atlas_e0_clear_ssh_pin
  if [ "$cleanup_status" -ne 0 ]; then
    printf 'Could not verify removal of the isolated VM116 P4 fixture.\n' >&2
    [ "$status" -ne 0 ] || status=1
  fi
  exit "$status"
}
trap cleanup EXIT

atlas_e0_ssh "$MANAGER_HOST" bash -s <<REMOTE
set -eu
test "\$(hostname)" = atlas-050-manager
command -v age >/dev/null
command -v age-keygen >/dev/null
test ! -e '$REMOTE_TMP'
umask 077
mkdir -m 700 '$REMOTE_TMP'
mkdir -m 700 '$REMOTE_TMP/source'
REMOTE

COPYFILE_DISABLE=1 tar --format=ustar --exclude='__pycache__' -czf - scripts \
  | atlas_e0_ssh "$MANAGER_HOST" "tar --touch -xzf - -C '$REMOTE_TMP/source'"

result="$(atlas_e0_ssh "$MANAGER_HOST" "PYTHONPATH='$REMOTE_TMP/source' python3 - '$REMOTE_TMP'" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import sys

from scripts.operations.models import OperationError
from scripts.operations.protection.age_reference_cipher import (
    LocalAgeReferenceCipher, decode_ciphertext,
)
from scripts.operations.protection.reference_store import ProtectedReferenceStore

root = Path(sys.argv[1])
profiles = root / "profiles"
profiles.mkdir(mode=0o700)
references = profiles / "references"
references.mkdir(parents=True, mode=0o700)
legacy_ref = "secret://postgresql/legacy-e2e@v1"
legacy = {"schemaVersion": "protection-postgresql-credential/v1",
          "reference": legacy_ref, "username": "e2e-user",
          "password": "synthetic-migration-sentinel"}
legacy_path = references / (hashlib.sha256(legacy_ref.encode()).hexdigest() + ".json")
legacy_path.write_text(json.dumps(legacy, sort_keys=True, separators=(",", ":")))
legacy_path.chmod(0o600)
store = ProtectedReferenceStore(profiles)
credential = store.resolve_postgresql_credential(legacy_ref)
if (credential.username, credential.password) != ("e2e-user", "synthetic-migration-sentinel"):
    raise SystemExit("legacy credential did not resolve")
encrypted = json.loads(legacy_path.read_text())
if encrypted.get("storageFormat") != "age-encrypted-reference/v1":
    raise SystemExit("legacy record was not migrated to encrypted format")
if "synthetic-migration-sentinel" in legacy_path.read_text():
    raise SystemExit("legacy plaintext remains on disk")

new_ref = "secret://s3/new-e2e@v1"
store.save_s3_credential(new_ref, access_key="synthetic-access",
                         secret_key="synthetic-secret")
new = store.resolve_s3_credential(new_ref)
if (new.access_key, new.secret_key) != ("synthetic-access", "synthetic-secret"):
    raise SystemExit("new encrypted credential did not round-trip")
new_path = references / (hashlib.sha256(new_ref.encode()).hexdigest() + ".json")
new_disk = new_path.read_text()
if "synthetic-access" in new_disk or "synthetic-secret" in new_disk:
    raise SystemExit("new plaintext credential remains on disk")

key = profiles.parent / "protection-keys" / "protection-references.agekey"
if key.stat().st_mode & 0o777 != 0o600 or key.parent.stat().st_mode & 0o777 != 0o700:
    raise SystemExit("local KEK permissions are not owner-only")
quarantined_key = key.with_suffix(".agekey.e2e-quarantine")
os.replace(key, quarantined_key)
try:
    try:
        LocalAgeReferenceCipher(key.parent).decrypt(decode_ciphertext(json.loads(new_disk)))
    except OperationError:
        pass
    else:
        raise SystemExit("missing KEK unexpectedly decrypted profile")
    if key.exists():
        raise SystemExit("missing KEK was silently regenerated")
finally:
    os.replace(quarantined_key, key)
print("legacy migration: PASS; new credential round-trip: PASS; missing KEK fail-closed: PASS")
PY
)"
printf '%s\n' "$result"
grep -Fqx 'legacy migration: PASS; new credential round-trip: PASS; missing KEK fail-closed: PASS' <<<"$result"

service="$(atlas_e0_ssh "$MANAGER_HOST" systemctl --user show atlas-kubekit-backup-scheduler.service -p ActiveState -p NRestarts --no-pager)"
printf '%s\n' "$service"
grep -Fqx 'ActiveState=active' <<<"$service"
grep -Fqx 'NRestarts=0' <<<"$service"
printf 'VM116 isolated P4 age profile compatibility smoke: PASS\n'
