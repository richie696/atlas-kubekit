#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prepare the fixed isolated C2 restore target through official stage scripts."""
import argparse
import base64
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.e2e import proxmox_c2_lab

LB_VMID = 148
CP_VMID = 147
STAGE = "/tmp/atlas-kubekit-050-c2-restore-lb"
CONFIRM = "CONFIGURE C2 RESTORE TARGET 147-148 VIP 10.20.1.58"
MAX_ARCHIVE = 5 * 1024 * 1024

_REMOTE = r'''import base64, json, re, shlex, subprocess, sys, tarfile, io
payload = json.loads(base64.b64decode("@PAYLOAD@"))
stage = payload["stage"]
lb = payload["lb"]
cp = payload["cp"]

def run(args, data=None, check=True, timeout=90):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False, timeout=timeout + 10)
    if check and result.returncode:
        raise RuntimeError("pve-command-failed:" + str(args[1]))
    return result

def guest(vmid, args, data=None, check=True, timeout=90):
    command = ["qm", "guest", "exec", str(vmid), "--synchronous", "1",
               "--timeout", str(timeout)]
    if data is not None:
        command += ["--pass-stdin", "1"]
    command += ["--"] + args
    result = run(command, data=data, check=check, timeout=timeout)
    if result.returncode:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise RuntimeError("guest-agent-invalid-response")

def require(value, error):
    if not value:
        raise RuntimeError(error)

def vm_config(vmid):
    result = run(["qm", "config", str(vmid)], check=False)
    if result.returncode:
        return None
    return dict(line.split(": ", 1) for line in result.stdout.decode().splitlines()
                if ": " in line)

def check_node(item):
    cfg = vm_config(item["vmid"])
    require(cfg is not None and cfg.get("name") == item["name"], "vm-identity-mismatch")
    require(cfg.get("description", "").startswith(payload["owner"] + " | vmid="
            + str(item["vmid"])), "vm-owner-mismatch")
    require("bridge=" + payload["bridge"] in cfg.get("net0", ""), "vm-network-mismatch")
    status = run(["qm", "status", str(item["vmid"])]).stdout.decode().strip()
    require(status.endswith("running"), "vm-not-running")
    probe = guest(item["vmid"], ["/bin/sh", "-c",
        "hostname -s; ip -o -4 addr show dev enp6s18; test -f /var/lib/k8s-deploy/ready"],
        check=False)
    require(probe is not None and probe.get("exitcode") == 0, "node-not-phase1-ready")
    output = probe.get("out-data", "")
    require(item["hostname"] in output and item["address"] + "/24" in output,
            "node-address-or-hostname-mismatch")

def stage_bundle(data, item):
    require(len(data) <= 5 * 1024 * 1024, "setup-package-too-large")
    guest(item["vmid"], ["/usr/bin/install", "-d", "-m", "700", stage])
    archive_path = stage + "/scripts.tar.gz"
    guest(item["vmid"], ["/bin/rm", "-f", archive_path])
    for offset in range(0, len(data), 32768):
        part = data[offset:offset + 32768]
        result = guest(item["vmid"], ["/bin/sh", "-c", "cat >> " + archive_path],
                       data=part, timeout=45)
        require(result is not None and result.get("exitcode") == 0,
                "setup-package-transfer-failed")
    result = guest(item["vmid"], ["/bin/tar", "-xzf", archive_path, "-C", stage], timeout=90)
    require(result is not None and result.get("exitcode") == 0, "setup-package-extract-failed")

try:
    require(payload["confirm"] == "CONFIGURE C2 RESTORE TARGET 147-148 VIP 10.20.1.58",
            "confirmation-mismatch")
    check_node(cp)
    check_node(lb)
    blank = guest(cp["vmid"], ["/bin/sh", "-c",
        "test ! -e /etc/kubernetes/manifests/etcd.yaml && "
        "test ! -e /var/lib/etcd/member && "
        "(test ! -d /var/lib/etcd || ! find /var/lib/etcd -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null | grep -q .) && "
        "! systemctl is-active --quiet kubelet"], check=False)
    require(blank is not None and blank.get("exitcode") == 0,
            "restore-control-plane-is-not-blank")

    # Configure only CP prerequisites and its dedicated data disk. This is the
    # official node stage; it intentionally does not call kubeadm init or 02's
    # cluster-init path, so the host remains an empty recovery target.
    bundle = base64.b64decode(payload["bundle"])
    stage_bundle(bundle, cp)
    cp_shell = "env " + " ".join(shlex.quote(k + "=" + v) for k, v in {
        "ATLAS_LANG": "zh_CN", "ATLAS_LOCALES_DIR": stage + "/locales",
        "IFACE": "enp6s18", "GATEWAY": "10.20.1.1", "SUBNET": "24",
        "DNS1": "10.20.1.1", "DNS2": "223.5.5.5", "DATA_DEVICE": "/dev/sdb",
        "K8S_TEST_MODE": "0",
    }.items()) + " bash " + shlex.quote(stage + "/scripts/stages/setup-k8s-node.sh") + \
        " 10.20.1.56 cp1 cp --k8s-only --yes"
    cp_log, cp_result = stage + "/setup-cp.log", stage + "/setup-cp.exit"
    guest(cp["vmid"], ["/bin/rm", "-f", cp_log, cp_result])
    launched = guest(cp["vmid"], ["/bin/sh", "-c", cp_shell + " > " + cp_log
        + " 2>&1; rc=$?; printf '%s\\n' \"$rc\" > " + cp_result + "; exit \"$rc\""],
        check=False, timeout=1800)
    require(launched is not None and launched.get("exitcode") == 0,
            "official-cp-prerequisite-stage-failed")
    cp_check = guest(cp["vmid"], ["/bin/bash", "-lc",
        "findmnt -rn -o SOURCE,FSTYPE,TARGET /var/lib/etcd | grep -E ' /var/lib/etcd$' && "
        "kubeadm version -o short && containerd --version && "
        "test ! -e /etc/kubernetes/manifests/etcd.yaml && "
        "test ! -e /var/lib/etcd/member"], check=False)
    require(cp_check is not None and cp_check.get("exitcode") == 0,
            "restore-control-plane-prerequisites-postcheck-failed")

    stage_bundle(bundle, lb)
    shell = "env " + " ".join(shlex.quote(k + "=" + v) for k, v in {
        "LB_NAME": "lb1", "VIP": "10.20.1.58", "API_PORT": "6443",
        "IFACE": "enp6s18", "CP_BACKENDS": "cp1=10.20.1.56", "VRRP_ID": "187",
        "LB_PRIORITY": "150", "AUTH_PASS": "c2LB43", "APP_INGRESS_VIP": "",
        "LB_STATS_ALLOWED_CIDR": "",
    }.items()) + " bash " + shlex.quote(stage + "/scripts/stages/setup-lb.sh") + " 10.20.1.57 --master"
    log_path, result_path = stage + "/setup-lb.log", stage + "/setup-lb.exit"
    guest(lb["vmid"], ["/bin/rm", "-f", log_path, result_path])
    result = guest(lb["vmid"], ["/bin/sh", "-c", shell + " > " + log_path
        + " 2>&1; rc=$?; printf '%s\\n' \"$rc\" > " + result_path + "; exit \"$rc\""],
        check=False, timeout=1800)
    require(result is not None and result.get("exitcode") == 0, "official-lb-script-failed")
    check = guest(lb["vmid"], ["/bin/bash", "-lc",
        "ip -o -4 addr show dev enp6s18 | grep -F '10.20.1.58/32' && "
        "systemctl is-active haproxy keepalived && "
        "ss -H -lnt 'sport = :6443' | grep -q . && "
        "haproxy -c -f /etc/haproxy/haproxy.cfg"], check=False)
    require(check is not None and check.get("exitcode") == 0,
            "restore-target-lb-postcheck-failed")
    blank_after = guest(cp["vmid"], ["/bin/sh", "-c",
        "test ! -e /etc/kubernetes/manifests/etcd.yaml && "
        "test ! -e /var/lib/etcd/member && "
        "(test ! -d /var/lib/etcd || ! find /var/lib/etcd -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null | grep -q .) && "
        "! systemctl is-active --quiet kubelet"], check=False)
    require(blank_after is not None and blank_after.get("exitcode") == 0,
            "restore-control-plane-became-initialized")
    cp_report = guest(cp["vmid"], ["/usr/bin/tail", "-n", "6", cp_log], check=False)
    lb_report = guest(lb["vmid"], ["/usr/bin/tail", "-n", "6", log_path], check=False)
    output = "CP: " + (cp_report or {}).get("out-data", "") + " LB: " + (lb_report or {}).get("out-data", "")
    output = re.sub(r"[^A-Za-z0-9 _.,:/'()=\\n-]", "?", output)[-1500:]
    guest(cp["vmid"], ["/bin/rm", "-rf", stage])
    guest(lb["vmid"], ["/bin/rm", "-rf", stage])
    print(json.dumps({"status": "restore-target-ready", "lbVMID": lb["vmid"],
                      "cpVMID": cp["vmid"], "apiVIP": "10.20.1.58", "tail": output},
                     sort_keys=True))
except Exception as error:
    print(json.dumps({"status": "failed", "error": str(error)}, sort_keys=True))
    raise SystemExit(1)
'''


def _bundle() -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for child in sorted((ROOT / "scripts").rglob("*")):
            if child.is_symlink() or not child.is_file():
                continue
            if "__pycache__" in child.parts or child.suffix in (".pyc", ".pyo"):
                continue
            archive.add(child, arcname=child.relative_to(ROOT).as_posix(), recursive=False)
        for child in sorted((ROOT / "locales").glob("*.json")):
            archive.add(child, arcname=child.relative_to(ROOT).as_posix(), recursive=False)
    data = stream.getvalue()
    if len(data) > MAX_ARCHIVE:
        raise ValueError("official LB stage package exceeds the fixed transfer limit")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        if "scripts/stages/setup-lb.sh" not in archive.getnames():
            raise ValueError("official setup-lb.sh is missing from the transfer package")
    return data


def build_remote_program(bundle: bytes, confirmation: str = CONFIRM) -> bytes:
    if confirmation != CONFIRM:
        raise ValueError("restore LB confirmation does not match the fixed target")
    profile = proxmox_c2_lab.RESTORE_TARGET_INVENTORY
    by_role = {item["role"]: item for item in profile}
    payload = {
        "owner": proxmox_c2_lab.RESTORE_TARGET_OWNER,
        "bridge": proxmox_c2_lab.BRIDGE,
        "stage": STAGE,
        "cp": by_role["cp"],
        "lb": by_role["lb"],
        "apiVIP": proxmox_c2_lab.RESTORE_TARGET_API_VIP,
        "confirm": confirmation,
        "bundle": base64.b64encode(bundle).decode("ascii"),
    }
    encoded = base64.b64encode(json.dumps(payload, sort_keys=True).encode()).decode()
    return _REMOTE.replace("@PAYLOAD@", encoded).encode()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", required=True)
    args = parser.parse_args(argv)
    ssh = shutil.which("ssh")
    key = Path.home() / ".ssh/id_ed25519"
    known_hosts = Path.home() / ".ssh/known_hosts"
    if not ssh or not key.is_file() or not known_hosts.is_file():
        print("Pinned Proxmox SSH client, key, and known_hosts are required.", file=sys.stderr)
        return 2
    try:
        proxmox_c2_lab._fingerprint_from_known_hosts(known_hosts)
        program = build_remote_program(_bundle(), args.confirm)
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 2
    command = [ssh, "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
               "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
               proxmox_c2_lab.PVE_USER + "@" + proxmox_c2_lab.PVE_HOST, "python3", "-"]
    process = subprocess.run(command, input=program, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, check=False)
    sys.stdout.buffer.write(process.stdout)
    if process.returncode:
        print("Restore-target LB setup stopped; inspect fixed status before retrying.",
              file=sys.stderr)
    return process.returncode


if __name__ == "__main__":
    raise SystemExit(main())
