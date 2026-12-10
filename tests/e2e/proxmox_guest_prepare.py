#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Prepare fixed 0.5.0 C2 lab guests through the Proxmox Guest Agent.

This driver transports the repository's official 01-prepare-node.sh to a
fixed, owned lab VM and feeds its documented interactive QA answers through a
PTY. It does not configure the guest itself and does not run arbitrary guest
commands supplied by the caller.
"""
import argparse
import base64
import io
import json
import os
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


STAGE_DIR = "/tmp/atlas-kubekit-050-c2-bootstrap"
MAX_BUNDLE_BYTES = 1024 * 1024
POLL_INTERVAL_SECONDS = 5
PREPARE_TIMEOUT_SECONDS = 2400
_REMOTE = r'''import base64, json, re, subprocess, sys, time
payload = json.loads(base64.b64decode("@PAYLOAD@"))
nodes = {item["hostname"]: item for item in payload["inventory"]}
owner = payload["owner"]
stage = payload["stage"]

def run(args, *, data=None, check=True, timeout=90):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError("pve-command-failed:" + args[1]
                           + (":" + str(result.returncode)))
    return result

def guest(vmid, args, *, data=None, check=True, timeout=90, asynchronous=False):
    command = ["qm", "guest", "exec", str(vmid)]
    if data is not None:
        command += ["--pass-stdin", "1"]
    if asynchronous:
        command += ["--synchronous", "0"]
    else:
        command += ["--synchronous", "1", "--timeout", str(timeout)]
    command += ["--"] + args
    result = run(command, data=data, check=check, timeout=timeout + 15)
    if result.returncode:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise RuntimeError("guest-agent-invalid-response")

def config(vmid):
    result = run(["qm", "config", str(vmid)], check=False)
    if result.returncode:
        return None
    return dict(line.split(": ", 1) for line in result.stdout.decode().splitlines()
                if ": " in line)

def require_owned(item):
    cfg = config(item["vmid"])
    require(cfg is not None, "vm-not-found")
    require(cfg.get("description", "").startswith(owner + " | vmid=" + str(item["vmid"])),
            "vm-owner-mismatch")
    require(cfg.get("name") == item["name"], "vm-name-mismatch")
    require("bridge=" + payload["bridge"] in cfg.get("net0", ""), "vm-network-mismatch")
    return cfg

def require(condition, code):
    if not condition:
        raise RuntimeError(code)

def power_status(vmid):
    result = run(["qm", "status", str(vmid)], check=False)
    return result.stdout.decode().strip() if result.returncode == 0 else "absent"

def stop_conflicting_guests():
    # The cloned cloud image has the same initial static .11 address. Keep only
    # the selected VM running until the official first-boot script assigns its
    # inventory address. Already prepared guests retain their unique address.
    for item in payload["inventory"]:
        cfg = require_owned(item)
        status = power_status(item["vmid"])
        if status.endswith("running") and item["hostname"] != target["hostname"]:
            guest_probe = guest(item["vmid"], ["/bin/sh", "-c",
                "test -e /var/lib/k8s-deploy/ready && hostname -s"], check=False)
            net = guest(item["vmid"], ["/bin/sh", "-c", "ip -o -4 addr show"], check=False)
            require(guest_probe is not None and net is not None,
                    "qga-unavailable-for-conflict-check")
            output = guest_probe.get("out-data", "").strip()
            addresses = re.findall(r"inet ([0-9.]+)/", net.get("out-data", ""))
            if "10.20.1.11" in addresses:
                require(not output, "unconfigured-template-address-has-ready-marker")
                run(["qm", "shutdown", str(item["vmid"]), "--timeout", "90"])
                deadline = time.monotonic() + 100
                while time.monotonic() < deadline and power_status(item["vmid"]).endswith("running"):
                    time.sleep(2)
                require(power_status(item["vmid"]).endswith("stopped"), "conflicting-vm-shutdown-timeout")
            else:
                require(output == item["hostname"] and item["address"] in addresses,
                        "running-owned-vm-has-unexpected-network-state")

def run_guest_probe(item, command):
    result = guest(item["vmid"], ["/bin/sh", "-c", command], check=True)
    require(result is not None and result.get("exitcode") == 0, "guest-probe-failed")
    return result.get("out-data", "")

def wait_for_guest_agent(item, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = guest(item["vmid"], ["/bin/true"], check=False, timeout=8)
        if result is not None and result.get("exitcode") == 0:
            return
        time.sleep(3)
    raise RuntimeError("guest-agent-start-timeout")

def stage_bundle(item):
    archive = base64.b64decode(payload["bundle"])
    require(len(archive) <= 1024 * 1024, "bootstrap-bundle-too-large")
    run_guest_probe(item, "install -d -m 700 " + stage)
    result = guest(item["vmid"], ["/usr/bin/tar", "-xzf", "-", "-C", "/tmp"],
                   data=archive, check=True, timeout=90)
    require(result is not None and result.get("exitcode") == 0, "guest-bundle-stage-failed")
    return run_guest_probe(item, "chmod 755 " + stage + "/01-prepare-node.sh; "
        "test -s " + stage + "/authorized_key.pub && "
        "chmod 644 " + stage + "/authorized_key.pub")

def execute_prepare(item):
    saved_config = guest(item["vmid"], ["/bin/sh", "-c",
        "test -s /var/lib/k8s-deploy/node.conf"], check=False)
    has_saved_config = saved_config is not None and saved_config.get("exitcode") == 0
    if item["role"] in ("cp", "worker") and not has_saved_config:
        report_text = run_guest_probe(item, "python3 " + stage
            + "/scripts/stages/storage.py probe --role " + item["role"])
        try:
            report = json.loads(report_text)
        except ValueError:
            raise RuntimeError("storage-probe-invalid-response")
        require(report.get("blank") == ["/dev/sdb"] and not report.get("assigned"),
                "node-data-disk-does-not-match-approved-inventory")
        answers = [item["hostname"], "enp6s18", "static", item["address"],
                   "24", "10.20.1.1", "ubuntu", "/dev/sdb",
                   stage + "/authorized_key.pub", "yes"]
    elif item["role"] == "lb":
        require(item["role"] == "lb", "unsupported-role-for-this-stage")
        answers = [item["hostname"], "enp6s18", "static", item["address"],
                   "24", "10.20.1.1", "ubuntu", stage + "/authorized_key.pub", "yes"]
    else:
        require(item["role"] in ("cp", "worker"), "unsupported-role-for-this-stage")
        answers = []
    script_args = "--lang zh_CN --resume" if has_saved_config else "--lang zh_CN"
    log_path, exit_path = stage + "/phase1.log", stage + "/phase1.exit"
    run_guest_probe(item, "rm -f " + log_path + " " + exit_path)
    if has_saved_config:
        print(json.dumps({"status": "resuming-saved-phase1", "vmid": item["vmid"]},
                         sort_keys=True), flush=True)
        command = ["/bin/sh", "-c", "bash " + stage + "/01-prepare-node.sh "
                   + script_args + " > " + log_path + " 2>&1; rc=$?; printf '%s\\n' \"$rc\" > "
                   + exit_path + "; exit \"$rc\""]
        stdin = None
    else:
        command = ["/bin/sh", "-c", "/usr/bin/script --quiet --return --command 'bash "
                   + stage + "/01-prepare-node.sh " + script_args + "' " + log_path
                   + "; rc=$?; printf '%s\\n' \"$rc\" > " + exit_path
                   + "; exit \"$rc\""]
        stdin = ("\n".join(answers) + "\n").encode()
    launch = guest(item["vmid"], command, data=stdin, asynchronous=True, check=True)
    require(launch is not None and isinstance(launch.get("pid"), int),
            "phase1-launch-not-confirmed")
    print(json.dumps({"status": "phase1-running", "vmid": item["vmid"]},
                     sort_keys=True), flush=True)
    deadline = time.monotonic() + payload["timeoutSeconds"]
    last_progress = time.monotonic()
    while time.monotonic() < deadline:
        status = power_status(item["vmid"])
        if status.endswith("running"):
            ready = guest(item["vmid"], ["/bin/sh", "-c",
                "test -f /var/lib/k8s-deploy/ready && printf ready"], check=False)
            if ready and ready.get("exitcode") == 0 and ready.get("out-data", "").strip() == "ready":
                verified = run_guest_probe(item,
                    "test \"$(hostname -s)\" = " + item["hostname"]
                    + " && ip -o -4 addr show dev enp6s18 | grep -F ' "
                    + item["address"] + "/24 ' && "
                    + "test -f /home/ubuntu/.k8s-deploy/node.conf")
                cleanup = guest(item["vmid"], ["/bin/rm", "-rf", stage], check=True)
                require(cleanup is not None and cleanup.get("exitcode") == 0,
                        "bootstrap-stage-cleanup-failed")
                return {"status": "prepared", "vmid": item["vmid"],
                        "hostname": item["hostname"], "address": item["address"],
                        "verification": "ready-marker-hostname-static-ip-node-manifest"}
            exit_result = guest(item["vmid"], ["/bin/cat", exit_path], check=False)
            resume_state = guest(item["vmid"], ["/bin/systemctl", "show",
                "--property=ActiveState", "--value", "k8s-prepare-resume.service"], check=False)
            if resume_state and resume_state.get("out-data", "").strip() == "failed":
                raise RuntimeError("phase1-resume-service-failed")
            if exit_result and exit_result.get("exitcode") == 0:
                exit_code = exit_result.get("out-data", "").strip()
                if re.fullmatch(r"[0-9]+", exit_code) and int(exit_code) != 0:
                    log_result = guest(item["vmid"], ["/usr/bin/tail", "-n", "12", log_path], check=False)
                    output = (log_result or {}).get("out-data", "")[-700:]
                    output = re.sub(r"[^A-Za-z0-9 _.,:/'()=\n-]", "?", output)
                    raise RuntimeError("phase1-script-failed:" + exit_code
                                       + (":" + output.strip() if output.strip() else ""))
                if exit_code == "0":
                    unit = guest(item["vmid"], ["/bin/systemctl", "show",
                        "--property=ActiveState", "--value", "k8s-prepare-initial.service"], check=False)
                    unit_state = (unit or {}).get("out-data", "").strip()
                    if unit_state == "failed":
                        logs = guest(item["vmid"], ["/usr/bin/journalctl", "-u",
                            "k8s-prepare-initial.service", "-n", "12", "--no-pager"], check=False)
                        output = (logs or {}).get("out-data", "")[-700:]
                        output = re.sub(r"[^A-Za-z0-9 _.,:/'()=\n-]", "?", output)
                        raise RuntimeError("phase1-supervised-service-failed"
                                           + (":" + output.strip() if output.strip() else ""))
            if time.monotonic() - last_progress >= 30:
                print(json.dumps({"status": "phase1-running", "vmid": item["vmid"]},
                                 sort_keys=True), flush=True)
                last_progress = time.monotonic()
        time.sleep(5)
    raise RuntimeError("phase1-timeout")

try:
    target = nodes[payload["targetName"]]
    require(target["vmid"] == payload["targetVMID"], "target-inventory-mismatch")
    require(target["role"] in ("cp", "worker", "lb"), "unsupported-target-role")
    require_owned(target)
    stop_conflicting_guests()
    status = power_status(target["vmid"])
    if status.endswith("stopped"):
        run(["qm", "start", str(target["vmid"])])
    require(power_status(target["vmid"]).endswith("running"), "target-vm-start-not-confirmed")
    wait_for_guest_agent(target)
    name = run_guest_probe(target, "hostname -s").strip()
    if name == target["hostname"]:
        ready = guest(target["vmid"], ["/bin/sh", "-c",
            "test -f /var/lib/k8s-deploy/ready"], check=False)
        if ready and ready.get("exitcode") == 0:
            print(json.dumps({"status": "already-prepared", "vmid": target["vmid"],
                              "hostname": target["hostname"], "address": target["address"]}, sort_keys=True))
            raise SystemExit(0)
    stage_bundle(target)
    print(json.dumps(execute_prepare(target), sort_keys=True))
except SystemExit:
    raise
except Exception as error:
    print(json.dumps({"status": "failed", "error": str(error)}, sort_keys=True))
    raise SystemExit(1)
'''


def _bundle(public_key: Path) -> bytes:
    if not public_key.is_file():
        raise RuntimeError("An SSH public key is required for the repository node-preparation script")
    key = public_key.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+(?: [^\r\n]*)?", key):
        raise RuntimeError("The selected public key is not a valid ED25519 key")
    files = [ROOT / "01-prepare-node.sh", ROOT / "scripts/stages/storage.py",
             ROOT / "scripts/lib/i18n.sh", ROOT / "scripts/lib/i18n.py",
             ROOT / "scripts/lib/packages.sh", ROOT / "scripts/lib/versions.sh",
             ROOT / "scripts/lib/network.sh", ROOT / "scripts/lib/identity.sh"]
    locale_files = sorted((ROOT / "locales").glob("*.json"))
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for path in files + locale_files:
            if path.is_file():
                archive.add(path, arcname=str(Path("atlas-kubekit-050-c2-bootstrap") / path.relative_to(ROOT)))
        info = tarfile.TarInfo("atlas-kubekit-050-c2-bootstrap/authorized_key.pub")
        encoded = (key + "\n").encode()
        info.size = len(encoded)
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(encoded))
    data = stream.getvalue()
    if len(data) > MAX_BUNDLE_BYTES:
        raise RuntimeError("The repository bootstrap bundle exceeds the Proxmox Guest Agent stdin limit")
    return data


def build_remote_program(target_name: str, bundle: bytes,
                         timeout_seconds: int = PREPARE_TIMEOUT_SECONDS,
                         profile: str = "cluster") -> bytes:
    if profile == "cluster":
        inventory, owner = proxmox_c2_lab.INVENTORY, proxmox_c2_lab.OWNER
    elif profile == "restore-target":
        inventory = proxmox_c2_lab.RESTORE_TARGET_INVENTORY
        owner = proxmox_c2_lab.RESTORE_TARGET_OWNER
    else:
        raise ValueError("unsupported fixed Proxmox profile")
    targets = {item["hostname"]: item for item in inventory
               if item["role"] in ("cp", "worker", "lb")}
    if target_name not in targets:
        raise ValueError("unsupported fixed C2 target")
    if not 60 <= timeout_seconds <= PREPARE_TIMEOUT_SECONDS:
        raise ValueError("unsupported phase-one timeout")
    payload = {
        "inventory": list(inventory),
        "owner": owner,
        "bridge": proxmox_c2_lab.BRIDGE,
        "stage": STAGE_DIR,
        "targetName": target_name,
        "targetVMID": targets[target_name]["vmid"],
        "bundle": base64.b64encode(bundle).decode("ascii"),
        "timeoutSeconds": timeout_seconds,
    }
    encoded = base64.b64encode(json.dumps(payload, sort_keys=True).encode()).decode()
    return _REMOTE.replace("@PAYLOAD@", encoded).encode()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("cluster", "restore-target"), default="cluster")
    parser.add_argument("--prepare", choices=("cp1", "w1", "w2", "lb1", "lb2"), required=True,
                        help="run official repository phase-one setup on one fixed lab VM")
    parser.add_argument("--public-key", type=Path,
                        default=Path.home() / ".ssh/id_ed25519.pub")
    args = parser.parse_args(argv)
    ssh = shutil.which("ssh")
    key = Path.home() / ".ssh/id_ed25519"
    known_hosts = Path.home() / ".ssh/known_hosts"
    if not ssh or not key.is_file() or not known_hosts.is_file():
        print("Pinned SSH client, key, and known_hosts are required.", file=sys.stderr)
        return 2
    try:
        proxmox_c2_lab._fingerprint_from_known_hosts(known_hosts)
        bundle = _bundle(args.public_key)
        program = build_remote_program(args.prepare, bundle, profile=args.profile)
    except (RuntimeError, ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 2
    command = [ssh, "-i", str(key), "-o", "IdentitiesOnly=yes",
               "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8", proxmox_c2_lab.PVE_USER + "@" + proxmox_c2_lab.PVE_HOST,
               "python3", "-"]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(program)
    process.stdin.close()
    for line in process.stdout:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
    stderr = process.stderr.read() if process.stderr is not None else b""
    returncode = process.wait()
    if returncode:
        print("Guest preparation stopped safely; inspect the fixed error and VM state before retrying.",
              file=sys.stderr)
        detail = stderr.decode("utf-8", errors="replace").splitlines()
        if detail:
            safe = re.sub(r"[^A-Za-z0-9 _.,:/'()=-]", "?", detail[-1])[:240]
            if safe:
                print("Remote transport: " + safe, file=sys.stderr)
    return returncode


if __name__ == "__main__":
    raise SystemExit(main())
