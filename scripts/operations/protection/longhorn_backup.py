# SPDX-License-Identifier: MIT
"""Idempotent PVC backup orchestration through Longhorn CRs (v1beta2)."""
from datetime import datetime, timezone
import hashlib
import re
import time
from typing import Protocol

from ..kube_labels import sha256_label
from ..models import OperationError, fingerprint
from .backup_execution import read_request
from .identity import public_id
from .longhorn_backup_url import backup_id as parse_backup_id
from .recovery_point import RecoveryPointManifest, read_manifest


ENGINE_VERSION = "longhorn-cr-v1beta2"
FORMAT_VERSION = "atlas-longhorn-native-v1"
NAMESPACE = "longhorn-system"
LABEL_KEY = "atlas-kubekit.io/request-sha256"


class LonghornApi(Protocol):
    def cluster_identity(self) -> str: ...
    def get(self, kind: str, name: str, namespace: str, optional: bool = False): ...
    def create_required(self, value: dict): ...


class LonghornTargetResolver(Protocol):
    def resolve(self, target_id: str, cluster_identity: str) -> dict:
        """Resolve the cluster-pinned BackupTarget name and URL digest."""


def parameters_sha256(target_id: str, object_id: str) -> str:
    public_id(target_id)
    public_id(object_id)
    return fingerprint({"engine": ENGINE_VERSION, "format": FORMAT_VERSION,
                        "targetId": target_id, "pvcUid": object_id})


def _timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        raise OperationError("ops.protection.longhorn_integrity")
    try:
        normalized = re.sub(r"(\.[0-9]{6})[0-9]+(?=Z|[+-])", r"\1", value)
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, TypeError):
        raise OperationError("ops.protection.longhorn_integrity") from None


def _resource_names(request):
    identity = "\0".join((request["clusterIdentity"], request["requestId"],
                           request["policyId"], request["objectKind"], request["namespace"] or "",
                           request["objectName"], request["objectId"], request["targetId"],
                           request["parametersSha256"]))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return "atlas-snap-" + digest[:40], "atlas-backup-" + digest[:40], sha256_label(digest)


def _metadata(resource, name, digest):
    metadata = resource.get("metadata", {}) if isinstance(resource, dict) else {}
    labels = metadata.get("labels", {}) if isinstance(metadata, dict) else {}
    if (not isinstance(metadata, dict) or not isinstance(labels, dict)
            or metadata.get("name") != name or labels.get(LABEL_KEY) != digest):
        raise OperationError("ops.protection.request_conflict")


def _positive_size(value):
    if isinstance(value, bool):
        raise OperationError("ops.protection.longhorn_integrity")
    try:
        size = int(value)
    except (ValueError, TypeError):
        raise OperationError("ops.protection.longhorn_integrity") from None
    if size <= 0 or str(size) != str(value):
        raise OperationError("ops.protection.longhorn_integrity")
    return size


def _source_identity(api, request):
    namespace, pvc_name = request["namespace"], request["objectName"]
    pvc = api.get("persistentvolumeclaim", pvc_name, namespace)
    pvc_meta = pvc.get("metadata", {})
    pvc_spec = pvc.get("spec", {})
    pvc_status = pvc.get("status", {})
    if (pvc_meta.get("uid") != request["objectId"]
            or pvc_status.get("phase") != "Bound"
            or not isinstance(pvc_spec.get("volumeName"), str)):
        raise OperationError("ops.protection.longhorn_source")

    pv = api.get("persistentvolume", pvc_spec["volumeName"], None)
    pv_spec = pv.get("spec", {})
    claim = pv_spec.get("claimRef", {})
    csi = pv_spec.get("csi", {})
    volume_handle = csi.get("volumeHandle")
    if (claim.get("uid") != request["objectId"] or claim.get("namespace") != namespace
            or claim.get("name") != pvc_name or csi.get("driver") != "driver.longhorn.io"
            or not isinstance(volume_handle, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", volume_handle)):
        raise OperationError("ops.protection.longhorn_source")

    volume = api.get("volumes.longhorn.io", volume_handle, NAMESPACE)
    if volume.get("metadata", {}).get("name") != volume_handle:
        raise OperationError("ops.protection.longhorn_source")
    configured_target = volume.get("spec", {}).get("backupTargetName") or "default"
    return volume_handle, configured_target


class LonghornPVCBackupEngine:
    """Create/reconcile one snapshot and native backup, then return its K1-P reference."""

    def __init__(self, api: LonghornApi, targets: LonghornTargetResolver,
                 *, timeout_seconds=900, poll_interval_seconds=2, sleep=time.sleep,
                 clock=lambda: datetime.now(timezone.utc), monotonic=time.monotonic):
        if (type(timeout_seconds) not in (int, float) or timeout_seconds <= 0
                or type(poll_interval_seconds) not in (int, float) or poll_interval_seconds <= 0):
            raise ValueError("timeouts must be positive")
        self.api = api
        self.targets = targets
        self.timeout_seconds = timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.sleep = sleep
        self.clock = clock
        self.monotonic = monotonic

    def execute(self, raw_request, run_id: str):
        request = read_request(raw_request)
        public_id(run_id)
        if (request["objectKind"] != "persistentvolumeclaim"
                or request["formatVersion"] != FORMAT_VERSION
                or request["engineVersion"] != ENGINE_VERSION
                or request["parametersSha256"] != parameters_sha256(request["targetId"], request["objectId"])):
            raise OperationError("ops.protection.request_conflict")
        if self.api.cluster_identity() != request["clusterIdentity"]:
            raise OperationError("ops.protection.longhorn_source")

        volume_name, configured_target = _source_identity(self.api, request)
        try:
            binding = self.targets.resolve(request["targetId"], request["clusterIdentity"])
        except Exception:
            raise OperationError("ops.protection.longhorn_target") from None
        if (not isinstance(binding, dict)
                or binding.keys() != {"backupTargetName", "backupTargetUrlSha256"}):
            raise OperationError("ops.protection.longhorn_target")
        target_name = binding["backupTargetName"]
        if not isinstance(target_name, str) or not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", target_name):
            raise OperationError("ops.protection.longhorn_target")
        if not isinstance(binding["backupTargetUrlSha256"], str) or not re.fullmatch(
                r"[0-9a-f]{64}", binding["backupTargetUrlSha256"]):
            raise OperationError("ops.protection.longhorn_target")
        if configured_target != target_name:
            raise OperationError("ops.protection.longhorn_target")
        target = self.api.get("backuptargets.longhorn.io", target_name, NAMESPACE)
        if (target.get("metadata", {}).get("name") != target_name
                or target.get("status", {}).get("available") is not True
                or not target.get("spec", {}).get("backupTargetURL")):
            raise OperationError("ops.protection.longhorn_target")
        target_url_digest = hashlib.sha256(
            target["spec"]["backupTargetURL"].encode("utf-8")
        ).hexdigest()
        if target_url_digest != binding["backupTargetUrlSha256"]:
            raise OperationError("ops.protection.longhorn_target")

        snapshot_name, backup_name, digest = _resource_names(request)
        labels = {LABEL_KEY: digest}
        snapshot = self._get_or_create("snapshots.longhorn.io", snapshot_name, {
            "apiVersion": "longhorn.io/v1beta2", "kind": "Snapshot",
            "metadata": {"name": snapshot_name, "namespace": NAMESPACE, "labels": labels},
            "spec": {"volume": volume_name, "createSnapshot": True, "labels": labels},
        }, digest)
        if snapshot.get("spec", {}).get("volume") != volume_name:
            raise OperationError("ops.protection.request_conflict")
        snapshot = self._wait_for_snapshot(snapshot_name, digest)
        snapshot_at = _timestamp(snapshot.get("status", {}).get("creationTime"))

        backup = self._get_or_create("backups.longhorn.io", backup_name, {
            "apiVersion": "longhorn.io/v1beta2", "kind": "Backup",
            "metadata": {"name": backup_name, "namespace": NAMESPACE, "labels": labels},
            "spec": {"backupMode": "incremental", "snapshotName": snapshot_name,
                     "labels": labels},
        }, digest)
        if backup.get("spec", {}).get("snapshotName") != snapshot_name:
            raise OperationError("ops.protection.request_conflict")
        completed = self._wait_for_backup(backup_name, digest)
        status = completed.get("status", {})
        if (status.get("volumeName") != volume_name
                or status.get("backupTargetName") != target_name
                or status.get("snapshotName") != snapshot_name):
            raise OperationError("ops.protection.longhorn_integrity")
        size = _positive_size(status.get("volumeSize"))
        backup_id = parse_backup_id(status.get("url"), volume_name)
        remote_snapshot_at = _timestamp(status.get("snapshotCreatedAt"))
        completed_at = _timestamp(status.get("backupCreatedAt"))
        if completed_at < max(snapshot_at, remote_snapshot_at):
            raise OperationError("ops.protection.longhorn_integrity")
        # The engine report and the synced backup metadata can record different
        # times for the same named snapshot. Do not understate its data age.
        data_at = min(snapshot_at, remote_snapshot_at)

        recovery_point_digest = hashlib.sha256(
            (request["clusterIdentity"] + "\0" + request["requestId"] + "\0" + run_id)
            .encode("utf-8")
        ).hexdigest()[:32]
        manifest: RecoveryPointManifest = read_manifest({
            "schemaVersion": "recovery-point/v1beta1",
            "recoveryPointId": "point-" + recovery_point_digest,
            "clusterIdentity": request["clusterIdentity"], "objectKind": request["objectKind"],
            "namespace": request["namespace"], "objectName": request["objectName"],
            "objectId": request["objectId"], "policyId": request["policyId"],
            "requestId": request["requestId"], "runId": run_id,
            "targetId": request["targetId"], "parametersSha256": request["parametersSha256"],
            "engineVersion": request["engineVersion"], "formatVersion": request["formatVersion"],
            "dataAt": data_at, "completedAt": max(completed_at, _timestamp(self.clock().isoformat().replace("+00:00", "Z"))),
            "artifact": {"volumeName": volume_name, "backupId": backup_id},
        })
        # Native publisher consumes the manifest artifact; no Longhorn block data is copied.
        return manifest, {"volumeSize": size, "backupTargetName": target_name}

    def _get_or_create(self, kind, name, desired, digest):
        existing = self.api.get(kind, name, NAMESPACE, optional=True)
        if existing is not None:
            _metadata(existing, name, digest)
            return existing
        try:
            created = self.api.create_required(desired)
        except Exception:
            # Resolve an API create race only if the deterministic object now
            # exists and carries the exact request identity.
            created = self.api.get(kind, name, NAMESPACE, optional=True)
            if created is None:
                raise OperationError("ops.protection.longhorn_api") from None
        if created is None:
            created = self.api.get(kind, name, NAMESPACE)
        _metadata(created, name, digest)
        return created

    def _wait_for_snapshot(self, name, digest):
        deadline = self.monotonic() + self.timeout_seconds
        while True:
            value = self.api.get("snapshots.longhorn.io", name, NAMESPACE)
            _metadata(value, name, digest)
            status = value.get("status", {})
            if status.get("error"):
                raise OperationError("ops.protection.longhorn_failed")
            if status.get("readyToUse") is True:
                return value
            if self.monotonic() >= deadline:
                raise OperationError("ops.protection.longhorn_timeout")
            self.sleep(self.poll_interval_seconds)

    def _wait_for_backup(self, name, digest):
        deadline = self.monotonic() + self.timeout_seconds
        while True:
            value = self.api.get("backups.longhorn.io", name, NAMESPACE)
            _metadata(value, name, digest)
            status = value.get("status", {})
            state = status.get("state", "")
            # Longhorn can report Completed via the engine monitor before the
            # Backup controller has read the final metadata from the backupstore.
            if state == "Completed" and status.get("lastSyncedAt"):
                _timestamp(status["lastSyncedAt"])
                return value
            if state == "Error":
                raise OperationError("ops.protection.longhorn_failed")
            if state not in ("", "New", "Pending", "InProgress", "Completed", "Unknown"):
                raise OperationError("ops.protection.longhorn_integrity")
            if self.monotonic() >= deadline:
                raise OperationError("ops.protection.longhorn_timeout")
            self.sleep(self.poll_interval_seconds)
