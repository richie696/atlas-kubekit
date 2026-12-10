#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise Longhorn PVC provisioning, durable writes, and owned cleanup."""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import time


NAMESPACE = "atlas-e0-longhorn-smoke"
OWNER_LABEL = "atlas-kubekit.io/e0-smoke"
OWNER_VALUE = "longhorn-storage-v1"
INITIAL_POD_NAME = "longhorn-storage-initial"
REMOUNT_POD_NAME = "longhorn-storage-remount"
PVC_NAME = "longhorn-storage-smoke"
VOLUME_TEXT = "atlas-kubekit-e0-longhorn-known-payload-v1\n"
SECOND_TEXT = "atlas-kubekit-e0-longhorn-remount-passed-v1\n"


class SmokeError(RuntimeError):
    pass


def kubectl(*args, input_text=None, timeout=60, check=True):
    command = ["kubectl"]
    if os.environ.get("KUBECONFIG"):
        command += ["--kubeconfig", os.environ["KUBECONFIG"]]
    command += list(args)
    result = subprocess.run(command, input=input_text, text=True,
                            capture_output=True, timeout=timeout, check=False)
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SmokeError(f"kubectl {' '.join(args[:3])} failed: {detail}")
    return result


def owned_namespace_exists():
    result = kubectl("get", "namespace", NAMESPACE, "-o", "json", check=False)
    if result.returncode:
        if "NotFound" in result.stderr:
            return False
        raise SmokeError(f"cannot inspect smoke namespace: {result.stderr.strip()}")
    namespace = json.loads(result.stdout)
    labels = namespace.get("metadata", {}).get("labels", {})
    if labels.get(OWNER_LABEL) != OWNER_VALUE:
        raise SmokeError(f"namespace {NAMESPACE} exists but is not owned by this smoke script")
    return True


def manifest(kind, name, spec, namespace=NAMESPACE):
    metadata = {"name": name, "labels": {OWNER_LABEL: OWNER_VALUE}}
    if namespace:
        metadata["namespace"] = namespace
    return {"apiVersion": "v1", "kind": kind, "metadata": metadata, "spec": spec}


def apply(document):
    kubectl("apply", "-f", "-", input_text=json.dumps(document))


def wait(resource, name, namespace, condition, timeout="180s"):
    args = ["wait", f"--for={condition}", resource, name, f"--timeout={timeout}"]
    if namespace:
        args += ["-n", namespace]
    kubectl(*args, timeout=timeout_seconds(timeout) + 15)


def timeout_seconds(value):
    if value.endswith("s"):
        return int(value[:-1])
    if value.endswith("m"):
        return int(value[:-1]) * 60
    raise ValueError("timeout must use seconds or minutes")


def exec_in_pod(pod_name, *command):
    return kubectl("exec", "-n", NAMESPACE, pod_name, "--", *command, timeout=60).stdout


def wait_pod_removed(pod_name):
    for _ in range(60):
        result = kubectl("get", "pod", pod_name, "-n", NAMESPACE,
                         "--ignore-not-found", "-o", "name", check=False)
        if result.returncode == 0 and not result.stdout.strip():
            return
        if result.returncode != 0 and "NotFound" in result.stderr:
            return
        if result.returncode != 0:
            raise SmokeError(f"cannot check pod deletion: {result.stderr.strip()}")
        time.sleep(2)
    raise SmokeError(f"smoke pod {pod_name} was not removed before remount check")


def verify_longhorn_volume():
    pv = json.loads(kubectl("get", "pvc", PVC_NAME, "-n", NAMESPACE, "-o", "json").stdout)
    volume_name = pv.get("spec", {}).get("volumeName")
    if not volume_name:
        raise SmokeError("PVC is Bound but has no PV volumeName")
    pv_doc = json.loads(kubectl("get", "pv", volume_name, "-o", "json").stdout)
    csi = pv_doc.get("spec", {}).get("csi", {})
    if csi.get("driver") != "driver.longhorn.io":
        raise SmokeError(f"PV uses unexpected CSI driver: {csi.get('driver')!r}")
    volume = json.loads(kubectl("get", "volumes.longhorn.io", volume_name,
                               "-n", "longhorn-system", "-o", "json").stdout)
    status = volume.get("status", {})
    robustness = status.get("robustness")
    state = status.get("state")
    if state != "attached" or robustness != "healthy":
        raise SmokeError(f"Longhorn volume state is {state!r}, robustness is {robustness!r}")
    replicas = json.loads(kubectl("get", "replicas.longhorn.io", "-n", "longhorn-system",
                                 "-o", "json").stdout).get("items", [])
    volume_replicas = [item for item in replicas
                       if item.get("spec", {}).get("volumeName") == volume_name
                       and item.get("spec", {}).get("failedAt", "") == ""]
    replica_nodes = {item.get("spec", {}).get("nodeID") for item in volume_replicas}
    configured_replicas = volume.get("spec", {}).get("numberOfReplicas")
    if configured_replicas != 2 or len(volume_replicas) != 2 or len(replica_nodes) != 2:
        raise SmokeError("expected two healthy replicas on two distinct storage nodes; "
                         f"configured={configured_replicas}, replicas={len(volume_replicas)}, "
                         f"nodes={sorted(str(node) for node in replica_nodes)}")
    return {"pv": volume_name, "state": state, "robustness": robustness,
            "replicas": len(volume_replicas), "replicaNodes": sorted(replica_nodes)}


def cleanup():
    if not owned_namespace_exists():
        print("[CLEANUP] no owned smoke namespace remains")
        return
    kubectl("delete", "namespace", NAMESPACE, "--wait=true", "--timeout=180s",
            timeout=195)
    result = kubectl("get", "namespace", NAMESPACE, check=False)
    if result.returncode == 0:
        raise SmokeError("owned smoke namespace still exists after cleanup")
    if "NotFound" not in result.stderr:
        raise SmokeError(f"cannot verify namespace cleanup: {result.stderr.strip()}")
    print("[CLEANUP] owned smoke namespace and temporary PVC removed")


def run(image):
    if owned_namespace_exists():
        print("[INFO] removing an owned namespace left by an interrupted prior smoke run")
        cleanup()
    namespace = {"apiVersion": "v1", "kind": "Namespace",
                 "metadata": {"name": NAMESPACE, "labels": {OWNER_LABEL: OWNER_VALUE}}}
    apply(namespace)
    wait("namespace", NAMESPACE, None, "jsonpath={.status.phase}=Active", "60s")

    pvc = manifest("PersistentVolumeClaim", PVC_NAME, {
        "accessModes": ["ReadWriteOnce"],
        "storageClassName": "longhorn",
        "resources": {"requests": {"storage": "1Gi"}},
    })
    pod = manifest("Pod", INITIAL_POD_NAME, {
        "restartPolicy": "Never",
        "containers": [{"name": "writer", "image": image,
                         "command": ["sh", "-c", "sleep 3600"],
                         "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                                       "limits": {"cpu": "100m", "memory": "64Mi"}},
                         "volumeMounts": [{"name": "data", "mountPath": "/data"}]}],
        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": PVC_NAME}}],
    })
    apply(pvc)
    wait("pvc", PVC_NAME, NAMESPACE, "jsonpath={.status.phase}=Bound", "240s")
    apply(pod)
    wait("pod", INITIAL_POD_NAME, NAMESPACE, "condition=Ready", "240s")

    expected_sha = hashlib.sha256(VOLUME_TEXT.encode()).hexdigest()
    payload = base64.b64encode(VOLUME_TEXT.encode()).decode()
    second_payload = base64.b64encode(SECOND_TEXT.encode()).decode()
    exec_in_pod(INITIAL_POD_NAME, "sh", "-ec", f"printf %s {payload} | base64 -d > /data/known.txt; sync")
    actual = exec_in_pod(INITIAL_POD_NAME, "sha256sum", "/data/known.txt").split()[0]
    if actual != expected_sha:
        raise SmokeError(f"initial volume read-back SHA-256 mismatch: {actual}")

    exec_in_pod(INITIAL_POD_NAME, "sh", "-ec", f"printf %s {second_payload} | base64 -d > /data/remount.txt; sync")
    kubectl("delete", "pod", INITIAL_POD_NAME, "-n", NAMESPACE, "--wait=true", "--timeout=120s",
            timeout=135)
    wait_pod_removed(INITIAL_POD_NAME)
    remount_pod = manifest("Pod", REMOUNT_POD_NAME, pod["spec"])
    apply(remount_pod)
    wait("pod", REMOUNT_POD_NAME, NAMESPACE, "condition=Ready", "240s")
    remounted = exec_in_pod(REMOUNT_POD_NAME, "cat", "/data/known.txt")
    second = exec_in_pod(REMOUNT_POD_NAME, "cat", "/data/remount.txt")
    if remounted != VOLUME_TEXT or second != SECOND_TEXT:
        raise SmokeError("PVC data did not persist across pod remount")
    volume_evidence = verify_longhorn_volume()
    print(json.dumps({"result": "passed", "namespace": NAMESPACE, "pvc": PVC_NAME,
                      "knownPayloadSha256": expected_sha,
                      "remountPayload": second.strip(), **volume_evidence},
                     ensure_ascii=False, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup", action="store_true", help="clean only the owned E0 smoke namespace")
    parser.add_argument("--image", default=os.environ.get("ATLAS_E0_SMOKE_IMAGE", "busybox:1.36.1"),
                        help="shell-capable image accessible to cluster nodes")
    args = parser.parse_args()
    if not args.image or any(character.isspace() for character in args.image):
        parser.error("--image must be a non-empty image reference without whitespace")
    try:
        if args.cleanup:
            cleanup()
            return 0
        run(args.image)
        cleanup()
        return 0
    except (SmokeError, OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as error:
        print(f"[FAIL] {error}", file=sys.stderr)
        try:
            cleanup()
        except (SmokeError, OSError, subprocess.SubprocessError) as cleanup_error:
            print(f"[CLEANUP-FAIL] {cleanup_error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
