# SPDX-License-Identifier: MIT
"""Restore a Longhorn backup to an owned, new Volume/PV/PVC without deleting data."""
from dataclasses import dataclass
import hashlib
import re
import time
from typing import Protocol, TypedDict

from ..kube_labels import sha256_label
from ..models import OperationError
from .identity import public_id
from .longhorn_backup import NAMESPACE
from .longhorn_backup_url import backup_id
from .schema import identifier
from .longhorn_restore_request import LonghornPVCRestoreRequest, read_restore_request
from .recovery_point import read_manifest


_VOLUME_PREFIX = "atlas-restore-"
_VOLUME_NAME_LIMIT = 40


class LonghornRestoreApi(Protocol):
    def cluster_identity(self) -> str: ...
    def get(self, kind: str, name=None, namespace=None, optional=False): ...
    def create_required(self, value: dict): ...


class LonghornRestoreClusterResolver(Protocol):
    def resolve(self, restore_target_id: str) -> dict: ...


class LonghornBackupTargetResolver(Protocol):
    def resolve(self, backup_target_id: str, cluster_identity: str) -> dict: ...


@dataclass(frozen=True)
class LonghornPVCRestorePlan:
    cluster_identity: str
    backup_url: str
    volume_size: str
    backup_target_name: str
    volume_name: str
    pv_name: str
    pvc_name: str
    namespace: str
    storage_class: str
    replica_count: int
    request_digest: str


class LonghornPVCRestoreResult(TypedDict):
    schemaVersion: str
    sourceClusterIdentity: str
    targetClusterIdentity: str
    recoveryPointId: str
    restoreRequestId: str
    catalogTargetId: str
    restoreTargetId: str
    targetNamespace: str
    targetPvcName: str
    volumeName: str
    pvName: str
    volumeSizeBytes: str
    volumeState: str
    claimPhase: str


def read_restore_result(value):
    required = set(LonghornPVCRestoreResult.__required_keys__)
    if not isinstance(value, dict) or value.keys() != required:
        raise OperationError("ops.protection.invalid")
    if value["schemaVersion"] != "longhorn-pvc-restore-result/v1beta1":
        raise OperationError("ops.protection.invalid")
    identifier(value["sourceClusterIdentity"], uid=True)
    identifier(value["targetClusterIdentity"], uid=True)
    if value["sourceClusterIdentity"] == value["targetClusterIdentity"]:
        raise OperationError("ops.protection.longhorn_restore_target")
    for field in ("recoveryPointId", "restoreRequestId", "catalogTargetId", "restoreTargetId",
                  "targetNamespace", "targetPvcName", "volumeName", "pvName"):
        public_id(value[field])
    if (not _dns_name(value["targetPvcName"])
            or not isinstance(value["targetNamespace"], str)
            or len(value["targetNamespace"]) > 63
            or "." in value["targetNamespace"] or not _dns_name(value["targetNamespace"])):
        raise OperationError("ops.protection.invalid")
    _positive_size(value["volumeSizeBytes"])
    if value["volumeState"] != "detached" or value["claimPhase"] != "Bound":
        raise OperationError("ops.protection.longhorn_restore_integrity")
    return dict(value)


def _dns_name(value):
    if not isinstance(value, str) or len(value) > 253:
        return False
    labels = value.split(".")
    return all(1 <= len(label) <= 63 and re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in labels)


def _positive_size(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value)):
        raise OperationError("ops.protection.longhorn_restore_integrity")
    number = int(value)
    if number > 2**63 - 1:
        raise OperationError("ops.protection.longhorn_restore_integrity")
    return value


def _identity(manifest, request):
    raw = "\0".join((manifest["clusterIdentity"], manifest["recoveryPointId"],
                     request.restore_request_id, request.restore_target_id,
                     request.target_namespace, request.target_pvc_name))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _restored_and_detached(status):
    if status.get("restoreRequired") is not False or status.get("state") != "detached":
        return False
    if status.get("robustness") == "healthy":
        return True
    if status.get("robustness") != "unknown" or status.get("restoreInitiated") is not True:
        return False
    conditions = status.get("conditions")
    if not isinstance(conditions, list):
        return False
    # Longhorn drops live replica health when it detaches the restored volume.
    # Require its explicit restore-complete and scheduling conditions here.
    by_type = {item.get("type"): item.get("status")
               for item in conditions if isinstance(item, dict)}
    return by_type.get("Scheduled") == "True" and by_type.get("Restore") == "False"


class LonghornPVCRestoreEngine:
    """Use only a target cluster's synced Backup CR and immutable target binding."""

    def __init__(self, api: LonghornRestoreApi,
                 restore_targets: LonghornRestoreClusterResolver,
                 backup_targets: LonghornBackupTargetResolver,
                 *, timeout_seconds=1800, poll_interval_seconds=2,
                 sleep=time.sleep, monotonic=time.monotonic):
        if (type(timeout_seconds) not in (int, float) or timeout_seconds <= 0
                or type(poll_interval_seconds) not in (int, float) or poll_interval_seconds <= 0):
            raise ValueError("timeouts must be positive")
        self.api = api
        self.restore_targets = restore_targets
        self.backup_targets = backup_targets
        self.timeout_seconds = timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.sleep = sleep
        self.monotonic = monotonic

    def preflight(self, raw_manifest, raw_request):
        manifest, request = self._validated(raw_manifest, raw_request)
        try:
            cluster_identity = self.api.cluster_identity()
            if cluster_identity == manifest["clusterIdentity"]:
                raise OperationError("ops.protection.longhorn_restore_target")
            restore_binding = self.restore_targets.resolve(request.restore_target_id)
        except Exception:
            raise OperationError("ops.protection.longhorn_restore_target") from None
        if (not isinstance(restore_binding, dict)
                or restore_binding.keys() != {"restoreTargetId", "clusterIdentity"}
                or restore_binding["restoreTargetId"] != request.restore_target_id
                or restore_binding["clusterIdentity"] != cluster_identity):
            raise OperationError("ops.protection.longhorn_restore_target")
        try:
            binding = self.backup_targets.resolve(manifest["targetId"], cluster_identity)
            namespace = self.api.get("namespace", request.target_namespace)
        except Exception:
            raise OperationError("ops.protection.longhorn_restore_target") from None
        if (namespace.get("metadata", {}).get("name") != request.target_namespace
                or namespace.get("status", {}).get("phase") != "Active"):
            raise OperationError("ops.protection.longhorn_restore_target")
        if (not isinstance(binding, dict)
                or binding.keys() != {"backupTargetName", "backupTargetUrlSha256"}):
            raise OperationError("ops.protection.longhorn_restore_target")
        target_name = binding["backupTargetName"]
        target_digest = binding["backupTargetUrlSha256"]
        if (not _dns_name(target_name) or not isinstance(target_digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", target_digest)):
            raise OperationError("ops.protection.longhorn_restore_target")

        target = self.api.get("backuptargets.longhorn.io", target_name, NAMESPACE)
        url = target.get("spec", {}).get("backupTargetURL")
        if (target.get("metadata", {}).get("name") != target_name
                or target.get("status", {}).get("available") is not True
                or not isinstance(url, str)
                or hashlib.sha256(url.encode("utf-8")).hexdigest() != target_digest):
            raise OperationError("ops.protection.longhorn_restore_target")

        backup_url, volume_size = self._find_backup(manifest, target_name)
        storage_class = self.api.get("storageclass", request.storage_class_name)
        if (storage_class.get("metadata", {}).get("name") != request.storage_class_name
                or storage_class.get("provisioner") != "driver.longhorn.io"
                or storage_class.get("parameters", {}).get("dataEngine", "v1") != "v1"):
            raise OperationError("ops.protection.longhorn_restore_target")

        digest = _identity(manifest, request)
        # Longhorn admission rewrites longer names. Keep 130 digest bits
        # within its limit so the resource name remains stable across retries.
        stem = _VOLUME_PREFIX + sha256_label(digest)[:_VOLUME_NAME_LIMIT - len(_VOLUME_PREFIX)]
        names = (stem, stem + "-pv")
        listed = self.api.get("volumes.longhorn.io", namespace=NAMESPACE)
        volumes = listed.get("items") if isinstance(listed, dict) else None
        if not isinstance(volumes, list):
            raise OperationError("ops.protection.longhorn_restore_integrity")
        volume = None
        for candidate in volumes:
            metadata = candidate.get("metadata") if isinstance(candidate, dict) else None
            if not isinstance(metadata, dict):
                raise OperationError("ops.protection.longhorn_restore_integrity")
            if metadata.get("name") == stem:
                volume = candidate
            elif self._owned(candidate, digest):
                # An earlier admission rewrite can leave a managed volume
                # under a different name. Preserve it and refuse a duplicate.
                raise OperationError("ops.protection.longhorn_restore_conflict")
        pv = self.api.get("persistentvolume", names[1], optional=True)
        pvc = self.api.get("persistentvolumeclaim", request.target_pvc_name,
                           request.target_namespace, optional=True)
        if volume is not None and not self._owned(volume, digest):
            raise OperationError("ops.protection.longhorn_restore_conflict")
        if pv is not None and not self._owned(pv, digest):
            raise OperationError("ops.protection.longhorn_restore_conflict")
        if pvc is not None and not self._owned(pvc, digest):
            raise OperationError("ops.protection.longhorn_restore_conflict")
        if pvc is not None and pvc.get("spec", {}).get("volumeName") != names[1]:
            raise OperationError("ops.protection.longhorn_restore_conflict")
        if pv is not None and pv.get("spec", {}).get("csi", {}).get("volumeHandle") != names[0]:
            raise OperationError("ops.protection.longhorn_restore_conflict")
        return LonghornPVCRestorePlan(
            cluster_identity=cluster_identity, backup_url=backup_url, volume_size=volume_size,
            backup_target_name=target_name, volume_name=names[0], pv_name=names[1],
            pvc_name=request.target_pvc_name, namespace=request.target_namespace,
            storage_class=request.storage_class_name, replica_count=request.replica_count,
            request_digest=digest,
        )

    def restore(self, raw_manifest, raw_request, run_id):
        manifest, request = self._validated(raw_manifest, raw_request)
        public_id(run_id)
        plan = self.preflight(manifest, raw_request)
        volume = self._get_or_create({
            "apiVersion": "longhorn.io/v1beta2", "kind": "Volume",
            "metadata": {"name": plan.volume_name, "namespace": NAMESPACE,
                         "labels": self._labels(plan)},
            "spec": {"size": plan.volume_size, "fromBackup": plan.backup_url,
                     "numberOfReplicas": plan.replica_count, "frontend": "blockdev",
                     "dataEngine": "v1"},
        }, "volumes.longhorn.io", NAMESPACE, plan)
        volume = self._wait_for_volume(plan, volume)
        pv = self._get_or_create({
            "apiVersion": "v1", "kind": "PersistentVolume",
            "metadata": {"name": plan.pv_name, "labels": self._labels(plan)},
            "spec": {"capacity": {"storage": plan.volume_size}, "volumeMode": "Filesystem",
                     "accessModes": ["ReadWriteOnce"], "persistentVolumeReclaimPolicy": "Retain",
                     "storageClassName": plan.storage_class,
                     "claimRef": {"namespace": plan.namespace, "name": plan.pvc_name},
                     "csi": {"driver": "driver.longhorn.io", "fsType": "ext4",
                             "volumeHandle": plan.volume_name}},
        }, "persistentvolume", None, plan)
        pvc = self._get_or_create({
            "apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": plan.pvc_name, "namespace": plan.namespace,
                         "labels": self._labels(plan)},
            "spec": {"accessModes": ["ReadWriteOnce"], "volumeMode": "Filesystem",
                     "resources": {"requests": {"storage": plan.volume_size}},
                     "storageClassName": plan.storage_class, "volumeName": plan.pv_name},
        }, "persistentvolumeclaim", plan.namespace, plan)
        pvc = self._wait_for_claim(plan, pvc)
        pv = self.api.get("persistentvolume", plan.pv_name)
        if (pv.get("spec", {}).get("csi", {}).get("volumeHandle") != plan.volume_name
                or pv.get("spec", {}).get("claimRef", {}).get("namespace") != plan.namespace
                or pv.get("spec", {}).get("claimRef", {}).get("name") != plan.pvc_name
                or pvc.get("spec", {}).get("volumeName") != plan.pv_name):
            raise OperationError("ops.protection.longhorn_restore_integrity")
        return read_restore_result({"schemaVersion": "longhorn-pvc-restore-result/v1beta1",
                "sourceClusterIdentity": manifest["clusterIdentity"],
                "targetClusterIdentity": plan.cluster_identity,
                "recoveryPointId": manifest["recoveryPointId"],
                "restoreRequestId": request.restore_request_id,
                "catalogTargetId": request.catalog_target_id,
                "restoreTargetId": request.restore_target_id,
                "targetNamespace": plan.namespace, "targetPvcName": plan.pvc_name,
                "volumeName": plan.volume_name, "pvName": plan.pv_name,
                "volumeSizeBytes": plan.volume_size, "volumeState": "detached",
                "claimPhase": "Bound"})

    @staticmethod
    def _validated(raw_manifest, raw_request):
        manifest = read_manifest(raw_manifest)
        if (manifest["objectKind"] != "persistentvolumeclaim"
                or manifest["artifact"].keys() != {"volumeName", "backupId"}):
            raise OperationError("ops.protection.invalid")
        request = read_restore_request(raw_request)
        if (request.cluster_identity != manifest["clusterIdentity"]
                or request.recovery_point_id != manifest["recoveryPointId"]
                or request.catalog_target_id != manifest["targetId"]):
            raise OperationError("ops.protection.recovery_point_missing")
        return manifest, request

    @staticmethod
    def _owned(resource, digest):
        labels = resource.get("metadata", {}).get("labels", {})
        return (isinstance(labels, dict)
                and labels.get("atlas-kubekit.io/restore-owner") == "atlas-kubekit"
                and labels.get("atlas-kubekit.io/restore-request") == sha256_label(digest))

    @staticmethod
    def _labels(plan):
        return {"atlas-kubekit.io/restore-owner": "atlas-kubekit",
                "atlas-kubekit.io/restore-request": sha256_label(plan.request_digest)}

    def _find_backup(self, manifest, target_name):
        listed = self.api.get("backups.longhorn.io", namespace=NAMESPACE)
        items = listed.get("items", []) if isinstance(listed, dict) else None
        if not isinstance(items, list):
            raise OperationError("ops.protection.longhorn_restore_integrity")
        matches = []
        for backup in items:
            status = backup.get("status", {})
            if (status.get("state") != "Completed"
                    or status.get("backupTargetName") != target_name
                    or status.get("volumeName") != manifest["artifact"]["volumeName"]):
                continue
            try:
                candidate_id = backup_id(status.get("url"), manifest["artifact"]["volumeName"])
                size = _positive_size(status.get("volumeSize"))
            except OperationError:
                continue
            if candidate_id == manifest["artifact"]["backupId"]:
                matches.append((status["url"], size))
        if len(matches) != 1:
            raise OperationError("ops.protection.longhorn_restore_integrity")
        return matches[0]

    def _get_or_create(self, desired, kind, namespace, plan):
        existing = self.api.get(kind, desired["metadata"]["name"], namespace, optional=True)
        if existing is not None:
            return self._validate_existing(existing, desired, plan)
        try:
            created = self.api.create_required(desired)
        except Exception:
            created = self.api.get(kind, desired["metadata"]["name"], namespace, optional=True)
            if created is None:
                raise OperationError("ops.protection.longhorn_restore_api") from None
        if created is None:
            created = self.api.get(kind, desired["metadata"]["name"], namespace)
        return self._validate_existing(created, desired, plan)

    def _validate_existing(self, existing, desired, plan):
        if not self._owned(existing, plan.request_digest):
            raise OperationError("ops.protection.longhorn_restore_conflict")
        metadata = existing.get("metadata", {})
        if metadata.get("name") != desired["metadata"]["name"]:
            raise OperationError("ops.protection.longhorn_restore_integrity")
        if desired["kind"] == "Volume":
            spec = existing.get("spec", {})
            if any(spec.get(key) != desired["spec"].get(key)
                   for key in ("size", "fromBackup", "numberOfReplicas", "frontend", "dataEngine")):
                raise OperationError("ops.protection.longhorn_restore_conflict")
        elif desired["kind"] == "PersistentVolume":
            spec = existing.get("spec", {})
            if (spec.get("csi", {}).get("driver") != "driver.longhorn.io"
                    or spec.get("csi", {}).get("volumeHandle") != plan.volume_name
                    or spec.get("csi", {}).get("fsType") != "ext4"
                    or spec.get("capacity", {}).get("storage") != plan.volume_size
                    or spec.get("storageClassName") != plan.storage_class
                    or spec.get("volumeMode") != "Filesystem"
                    or spec.get("accessModes") != ["ReadWriteOnce"]
                    or spec.get("persistentVolumeReclaimPolicy") != "Retain"
                    or spec.get("claimRef", {}).get("namespace") != plan.namespace
                    or spec.get("claimRef", {}).get("name") != plan.pvc_name):
                raise OperationError("ops.protection.longhorn_restore_conflict")
        elif desired["kind"] == "PersistentVolumeClaim":
            spec = existing.get("spec", {})
            if (spec.get("volumeName") != plan.pv_name
                    or spec.get("storageClassName") != plan.storage_class
                    or spec.get("resources", {}).get("requests", {}).get("storage") != plan.volume_size
                    or spec.get("accessModes") != ["ReadWriteOnce"]
                    or spec.get("volumeMode") != "Filesystem"
                    or metadata.get("namespace") != plan.namespace):
                raise OperationError("ops.protection.longhorn_restore_conflict")
        return existing

    def _wait_for_volume(self, plan, initial):
        deadline = self.monotonic() + self.timeout_seconds
        value = initial
        while True:
            status = value.get("status", {})
            if _restored_and_detached(status):
                return value
            if status.get("robustness") == "faulted" or status.get("state") == "error":
                raise OperationError("ops.protection.longhorn_restore_failed")
            if self.monotonic() >= deadline:
                raise OperationError("ops.protection.longhorn_restore_timeout")
            self.sleep(self.poll_interval_seconds)
            value = self.api.get("volumes.longhorn.io", plan.volume_name, NAMESPACE)
            if not self._owned(value, plan.request_digest):
                raise OperationError("ops.protection.longhorn_restore_conflict")

    def _wait_for_claim(self, plan, initial):
        deadline = self.monotonic() + self.timeout_seconds
        value = initial
        while True:
            status = value.get("status", {})
            if status.get("phase") == "Bound":
                if value.get("spec", {}).get("volumeName") != plan.pv_name:
                    raise OperationError("ops.protection.longhorn_restore_conflict")
                return value
            if self.monotonic() >= deadline:
                raise OperationError("ops.protection.longhorn_restore_timeout")
            self.sleep(self.poll_interval_seconds)
            value = self.api.get("persistentvolumeclaim", plan.pvc_name, plan.namespace)
            if not self._owned(value, plan.request_digest):
                raise OperationError("ops.protection.longhorn_restore_conflict")
