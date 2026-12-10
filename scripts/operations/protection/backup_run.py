# SPDX-License-Identifier: MIT
"""K1-R beta. Validate one public backup attempt, independently of its engine."""
from typing import Literal, Optional, TypedDict, cast

from .identity import public_id, utc_timestamp, validate_source
from .schema import invalid


class BackupRun(TypedDict):
    schemaVersion: Literal["backup-run/v1beta1"]
    clusterIdentity: str
    policyId: str
    requestId: str
    runId: str
    objectKind: Literal["control-plane", "persistentvolumeclaim", "postgresql"]
    objectId: str
    namespace: Optional[str]
    objectName: str
    startedAt: str
    endedAt: Optional[str]
    status: Literal["running", "published", "failed", "publication-unknown"]
    errorCode: Optional[str]
    recoveryPointId: Optional[str]


VERSION = "backup-run/v1beta1"
FAILURE_CODES = ("source-unavailable", "credential-rejected", "target-unreachable",
                 "integrity-failed", "request-conflict", "engine-failed")
PUBLICATION_UNKNOWN_CODE = "publication-unconfirmed"


def read_run(record: object) -> BackupRun:
    """Return a validated copy or raise OperationError without exposing input."""
    if not isinstance(record, dict) or record.keys() != BackupRun.__required_keys__:
        invalid()
    if record["schemaVersion"] != VERSION:
        invalid()
    validate_source(record)
    for key in ("policyId", "requestId", "runId"):
        public_id(record[key])
    start = utc_timestamp(record["startedAt"])
    state = record["status"]
    if state == "running":
        if record["endedAt"] is not None:
            invalid()
    elif utc_timestamp(record["endedAt"]) < start:
        invalid()

    point, error = record["recoveryPointId"], record["errorCode"]
    if state == "published":
        public_id(point)
    elif point is not None:
        invalid()
    if state == "failed":
        if error not in FAILURE_CODES:
            invalid()
    elif state == "publication-unknown":
        if error != PUBLICATION_UNKNOWN_CODE:
            invalid()
    elif state not in ("running", "published") or error is not None:
        invalid()
    return cast(BackupRun, record.copy())
