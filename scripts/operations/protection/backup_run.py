# SPDX-License-Identifier: MIT
"""K1-R beta. Validate one public backup attempt, independently of its engine."""
from datetime import datetime
import re
from typing import Literal, Optional, TypedDict, cast

from ..models import OperationError
from .schema import identifier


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
_FAILURE_CODES = ("source-unavailable", "credential-rejected", "target-unreachable",
                  "integrity-failed", "request-conflict", "engine-failed")


def _invalid():
    raise OperationError("ops.protection.invalid")


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        _invalid()


def _timestamp(value):
    # Require a complete date and UTC time regardless of Python's ISO parser version.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value
    ):
        _invalid()
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        _invalid()


def read_run(record: object) -> BackupRun:
    """Return a validated copy or raise OperationError without exposing input."""
    if not isinstance(record, dict) or record.keys() != BackupRun.__required_keys__:
        _invalid()
    if record["schemaVersion"] != VERSION:
        _invalid()
    identifier(record["clusterIdentity"], uid=True)
    for key in ("policyId", "requestId", "runId", "objectId", "objectName"):
        _id(record[key])
    kind = record["objectKind"]
    if kind == "persistentvolumeclaim":
        identifier(record["namespace"])
        identifier(record["objectName"])
        identifier(record["objectId"], uid=True)
    elif kind not in ("control-plane", "postgresql") or record["namespace"] is not None:
        _invalid()

    start = _timestamp(record["startedAt"])
    state = record["status"]
    if state == "running":
        if record["endedAt"] is not None:
            _invalid()
    elif _timestamp(record["endedAt"]) < start:
        _invalid()

    point, error = record["recoveryPointId"], record["errorCode"]
    if state == "published":
        _id(point)
    elif point is not None:
        _invalid()
    if state == "failed":
        if error not in _FAILURE_CODES:
            _invalid()
    elif state == "publication-unknown":
        if error != "publication-unconfirmed":
            _invalid()
    elif state not in ("running", "published") or error is not None:
        _invalid()
    return cast(BackupRun, record.copy())
