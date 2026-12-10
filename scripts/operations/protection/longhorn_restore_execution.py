# SPDX-License-Identifier: MIT
"""Coordinate L2 restore effects and persist their K1-V verification outcome."""
from datetime import datetime, timezone
from typing import Protocol
import uuid

from ..models import OperationError
from .identity import public_id
from .longhorn_restore import read_restore_result
from .longhorn_restore_request import LonghornPVCRestoreRequest, read_restore_request
from .recovery_point import read_manifest
from .restore_outcome import (
    RestoreOutcomeStore, has_complete_success_checks, read_outcome,
)


class LonghornRestoreEngine(Protocol):
    def preflight(self, manifest, request): ...
    def restore(self, manifest, request, run_id): ...


class LonghornPVCRestoreVerifier(Protocol):
    def verify(self, result, manifest, request) -> list[dict]: ...


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _failure_code(error):
    key = getattr(error, "key", "")
    if "credential" in key or "host_key" in key:
        return "credential-rejected"
    if "integrity" in key or "archive" in key:
        return "integrity-failed"
    if "version" in key:
        return "version-incompatible"
    if "conflict" in key:
        return "target-conflict"
    if "recovery_point" in key or "artifact" in key or "s3" in key:
        return "artifact-unavailable"
    if "verification" in key:
        return "verification-failed"
    if "target" in key or "namespace" in key:
        return "target-unavailable"
    return "engine-failed"


class LonghornPVCRestoreExecution:
    """Persist running before target writes; only verified known content can succeed."""

    def __init__(self, engine: LonghornRestoreEngine,
                 verifier: LonghornPVCRestoreVerifier,
                 outcomes: RestoreOutcomeStore, *, clock=_now, run_id_factory=None):
        self.engine = engine
        self.verifier = verifier
        self.outcomes = outcomes
        self.clock = clock
        self.run_id_factory = run_id_factory or (lambda: "restore-run-" + uuid.uuid4().hex)

    def execute(self, raw_manifest, raw_request):
        point = read_manifest(raw_manifest)
        if (point["objectKind"] != "persistentvolumeclaim"
                or set(point["artifact"]) != {"volumeName", "backupId"}):
            raise OperationError("ops.protection.invalid")
        request = read_restore_request(raw_request)
        if (point["clusterIdentity"] != request.cluster_identity
                or point["recoveryPointId"] != request.recovery_point_id
                or point["targetId"] != request.catalog_target_id):
            raise OperationError("ops.protection.recovery_point_missing")
        run_id = self.run_id_factory()
        public_id(run_id)
        base = {
            "schemaVersion": "restore-outcome/v1beta1",
            "clusterIdentity": point["clusterIdentity"],
            "objectKind": point["objectKind"], "objectId": point["objectId"],
            "namespace": point["namespace"], "objectName": point["objectName"],
            "policyId": point["policyId"], "restoreRequestId": request.restore_request_id,
            "restoreRunId": run_id, "recoveryPointId": point["recoveryPointId"],
            "targetId": request.restore_target_id, "startedAt": self.clock(),
        }
        self.outcomes.write(read_outcome(dict(
            base, endedAt=None, status="running", errorCode=None, checks=[])))
        try:
            self.engine.preflight(point, raw_request)
        except Exception as error:
            if getattr(error, "key", "") == "ops.protection.restore_result_unknown":
                return self._finish(base, "outcome-unknown", "result-unconfirmed", [])
            return self._finish(base, "failed", _failure_code(error), [])

        try:
            raw_result = self.engine.restore(point, raw_request, run_id)
            result = read_restore_result(raw_result)
            if any(result[key] != expected for key, expected in (
                ("sourceClusterIdentity", point["clusterIdentity"]),
                ("recoveryPointId", point["recoveryPointId"]),
                ("restoreRequestId", request.restore_request_id),
                ("catalogTargetId", request.catalog_target_id),
                ("restoreTargetId", request.restore_target_id),
                ("targetNamespace", request.target_namespace),
                ("targetPvcName", request.target_pvc_name),
            )):
                raise OperationError("ops.protection.longhorn_restore_integrity")
        except Exception as error:
            if getattr(error, "key", "") == "ops.protection.restore_result_unknown":
                return self._finish(base, "outcome-unknown", "result-unconfirmed", [])
            return self._finish(base, "failed", _failure_code(error), [])

        try:
            checks = self.verifier.verify(result, point, request)
            verified = has_complete_success_checks("persistentvolumeclaim", checks)
            return self._finish(base, "succeeded" if verified else "failed",
                                None if verified else "verification-failed", checks)
        except Exception:
            return self._finish(base, "failed", "verification-failed", [])

    def _finish(self, base, status, error_code, checks):
        outcome = read_outcome(dict(
            base, endedAt=self.clock(), status=status, errorCode=error_code, checks=checks))
        self.outcomes.write(outcome)
        return outcome
