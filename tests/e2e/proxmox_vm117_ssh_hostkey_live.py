#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Read VM117's ED25519 host fingerprint through the pinned Proxmox Guest Agent."""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


PVE_HOST = "10.20.1.10"
PVE_HOSTKEY_SHA256 = "SHA256:UUHVc++JIQq9fEiUtzslQZKSgjKqoQMWyinoWop7plU"
VMID = 117
VM_NAME = "atlas-050-s3"

REMOTE = r'''import base64, json, re, subprocess, sys
plan=json.loads(base64.b64decode("@PAYLOAD@"))

def run(args, timeout=15):
    return subprocess.run(args, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False, timeout=timeout)

def need(ok, reason):
    if not ok:
        raise RuntimeError(reason)

try:
    cfg=run(["qm", "config", "117"])
    need(cfg.returncode == 0, "vm-config-unavailable")
    values=dict(line.split(": ", 1) for line in cfg.stdout.splitlines() if ": " in line)
    need(values.get("name") == "atlas-050-s3", "vm-identity-mismatch")
    state=run(["qm", "status", "117"])
    need(state.returncode == 0 and state.stdout.strip().endswith("running"),
         "vm-not-running")
    result=run(["qm", "guest", "exec", "117", "--synchronous", "1",
        "--timeout", "10", "--", "/usr/bin/ssh-keygen", "-lf",
        "/etc/ssh/ssh_host_ed25519_key.pub"], timeout=20)
    need(result.returncode == 0, "guest-agent-command-failed")
    payload=json.loads(result.stdout)
    need(payload.get("exitcode") == 0, "guest-host-key-read-failed")
    match=re.search(r"\bSHA256:[A-Za-z0-9+/]{43}\b", payload.get("out-data", ""))
    need(match is not None, "guest-host-key-fingerprint-invalid")
    observed=match.group(0)
    expected=plan["expectedFingerprint"]
    status="matches-expected" if observed == expected else "fingerprint-mismatch"
    print(json.dumps({"status":status, "vmid":117, "name":"atlas-050-s3",
        "expectedFingerprint":expected, "observedFingerprint":observed,
        "source":"pinned-proxmox-qemu-guest-agent"}, sort_keys=True))
    raise SystemExit(0 if observed == expected else 1)
except SystemExit:
    raise
except Exception as error:
    message=re.sub(r"[^A-Za-z0-9 _.,:/=-]", "?", str(error))[:160]
    print(json.dumps({"status":"failed", "error":message}, sort_keys=True))
    raise SystemExit(1)
'''


def validate_fingerprint(value: str) -> str:
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", value):
        raise ValueError("expected fingerprint must be an ED25519 SHA256 fingerprint")
    return value


def remote_program(expected_fingerprint: str) -> bytes:
    expected = validate_fingerprint(expected_fingerprint)
    payload = base64.b64encode(json.dumps(
        {"expectedFingerprint": expected}, sort_keys=True,
    ).encode("utf-8")).decode("ascii")
    return REMOTE.replace("@PAYLOAD@", payload).encode("utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-fingerprint", required=True,
                        help="console-confirmed VM117 ED25519 SHA256 fingerprint")
    args = parser.parse_args(argv)
    try:
        remote = remote_program(args.expected_fingerprint)
    except ValueError as error:
        parser.error(str(error))

    config = os.environ.get("ATLAS_E0_SSH_CONFIG", "")
    if not config or not Path(config).is_file():
        print("Set ATLAS_E0_SSH_CONFIG to the SSH authentication config.", file=sys.stderr)
        return 2
    if not shutil.which("ssh"):
        print("SSH client is required.", file=sys.stderr)
        return 2

    env = os.environ.copy()
    env["ATLAS_E0_PVE_HOSTKEY_SHA256"] = PVE_HOSTKEY_SHA256
    shell = r'''
set -euo pipefail
source "$1"
atlas_e0_pin_ssh_host 10.20.1.10 "$ATLAS_E0_PVE_HOSTKEY_SHA256"
trap atlas_e0_clear_ssh_pin EXIT
ATLAS_E0_PIN_KNOWN_HOSTS="$ATLAS_E0_PIN_KNOWN_HOSTS" atlas_e0_ssh \
  -o ConnectTimeout=8 "root@10.20.1.10" python3 -
'''
    helper = Path(__file__).with_name("lib") / "ssh_host_pin.sh"
    try:
        result = subprocess.run(
            ["bash", "-c", shell, "proxmox-vm117-key", str(helper)],
            input=remote, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=False, env=env, timeout=45,
        )
    except subprocess.TimeoutExpired:
        print("Pinned Proxmox Guest Agent fingerprint check timed out.", file=sys.stderr)
        return 1
    if result.stdout:
        sys.stdout.buffer.write(result.stdout)
    if result.returncode and not result.stdout:
        print("Pinned Proxmox read-only check failed before returning guest evidence.",
              file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
