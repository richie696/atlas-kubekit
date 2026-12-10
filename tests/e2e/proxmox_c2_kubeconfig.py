#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Export the verified C2 admin kubeconfig through the pinned PVE Guest Agent."""

import argparse
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.e2e import proxmox_c2_lab

VMID = 142
VM_NAME = "atlas-050-c2-cp1"
VM_OWNER = "Atlas KubeKit 0.5.0 E0 C2 isolated target | vmid=142 | role=cp"
VM_IP = "10.20.1.50"
API_VIP = "10.20.1.55"
DEFAULT_OUTPUT = Path.home() / ".kube" / "atlas-kubekit-050-c2.config"

_REMOTE = r'''import base64, json, subprocess

def run(args):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError("pve-command-failed:" + args[1])
    return result.stdout

config = dict(line.split(": ", 1) for line in
              run(["qm", "config", "142"]).splitlines() if ": " in line)
if config.get("name") != "atlas-050-c2-cp1": raise RuntimeError("vm-name-mismatch")
if config.get("description") != "Atlas KubeKit 0.5.0 E0 C2 isolated target | vmid=142 | role=cp":
    raise RuntimeError("vm-owner-mismatch")
if "bridge=vmbr0" not in config.get("net0", ""): raise RuntimeError("vm-network-mismatch")
if not run(["qm", "status", "142"]).strip().endswith("running"):
    raise RuntimeError("vm-not-running")
result = json.loads(run(["qm", "guest", "exec", "142", "--synchronous", "1",
                        "--timeout", "15", "--", "/bin/sh", "-c",
                        "test -f /var/lib/k8s-deploy/ready && "
                        "test \"$(hostname -s)\" = cp1 && "
                        "ip -4 -o addr show dev enp6s18 | grep -Fq '10.20.1.50/24' && "
                        "base64 -w0 /etc/kubernetes/admin.conf"]))
if result.get("exitcode") != 0: raise RuntimeError("guest-identity-or-kubeconfig-check-failed")
encoded = result.get("out-data", "").strip()
try: raw = base64.b64decode(encoded, validate=True)
except Exception: raise RuntimeError("guest-kubeconfig-transfer-invalid")
if not raw or len(raw) > 1024 * 1024: raise RuntimeError("guest-kubeconfig-size-invalid")
print(json.dumps({"kubeconfigBase64": base64.b64encode(raw).decode("ascii")}))
'''


def _validate_kubeconfig(raw: bytes) -> None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("kubeconfig is not UTF-8") from error
    if "apiVersion: v1" not in text or "kind: Config" not in text:
        raise ValueError("guest file is not a Kubernetes kubeconfig")
    servers = [line.strip().split(None, 1)[1] for line in text.splitlines()
               if line.strip().startswith("server:")]
    if servers != [f"https://{API_VIP}:6443"]:
        raise ValueError("kubeconfig API endpoint does not match the fixed C2 VIP")
    for required in ("certificate-authority-data:", "client-certificate-data:",
                     "client-key-data:"):
        if required not in text:
            raise ValueError("kubeconfig is missing embedded TLS credentials")


def _atomic_create_private_file(destination: Path, raw: bytes) -> None:
    destination = destination.expanduser()
    parent = destination.parent
    missing = []
    cursor = parent
    while not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for directory in missing:
        directory.chmod(0o700)
    if parent.is_symlink() or not parent.is_dir():
        raise ValueError("output directory must be a real directory")
    parent_stat = parent.stat()
    if parent_stat.st_uid != os.getuid():
        raise ValueError("output directory is not owned by the current user")
    if parent_stat.st_mode & 0o077:
        raise ValueError("output directory must not be accessible by group or other users")
    fd, temporary = tempfile.mkstemp(prefix=".atlas-kubeconfig-", dir=str(parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # Hard-link publication is atomic and refuses to replace an existing file or symlink.
        os.link(temporary, destination)
    except FileExistsError as error:
        raise ValueError("output already exists; choose another path") from error
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def build_remote_program() -> bytes:
    return _REMOTE.encode("utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                        help="new private file path (default: %(default)s); never overwrites")
    args = parser.parse_args(argv)
    ssh = shutil.which("ssh")
    key = Path.home() / ".ssh" / "id_ed25519"
    known_hosts = Path.home() / ".ssh" / "known_hosts"
    if not ssh or not key.is_file() or not known_hosts.is_file():
        print("Pinned Proxmox SSH client, key, and known_hosts are required.", file=sys.stderr)
        return 2
    try:
        proxmox_c2_lab._fingerprint_from_known_hosts(known_hosts)
        command = [ssh, "-i", str(key), "-o", "IdentitiesOnly=yes",
                   "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                   "-o", "ConnectTimeout=8", "root@10.20.1.10", "python3", "-"]
        result = subprocess.run(command, input=build_remote_program(),
                                capture_output=True, check=False, timeout=45)
        if result.returncode:
            raise RuntimeError("pinned PVE Guest Agent export failed")
        document = json.loads(result.stdout)
        raw = base64.b64decode(document["kubeconfigBase64"], validate=True)
        _validate_kubeconfig(raw)
        _atomic_create_private_file(args.output, raw)
        print(f"Exported C2 kubeconfig to {args.output.expanduser()} (mode 0600).")
        print(f"Verified context endpoint: https://{API_VIP}:6443")
        return 0
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError,
            KeyError, TypeError, json.JSONDecodeError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
