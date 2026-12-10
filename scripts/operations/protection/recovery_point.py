# SPDX-License-Identifier: MIT
"""K1-P public completed-manifest contract. All storage I/O belongs to the publisher."""
from copy import deepcopy
import re
from typing import Literal, Optional, TypedDict, Union, cast

from .backup_run import BackupRun, read_run
from .identity import public_id, recovery_key_reference, utc_timestamp, validate_source
from .schema import invalid


class EncryptedFile(TypedDict):
    fileName: str
    size: int
    sha256: str
    encryption: Literal["age"]
    recoveryKeyRef: str


class LonghornBackup(TypedDict):
    volumeName: str
    backupId: str


class RecoveryPointManifest(TypedDict):
    schemaVersion: Literal["recovery-point/v1beta1"]
    recoveryPointId: str
    clusterIdentity: str
    objectKind: Literal["control-plane", "persistentvolumeclaim", "postgresql"]
    namespace: Optional[str]
    objectName: str
    objectId: str
    policyId: str
    requestId: str
    runId: str
    targetId: str
    parametersSha256: str
    engineVersion: str
    formatVersion: str
    dataAt: str
    completedAt: str
    artifact: Union[EncryptedFile, LonghornBackup]


VERSION = "recovery-point/v1beta1"


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        invalid()


def read_manifest(value: object) -> RecoveryPointManifest:
    """Validate a completed marker's payload; callers verify the marker and its artifacts."""
    if not isinstance(value, dict) or value.keys() != RecoveryPointManifest.__required_keys__:
        invalid()
    if value["schemaVersion"] != VERSION:
        invalid()
    validate_source(value)
    for key in ("policyId", "requestId", "runId", "targetId", "recoveryPointId",
                "engineVersion", "formatVersion"):
        public_id(value[key])
    _digest(value["parametersSha256"])
    if utc_timestamp(value["dataAt"]) > utc_timestamp(value["completedAt"]):
        invalid()
    artifact = value["artifact"]
    if not isinstance(artifact, dict):
        invalid()
    if value["objectKind"] == "persistentvolumeclaim":
        if artifact.keys() != LonghornBackup.__required_keys__:
            invalid()
        for key in ("volumeName", "backupId"):
            public_id(artifact[key])
    else:
        if artifact.keys() != EncryptedFile.__required_keys__ or artifact["encryption"] != "age":
            invalid()
        public_id(artifact["fileName"])
        recovery_key_reference(artifact["recoveryKeyRef"])
        if type(artifact["size"]) is not int or artifact["size"] <= 0:
            invalid()
        _digest(artifact["sha256"])
    return cast(RecoveryPointManifest, deepcopy(value))


def compare_request(manifest: RecoveryPointManifest, attempt: BackupRun, target_id: str,
                    parameters_sha256: str) -> Literal["different-request", "request-conflict", "replay"]:
    """Compare a stored winner with an attempt, including retries after a lost receipt."""
    point = read_manifest(manifest)
    run = read_run(attempt)
    public_id(target_id)
    _digest(parameters_sha256)
    if any(point[k] != run[k] for k in ("clusterIdentity", "requestId")):
        return "different-request"
    if (point["targetId"] != target_id or point["parametersSha256"] != parameters_sha256
            or any(point[k] != run[k] for k in ("policyId", "objectKind", "namespace",
                                                "objectName", "objectId"))):
        return "request-conflict"
    return "replay"
