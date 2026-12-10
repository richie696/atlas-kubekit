#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run the official phase-two installer on the fixed 0.5.0 C2 lab.

Only the repository's 02-deploy-cluster.sh performs OS/cluster configuration.
This adapter transfers the repository package through the pinned Proxmox Guest
Agent, supplies QA answers to that script, and checks its completion marker.
"""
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
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.e2e import proxmox_c2_lab

STAGE = "/tmp/atlas-kubekit-050-c2-phase2"
TARGET_VMID = 145  # fixed lb1 initiator
CONFIRM = "DEPLOY C2 CLUSTER 142-146 VIP 10.20.1.55"
MAX_ARCHIVE = 5 * 1024 * 1024
_REMOTE = r'''import base64, io, json, re, subprocess, sys, tarfile, time
payload = json.loads(base64.b64decode("@PAYLOAD@"))
inventory = payload["inventory"]
owner = payload["owner"]
stage = payload["stage"]
vmid = payload["targetVMID"]
codes = {}

def run(args, data=None, check=True, timeout=60):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False, timeout=timeout + 10)
    if check and result.returncode:
        raise RuntimeError("pve-command-failed:" + str(args[1]))
    return result

def guest(target, args, data=None, check=True, timeout=60, asynchronous=False):
    command = ["qm", "guest", "exec", str(target)]
    if data is not None: command += ["--pass-stdin", "1"]
    if asynchronous: command += ["--synchronous", "0"]
    else: command += ["--synchronous", "1", "--timeout", str(timeout)]
    command += ["--"] + args
    result = run(command, data=data, check=check, timeout=timeout)
    if result.returncode: return None
    try: return json.loads(result.stdout)
    except ValueError: raise RuntimeError("guest-agent-invalid-response")

def require(ok, code):
    if not ok: raise RuntimeError(code)

def vm_config(target):
    result = run(["qm", "config", str(target)], check=False)
    if result.returncode: return None
    return dict(line.split(": ", 1) for line in result.stdout.decode().splitlines()
                if ": " in line)

def check_guest(item):
    cfg = vm_config(item["vmid"])
    require(cfg is not None, "vm-not-found")
    require(cfg.get("description", "").startswith(owner + " | vmid=" + str(item["vmid"])),
            "vm-owner-mismatch")
    require(cfg.get("name") == item["name"], "vm-name-mismatch")
    require("bridge=" + payload["bridge"] in cfg.get("net0", ""), "vm-network-mismatch")
    require(run(["qm", "status", str(item["vmid"])]).stdout.decode().strip().endswith("running"),
            "vm-not-running")
    state = guest(item["vmid"], ["/bin/sh", "-c",
        "test -f /var/lib/k8s-deploy/ready && hostname -s && ip -o -4 addr show dev enp6s18"], check=False)
    require(state is not None and state.get("exitcode") == 0, "phase-one-not-ready")
    output = state.get("out-data", "")
    require(item["hostname"] in output and item["address"] + "/24" in output,
            "guest-identity-address-mismatch")

def stage_bundle(data):
    require(len(data) <= 5 * 1024 * 1024, "phase2-package-too-large")
    guest(vmid, ["/usr/bin/install", "-d", "-m", "700", stage])
    archive_path = stage + "/package.tar.gz"
    guest(vmid, ["/bin/rm", "-f", archive_path])
    for offset in range(0, len(data), 32768):
        chunk = data[offset:offset + 32768]
        result = guest(vmid, ["/bin/sh", "-c", "cat >> " + archive_path],
                       data=chunk, timeout=45)
        require(result is not None and result.get("exitcode") == 0, "phase2-package-transfer-failed")
    result = guest(vmid, ["/bin/tar", "-xzf", archive_path, "-C", stage], timeout=90)
    require(result is not None and result.get("exitcode") == 0, "phase2-package-extract-failed")

def make_bundle():
    data = base64.b64decode(payload["bundle"])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        names = set(archive.getnames())
        require("02-deploy-cluster.sh" in names, "phase2-installer-missing")
        require(any(name.startswith("scripts/stages/") for name in names), "phase2-stages-missing")
        require(not any(name.endswith(("id_ed25519", ".key", ".pem")) for name in names),
                "private-material-in-package")
    return data

try:
    require(payload["confirm"] == "DEPLOY C2 CLUSTER 142-146 VIP 10.20.1.55", "confirmation-mismatch")
    by_name = {item["hostname"]: item for item in inventory}
    require(set(by_name) == {"cp1", "w1", "w2", "lb1", "lb2"}, "inventory-mismatch")
    require(by_name["lb1"]["vmid"] == vmid == 145, "initiator-mismatch")
    for item in inventory: check_guest(item)
    bundle = make_bundle()
    stage_bundle(bundle)

    # Rotate each fixed target's one-time pairing code using the official 01 script.
    for name in ("lb2", "cp1", "w1", "w2"):
        item = by_name[name]
        result = guest(item["vmid"], ["/usr/bin/bash", "/usr/local/lib/k8s-deploy/01-prepare-node.sh",
            "--pair", "--user", "ubuntu", "--ip", item["address"]], timeout=20)
        require(result is not None and result.get("exitcode") == 0, "pairing-code-rotation-failed")
        matches = re.findall(r"[0-9A-HJ-KM-NP-TV-Z]{4}(?:-[0-9A-HJ-KM-NP-TV-Z]{4}){3}",
                             result.get("out-data", "").upper())
        require(matches, "pairing-code-format-invalid")
        code = matches[-1]
        decoder = "import sys; sys.path.insert(0, %r); from scripts.stages.enrollment import decode_pairing_code; print('\\t'.join(decode_pairing_code(sys.stdin.readline())))" % stage
        decoded = guest(145, ["/usr/bin/python3", "-c", decoder],
                        data=(code + "\n").encode(), timeout=10)
        require(decoded is not None and decoded.get("exitcode") == 0,
                "pairing-code-decode-failed:" + name)
        require(decoded.get("out-data", "").split("\t", 1)[0] == item["address"],
                "pairing-code-target-mismatch:" + name)
        reachable = guest(145, ["/usr/bin/python3", "-c",
            "import socket,sys; s=socket.create_connection((sys.argv[1],25422),5); s.close(); print('reachable')",
            item["address"]], timeout=10)
        require(reachable is not None and reachable.get("exitcode") == 0
                and reachable.get("out-data", "").strip() == "reachable",
                "enrollment-port-unreachable:" + name)
        active = guest(item["vmid"], ["/bin/systemctl", "is-active", "k8s-enroll.service"], timeout=10)
        require(active is not None and active.get("exitcode") == 0
                and active.get("out-data", "").strip() == "active",
                "enrollment-service-inactive:" + name)
        codes[name] = code

    answers = [codes[name] for name in ("lb2", "cp1", "w1", "w2")] + [
        "done", "application", "standard", "10.20.1.55", "", "", "", "6443",
        "187", "10.244.0.0/16", "10.96.0.0/12", "DEPLOY ALL"]
    answer_bytes = ("\n".join(answers) + "\n").encode()
    answers_path = stage + "/answers"
    answers_result = guest(vmid, ["/bin/sh", "-c", "umask 077; cat > " + answers_path],
                          data=answer_bytes)
    require(answers_result is not None and answers_result.get("exitcode") == 0,
            "phase2-answer-file-write-failed")
    log_path, exit_path = stage + "/phase2.log", stage + "/phase2.exit"
    guest(vmid, ["/bin/rm", "-f", log_path, exit_path])
    command = ["/bin/sh", "-c", "/usr/bin/script --quiet --flush --return --command 'bash " + stage +
        "/02-deploy-cluster.sh --lang zh_CN' " + log_path + " < " + answers_path
        + "; rc=$?; /bin/rm -f " + answers_path + "; chmod 600 " + log_path +
        "; printf '%s\\n' \"$rc\" > " + exit_path + "; chmod 600 " + exit_path + "; exit \"$rc\""]
    launch = guest(vmid, command, asynchronous=True)
    require(launch is not None and isinstance(launch.get("pid"), int), "phase2-launch-not-confirmed")
    print(json.dumps({"status": "phase2-running", "initiatorVMID": vmid}, sort_keys=True), flush=True)
    deadline = time.monotonic() + 6 * 60 * 60
    while time.monotonic() < deadline:
        state = guest(vmid, ["/bin/cat", exit_path], check=False)
        if state is not None and state.get("exitcode") == 0:
            exit_code = state.get("out-data", "").strip()
            log = guest(vmid, ["/usr/bin/tail", "-n", "40", log_path], check=False)
            output = (log or {}).get("out-data", "")
            for code in codes.values(): output = output.replace(code, "[redacted pairing code]")
            output = re.sub(r"[^A-Za-z0-9 _.,:/'()=\n-]", "?", output)[-2200:]
            status = guest(vmid, ["/usr/bin/bash", stage + "/02-deploy-cluster.sh", "--lang", "zh_CN", "--status"], check=False)
            marker = guest(vmid, ["/usr/bin/test", "-f", "/var/lib/k8s-deploy/cluster-ready"], check=False)
            complete = (status is not None and status.get("exitcode") == 0
                        and marker is not None and marker.get("exitcode") == 0)
            cleanup = guest(vmid, ["/bin/rm", "-rf", stage], check=True)
            require(cleanup is not None and cleanup.get("exitcode") == 0, "phase2-stage-cleanup-failed")
            if exit_code != "0" or not complete:
                print(json.dumps({"status": "failed", "exitCode": exit_code,
                                  "clusterStatus": "incomplete", "tail": output}, sort_keys=True))
                raise SystemExit(1)
            print(json.dumps({"status": "cluster-ready", "initiatorVMID": vmid,
                              "apiVIP": "10.20.1.55", "tail": output}, sort_keys=True))
            raise SystemExit(0)
        time.sleep(10)
    raise RuntimeError("phase2-timeout")
except SystemExit:
    raise
except Exception as error:
    # Pairing values are not included in fixed error text or caller output.
    print(json.dumps({"status": "failed", "error": str(error)}, sort_keys=True))
    raise SystemExit(1)
'''


def _bundle() -> bytes:
    stream = io.BytesIO()
    roots = [ROOT / "02-deploy-cluster.sh", ROOT / "VERSION"]
    roots.extend(ROOT / directory for directory in ("scripts", "locales"))
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for path in roots:
            if not path.exists():
                continue
            if path.is_file():
                archive.add(path, arcname=path.relative_to(ROOT).as_posix(), recursive=False)
                continue
            for child in sorted(path.rglob("*")):
                if child.is_symlink() or not child.is_file():
                    continue
                if "__pycache__" in child.parts or child.suffix in (".pyc", ".pyo"):
                    continue
                archive.add(child, arcname=child.relative_to(ROOT).as_posix(), recursive=False)
    data = stream.getvalue()
    if len(data) > MAX_ARCHIVE:
        raise ValueError("official phase-two package exceeds the fixed 5 MiB transfer limit")
    return data


def build_remote_program(bundle: bytes, confirmation: str = CONFIRM) -> bytes:
    if confirmation != CONFIRM:
        raise ValueError("deployment confirmation does not match the fixed C2 lab")
    payload = {
        "inventory": list(proxmox_c2_lab.INVENTORY),
        "owner": proxmox_c2_lab.OWNER,
        "bridge": proxmox_c2_lab.BRIDGE,
        "stage": STAGE,
        "targetVMID": TARGET_VMID,
        "confirm": confirmation,
        "bundle": base64.b64encode(bundle).decode("ascii"),
    }
    encoded = base64.b64encode(json.dumps(payload, sort_keys=True).encode()).decode()
    return _REMOTE.replace("@PAYLOAD@", encoded).encode()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", required=True)
    args = parser.parse_args(argv)
    key = Path.home() / ".ssh/id_ed25519"
    known_hosts = Path.home() / ".ssh/known_hosts"
    ssh = shutil.which("ssh")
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
        print("Phase-two runner stopped safely; inspect the fixed status before retrying.", file=sys.stderr)
    return process.returncode


if __name__ == "__main__":
    raise SystemExit(main())
