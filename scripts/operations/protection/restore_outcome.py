# SPDX-License-Identifier: MIT
"""K1-V beta. Public restore/drill results independent of a recovery engine."""
from copy import deepcopy
from datetime import datetime
from typing import Literal, Optional, Protocol, TypedDict, cast

from .identity import public_id, utc_timestamp, validate_source
from .schema import identifier, invalid


class RestoreCheck(TypedDict):
    checkId: str
    status: Literal["passed", "failed", "not-run"]
    evidenceId: Optional[str]


class RestoreOutcome(TypedDict):
    schemaVersion: Literal["restore-outcome/v1beta1"]
    clusterIdentity: str
    objectKind: Literal["control-plane", "persistentvolumeclaim", "postgresql"]
    objectId: str
    namespace: Optional[str]
    objectName: str
    policyId: str
    restoreRequestId: str
    restoreRunId: str
    recoveryPointId: str
    targetId: str
    startedAt: str
    endedAt: Optional[str]
    status: Literal["running", "succeeded", "failed", "outcome-unknown"]
    errorCode: Optional[str]
    checks: list[RestoreCheck]


VERSION = "restore-outcome/v1beta1"


class RestoreOutcomeStore(Protocol):
    """Persistence port owned by restore consumers, not by an engine adapter."""

    def write(self, outcome: "RestoreOutcome") -> bool:
        """Append an attempt or transition running to terminal; return whether created."""

    def list_for_object(self, cluster_identity: str, object_kind: str, object_id: str) -> list["RestoreOutcome"]:
        """Return validated outcomes for one source object identity."""

    def list_all(self) -> tuple["RestoreOutcome", ...]:
        """Return validated outcomes for read-only reporting consumers."""


_CHECK_IDS = frozenset(
    (
        "target-api-readable",
        "target-api-write",
        "source-physical-isolation",
        "sensitive-stage-cleanup",
        "file-content-match",
        "file-write",
        "database-record-match",
        "database-constraints-preserved",
        "database-write",
    )
)
_REQUIRED_SUCCESS_CHECKS = {
    "control-plane": frozenset(("target-api-readable", "target-api-write")),
    "persistentvolumeclaim": frozenset(("file-content-match", "file-write")),
    "postgresql": frozenset((
        "database-record-match", "database-constraints-preserved", "database-write",
    )),
}
_FAILURE_CODES = frozenset(
    (
        "target-unavailable",
        "artifact-unavailable",
        "credential-rejected",
        "integrity-failed",
        "version-incompatible",
        "target-conflict",
        "engine-failed",
        "verification-failed",
    )
)


def read_outcome(value: object) -> RestoreOutcome:
    """Validate one public result record without admitting raw logs or credentials."""
    if not isinstance(value, dict) or value.keys() != RestoreOutcome.__required_keys__:
        invalid()
    if value["schemaVersion"] != VERSION:
        invalid()
    validate_source(value)
    for key in ("policyId", "restoreRequestId", "restoreRunId", "recoveryPointId", "targetId"):
        public_id(value[key])

    start = utc_timestamp(value["startedAt"])
    state = value["status"]
    if state == "running":
        if value["endedAt"] is not None:
            invalid()
    elif utc_timestamp(value["endedAt"]) < start:
        invalid()

    error = value["errorCode"]
    if state == "succeeded":
        if error is not None:
            invalid()
    elif state == "failed":
        if not isinstance(error, str) or error not in _FAILURE_CODES:
            invalid()
    elif state == "outcome-unknown":
        if error != "result-unconfirmed":
            invalid()
    elif state != "running" or error is not None:
        invalid()

    checks = value["checks"]
    if not isinstance(checks, list):
        invalid()
    seen = set()
    for check in checks:
        if (not isinstance(check, dict) or
                check.keys() != RestoreCheck.__required_keys__ or
                not isinstance(check["checkId"], str) or
                check["checkId"] not in _CHECK_IDS or
                check["status"] not in ("passed", "failed", "not-run")):
            invalid()
        if check["checkId"] in seen:
            invalid()
        seen.add(check["checkId"])
        evidence_id = check["evidenceId"]
        if evidence_id is not None:
            public_id(evidence_id)

    if state == "succeeded" and not has_complete_success_checks(value["objectKind"], checks):
        invalid()
    return cast(RestoreOutcome, deepcopy(value))


def has_complete_success_checks(object_kind: str, checks: object) -> bool:
    """Return whether a result contains the complete, all-passed evidence set for its kind."""
    required = _REQUIRED_SUCCESS_CHECKS.get(object_kind)
    if required is None or not isinstance(checks, list):
        return False
    found = set()
    for check in checks:
        if not isinstance(check, dict) or check.get("status") != "passed":
            return False
        check_id = check.get("checkId")
        optional_control_plane_check = (
            object_kind == "control-plane" and check_id in ("sensitive-stage-cleanup", "source-physical-isolation")
        )
        if (not isinstance(check_id, str)
                or (check_id not in required and not optional_control_plane_check)):
            return False
        if check_id in found:
            return False
        if check_id in required:
            found.add(check_id)
    return found == required


def validate_source_key(cluster_identity: str, object_kind: str, object_id: str) -> None:
    """Validate the canonical source-object lookup key used by readers and summaries."""
    identifier(cluster_identity, uid=True)
    if object_kind not in ("control-plane", "persistentvolumeclaim", "postgresql"):
        invalid()
    if object_kind == "persistentvolumeclaim":
        identifier(object_id, uid=True)
    else:
        public_id(object_id)


def summarize_outcomes(
    records: object, cluster_identity: str, object_kind: str, object_id: str
) -> dict:
    """Return newest attempt and newest successful evidence for one source object."""
    if not isinstance(records, list):
        invalid()
    validate_source_key(cluster_identity, object_kind, object_id)

    validated = [read_outcome(record) for record in records]
    matching = [
        record for record in validated
        if record["clusterIdentity"] == cluster_identity
        and record["objectKind"] == object_kind
        and record["objectId"] == object_id
    ]
    matching.sort(
        key=lambda item: (
            datetime.fromisoformat(item["startedAt"].replace("Z", "+00:00")),
            item["restoreRunId"],
        )
    )
    latest = matching[-1] if matching else None
    successful = [item for item in matching if item["status"] == "succeeded"]
    return {
        "latestOutcome": latest,
        "lastSuccessfulOutcome": successful[-1] if successful else None,
    }
