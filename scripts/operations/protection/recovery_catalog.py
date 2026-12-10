# SPDX-License-Identifier: MIT
"""Read-only U2 recovery-point discovery and safe restore preflight preview."""
from typing import Optional, TypedDict

from ..models import OperationError
from .identity import public_id, utc_timestamp
from .object_store import ObjectStore, ObjectStoreError
from .recovery_point import RecoveryPointManifest, read_manifest
from .s3_recovery_points import (
    discover_recovery_points,
    retrieve_file_recovery_point,
    select_recovery_point,
)


class RecoveryPointPreview(TypedDict):
    clusterIdentity: str
    objectKind: str
    namespace: Optional[str]
    objectName: str
    objectId: str
    policyId: str
    recoveryPointId: str
    targetId: str
    dataAt: str
    completedAt: str
    restoreLocation: str
    requiredCredentialRef: Optional[str]
    availability: str


def _artifact_key(point):
    artifact = point["artifact"]
    return "/".join((point["clusterIdentity"], point["policyId"], point["recoveryPointId"],
                     point["runId"], artifact["fileName"]))


def _availability(store: ObjectStore, point: RecoveryPointManifest):
    artifact = point["artifact"]
    if "backupId" in artifact:
        # Longhorn-native availability requires its source/remote backup adapter.
        return "native-reference-unverified"
    try:
        stored = store.head(_artifact_key(point))
    except ObjectStoreError as error:
        if error.code == "clock-skew":
            raise OperationError("ops.protection.s3_clock_skew") from None
        if error.code == "credential-rejected":
            raise OperationError("ops.protection.s3_credentials") from None
        if error.code == "not-found":
            return "missing"
        return "unreachable"
    return "size-mismatch" if stored.size != artifact["size"] else "present-size-matches-unverified"


def _preview(store, raw_point):
    point = read_manifest(raw_point)
    if point["targetId"] != store.target_id:
        raise OperationError("ops.protection.s3_target")
    artifact = point["artifact"]
    return {
        "clusterIdentity": point["clusterIdentity"],
        "objectKind": point["objectKind"],
        "namespace": point["namespace"],
        "objectName": point["objectName"],
        "objectId": point["objectId"],
        "policyId": point["policyId"],
        "recoveryPointId": point["recoveryPointId"],
        "targetId": point["targetId"],
        "dataAt": point["dataAt"],
        "completedAt": point["completedAt"],
        "restoreLocation": "new-isolated-target",
        "requiredCredentialRef": artifact.get("recoveryKeyRef"),
        "availability": _availability(store, point),
    }


def list_recovery_point_previews(
    store: ObjectStore,
    cluster_identity: str,
    *,
    object_kind: Optional[str] = None,
    object_id: Optional[str] = None,
    namespace: Optional[str] = None,
    object_name: Optional[str] = None,
    at_or_before: Optional[str] = None,
):
    """List only the requested source cluster's published points with non-destructive preflight facts."""
    public_id(cluster_identity)
    if object_kind is not None and object_kind not in (
        "control-plane", "persistentvolumeclaim", "postgresql"
    ):
        raise OperationError("ops.protection.invalid")
    for value in (object_id, object_name, namespace):
        if value is not None:
            public_id(value)
    if at_or_before is not None:
        utc_timestamp(at_or_before)

    points = discover_recovery_points(store, cluster_identity)
    if object_kind is not None:
        points = tuple(point for point in points if point["objectKind"] == object_kind)
    if object_id is not None:
        points = tuple(point for point in points if point["objectId"] == object_id)
    if object_name is not None:
        points = tuple(point for point in points if point["objectName"] == object_name)
    if namespace is not None:
        points = tuple(point for point in points if point["namespace"] == namespace)
    if at_or_before is not None:
        limit = utc_timestamp(at_or_before)
        points = tuple(point for point in points if utc_timestamp(point["dataAt"]) <= limit)
    return tuple(_preview(store, point) for point in points)


def select_recovery_point_preview(
    store: ObjectStore,
    cluster_identity: str,
    object_kind: str,
    object_name: str,
    *,
    namespace: Optional[str] = None,
    object_id: Optional[str] = None,
    at_or_before: Optional[str] = None,
):
    """Preview the newest matching point without implying that its bytes were verified."""
    points = discover_recovery_points(store, cluster_identity)
    selected = select_recovery_point(
        points, object_kind, object_name, namespace, object_id, at_or_before
    )
    return _preview(store, selected)


def fetch_recovery_point(store: ObjectStore, cluster_identity: str,
                         recovery_point_id: str, destination):
    """Retrieve one explicitly selected file artifact into a private, new path."""
    public_id(cluster_identity)
    public_id(recovery_point_id)
    points = discover_recovery_points(store, cluster_identity)
    point = next((item for item in points
                  if item["recoveryPointId"] == recovery_point_id), None)
    if point is None:
        raise OperationError("ops.protection.recovery_point_missing")
    if "fileName" not in point["artifact"]:
        raise OperationError("ops.protection.native_recovery_unsupported")
    verified, path = retrieve_file_recovery_point(store, point, destination)
    return verified, path


def fetch_native_longhorn_recovery_point(store: ObjectStore, cluster_identity: str,
                                         recovery_point_id: str):
    """Return one published Longhorn marker; target availability is checked by L2."""
    public_id(cluster_identity)
    public_id(recovery_point_id)
    points = discover_recovery_points(store, cluster_identity)
    point = next((item for item in points
                  if item["recoveryPointId"] == recovery_point_id), None)
    if point is None or point["objectKind"] != "persistentvolumeclaim":
        raise OperationError("ops.protection.recovery_point_missing")
    if not {"volumeName", "backupId"} == set(point["artifact"]):
        raise OperationError("ops.protection.native_recovery_unsupported")
    return point
