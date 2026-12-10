# SPDX-License-Identifier: MIT
"""Coordinate D2 restore execution and persist its K1-V outcome."""
from datetime import datetime, timezone
from typing import Protocol
import uuid

from ..models import OperationError
from .identity import public_id
from .recovery_point import read_manifest
from .restore_outcome import (
    RestoreOutcome, RestoreOutcomeStore, has_complete_success_checks, read_outcome,
)


class PostgreSQLRestoreEngine(Protocol):
    def restore(self, manifest, artifact_path, target_database):
        """Restore one verified recovery point into a new database."""


class PostgreSQLRestoreVerifier(Protocol):
    def verify(self, result, manifest, target_database):
        """Return public checks backed by actual data, constraint, and write evidence."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _failure_code(error):
    key = getattr(error, "key", "")
    if "credential" in key or "recovery_key" in key:
        return "credential-rejected"
    if "integrity" in key or "ciphertext" in key or "archive" in key:
        return "integrity-failed"
    if "version" in key:
        return "version-incompatible"
    if "conflict" in key or "target_conflict" in key:
        return "target-conflict"
    if "artifact" in key or "s3" in key:
        return "artifact-unavailable"
    if "target" in key:
        return "target-unavailable"
    if "verification" in key:
        return "verification-failed"
    return "engine-failed"


def _finish_unknown_code(error):
    return getattr(error, "key", "") == "ops.protection.restore_result_unknown"


class PostgreSQLRestoreExecution:
    """Run a single restore attempt; the engine and verifier remain independent ports."""

    def __init__(self, engine: PostgreSQLRestoreEngine, verifier: PostgreSQLRestoreVerifier,
                 outcomes: RestoreOutcomeStore, *, clock=_now, run_id_factory=None):
        self.engine = engine
        self.verifier = verifier
        self.outcomes = outcomes
        self.clock = clock
        self.run_id_factory = run_id_factory or (lambda: "restore-run-" + uuid.uuid4().hex)

    def execute(self, manifest, artifact_path, *, restore_request_id, target_id,
                target_database):
        point = read_manifest(manifest)
        if point["objectKind"] != "postgresql" or "fileName" not in point["artifact"]:
            raise OperationError("ops.protection.invalid")
        public_id(restore_request_id)
        public_id(target_id)
        public_id(target_database)
        run_id = self.run_id_factory()
        public_id(run_id)
        started = self.clock()
        base = {
            "schemaVersion": "restore-outcome/v1beta1",
            "clusterIdentity": point["clusterIdentity"],
            "objectKind": point["objectKind"],
            "objectId": point["objectId"],
            "namespace": point["namespace"],
            "objectName": point["objectName"],
            "policyId": point["policyId"],
            "restoreRequestId": restore_request_id,
            "restoreRunId": run_id,
            "recoveryPointId": point["recoveryPointId"],
            "targetId": target_id,
            "startedAt": started,
        }
        running = read_outcome(dict(base, endedAt=None, status="running", errorCode=None, checks=[]))
        self.outcomes.write(running)

        try:
            result = self.engine.restore(point, artifact_path, target_database)
        except Exception as error:
            if _finish_unknown_code(error):
                return self._finish(base, started, "outcome-unknown", "result-unconfirmed", [])
            return self._finish(base, started, "failed", _failure_code(error), [])

        try:
            checks = self.verifier.verify(result, point, target_database)
        except Exception as error:
            if _finish_unknown_code(error):
                return self._finish(base, started, "outcome-unknown", "result-unconfirmed", [])
            return self._finish(base, started, "failed", "verification-failed", [])
        try:
            verified = has_complete_success_checks(point["objectKind"], checks)
            candidate = read_outcome(dict(
                base, endedAt=self.clock(), status="succeeded" if verified else "failed",
                errorCode=None if verified else "verification-failed", checks=checks,
            ))
        except OperationError:
            return self._finish(base, started, "failed", "verification-failed", [])
        self.outcomes.write(candidate)
        return candidate

    def _finish(self, base, started, status, error_code, checks):
        outcome = read_outcome(dict(
            base, endedAt=self.clock(), status=status, errorCode=error_code, checks=checks,
        ))
        self.outcomes.write(outcome)
        return outcome
