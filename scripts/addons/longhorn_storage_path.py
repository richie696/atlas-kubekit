#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Plan a safe Longhorn filesystem-disk reconciliation."""
import json
import re
import subprocess
import sys
import time


NAMESPACE = "longhorn-system"
DRIVER = "driver.longhorn.io"
DATA_DISK_NAME = "atlas-data"
_PATH = re.compile(r"^/[A-Za-z0-9._/-]+$")
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def validate_path(value):
    if not isinstance(value, str) or not _PATH.fullmatch(value):
        raise ValueError("Longhorn data path must be an absolute path without shell metacharacters")
    value = value.rstrip("/")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts[1:]) or value in ("", "/"):
        raise ValueError("Longhorn data path must be normalized and cannot be the filesystem root")
    return value


def _ready(disk_status):
    if not isinstance(disk_status, dict):
        raise ValueError("invalid Longhorn disk status")
    conditions = disk_status.get("conditions", [])
    if not isinstance(conditions, list) or any(not isinstance(condition, dict)
                                               for condition in conditions):
        raise ValueError("invalid Longhorn disk conditions")
    return any(condition.get("type") == "Ready" and condition.get("status") == "True"
               for condition in conditions)


def plan(nodes_document, storage_counts, desired_path):
    """Return merge patches; never repurpose an existing Longhorn disk path."""
    desired_path = validate_path(desired_path)
    if not isinstance(nodes_document, dict) or not isinstance(nodes_document.get("items"), list):
        raise ValueError("invalid LonghornNode list")
    required_counts = ("longhornPV", "longhornPVC", "volume", "replica", "engine")
    if not isinstance(storage_counts, dict) or any(
        type(storage_counts.get(key)) is not int or storage_counts[key] < 0
        for key in required_counts
    ):
        raise ValueError("invalid Longhorn storage inventory")
    nodes = nodes_document["items"]
    if not nodes:
        raise ValueError("no Longhorn storage nodes are registered")
    has_storage = any(storage_counts.values())
    result = []
    seen = set()
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("invalid Longhorn node record")
        metadata = node.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("invalid Longhorn node metadata")
        name = metadata.get("name")
        if not isinstance(name, str) or not _NAME.fullmatch(name) or name in seen:
            raise ValueError("invalid or duplicate Longhorn node name")
        resource_version = metadata.get("resourceVersion")
        if not isinstance(resource_version, str) or not resource_version:
            raise ValueError(f"missing Longhorn node resourceVersion on node {name}")
        seen.add(name)
        spec = node.get("spec", {})
        status = node.get("status", {})
        if not isinstance(spec, dict) or not isinstance(status, dict):
            raise ValueError(f"invalid Longhorn node state on node {name}")
        disks = spec.get("disks", {})
        status_disks = status.get("diskStatus", {})
        if not isinstance(disks, dict) or not isinstance(status_disks, dict):
            raise ValueError(f"invalid disk configuration on node {name}")
        for disk_name in disks:
            if not isinstance(disk_name, str) or not _NAME.fullmatch(disk_name):
                raise ValueError(f"invalid disk name on node {name}")
            if not isinstance(disks[disk_name], dict):
                raise ValueError(f"invalid disk record on node {name}")
        for disk_status in status_disks.values():
            _ready(disk_status)
            status_path = disk_status.get("diskPath")
            if status_path:
                validate_path(status_path.rstrip("/"))

        path_matches = [disk_name for disk_name, disk in disks.items()
                        if validate_path(disk.get("path")) == desired_path]
        if len(path_matches) > 1:
            raise ValueError(f"multiple Longhorn disks use the target path on node {name}")
        healthy_matches = [disk_name for disk_name in path_matches
                           if _ready(status_disks.get(disk_name, {}))
                           and status_disks[disk_name].get("diskPath")
                           and validate_path(status_disks[disk_name]["diskPath"].rstrip("/")) == desired_path]
        if len(healthy_matches) > 1:
            raise ValueError(f"multiple healthy Longhorn disks use the target path on node {name}")
        # A failed partial run may have rewritten an old disk's spec.path while
        # status still reports its original mount. Treat it as legacy and add a
        # separate disk entry rather than reusing that disk identity.
        status_matches = [disk_name for disk_name in path_matches
                          if status_disks.get(disk_name, {}).get("diskPath")
                          and validate_path(status_disks[disk_name]["diskPath"].rstrip("/")) == desired_path]
        target_name = healthy_matches[0] if healthy_matches else (
            status_matches[0] if status_matches else DATA_DISK_NAME)
        target_status = status_disks.get(target_name, {})

        # A healthy configured target is idempotent only when every other disk is
        # already excluded from scheduling. Never alter existing disks once data exists.
        if healthy_matches \
                and validate_path(target_status.get("diskPath", "").rstrip("/")) == desired_path:
            other_schedulable = [disk_name for disk_name, disk in disks.items()
                                 if disk_name != target_name and disk.get("allowScheduling") is not False]
            if not other_schedulable:
                result.append({"name": name, "diskName": target_name,
                               "action": "unchanged", "patch": {}})
                continue
            if has_storage:
                raise ValueError(f"Longhorn data exists and extra disks are schedulable on node {name}")

        if has_storage:
            raise ValueError("Longhorn storage objects exist; refusing to reconfigure registered disks")
        if DATA_DISK_NAME in disks and DATA_DISK_NAME != target_name:
            raise ValueError(f"reserved disk name {DATA_DISK_NAME} is already used on node {name}")

        desired_disks = {}
        legacy_names = []
        for disk_name, disk in disks.items():
            if not isinstance(disk, dict):
                raise ValueError(f"invalid disk record on node {name}")
            status = status_disks.get(disk_name, {})
            status_path = status.get("diskPath")
            spec_path = validate_path(disk.get("path"))
            if status_path:
                status_path = validate_path(status_path.rstrip("/"))
                # Recover from an interrupted earlier run that changed spec.path
                # without replacing Longhorn's disk UUID/configuration.
                if spec_path != status_path:
                    spec_path = status_path
            elif spec_path == desired_path:
                raise ValueError(f"cannot safely recover original path for disk {disk_name} on {name}")
            # A LonghornNode disk entry may carry additional supported or
            # version-specific settings. Reconciliation owns only path recovery
            # and scheduling eligibility, so retain every other field verbatim.
            legacy_spec = dict(disk)
            legacy_spec["path"] = spec_path
            legacy_spec["allowScheduling"] = False
            desired_disks[disk_name] = legacy_spec
            legacy_names.append(disk_name)

        if target_name in disks:
            # A target path already belongs to this disk, but its status is not
            # healthy. Keep its metadata and let the normal readiness check fail
            # with evidence instead of silently resetting its identity.
            if validate_path(disks[target_name].get("path")) != desired_path:
                raise ValueError(f"Longhorn disk name {target_name} is already used for another path on node {name}")
            target_spec = dict(desired_disks[target_name])
            target_spec["allowScheduling"] = True
            desired_disks[target_name] = target_spec
        else:
            desired_disks[DATA_DISK_NAME] = {
                "allowScheduling": True,
                "diskDriver": "",
                "diskType": "filesystem",
                "evictionRequested": False,
                "path": desired_path,
                "storageReserved": 0,
                "tags": [],
            }
            target_name = DATA_DISK_NAME
        result.append({"name": name, "diskName": target_name,
                       "action": "reconcile", "patch": {
                           "metadata": {"resourceVersion": resource_version},
                           "spec": {"disks": desired_disks},
                       },
                       "legacyDiskNames": legacy_names})
    return {"path": desired_path, "nodes": result}


def _kubectl_json(arguments):
    result = subprocess.run(["kubectl", *arguments, "-o", "json"], text=True,
                            capture_output=True, check=False, timeout=45)
    if result.returncode:
        raise RuntimeError("Kubernetes storage inspection failed")
    try:
        return json.loads(result.stdout)
    except (TypeError, ValueError):
        raise RuntimeError("Kubernetes returned invalid storage data") from None


def _initial_disks_pending(nodes, desired_path):
    items = nodes.get("items") if isinstance(nodes, dict) else None
    if not isinstance(items, list):
        return False
    if not items:
        return True
    for item in items:
        if not isinstance(item, dict):
            continue
        spec, status = item.get("spec", {}), item.get("status", {})
        if not isinstance(spec, dict) or not isinstance(status, dict):
            continue
        disks, observed = spec.get("disks"), status.get("diskStatus")
        if disks is None or observed is None:
            return True
        if not isinstance(disks, dict) or not isinstance(observed, dict):
            continue
        for name, disk in disks.items():
            path = disk.get("path") if isinstance(disk, dict) else None
            observation = observed.get(name, {})
            if (isinstance(path, str) and path.rstrip("/") == desired_path
                    and isinstance(observation, dict) and not observation.get("diskPath")):
                return True
    return False


def inspect_cluster(desired_path, *, wait_for_initial_disks=False):
    desired_path = validate_path(desired_path)
    node_query = ["-n", NAMESPACE, "get", "nodes.longhorn.io"]
    nodes = _kubectl_json(node_query)
    if wait_for_initial_disks:
        deadline = time.monotonic() + 120
        while _initial_disks_pending(nodes, desired_path):
            if time.monotonic() >= deadline:
                raise RuntimeError("Timed out waiting for Longhorn node disk status to initialize")
            time.sleep(3)
            nodes = _kubectl_json(node_query)
    pvs = _kubectl_json(["get", "pv"])
    pvcs = _kubectl_json(["get", "pvc", "-A"])
    storageclasses = _kubectl_json(["get", "storageclass"])
    volumes = _kubectl_json(["-n", NAMESPACE, "get", "volumes.longhorn.io"])
    replicas = _kubectl_json(["-n", NAMESPACE, "get", "replicas.longhorn.io"])
    engines = _kubectl_json(["-n", NAMESPACE, "get", "engines.longhorn.io"])
    longhorn_classes = {
        item.get("metadata", {}).get("name")
        for item in storageclasses.get("items", [])
        if item.get("provisioner") == DRIVER
    }
    longhorn_pvs = [
        item for item in pvs.get("items", [])
        if item.get("spec", {}).get("csi", {}).get("driver") == DRIVER
        or item.get("spec", {}).get("storageClassName") in longhorn_classes
    ]
    longhorn_pv_names = {item.get("metadata", {}).get("name") for item in longhorn_pvs}
    longhorn_pvcs = [
        item for item in pvcs.get("items", [])
        if item.get("spec", {}).get("storageClassName") in longhorn_classes
        or item.get("spec", {}).get("volumeName") in longhorn_pv_names
    ]
    return plan(nodes, {"longhornPV": len(longhorn_pvs),
                        "longhornPVC": len(longhorn_pvcs),
                        "volume": len(volumes.get("items", [])),
                        "replica": len(replicas.get("items", [])),
                        "engine": len(engines.get("items", []))}, desired_path)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--validate":
        try:
            print(validate_path(sys.argv[2]))
        except ValueError as error:
            print(str(error), file=sys.stderr)
            raise SystemExit(1)
        raise SystemExit(0)
    wait_for_initial_disks = len(sys.argv) == 3 and sys.argv[1] == "--wait-for-initial-disks"
    if len(sys.argv) != 2 and not wait_for_initial_disks:
        print("usage: longhorn_storage_path.py [--validate|--wait-for-initial-disks] ABSOLUTE_PATH",
              file=sys.stderr)
        raise SystemExit(2)
    try:
        plan_document = inspect_cluster(sys.argv[-1], wait_for_initial_disks=wait_for_initial_disks)
        print(json.dumps(plan_document, separators=(",", ":")))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
