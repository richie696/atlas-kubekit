# SPDX-License-Identifier: MIT
"""Strict Beta request contract for restoring one PVC into a new isolated claim."""
from dataclasses import dataclass
import re

from ..models import OperationError
from .identity import public_id
from .schema import identifier


def _kubernetes_name(value, *, namespace=False):
    if not isinstance(value, str) or len(value) > (63 if namespace else 253):
        return False
    labels = value.split(".")
    return (not namespace or len(labels) == 1) and all(
        1 <= len(label) <= 63 and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in labels)


@dataclass(frozen=True)
class LonghornPVCRestoreRequest:
    cluster_identity: str
    recovery_point_id: str
    restore_request_id: str
    catalog_target_id: str
    restore_target_id: str
    target_namespace: str
    target_pvc_name: str
    storage_class_name: str
    replica_count: int
    isolated: bool


def read_restore_request(value):
    required = {"schemaVersion", "clusterIdentity", "recoveryPointId", "restoreRequestId",
                "catalogTargetId", "restoreTargetId", "targetNamespace", "targetPvcName", "storageClassName",
                "replicaCount", "isolated"}
    if not isinstance(value, dict) or value.keys() != required:
        raise OperationError("ops.protection.invalid")
    if value["schemaVersion"] != "longhorn-pvc-restore-request/v1beta1":
        raise OperationError("ops.protection.invalid")
    identifier(value["clusterIdentity"], uid=True)
    public_id(value["recoveryPointId"])
    public_id(value["restoreRequestId"])
    if not value["restoreRequestId"].startswith("restore-"):
        raise OperationError("ops.protection.invalid")
    public_id(value["catalogTargetId"])
    public_id(value["restoreTargetId"])
    if (not _kubernetes_name(value["targetNamespace"], namespace=True)
            or not _kubernetes_name(value["targetPvcName"])
            or not _kubernetes_name(value["storageClassName"])):
        raise OperationError("ops.protection.invalid")
    if type(value["replicaCount"]) is not int or not 1 <= value["replicaCount"] <= 5:
        raise OperationError("ops.protection.invalid")
    if value["isolated"] is not True:
        raise OperationError("ops.protection.longhorn_restore_target")
    return LonghornPVCRestoreRequest(
        value["clusterIdentity"], value["recoveryPointId"], value["restoreRequestId"],
        value["catalogTargetId"], value["restoreTargetId"], value["targetNamespace"],
        value["targetPvcName"], value["storageClassName"], value["replicaCount"], True,
    )
