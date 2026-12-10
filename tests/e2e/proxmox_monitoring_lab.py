#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Start or inspect the existing 0.4.0 monitoring validation VMs on pinned PVE."""
import argparse
import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


PVE_HOST = "10.20.1.10"
PVE_USER = "root"
PVE_HOSTKEY_SHA256 = "SHA256:UUHVc++JIQq9fEiUtzslQZKSgjKqoQMWyinoWop7plU"
BRIDGE = "vmbr0"
OWNER_PREFIX = "Atlas KubeKit 0.4.0 dedicated monitoring validation cluster"
START_CONFIRMATION = "START ATLAS MONITORING VM133-140"
ROLLBACK_CONFIRMATION = "ROLLBACK START ATLAS MONITORING VM133-140"
RESERVE_MIB = 1024
INVENTORY = (
    {"vmid": 133, "name": "atlas-monitoring-lb1", "role": "lb", "cores": 2, "memory": 2048,
     "addresses": ["10.20.1.40", "10.20.1.42", "10.20.1.43"]},
    {"vmid": 134, "name": "atlas-monitoring-lb2", "role": "lb", "cores": 2, "memory": 2048,
     "addresses": ["10.20.1.41"]},
    {"vmid": 135, "name": "atlas-monitoring-cp1", "role": "cp", "cores": 2, "memory": 6144,
     "addresses": ["10.20.1.34"]},
    {"vmid": 136, "name": "atlas-monitoring-cp2", "role": "cp", "cores": 2, "memory": 6144,
     "addresses": ["10.20.1.35"]},
    {"vmid": 137, "name": "atlas-monitoring-cp3", "role": "cp", "cores": 2, "memory": 6144,
     "addresses": ["10.20.1.36"]},
    {"vmid": 138, "name": "atlas-monitoring-w1", "role": "worker", "cores": 2, "memory": 8192,
     "addresses": ["10.20.1.37"]},
    {"vmid": 139, "name": "atlas-monitoring-w2", "role": "worker", "cores": 2, "memory": 8192,
     "addresses": ["10.20.1.38"]},
    {"vmid": 140, "name": "atlas-monitoring-w3", "role": "worker", "cores": 2, "memory": 8192,
     "addresses": ["10.20.1.39"]},
)
CURRENT_050_INVENTORY = (
    {"vmid": 142, "name": "atlas-050-c2-cp1"},
    {"vmid": 143, "name": "atlas-050-c2-w1"},
    {"vmid": 144, "name": "atlas-050-c2-w2"},
    {"vmid": 145, "name": "atlas-050-c2-lb1"},
    {"vmid": 146, "name": "atlas-050-c2-lb2"},
    {"vmid": 147, "name": "atlas-050-c2-restore-cp1"},
    {"vmid": 148, "name": "atlas-050-c2-restore-lb1"},
)

REMOTE = r'''import json, re, subprocess, sys, time
import ipaddress
plan=json.loads(__import__("base64").b64decode("@PAYLOAD@"))
inventory=plan["inventory"]
current_inventory=plan["currentInventory"]
owner=plan["owner"]
bridge=plan["bridge"]
reserve=plan["reserveMiB"]
candidate_addresses=plan["candidateAddresses"]

def run(args, check=True):
    result=subprocess.run(args, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=False)
    if check and result.returncode:
        raise RuntimeError("command-failed:" + args[0] + ("-" + args[1] if len(args)>1 else ""))
    return result

def need(value, code):
    if not value:
        raise RuntimeError(code)

def config(vmid):
    result=run(["qm", "config", str(vmid)], check=False)
    need(result.returncode == 0, "expected-vm-missing")
    return dict(line.split(": ",1) for line in result.stdout.splitlines() if ": " in line)

def status(vmid):
    result=run(["qm", "status", str(vmid)])
    value=result.stdout.strip().rsplit(" ",1)[-1]
    need(value in ("running", "stopped"), "unexpected-vm-status")
    return value

def headroom_mib():
    mem=int(run(["awk", "/MemAvailable/ {print $2}", "/proc/meminfo"]).stdout.strip())
    swap=int(run(["awk", "/SwapFree/ {print $2}", "/proc/meminfo"]).stdout.strip())
    return (mem + swap) // 1024

def guest_ipv4(vmid):
    result=run(["qm", "guest", "cmd", str(vmid), "network-get-interfaces"], check=False)
    need(result.returncode == 0, "guest-agent-network-unavailable")
    payload=json.loads(result.stdout)
    if isinstance(payload, dict) and "result" in payload:
        payload=payload["result"]
    addresses=set()
    for interface in payload:
        for item in interface.get("ip-addresses", []):
            address=item.get("ip-address", "")
            if item.get("ip-address-type") == "ipv4" and not address.startswith("127."):
                addresses.add(address)
    return sorted(addresses)

def verify_no_running_vm_address_conflicts():
    planned={address for node in inventory for address in node["addresses"]}
    conflicts=[]
    target_vmids={node["vmid"] for node in inventory}
    listing=run(["qm", "list"])
    vmids=[]
    for line in listing.stdout.splitlines()[1:]:
        fields=line.split()
        if fields and fields[0].isdigit():
            vmids.append(int(fields[0]))
    for vmid in vmids:
        if vmid in target_vmids:
            continue
        result=run(["qm", "config", str(vmid)], check=False)
        need(result.returncode == 0, "running-vm-config-unavailable-for-conflict-check")
        current_config=dict(line.split(": ",1) for line in result.stdout.splitlines()
                            if ": " in line)
        attached=any(re.fullmatch(r"net[0-9]+", key)
                     and "bridge=" + bridge in value
                     for key,value in current_config.items())
        if not attached or status(vmid) != "running":
            continue
        try:
            addresses=guest_ipv4(vmid)
        except Exception:
            raise RuntimeError("guest-agent-unavailable-for-conflict-check:" + str(vmid))
        need(bool(addresses), "running-bridged-vm-has-no-address-for-conflict-check:" + str(vmid))
        conflicts.extend((vmid, address) for address in sorted(planned & set(addresses)))
    need(not conflicts, "monitoring-address-conflict-with-running-vms:" +
         ",".join(str(vmid) + "=" + address
                   for vmid, address in sorted(set(conflicts))))

def verify_inventory():
    result=run(["pveversion", "-v"])
    need("pve-manager" in result.stdout, "not-proxmox")
    states={}
    for node in inventory:
        current=config(node["vmid"])
        need(current.get("name") == node["name"], "vm-name-mismatch")
        description=current.get("description", "")
        need(description.startswith(owner), "vm-owner-or-role-mismatch")
        need(current.get("cores") == str(node["cores"]), "vm-cpu-config-mismatch")
        need(current.get("memory") == str(node["memory"]), "vm-memory-config-mismatch")
        need("bridge=" + bridge in current.get("net0", ""), "vm-bridge-mismatch")
        states[node["vmid"]]=status(node["vmid"])
    return states

def survey_addresses():
    network=ipaddress.ip_network("10.20.1.0/24")
    candidates=[]
    for value in candidate_addresses:
        address=ipaddress.ip_address(value)
        need(isinstance(address, ipaddress.IPv4Address) and address in network
             and address not in (network.network_address, network.broadcast_address),
             "invalid-survey-address")
        candidates.append(str(address))
    need(bool(candidates) and len(candidates) <= 32
         and len(set(candidates)) == len(candidates), "invalid-survey-address-list")

    # Include static cloud-init assignments from stopped VMs and guest-reported
    # addresses from every running bridged VM. If QGA cannot establish a complete
    # running-VM view, report the survey as unavailable instead of suggesting free IPs.
    owners={address:set() for address in candidates}
    listing=run(["qm", "list"])
    vmids=[]
    for line in listing.stdout.splitlines()[1:]:
        fields=line.split()
        if fields and fields[0].isdigit():
            vmids.append(int(fields[0]))
    for vmid in vmids:
        result=run(["qm", "config", str(vmid)], check=False)
        need(result.returncode == 0, "vm-config-unavailable-for-address-survey:" + str(vmid))
        current_config=dict(line.split(": ",1) for line in result.stdout.splitlines()
                            if ": " in line)
        attached=any(re.fullmatch(r"net[0-9]+", key)
                     and "bridge=" + bridge in value
                     for key,value in current_config.items())
        if not attached:
            continue
        vm_status=status(vmid)
        for key,value in current_config.items():
            if re.fullmatch(r"ipconfig[0-9]+", key):
                match=re.search(r"(?:^|,)ip=(10\.20\.1\.[0-9]{1,3})(?:/[0-9]+)?(?:,|$)", value)
                if match and match.group(1) in owners:
                    owners[match.group(1)].add(str(vmid) + ":configured")
        if vm_status == "running":
            addresses=guest_ipv4(vmid)
            need(bool(addresses), "running-bridged-vm-has-no-address-for-survey:" + str(vmid))
            for address in addresses:
                if address in owners:
                    owners[address].add(str(vmid) + ":guest")

    observations=[]
    for address in candidates:
        ping=run(["ping", "-n", "-c", "1", "-W", "1", "-I", bridge, address], check=False)
        neighbor=run(["ip", "-4", "neigh", "show", "to", address, "dev", bridge], check=False)
        need(neighbor.returncode == 0, "neighbor-table-unavailable")
        neighbor_text=neighbor.stdout.strip()
        if "lladdr " in neighbor_text:
            neighbor_status="mac-observed"
        elif "INCOMPLETE" in neighbor_text:
            neighbor_status="resolution-incomplete"
        elif "FAILED" in neighbor_text:
            neighbor_status="resolution-failed"
        elif neighbor_text:
            neighbor_status="entry-without-mac"
        else:
            neighbor_status="no-entry-observed"
        observations.append({
            "address":address,
            "icmp":"reply-observed" if ping.returncode == 0 else "no-reply-observed",
            "neighbor":neighbor_status,
            "neighborState":neighbor_text[:96] if neighbor_text else None,
            "pveVmOwners":sorted(owners[address]),
        })
    print(json.dumps({
        "status":"surveyed",
        "scope":"read-only-icmp-pve-guest-agent-cloud-init-neighbor-table",
        "observations":observations,
        "limitations":[
            "No response or neighbor entry does not prove an address is unused.",
            "This does not inspect router DHCP reservations, non-PVE hosts, or static assignments not stored in PVE cloud-init configuration."
        ]
    }, sort_keys=True))

def inspect(states):
    rows=[]
    for node in inventory:
        row={"vmid":node["vmid"], "name":node["name"], "role":node["role"],
             "status":states[node["vmid"]]}
        if row["status"] == "running":
            try:
                row["ipv4"]=guest_ipv4(node["vmid"])
            except Exception:
                row["guestAgent"]="unavailable"
        rows.append(row)
    current_rows=[]
    for node in current_inventory:
        result=run(["qm", "config", str(node["vmid"])], check=False)
        if result.returncode:
            current_rows.append({"vmid":node["vmid"], "status":"absent"})
            continue
        current_config=dict(line.split(": ",1) for line in result.stdout.splitlines()
                            if ": " in line)
        need(current_config.get("name") == node["name"], "current-cluster-vm-identity-mismatch")
        node_status=status(node["vmid"])
        current_row={"vmid":node["vmid"], "name":node["name"], "status":node_status}
        if node_status == "running":
            try:
                current_row["ipv4"]=guest_ipv4(node["vmid"])
            except Exception:
                current_row["guestAgent"]="unavailable"
        current_rows.append(current_row)
    print(json.dumps({"status":"inspected", "resources":{"availablePlusFreeSwapMiB":headroom_mib(),
        "configuredVmMemoryMiB":sum(node["memory"] for node in inventory),
        "reserveMiB":reserve}, "monitoringVms":rows,
        "other050Vms":current_rows}, sort_keys=True))

def start(states):
    verify_no_running_vm_address_conflicts()
    plan_nodes=[node for node in inventory if states[node["vmid"]] != "running"]
    demand=sum(node["memory"] for node in plan_nodes)
    initial_headroom=headroom_mib()
    need(initial_headroom >= demand + reserve,
         "insufficient-memory-and-swap-headroom:available-plus-free-swap=" +
         str(initial_headroom) + "MiB;demand=" + str(demand) + "MiB;reserve=" + str(reserve) + "MiB")
    started=[]
    for node in plan_nodes:
        remaining=[other for other in plan_nodes if other["vmid"] not in started]
        remaining_demand=sum(other["memory"] for other in remaining)
        need(headroom_mib() >= remaining_demand + reserve,
             "resource-reserve-reached-partial-start-preserved")
        run(["qm", "start", str(node["vmid"])])
        need(status(node["vmid"]) == "running", "vm-start-not-confirmed")
        started.append(node["vmid"])
        # Wait for QGA; leave the VM running if its guest or agent is unhealthy.
        deadline=time.monotonic()+120
        last_error="guest-agent-network-unavailable"
        while time.monotonic() < deadline:
            try:
                addresses=guest_ipv4(node["vmid"])
                need(bool(addresses), "guest-has-no-non-loopback-ipv4")
                last_error=""
                break
            except Exception as error:
                last_error=str(error)
                time.sleep(5)
        need(not last_error, "vm-running-but-guest-agent-not-ready:" + last_error)
        print(json.dumps({"status":"started", "vmid":node["vmid"],
                          "name":node["name"], "ipv4":addresses,
                          "remainingMiB":headroom_mib()}, sort_keys=True), flush=True)
    rows=[]
    for node in inventory:
        need(status(node["vmid"]) == "running", "inventory-not-fully-running")
        rows.append({"vmid":node["vmid"], "name":node["name"],
                     "role":node["role"], "ipv4":guest_ipv4(node["vmid"])})
    print(json.dumps({"status":"all-running", "vms":rows}, sort_keys=True))

def rollback_start(states):
    # Restore only the fixed monitoring VMs to the stopped state observed pre-run.
    for node in reversed(inventory):
        vmid=node["vmid"]
        if status(vmid) == "stopped":
            continue
        run(["qm", "shutdown", str(vmid), "--timeout", "120"])
        deadline=time.monotonic()+150
        while time.monotonic() < deadline and status(vmid) != "stopped":
            time.sleep(3)
        need(status(vmid) == "stopped", "graceful-shutdown-not-confirmed:" + str(vmid))
        print(json.dumps({"status":"stopped", "vmid":vmid, "name":node["name"]},
                         sort_keys=True), flush=True)
    print(json.dumps({"status":"monitoring-vms-restored-to-stopped-state",
                      "vmids":[node["vmid"] for node in inventory]}, sort_keys=True))

try:
    if plan["mode"] == "survey":
        survey_addresses()
    elif plan["mode"] == "inspect":
        inspect(verify_inventory())
    elif plan["mode"] == "start":
        start(verify_inventory())
    else:
        rollback_start(verify_inventory())
except Exception as error:
    message=re.sub(r"[^A-Za-z0-9 _.,:/=-]", "?", str(error))[:180]
    print(json.dumps({"status":"failed", "error":message}, sort_keys=True))
    raise SystemExit(1)
'''


def parse_survey_addresses(values) -> list[str]:
    if not values or len(values) > 32:
        raise ValueError("provide between 1 and 32 survey addresses")
    network = ipaddress.ip_network("10.20.1.0/24")
    result = []
    for value in values:
        address = ipaddress.ip_address(value)
        if not isinstance(address, ipaddress.IPv4Address) or address not in network:
            raise ValueError("survey addresses must be IPv4 hosts in 10.20.1.0/24")
        if address in (network.network_address, network.broadcast_address):
            raise ValueError("network and broadcast addresses cannot be surveyed")
        normalized = str(address)
        if normalized in result:
            raise ValueError("duplicate survey address")
        result.append(normalized)
    return result


def remote_program(mode: str, candidate_addresses=()) -> bytes:
    if mode not in ("inspect", "start", "rollback", "survey"):
        raise ValueError("unsupported mode")
    candidates = parse_survey_addresses(candidate_addresses) if mode == "survey" else []
    payload = {"mode": mode, "inventory": list(INVENTORY),
               "currentInventory": list(CURRENT_050_INVENTORY),
               "owner": OWNER_PREFIX, "bridge": BRIDGE,
               "reserveMiB": RESERVE_MIB,
               "candidateAddresses": candidates}
    encoded = base64.b64encode(json.dumps(payload, sort_keys=True).encode()).decode("ascii")
    return REMOTE.replace("@PAYLOAD@", encoded).encode()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--inspect", action="store_true", help="read-only VM status and QGA addresses")
    action.add_argument("--start", action="store_true", help="start only the fixed existing monitoring VMs")
    action.add_argument("--rollback-start", action="store_true",
                        help="gracefully restore these monitoring VMs to stopped state")
    action.add_argument("--survey-addresses", nargs="+", metavar="IPv4",
                        help="read-only ICMP/neighbor/QGA survey of candidate IPs in 10.20.1.0/24")
    parser.add_argument("--confirm", default="", help="exact confirmation required with a state change")
    args = parser.parse_args(argv)
    mode = ("start" if args.start else "rollback" if args.rollback_start
            else "survey" if args.survey_addresses else "inspect")
    candidates = []
    if mode == "survey":
        try:
            candidates = parse_survey_addresses(args.survey_addresses)
        except ValueError as error:
            parser.error(str(error))
    expected_confirmation = START_CONFIRMATION if args.start else ROLLBACK_CONFIRMATION
    if (args.start or args.rollback_start) and args.confirm != expected_confirmation:
        parser.error("state change requires --confirm '" + expected_confirmation + "'")

    config = os.environ.get("ATLAS_E0_SSH_CONFIG", "")
    if not config or not Path(config).is_file():
        print("Set ATLAS_E0_SSH_CONFIG to the SSH authentication config.", file=sys.stderr)
        return 2
    ssh = shutil.which("ssh")
    if not ssh:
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
    result = subprocess.run(["bash", "-c", shell, "atlas-monitoring-lab", str(helper)],
                            input=remote_program(mode, candidates), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False, env=env,
                            pass_fds=())
    if result.stdout:
        sys.stdout.buffer.write(result.stdout)
    if result.returncode:
        # Keep diagnostics free of SSH command details and credentials.
        print("Pinned Proxmox operation failed; inspect the structured result and VM state.",
              file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
