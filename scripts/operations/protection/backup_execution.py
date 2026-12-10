# SPDX-License-Identifier: MIT
"""P2 single-host idempotent coordination between backup engines and K1-P."""
from datetime import datetime, timezone
import hashlib
import re
from typing import Protocol, TypedDict, Literal, Optional
import uuid

from ..locking import exclusive_lock
from ..models import OperationError
from .backup_run import BackupRun, read_run
from .identity import public_id, validate_source
from .recovery_point import RecoveryPointManifest, compare_request, read_manifest
from .run_history import RunHistory
from .schema import invalid


class BackupRequest(TypedDict):
    clusterIdentity: str
    policyId: str
    requestId: str
    objectKind: Literal["control-plane", "persistentvolumeclaim", "postgresql"]
    objectId: str
    namespace: Optional[str]
    objectName: str
    targetId: str
    parametersSha256: str
    engineVersion: str
    formatVersion: str


class BackupEngine(Protocol):
    def execute(self, request: BackupRequest, run_id: str):
        """Return ``(RecoveryPointManifest, artifact_reference)`` for this attempt."""


class RecoveryPointPublisher(Protocol):
    def find(self, cluster_identity: str, request_id: str):
        """Return the validated completion marker or None; errors mean state is unknown."""

    def publish(self, manifest: RecoveryPointManifest, attempt: BackupRun, artifact):
        """Conditionally publish and return (published|replay, manifest)."""


class BackupExecutionResult(TypedDict):
    state: Literal["published", "failed", "publication-unknown"]
    record: BackupRun
    replayed: bool
    recoveryPoint: Optional[RecoveryPointManifest]


def _result(state, record, *, replayed=False, recovery_point=None):
    return {"state": state, "record": record, "replayed": replayed,
            "recoveryPoint": recovery_point}


class S3RecoveryPointAdapter:
    """K1-P adapter keeping P2 independent of the concrete object store API."""

    def __init__(self, store):
        self.store = store

    def find(self, cluster_identity, request_id):
        from .s3_recovery_points import discover_recovery_points
        points = discover_recovery_points(self.store, cluster_identity)
        return next((point for point in points if point["requestId"] == request_id), None)

    def publish(self, manifest, attempt, artifact):
        from .s3_recovery_points import publish_file_recovery_point, publish_native_recovery_point
        if "backupId" in manifest.get("artifact", {}):
            return publish_native_recovery_point(self.store, manifest, attempt)
        return publish_file_recovery_point(self.store, manifest, attempt, artifact)


def read_request(value: object) -> BackupRequest:
    required = BackupRequest.__required_keys__
    if not isinstance(value, dict) or value.keys() != required:
        invalid()
    candidate = value.copy()
    # The K1-R validator owns the source identity rules.
    source = {key: candidate[key] for key in (
        "clusterIdentity", "objectKind", "objectId", "namespace", "objectName"
    )}
    validate_source(source)
    for key in ("policyId", "requestId", "targetId", "engineVersion", "formatVersion"):
        public_id(candidate[key])
    digest = candidate["parametersSha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        invalid()
    return candidate


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _lock_name(request):
    digest = hashlib.sha256(
        (request["clusterIdentity"] + "\0" + request["requestId"]).encode("utf-8")
    ).hexdigest()
    return "backup-" + digest[:64]


def _record(request, run_id, started, *, status="running", ended=None,
            error=None, point=None):
    return read_run({
        "schemaVersion": "backup-run/v1beta1",
        "clusterIdentity": request["clusterIdentity"],
        "policyId": request["policyId"],
        "requestId": request["requestId"],
        "runId": run_id,
        "objectKind": request["objectKind"],
        "objectId": request["objectId"],
        "namespace": request["namespace"],
        "objectName": request["objectName"],
        "startedAt": started,
        "endedAt": ended,
        "status": status,
        "errorCode": error,
        "recoveryPointId": point,
    })


def _failure_code(error):
    key = getattr(error, "key", "")
    if "credential" in key:
        return "credential-rejected"
    if "integrity" in key:
        return "integrity-failed"
    if "target" in key or "s3_unavailable" in key or "s3_clock_skew" in key:
        return "target-unreachable"
    if "request_conflict" in key or "marker_conflict" in key:
        return "request-conflict"
    if "source" in key:
        return "source-unavailable"
    return "engine-failed"


def _assert_manifest(request, run_id, raw):
    point = read_manifest(raw)
    for key in ("clusterIdentity", "policyId", "requestId", "objectKind", "objectId",
                "namespace", "objectName", "targetId", "parametersSha256", "engineVersion",
                "formatVersion"):
        expected_key = "targetId" if key == "targetId" else key
        if point[key] != request[expected_key]:
            raise OperationError("ops.protection.request_conflict")
    if point["runId"] != run_id:
        raise OperationError("ops.protection.request_conflict")
    return point


def _assert_bound_manifest(request, attempt, raw):
    point = read_manifest(raw)
    if compare_request(point, attempt, request["targetId"],
                       request["parametersSha256"]) != "replay":
        raise OperationError("ops.protection.request_conflict")
    if any(point[key] != request[key] for key in ("engineVersion", "formatVersion")):
        raise OperationError("ops.protection.request_conflict")
    return point


class BackupExecution:
    """Coordinate retries; the injected engine and publisher own actual side effects."""

    def __init__(self, history: RunHistory, engine: BackupEngine,
                 publisher: RecoveryPointPublisher):
        self.history, self.engine, self.publisher = history, engine, publisher

    def execute(self, raw_request):
        request = read_request(raw_request)
        with exclusive_lock(self.history.directory, _lock_name(request)):
            self.history.bind(request)
            attempts = list(self.history.attempts(request["clusterIdentity"], request["requestId"]))
            if attempts and attempts[-1]["status"] == "published":
                return _result("published", attempts[-1], replayed=True)

            # A previous process may have stopped after writing `running`.
            for previous in attempts:
                if previous["status"] == "running":
                    self.history.write_attempt(dict(previous, status="publication-unknown",
                        endedAt=_now(), errorCode="publication-unconfirmed"))

            run_id = "run-" + uuid.uuid4().hex
            started = _now()
            current = _record(request, run_id, started)
            self.history.write_attempt(current)

            # Reconcile remote state before invoking an engine on every attempt.
            try:
                existing = self.publisher.find(request["clusterIdentity"], request["requestId"])
            except Exception:
                completed = _record(request, run_id, started,
                    status="publication-unknown", ended=_now(),
                    error="publication-unconfirmed")
                self.history.write_attempt(completed)
                return _result("publication-unknown", completed)
            if existing is not None:
                try:
                    existing = _assert_bound_manifest(request, current, existing)
                except Exception:
                    completed = _record(request, run_id, started, status="failed", ended=_now(),
                                        error="request-conflict")
                    self.history.write_attempt(completed)
                    return _result("failed", completed)
                completed = _record(request, run_id, started, status="published",
                                    ended=_now(), point=existing["recoveryPointId"])
                self.history.write_attempt(completed)
                return _result("published", completed, replayed=True,
                               recovery_point=existing)

            try:
                raw_point, artifact = self.engine.execute(request, run_id)
                point = _assert_manifest(request, run_id, raw_point)
            except Exception as exc:
                completed = _record(request, run_id, started, status="failed", ended=_now(),
                                    error=_failure_code(exc))
                self.history.write_attempt(completed)
                return _result("failed", completed)

            try:
                result, published = self.publisher.publish(point, current, artifact)
                if result not in ("published", "replay"):
                    raise OperationError("ops.protection.request_conflict")
                published = _assert_bound_manifest(request, current, published)
                completed = _record(request, run_id, started, status="published", ended=_now(),
                                    point=published["recoveryPointId"])
                self.history.write_attempt(completed)
                return _result("published", completed, replayed=result == "replay",
                               recovery_point=published)
            except Exception as exc:
                unknown = getattr(exc, "key", "") in (
                    "ops.protection.publication_unknown", "ops.protection.s3_unavailable"
                )
                completed = _record(request, run_id, started,
                    status="publication-unknown" if unknown else "failed", ended=_now(),
                    error="publication-unconfirmed" if unknown else _failure_code(exc))
                self.history.write_attempt(completed)
                return _result(completed["status"], completed)
