#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Exercise Longhorn backup and optional cross-cluster restore through 06 in E0."""

import argparse
from contextlib import contextmanager, ExitStack
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.operations.protection.longhorn_backup import LABEL_KEY
from scripts.operations.protection.longhorn_restore import _identity
from scripts.operations.protection.longhorn_restore_request import read_restore_request
from scripts.operations.protection.longhorn_restore_workflow import confirmation_text
from scripts.operations.protection.object_store import ObjectStoreError
from scripts.operations.protection.reference_store import ProtectedReferenceStore
from scripts.operations.protection.restore_history import SQLiteRestoreOutcomeStore
from scripts.operations.protection.run_history import RunHistory
from scripts.operations.protection.s3_recovery_points import discover_recovery_points
from scripts.operations.protection.s3_store import S3Store
from scripts.operations.kube_labels import sha256_label
from tests.e2e.longhorn_storage_smoke import kubectl, wait
from tests.e2e.manager_recovery_catalog_fixture import load_config


LONGHORN = "longhorn-system"
OWNER_LABEL = "atlas-kubekit.io/e0-backup"
SOURCE_CLUSTER = "ee12aa48-1019-46e0-9572-b1a9c4af927e"
RESTORE_CLUSTER = "4383aa20-6198-4c38-ac8c-4c4534a4cf75"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def get(kind, name, namespace=None):
    args = ("-n", namespace) if namespace else ()
    return json.loads(kubectl(*args, "get", kind, name, "-o", "json").stdout)


def create(stack, scope, api, kind, resource, name, namespace=None, **fields):
    metadata = {"name": name, "labels": {OWNER_LABEL: scope}}
    if namespace:
        metadata["namespace"] = namespace
    result = kubectl("create", "-f", "-", input_text=json.dumps({
        "apiVersion": api, "kind": kind, "metadata": metadata, **fields,
    }), check=False)
    # kubectl can echo rejected Secret contents. Report only the resource type.
    require(result.returncode == 0, f"could not create disposable {kind}")
    stack.callback(delete, resource, name, namespace)


def delete(kind, name, namespace=None):
    args = ("-n", namespace) if namespace else ()
    kubectl(*args, "delete", kind, name, "--ignore-not-found=true", "--timeout=135s", timeout=150)


def labeled_resources(kind):
    return json.loads(kubectl("-n", LONGHORN, "get", kind, "-l", LABEL_KEY, "-o", "json").stdout)["items"]


def volume_snapshots(volume):
    return {item["metadata"]["name"] for item in labeled_resources("snapshots.longhorn.io")
            if item.get("spec", {}).get("volume") == volume}


def clean_native_backups(volume):
    snapshots = volume_snapshots(volume)
    for backup in labeled_resources("backups.longhorn.io"):
        if (backup.get("status", {}).get("volumeName") == volume or
                backup.get("spec", {}).get("snapshotName") in snapshots):
            delete("backups.longhorn.io", backup["metadata"]["name"], LONGHORN)


def clean_native_snapshots(volume):
    # Called after deleting the PVC. The controller can then finalize even a
    # snapshot still in the volume head's chain without purging live data.
    for snapshot in volume_snapshots(volume):
        delete("snapshots.longhorn.io", snapshot, LONGHORN)


def destroy_bucket(store):
    while True:
        rows, _ = store.list("")
        if not rows:
            break
        for item in rows:
            store.delete(item.key)
    store.delete_bucket()
    try:
        store.list("")
    except ObjectStoreError as error:
        require(error.status == 404, "could not verify disposable bucket cleanup")
    else:
        raise RuntimeError("disposable bucket still exists")


def cli(root, *args, env=None, timeout=30, check=True):
    result = subprocess.run(["bash", str(ROOT / "06-maintain-cluster.sh"), "--lang", "en",
                             "--output-dir", str(root / "reports"), "--profile-dir", str(root / "profile"),
                             "--kubeconfig", os.environ["KUBECONFIG"],
                             *args], capture_output=True, text=True, timeout=timeout, env=env, check=False)
    if check:
        require(result.returncode == 0, f"06 {args[0]} failed (exit {result.returncode})")
    return result


@contextmanager
def kubeconfig(path):
    previous = os.environ.get("KUBECONFIG")
    os.environ["KUBECONFIG"] = str(path)
    try:
        yield
    finally:
        if previous is None:
            del os.environ["KUBECONFIG"]
        else:
            os.environ["KUBECONFIG"] = previous


def cleanup_restore(request, point):
    digest = _identity(point, read_restore_request(request))
    selector = ("atlas-kubekit.io/restore-owner=atlas-kubekit,"
                "atlas-kubekit.io/restore-request=" + sha256_label(digest))
    for kind, namespace in (("pvc", request["targetNamespace"]), ("pv", None),
                            ("volumes.longhorn.io", LONGHORN)):
        args = ("-n", namespace) if namespace else ()
        listing = kubectl(*args, "get", kind, "-l", selector, "-o", "json")
        for item in json.loads(listing.stdout)["items"]:
            delete(kind, item["metadata"]["name"], namespace)


def restore(root, cfg, scope, name, target_url, point, checksum, target_config):
    with kubeconfig(target_config), ExitStack() as stack:
        target_cluster = get("namespace", "kube-system")["metadata"]["uid"]
        require(target_cluster == RESTORE_CLUSTER, "unexpected E0 restore cluster")
        pods = json.loads(kubectl("-n", LONGHORN, "get", "pods", "-l", "app=longhorn-manager",
                                  "-o", "json").stdout)["items"]
        images = {status["imageID"].split("://")[-1]
                  for pod in pods for status in pod.get("status", {}).get("containerStatuses", [])
                  if status["name"] == "longhorn-manager" and status["ready"]}
        require(len(images) == 1, "restore nodes do not report one ready manager image")
        image = images.pop()
        require(re.fullmatch(r"[^@ ]+@sha256:[a-f0-9]{64}", image),
                "restore probe image is not a pullable digest reference")
        create(stack, scope, "v1", "Secret", "secret", name, LONGHORN, type="Opaque", stringData={
            "AWS_ACCESS_KEY_ID": cfg.access_key, "AWS_SECRET_ACCESS_KEY": cfg.secret_key,
            "AWS_ENDPOINTS": cfg.endpoint,
        })
        create(stack, scope, "longhorn.io/v1beta2", "BackupTarget", "backuptargets.longhorn.io",
               name, LONGHORN, spec={"backupTargetURL": target_url, "credentialSecret": name,
                                      "pollInterval": "15s"})
        wait("backuptargets.longhorn.io", name, LONGHORN, "jsonpath={.status.available}=true", "120s")
        wait("backups.longhorn.io", point["artifact"]["backupId"], LONGHORN, "create", "180s")
        wait("backups.longhorn.io", point["artifact"]["backupId"], LONGHORN,
             "jsonpath={.status.state}=Completed", "180s")
        create(stack, scope, "v1", "Namespace", "namespace", name)
        cli(root, "--protection-profile-save", "--profile-kind", "longhorn-target",
            "--profile-target-id", name, "--profile-longhorn-backup-target-name", name)
        cli(root, "--protection-profile-save", "--profile-kind", "longhorn-restore-target",
            "--profile-target-id", name)
        point_id = point["recoveryPointId"]
        rules = root / "restore-verification.json"
        rules.write_text(json.dumps({
            "schemaVersion": "longhorn-restore-verification/v1", "restoreTargetId": name,
            "recoveryPointId": point_id, "probeImage": image, "knownFile": "known.txt",
            "expectedSha256": checksum,
        }), encoding="utf-8")
        cli(root, "--protection-profile-save", "--profile-kind", "longhorn-restore-verification",
            "--profile-target-id", name, "--profile-recovery-point-id", point_id,
            "--profile-verification-file", str(rules))
        request = {
            "schemaVersion": "longhorn-pvc-restore-request/v1beta1",
            "clusterIdentity": point["clusterIdentity"], "recoveryPointId": point_id,
            "restoreRequestId": "restore-" + scope, "catalogTargetId": name, "restoreTargetId": name,
            "targetNamespace": name, "targetPvcName": "recovered", "storageClassName": "longhorn",
            "replicaCount": 2, "isolated": True,
        }
        request_file = root / "restore-request.json"
        request_file.write_text(json.dumps(request), encoding="utf-8")
        history_dir = root / "history"
        command = ("--protection-longhorn-restore", "--longhorn-restore-request-file", str(request_file),
                   "--longhorn-restore-s3-target-id", name)
        confirmation = confirmation_text(request)
        wrong = cli(root, *command, "--protection-history-dir", str(history_dir),
                    "--longhorn-restore-confirmation", "DECLINE", check=False)
        require(wrong.returncode != 0 and confirmation in wrong.stdout,
                "06 did not preview and reject the mismatched confirmation")
        require(not kubectl("-n", name, "get", "pvc", "-o", "name").stdout.strip(),
                "06 created a PVC before confirmation")
        with ExitStack() as conflict_fixture:
            create(conflict_fixture, scope, "v1", "PersistentVolumeClaim", "pvc", "recovered", name,
                   spec={"storageClassName": "", "accessModes": ["ReadWriteOnce"],
                         "resources": {"requests": {"storage": "1Gi"}}})
            before = get("pvc", "recovered", name)
            conflict_dir = root / "conflict-history"
            conflict = cli(root, *command, "--protection-history-dir", str(conflict_dir),
                           "--longhorn-restore-confirmation", confirmation, check=False)
            rejected = SQLiteRestoreOutcomeStore(conflict_dir).list_all()
            after = get("pvc", "recovered", name)
            require(conflict.returncode != 0 and len(rejected) == 1
                    and rejected[0]["errorCode"] == "target-conflict"
                    and after["metadata"]["uid"] == before["metadata"]["uid"]
                    and after["spec"] == before["spec"],
                    "06 failed to preserve the pre-existing target claim")
        stack.callback(cleanup_restore, request, point)
        print("Target has discovered the completed native backup. Starting formal 06 restore.", flush=True)
        result = cli(root, *command, "--protection-history-dir", str(history_dir),
                     "--longhorn-restore-confirmation", confirmation,
                     timeout=2400, check=False)
        records = SQLiteRestoreOutcomeStore(history_dir).list_for_object(
            point["clusterIdentity"], "persistentvolumeclaim", point["objectId"])
        require(len(records) == 1, "06 did not record exactly one restore outcome")
        outcome = records[0]
        require(result.returncode == 0 and outcome["status"] == "succeeded",
                "06 restore failed: " + str((outcome["errorCode"], outcome["checks"])))
        checks = {item["checkId"]: item["status"] for item in outcome["checks"]}
        require(checks == {"file-content-match": "passed", "file-write": "passed"},
                "06 did not verify restored content and durable write")
        require(get("pvc", "recovered", name)["status"]["phase"] == "Bound",
                "target claim is not Bound after restore")
        return {"targetClusterIdentity": target_cluster, "restoreRequestId": request["restoreRequestId"],
                "restoreRunId": outcome["restoreRunId"], "checks": outcome["checks"],
                "mismatchedConfirmationRejected": True, "existingClaimPreserved": True}


def backup(root, cfg, scope, target_config=None):
    store = S3Store(cfg)
    native_store = S3Store(replace(cfg, bucket=cfg.bucket + "-native"))
    cluster = get("namespace", "kube-system")["metadata"]["uid"]
    require(cluster == SOURCE_CLUSTER, "unexpected E0 source cluster")
    name = "atlas-lh-e0-" + scope
    request = "req-" + scope
    credential = "secret://s3/lh-e0@v1"
    target_url = f"s3://{native_store.config.bucket}@{cfg.region}/"
    manager = get("daemonset", "longhorn-manager", LONGHORN)
    image = next(item["image"] for item in manager["spec"]["template"]["spec"]["containers"]
                 if item["name"] == "longhorn-manager")
    with ExitStack() as stack:
        for isolated_store in (store, native_store):
            try:
                isolated_store.list("")
            except ObjectStoreError as error:
                require(error.status == 404, "could not prove the disposable bucket absent")
            else:
                raise RuntimeError("disposable bucket already exists")
            isolated_store.create_bucket()
            stack.callback(destroy_bucket, isolated_store)
        create(stack, scope, "v1", "Secret", "secret", name, LONGHORN, type="Opaque", stringData={
            "AWS_ACCESS_KEY_ID": cfg.access_key, "AWS_SECRET_ACCESS_KEY": cfg.secret_key,
            "AWS_ENDPOINTS": cfg.endpoint,
        })
        create(stack, scope, "longhorn.io/v1beta2", "BackupTarget", "backuptargets.longhorn.io",
               name, LONGHORN, spec={"backupTargetURL": target_url, "credentialSecret": name,
                                      "pollInterval": "15s"})
        wait("backuptargets.longhorn.io", name, LONGHORN, "jsonpath={.status.available}=true", "120s")
        print("Disposable Longhorn backup target is available", flush=True)
        storage_class = get("storageclass", "longhorn")
        require(storage_class["provisioner"] == "driver.longhorn.io", "unexpected source StorageClass")
        create(stack, scope, "storage.k8s.io/v1", "StorageClass", "storageclass", name,
               provisioner="driver.longhorn.io", reclaimPolicy="Delete", volumeBindingMode="Immediate",
               parameters={**storage_class["parameters"], "backupTargetName": name})
        create(stack, scope, "v1", "Namespace", "namespace", name)
        # Removing the namespace also removes the test Pod, PVC and dynamically provisioned PV.
        with ExitStack() as namespace_resources:
            create(namespace_resources, scope, "v1", "PersistentVolumeClaim", "pvc", "source", name,
                   spec={"storageClassName": name, "accessModes": ["ReadWriteOnce"],
                         "resources": {"requests": {"storage": "1Gi"}}})
            wait("pvc", "source", name, "jsonpath={.status.phase}=Bound", "180s")
            pvc = get("pvc", "source", name)
            uid = pvc["metadata"]["uid"]
            volume = get("pv", pvc["spec"]["volumeName"])["spec"]["csi"]["volumeHandle"]
            stack.callback(clean_native_snapshots, volume)
            require(get("volumes.longhorn.io", volume, LONGHORN)["spec"]["backupTargetName"] == name,
                    "the test volume did not select the isolated backup target")
            writer_spec = {"restartPolicy": "Never",
                           "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "source"}}],
                           "containers": [{"name": "writer", "image": image,
                                           "command": ["sh", "-c", "sleep 2400"],
                                           "volumeMounts": [{"name": "data", "mountPath": "/data"}]}]}
            if target_config:
                # The restored application filesystem permits its test UID/GID
                # to write. The restore verifier keeps the backed-up permissions.
                writer_spec["securityContext"] = {"runAsNonRoot": True, "runAsUser": 10001,
                                                  "runAsGroup": 10001, "fsGroup": 10001}
            create(namespace_resources, scope, "v1", "Pod", "pod", "writer", name, spec=writer_spec)
            wait("pod", "writer", name, "condition=Ready", "180s")
            namespace_resources.callback(clean_native_backups, volume)
            payload = "atlas-longhorn-native-" + scope + "\n"
            kubectl("-n", name, "exec", "-i", "writer", "--", "sh", "-ec",
                    "cat > /data/known.txt; sync", input_text=payload)
            checksum = hashlib.sha256(payload.encode()).hexdigest()
            require(kubectl("-n", name, "exec", "writer", "--", "sha256sum", "/data/known.txt")
                    .stdout.split()[0] == checksum, "source marker read-back failed")

            refs = ProtectedReferenceStore(root / "profile")
            refs.save_s3_credential(credential, access_key=cfg.access_key, secret_key=cfg.secret_key)
            refs.save_target(name, endpoint=cfg.endpoint, bucket=cfg.bucket, region=cfg.region,
                             credential_ref=credential, allow_private_http=True)
            cli(root, "--protection-profile-save", "--profile-kind", "longhorn-target",
                "--profile-target-id", name, "--profile-longhorn-backup-target-name", name)
            cli(root, "--protection-policy-save", "--policy-id", name, "--policy-dir", str(root / "policies"),
                "--policy-cluster-identity", cluster, "--policy-object-kind", "persistentvolumeclaim",
                "--policy-object-id", uid, "--policy-object-name", "source", "--policy-namespace", name,
                "--policy-period-seconds", "3600", "--policy-retention-count", "2",
                "--policy-target-id", name, "--policy-credential-ref", credential)
            command = ("--protection-backup-run", "--policy-id", name, "--policy-cluster-identity", cluster,
                       "--request-id", request, "--policy-dir", str(root / "policies"),
                       "--protection-artifact-dir", str(root / "artifacts"),
                       "--protection-history-dir", str(root / "history"))
            print("Fixture PVC written and verified. Starting formal 06 backup.", flush=True)
            history = RunHistory(root / "history")
            result = cli(root, *command, timeout=960, check=False)
            attempts = history.attempts(cluster, request)
            if result.returncode:
                snapshots = [item for item in labeled_resources("snapshots.longhorn.io")
                             if item.get("spec", {}).get("volume") == volume]
                names = {item["metadata"]["name"] for item in snapshots}
                for item in labeled_resources("backups.longhorn.io"):
                    if item.get("spec", {}).get("snapshotName") in names:
                        status = item.get("status", {})
                        print(json.dumps({field: status.get(field) for field in (
                            "state", "backupTargetName", "volumeName", "volumeSize", "snapshotName",
                            "snapshotCreatedAt", "backupCreatedAt", "lastSyncedAt")}), flush=True)
                for item in snapshots:
                    status = item.get("status", {})
                    print(json.dumps({"snapshot": item["metadata"]["name"],
                                      "creationTime": status.get("creationTime"),
                                      "readyToUse": status.get("readyToUse")}), flush=True)
                raise RuntimeError("06 Longhorn backup failed: " + str([
                    (row["status"], row["errorCode"]) for row in attempts]))
            points = discover_recovery_points(store, cluster)
            require(len(attempts) == len(points) == 1 and attempts[0]["status"] == "published",
                    "06 did not publish exactly one native recovery point")
            point = points[0]
            for field in ("requestId", "runId", "recoveryPointId", "objectId", "policyId", "namespace"):
                require(point[field] == attempts[0][field], f"S3 and local history disagree on {field}")
            native = get("backups.longhorn.io", point["artifact"]["backupId"], LONGHORN)["status"]
            require(native["state"] == "Completed" and native["volumeName"] == volume and
                    native["backupTargetName"] == name and point["artifact"]["volumeName"] == volume,
                    "native backup, target, and recovery point disagree")
            objects, _ = native_store.list("backupstore/")
            require(objects and any(item.size for item in objects), "S3 native backupstore is empty")
            cli(root, *command)
            require(history.attempts(cluster, request) == attempts and
                    discover_recovery_points(store, cluster) == points, "same request was published twice")

            env = dict(os.environ, ATLAS_S3_ENDPOINT=cfg.endpoint, ATLAS_S3_BUCKET=cfg.bucket,
                       ATLAS_S3_TARGET_ID=name, ATLAS_S3_REGION=cfg.region,
                       ATLAS_S3_ACCESS_KEY=cfg.access_key, ATLAS_S3_SECRET_KEY=cfg.secret_key,
                       ATLAS_S3_INSECURE_LAB_HTTP="1")
            def list_points(identity):
                return json.loads(cli(root, "--recovery-points-list", "--recovery-cluster-identity",
                                      identity, "--recovery-object-id", uid, env=env).stdout)

            preview = list_points(cluster)
            require(preview["count"] == 1 and preview["recoveryPoints"][0]["recoveryPointId"] ==
                    point["recoveryPointId"] and list_points("unrelated-" + scope)["count"] == 0,
                    "06 recovery-point listing did not preserve cluster identity")
            print("Native backup and 06 catalog assertions passed.", flush=True)
            recovery = (restore(root, cfg, scope, name, target_url, point, checksum, target_config)
                        if target_config else None)
            print("Cleaning fixture resources.", flush=True)
            report = {"result": "passed", "knownFileSha256": checksum, "nativeState": native["state"],
                    "s3BackupstoreObjects": len(objects), "sameRequestReplay": True,
                    "clusterScopedCatalog": True, **{field: point[field] for field in (
                        "clusterIdentity", "requestId", "runId", "recoveryPointId", "objectId", "artifact")}}
            if recovery:
                report["restore"] = recovery
            return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-kubeconfig", type=Path)
    parser.add_argument("--restore-kubeconfig", type=Path)
    args = parser.parse_args()
    if (args.source_kubeconfig is None) != (args.restore_kubeconfig is None):
        parser.error("the isolated restore test requires both kubeconfigs")
    if args.source_kubeconfig is None:
        require(os.geteuid() == 0 and socket.gethostname().split(".")[0] == "cp1",
                "run on the E0 source control plane")
    else:
        for path in (args.source_kubeconfig, args.restore_kubeconfig):
            require(path.is_file() and path.stat().st_mode & 0o077 == 0,
                    "lab kubeconfig must be a private file")
        with kubeconfig(args.restore_kubeconfig):
            require(get("namespace", "kube-system")["metadata"]["uid"] == RESTORE_CLUSTER,
                    "unexpected E0 restore cluster")
    os.umask(0o077)
    store = load_config("-")
    require(store.config.endpoint == "http://10.20.1.21:9000" and
            store.config.bucket == "atlas-e0-temporary", "unexpected E0 lab S3 configuration")
    scope = uuid4().hex
    cfg = replace(store.config, bucket="atlas-lh-e0-" + scope, target_id="atlas-lh-e0-" + scope)
    with kubeconfig(args.source_kubeconfig or "/etc/kubernetes/admin.conf"), \
            tempfile.TemporaryDirectory(prefix="atlas-lh-live-") as temporary:
        report = backup(Path(temporary).resolve(), cfg, scope, args.restore_kubeconfig)
    print(json.dumps(report, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
