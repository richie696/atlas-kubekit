# SPDX-License-Identifier: MIT
"""Coordinate an isolated control-plane restore through narrow ports."""
from datetime import datetime, timezone
import ipaddress
from typing import NamedTuple, Protocol
import uuid

from ..models import OperationError
from .identity import public_id
from .control_plane_restore_plan import (
    ControlPlaneRestorePlan, build_control_plane_restore_plan,
)
from .recovery_point import read_manifest
from .restore_outcome import (
    RestoreOutcomeStore, has_complete_success_checks, read_outcome,
)


class ControlPlaneRestoreTargetResolver(Protocol):
    def resolve(self, restore_target_id: str):
        """Return only a pre-registered, immutable target profile."""


class ControlPlaneRestoreEngine(Protocol):
    def preflight(self, manifest, verified_artifact, target,
                  plan: ControlPlaneRestorePlan):
        """Verify isolation, pinned host identity, target topology and versions without writes."""

    def restore(self, manifest, verified_artifact, target,
                plan: ControlPlaneRestorePlan):
        """Apply only the exact plan approved by preflight."""


class ControlPlaneRestoreEngineResult(NamedTuple):
    """Target endpoint reached after the engine completed its restore phases."""
    restore_target_id: str
    api_endpoint: str


class ControlPlaneRestoreArtifactVerifier(Protocol):
    def open(self, manifest, artifact_path):
        """Yield a decrypted, structurally validated archive in a private temporary scope."""


class ControlPlaneRestoreVerifier(Protocol):
    def verify(self, result, manifest, target):
        """Return API read and isolated write/read checks backed by observed responses."""


class ControlPlaneSourceIsolationGate(Protocol):
    def verify(self, manifest):
        """Prove the registered single-CP source is fenced using read-only checks."""


class ControlPlaneRestoreTargetPreflight(Protocol):
    def inspect_target(self, target, *, expected_kubernetes_version=None,
                       source_topology=None, source_host_key_fingerprint=None,
                       expected_api_port=6443):
        """Probe the pinned host and reject observed source/target address overlap."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _failure_code(error):
    key = getattr(error, "key", "")
    if "credential" in key or "host_key" in key:
        return "credential-rejected"
    if "integrity" in key or "ciphertext" in key or "archive" in key:
        return "integrity-failed"
    if "version" in key:
        return "version-incompatible"
    if "conflict" in key or "target_conflict" in key:
        return "target-conflict"
    if "artifact" in key or "s3" in key:
        return "artifact-unavailable"
    if ("target" in key or "isolation" in key or "topology" in key
            or "control_plane_config" in key or "reference_missing" in key):
        return "target-unavailable"
    if "verification" in key:
        return "verification-failed"
    return "engine-failed"


def _verify_source_target_separation(manifest, verified_artifact, source_report, target):
    """Reject obvious source/destination aliasing before target probes or writes."""
    topology = getattr(verified_artifact, "source_topology", None)
    try:
        source_addresses = {address for _node, address in topology.node_addresses}
        source_vip = topology.api_vip
        source_host_key_fingerprint = source_report.host_key_fingerprint
        reported_identity = source_report.cluster_identity
        reported_vip = source_report.api_vip
        target_host = target.host
        target_vip = target.api_vip
    except (AttributeError, TypeError, ValueError):
        raise OperationError("ops.protection.integrity") from None
    if (reported_identity != manifest["clusterIdentity"] or reported_vip != source_vip
            or not isinstance(source_host_key_fingerprint, str)
            or not source_host_key_fingerprint.startswith("SHA256:")
            or not isinstance(target_host, str) or not isinstance(target_vip, str)):
        raise OperationError("ops.protection.control_plane_source_isolation")
    try:
        try:
            target_host = str(ipaddress.IPv4Address(target_host))
        except ipaddress.AddressValueError:
            target_host = target_host.casefold()
        try:
            target_vip = str(ipaddress.IPv4Address(target_vip))
        except ipaddress.AddressValueError:
            target_vip = target_vip.casefold()
        source_addresses = {str(ipaddress.IPv4Address(address))
                            for address in source_addresses}
        source_vip = str(ipaddress.IPv4Address(source_vip))
    except ipaddress.AddressValueError:
        raise OperationError("ops.protection.integrity") from None
    if (target_host in source_addresses
            or target_vip in source_addresses or target_vip == source_vip
            or target_host == target_vip):
        raise OperationError("ops.protection.control_plane_target_conflict")


class ControlPlaneRestoreExecution:
    """Resolve a named target, persist K1-V, preflight, then permit engine side effects."""

    def __init__(self, targets: ControlPlaneRestoreTargetResolver,
                 engine: ControlPlaneRestoreEngine,
                 verifier: ControlPlaneRestoreVerifier,
                 outcomes: RestoreOutcomeStore, *, artifact_verifier=None,
                 source_isolation_gate=None, target_preflight=None,
                 clock=_now, run_id_factory=None):
        self.targets = targets
        self.engine = engine
        self.verifier = verifier
        self.outcomes = outcomes
        self.artifact_verifier = artifact_verifier
        self.source_isolation_gate = source_isolation_gate
        self.target_preflight = target_preflight
        self.clock = clock
        self.run_id_factory = run_id_factory or (lambda: "restore-run-" + uuid.uuid4().hex)

    def execute(self, manifest, artifact_path, *, restore_request_id, restore_target_id):
        point = read_manifest(manifest)
        if point["objectKind"] != "control-plane" or "fileName" not in point["artifact"]:
            raise OperationError("ops.protection.invalid")
        public_id(restore_request_id)
        public_id(restore_target_id)
        run_id = self.run_id_factory()
        public_id(run_id)
        started = self.clock()
        base = {
            "schemaVersion": "restore-outcome/v1beta1",
            "clusterIdentity": point["clusterIdentity"],
            "objectKind": point["objectKind"],
            "objectId": point["objectId"],
            "namespace": None,
            "objectName": point["objectName"],
            "policyId": point["policyId"],
            "restoreRequestId": restore_request_id,
            "restoreRunId": run_id,
            "recoveryPointId": point["recoveryPointId"],
            "targetId": restore_target_id,
            "startedAt": started,
        }
        self.outcomes.write(read_outcome(dict(
            base, endedAt=None, status="running", errorCode=None, checks=[],
        )))

        try:
            if self.artifact_verifier is None:
                raise OperationError("ops.protection.integrity")
            with self.artifact_verifier.open(point, artifact_path) as verified_artifact:
                if self.source_isolation_gate is None:
                    raise OperationError("ops.protection.control_plane_source_isolation")
                source_report = self.source_isolation_gate.verify(point)
                source_host_key_fingerprint = source_report.host_key_fingerprint
                target = self.targets.resolve(restore_target_id)
                if (getattr(target, "restore_target_id", None) != restore_target_id
                        or getattr(target, "isolated", False) is not True):
                    raise OperationError("ops.protection.control_plane_config")
                _verify_source_target_separation(
                    point, verified_artifact, source_report, target,
                )
                if self.target_preflight is None:
                    raise OperationError("ops.protection.control_plane_target_preflight")
                archive_manifest = getattr(verified_artifact, "archive_manifest", {})
                kubernetes_version = archive_manifest.get("kubernetesVersion")
                self.target_preflight.inspect_target(
                    target, expected_kubernetes_version=kubernetes_version,
                    source_topology=verified_artifact.source_topology,
                    source_host_key_fingerprint=source_host_key_fingerprint,
                    expected_api_port=verified_artifact.source_topology.api_port,
                )
                plan = build_control_plane_restore_plan(
                    point, verified_artifact, target,
                )
                # Artifact decryption/identity validation and this read-only
                # topology/isolation check must finish before the first write.
                self.engine.preflight(point, verified_artifact, target, plan)
                result = self.engine.restore(point, verified_artifact, target, plan)
                if (not isinstance(result, ControlPlaneRestoreEngineResult)
                        or result.restore_target_id != restore_target_id):
                    raise OperationError("ops.error.target")
        except Exception as error:
            if getattr(error, "key", "") == "ops.protection.restore_result_unknown":
                return self._finish(base, "outcome-unknown", "result-unconfirmed", [])
            return self._finish(base, "failed", _failure_code(error), [])

        try:
            checks = self.verifier.verify(result, point, target)
            verified = has_complete_success_checks("control-plane", checks)
            source_evidence_id = getattr(source_report, "evidence_id", None)
            if source_evidence_id is not None:
                checks = [*checks, {"checkId": "source-physical-isolation", "status": "passed",
                                    "evidenceId": source_evidence_id}]
            finalize = getattr(self.engine, "finalize", None)
            if verified and callable(finalize):
                try:
                    evidence_id = finalize(result, point, target)
                    checks = [*checks, {
                        "checkId": "sensitive-stage-cleanup", "status": "passed",
                        "evidenceId": evidence_id,
                    }]
                except Exception as error:
                    if getattr(error, "key", "") == "ops.protection.restore_result_unknown":
                        return self._finish(base, "outcome-unknown", "result-unconfirmed", checks)
                    checks = [*checks, {
                        "checkId": "sensitive-stage-cleanup", "status": "failed",
                        "evidenceId": None,
                    }]
                    return self._finish(base, "failed", "verification-failed", checks)
            candidate = read_outcome(dict(
                base, endedAt=self.clock(), status="succeeded" if verified else "failed",
                errorCode=None if verified else "verification-failed", checks=checks,
            ))
        except Exception:
            return self._finish(base, "failed", "verification-failed", [])
        self.outcomes.write(candidate)
        return candidate

    def _finish(self, base, status, error_code, checks):
        outcome = read_outcome(dict(
            base, endedAt=self.clock(), status=status, errorCode=error_code, checks=checks,
        ))
        self.outcomes.write(outcome)
        return outcome
