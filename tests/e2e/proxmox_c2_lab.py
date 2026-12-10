#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Create the fixed, isolated 0.5.0 C2 lab VMs on the verified Proxmox host.

This script provisions VM shells only. It never removes or resets VMs, never
initializes Kubernetes, and never assigns the API VIP. OS and cluster setup
remain the responsibility of the repository deployment scripts.
"""
import argparse
import base64
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


PVE_HOST = "10.20.1.10"
PVE_USER = "root"
PVE_HOSTKEY_SHA256 = "SHA256:UUHVc++JIQq9fEiUtzslQZKSgjKqoQMWyinoWop7plU"
TEMPLATE_ID = 115
STORAGE = "os_data"
BRIDGE = "vmbr0"
OWNER = "Atlas KubeKit 0.5.0 E0 C2 isolated target"
CONFIRMATION = "CREATE C2 LAB 142-146"
API_VIP = "10.20.1.55"
RESTORE_TARGET_OWNER = "Atlas KubeKit 0.5.0 C2 blank restore target"
RESTORE_TARGET_CONFIRMATION = "CREATE C2 RESTORE TARGET 147-148 VIP 10.20.1.58"
RESTORE_TARGET_API_VIP = "10.20.1.58"

INVENTORY = (
    {"vmid": 142, "name": "atlas-050-c2-cp1", "hostname": "cp1",
     "address": "10.20.1.50", "role": "cp", "cores": 4, "memory": 4096,
     "data_disk_gib": 100},
    {"vmid": 143, "name": "atlas-050-c2-w1", "hostname": "w1",
     "address": "10.20.1.51", "role": "worker", "cores": 4, "memory": 6144,
     "data_disk_gib": 500},
    {"vmid": 144, "name": "atlas-050-c2-w2", "hostname": "w2",
     "address": "10.20.1.52", "role": "worker", "cores": 4, "memory": 6144,
     "data_disk_gib": 500},
    {"vmid": 145, "name": "atlas-050-c2-lb1", "hostname": "lb1",
     "address": "10.20.1.53", "role": "lb", "cores": 2, "memory": 2048,
     "data_disk_gib": 0},
    {"vmid": 146, "name": "atlas-050-c2-lb2", "hostname": "lb2",
     "address": "10.20.1.54", "role": "lb", "cores": 2, "memory": 2048,
     "data_disk_gib": 0},
)

RESTORE_TARGET_INVENTORY = (
    {"vmid": 147, "name": "atlas-050-c2-restore-cp1", "hostname": "cp1",
     "address": "10.20.1.56", "role": "cp", "cores": 4, "memory": 4096,
     "data_disk_gib": 100},
    {"vmid": 148, "name": "atlas-050-c2-restore-lb1", "hostname": "lb1",
     "address": "10.20.1.57", "role": "lb", "cores": 2, "memory": 2048,
     "data_disk_gib": 0},
)


_REMOTE = r'''import base64, ipaddress, json, re, subprocess
plan = json.loads(base64.b64decode("@PAYLOAD@"))
inventory = plan["inventory"]
owner = plan["owner"]
storage = plan["storage"]
bridge = plan["bridge"]
template_id = plan["templateId"]
api_vip = plan["apiVIP"]

def run(args, *, check=True):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False)
    if check and result.returncode:
        label = args[0]
        if args[0] == "qm" and len(args) > 1:
            label = "qm-" + args[1]
            if args[1] == "clone":
                label = "qm-clone"
            if args[1] == "set" and "--scsi1" in args:
                label = "qm-add-data-disk"
            elif args[1] == "set" and "--net0" in args:
                label = "qm-enable-network"
        detail = result.stderr.strip().splitlines()
        safe_detail = re.sub(r"[^A-Za-z0-9 _.,:/'()=-]", "?", detail[0])[:200] if detail else ""
        raise RuntimeError("pve-command-failed:" + label + (":" + safe_detail if safe_detail else ""))
    return result

def config(vmid):
    result = run(["qm", "config", str(vmid)], check=False)
    if result.returncode:
        return None
    return dict(line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line)

def require(condition, code):
    if not condition:
        raise RuntimeError(code)

def verify_host():
    version = run(["pveversion", "-v"])
    require("pve-manager" in version.stdout, "not-proxmox")
    template = config(template_id)
    require(template is not None and template.get("template") == "1"
            and template.get("agent", "").split(",")[0] == "1"
            and template.get("name") == "atlas-e2e-ubuntu2404-agent"
            and template.get("scsi0", "").startswith(storage + ":"),
            "template-identity-mismatch")
    require(run(["qm", "status", str(template_id)]).stdout.strip().endswith("stopped"),
            "template-must-be-stopped")
    storage_status = run(["pvesm", "status", "--storage", storage])
    require(storage in storage_status.stdout and "active" in storage_status.stdout,
            "storage-unavailable")
    memory = run(["awk", "/MemAvailable/ {print $2}", "/proc/meminfo"])
    require(int(memory.stdout.strip()) >= 24 * 1024 * 1024, "insufficient-memory")

def assert_addresses_free(owned_vmids):
    addresses = [node["address"] for node in inventory if node["vmid"] not in owned_vmids] + [api_vip]
    for raw_address in addresses:
        address = str(ipaddress.IPv4Address(raw_address))
        ping = run(["ping", "-c", "1", "-W", "1", address], check=False)
        neighbors = run(["ip", "neigh", "show", "to", address, "dev", bridge], check=False).stdout
        require(ping.returncode != 0 and
                not re.search(r"\blladdr\s+[0-9a-fA-F:]+\b", neighbors),
                "address-has-existing-neighbor")

def expected_config(node):
    return ("name", node["name"]), ("cores", str(node["cores"])), ("memory", str(node["memory"]))

def main():
    verify_host()
    present = {}
    for node in inventory:
        existing = config(node["vmid"])
        present[node["vmid"]] = existing
        if plan["mode"] == "inspect":
            status = run(["qm", "status", str(node["vmid"])], check=False)
            report = {"vmid": node["vmid"], "config": existing,
                      "status": status.stdout.strip() if status.returncode == 0 else "absent"}
            if status.returncode == 0 and status.stdout.strip().endswith("running"):
                guest = run(["qm", "guest", "cmd", str(node["vmid"]),
                             "network-get-interfaces"], check=False)
                try:
                    payload = json.loads(guest.stdout)
                    if isinstance(payload, dict) and "result" in payload:
                        payload = payload["result"]
                    report["guestIPv4"] = sorted({item["ip-address"]
                        for interface in payload
                        for item in interface.get("ip-addresses", [])
                        if item.get("ip-address-type") == "ipv4"
                        and not item.get("ip-address", "").startswith("127.")})
                except (ValueError, TypeError, AttributeError):
                    detail = (guest.stderr.strip() or guest.stdout.strip()).splitlines()
                    report["guestAgent"] = re.sub(
                        r"[^A-Za-z0-9 _.,:/'()=-]", "?", detail[0],
                    )[:180] if detail else "unavailable"
                probe = run(["qm", "guest", "exec", str(node["vmid"]),
                             "--synchronous", "1", "--timeout", "10", "--",
                             "/bin/sh", "-c", "hostname; ip -4 -o addr show; dpkg-query -W -f='${Status}\\n' cloud-init qemu-guest-agent 2>/dev/null || true"],
                            check=False)
                try:
                    result = json.loads(probe.stdout)
                    output = result.get("out-data", "")
                    report["guestReadOnlyProbe"] = {
                        "exitCode": result.get("exitcode"),
                        "output": re.sub(r"[^A-Za-z0-9 _.:/@=-]", "?", output)[:300],
                    }
                except (ValueError, AttributeError):
                    report["guestReadOnlyProbe"] = "unavailable"
            print(json.dumps(report, sort_keys=True))
            continue
        if existing is not None:
            require(existing.get("description", "").startswith(owner + " | vmid=" + str(node["vmid"])),
                    "vmid-already-owned-by-other-resource")
            for key, value in expected_config(node):
                require(existing.get(key) == value, "owned-vm-config-drift")
            require("bridge=" + bridge in existing.get("net0", ""),
                    "vm-network-bridge-mismatch")
            disk = existing.get("scsi1", "")
            if disk:
                require(node["data_disk_gib"] > 0
                        and disk.startswith(storage + ":")
                        and (",size=" + str(node["data_disk_gib"]) + "G") in disk,
                        "vm-data-disk-owned-by-other-storage")
    if plan["mode"] == "inspect":
        return
    owned_vmids = {vmid for vmid, existing in present.items() if existing is not None}
    assert_addresses_free(owned_vmids)

    actions = []
    for node in inventory:
        existing = present[node["vmid"]]
        actions.append({"vmid": node["vmid"], "address": node["address"],
                        "role": node["role"], "action": "resume-owned" if existing else "clone"})
    if plan["mode"] == "plan":
        print(json.dumps({"status": "plan", "templateId": template_id,
                          "apiVIP": api_vip, "actions": actions}, sort_keys=True))
        return

    for node in inventory:
        vmid = node["vmid"]
        current = config(vmid)
        if current is None:
            run(["qm", "clone", str(template_id), str(vmid), "--name", node["name"],
                 "--full", "0"])
            description = owner + " | vmid=" + str(vmid) + " | role=" + node["role"]
            run(["qm", "set", str(vmid), "--description", description])
            run(["qm", "set", str(vmid), "--cores", str(node["cores"]),
                 "--memory", str(node["memory"]), "--agent", "enabled=1"])
            if node["data_disk_gib"]:
                run(["qm", "set", str(vmid), "--scsi1",
                     storage + ":" + str(node["data_disk_gib"])])
            current = config(vmid)
            require(current is not None and current.get("description", "").startswith(owner),
                    "cloned-vm-ownership-unconfirmed")
        net = current.get("net0", "")
        require("bridge=" + bridge in net, "vm-network-bridge-mismatch")
        net = re.sub(r",?link_down=1", "", net)
        if net != current.get("net0"):
            run(["qm", "set", str(vmid), "--net0", net])
        if node["data_disk_gib"]:
            disk = current.get("scsi1", "")
            if not disk:
                run(["qm", "set", str(vmid), "--scsi1",
                     storage + ":" + str(node["data_disk_gib"])])
                current = config(vmid)
                disk = current.get("scsi1", "") if current else ""
            require(disk.startswith(storage + ":")
                    and (",size=" + str(node["data_disk_gib"]) + "G") in disk,
                    "vm-data-disk-owned-by-other-storage")
        status = run(["qm", "status", str(vmid)]).stdout.strip()
        if not status.endswith("running"):
            run(["qm", "start", str(vmid)])
        require(run(["qm", "status", str(vmid)]).stdout.strip().endswith("running"),
                "vm-start-not-confirmed")

    print(json.dumps({"status": "created-and-started", "templateId": template_id,
        "apiVIP": api_vip, "actions": actions,
        "note": "VMs only; guest OS and Kubernetes setup must use repository scripts"},
        sort_keys=True))

try:
    main()
except Exception as error:
    # Never print commands, environment, SSH material, or unfiltered stderr.
    print(json.dumps({"status": "failed", "error": str(error)}, sort_keys=True))
    raise SystemExit(1)
'''


def _fingerprint_from_known_hosts(known_hosts: Path) -> str:
    lookup = subprocess.run(
        ["ssh-keygen", "-F", PVE_HOST, "-f", str(known_hosts)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    keys = [line for line in lookup.stdout.splitlines()
            if line and not line.startswith("#") and len(line.split()) >= 3
            and line.split()[1] == "ssh-ed25519"]
    if not keys:
        raise RuntimeError("The Proxmox host is not pinned in known_hosts")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as stream:
        stream.write("\n".join(keys) + "\n")
        stream.flush()
        result = subprocess.run(
            ["ssh-keygen", "-lf", stream.name], text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
    fingerprints = {line.split()[1] for line in result.stdout.splitlines()
                    if len(line.split()) >= 2}
    if fingerprints != {PVE_HOSTKEY_SHA256}:
        raise RuntimeError("Pinned Proxmox host fingerprint does not match")
    return PVE_HOSTKEY_SHA256


def _profile(profile: str):
    if profile == "cluster":
        return INVENTORY, OWNER, API_VIP
    if profile == "restore-target":
        return RESTORE_TARGET_INVENTORY, RESTORE_TARGET_OWNER, RESTORE_TARGET_API_VIP
    raise ValueError("unsupported profile")


def _payload(mode: str, profile: str = "cluster") -> str:
    inventory, owner, api_vip = _profile(profile)
    data = {"mode": mode, "inventory": list(inventory), "owner": owner,
            "storage": STORAGE, "bridge": BRIDGE, "templateId": TEMPLATE_ID,
            "apiVIP": api_vip}
    return base64.b64encode(json.dumps(data, sort_keys=True).encode()).decode("ascii")


def build_remote_program(mode: str, profile: str = "cluster") -> bytes:
    if mode not in ("plan", "inspect", "apply"):
        raise ValueError("unsupported mode")
    return _REMOTE.replace("@PAYLOAD@", _payload(mode, profile)).encode("utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--plan", action="store_true", help="read-only preflight and plan (default)")
    action.add_argument("--inspect", action="store_true", help="read-only status for the fixed lab VMIDs")
    action.add_argument("--apply", action="store_true", help="create/start only the fixed lab VMs")
    parser.add_argument("--profile", choices=("cluster", "restore-target"), default="cluster")
    parser.add_argument("--confirm", default="", help="must equal: " + CONFIRMATION)
    args = parser.parse_args(argv)
    mode = "apply" if args.apply else "inspect" if args.inspect else "plan"
    expected_confirmation = (RESTORE_TARGET_CONFIRMATION if args.profile == "restore-target"
                             else CONFIRMATION)
    if args.apply and args.confirm != expected_confirmation:
        parser.error("--apply requires --confirm '" + expected_confirmation + "'")

    ssh = shutil.which("ssh")
    key = Path.home() / ".ssh/id_ed25519"
    known_hosts = Path.home() / ".ssh/known_hosts"
    if not ssh or not key.is_file() or not known_hosts.is_file():
        print("Pinned SSH client, key, and known_hosts are required.", file=sys.stderr)
        return 2
    try:
        _fingerprint_from_known_hosts(known_hosts)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2

    command = [ssh, "-i", str(key), "-o", "IdentitiesOnly=yes",
               "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=8", PVE_USER + "@" + PVE_HOST, "python3", "-"]
    result = subprocess.run(command, input=build_remote_program(mode, args.profile),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.stdout:
        sys.stdout.buffer.write(result.stdout)
    if result.returncode:
        print("Proxmox operation failed; inspect the reported fixed error and VM state before retrying.",
              file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
