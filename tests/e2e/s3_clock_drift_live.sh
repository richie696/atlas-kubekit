#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Read-only clock comparison for the C1/P4 S3 preflight.
set -Eeuo pipefail

readonly S3_HOST="ubuntu@10.20.1.21"
readonly CP_HOST="ubuntu@10.20.1.23"
# shellcheck source=tests/e2e/lib/ssh_host_pin.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/ssh_host_pin.sh"

cleanup() {
  atlas_e0_clear_ssh_pin
}
trap cleanup EXIT

atlas_e0_pin_ssh_host 10.20.1.21 "${ATLAS_E0_S3_HOSTKEY_SHA256:-}"
rustfs_time="$(atlas_e0_ssh -o ConnectTimeout=10 "$S3_HOST" 'date -u +%Y-%m-%dT%H:%M:%SZ')"
s3_date="$(python3 - <<'PY'
from urllib.request import urlopen
with urlopen("http://10.20.1.21:9000/health/ready", timeout=5) as response:
    if response.status != 200:
        raise SystemExit("RustFS readiness endpoint is not ready")
    value = response.headers.get("Date")
    if not value:
        raise SystemExit("RustFS readiness response has no Date header")
    print(value)
PY
)"
atlas_e0_clear_ssh_pin

atlas_e0_pin_ssh_host 10.20.1.23 "${ATLAS_E0_CP_HOSTKEY_SHA256:-}"
cp_time="$(atlas_e0_ssh -o ConnectTimeout=10 "$CP_HOST" 'date -u +%Y-%m-%dT%H:%M:%SZ')"

python3 - "$cp_time" "$s3_date" "$rustfs_time" <<'PY'
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import sys

cp = datetime.strptime(sys.argv[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
s3 = parsedate_to_datetime(sys.argv[2])
if s3.tzinfo is None:
    raise SystemExit("RustFS Date header has no timezone")
s3 = s3.astimezone(timezone.utc)
rustfs = datetime.strptime(sys.argv[3], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
local = datetime.now(timezone.utc)
differences = {
    "sourceMinusLocalSeconds": round((cp - local).total_seconds()),
    "rustfsMinusLocalSeconds": round((s3 - local).total_seconds()),
    "sourceMinusRustfsSeconds": round((cp - s3).total_seconds()),
    "rustfsGuestMinusLocalSeconds": round((rustfs - local).total_seconds()),
    "rustfsHttpMinusGuestSeconds": round((s3 - rustfs).total_seconds()),
    "sourceMinusRustfsGuestSeconds": round((cp - rustfs).total_seconds()),
}
print(json.dumps({
    "localUtc": local.isoformat(timespec="seconds"),
    "sourceControlPlaneUtc": cp.isoformat(timespec="seconds"),
    "rustfsHttpDateUtc": s3.isoformat(timespec="seconds"),
    "rustfsGuestUtc": rustfs.isoformat(timespec="seconds"),
    "maxAllowedSkewSeconds": 900,
    "differences": differences,
    "sourceAndRustfsWithinLimit": abs(differences["sourceMinusRustfsGuestSeconds"]) <= 900,
    "rustfsHttpMatchesGuestWithinLimit": abs(differences["rustfsHttpMinusGuestSeconds"]) <= 900,
}, sort_keys=True))
PY
