# SPDX-License-Identifier: MIT
import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_execution import (
    ControlPlaneRestoreEngineResult, ControlPlaneRestoreExecution,
)
from scripts.operations.protection.control_plane_restore_target import ControlPlaneTarget
from scripts.operations.protection.control_plane_backup import FORMAT_VERSION
from scripts.operations.protection.restore_history import SQLiteRestoreOutcomeStore


MANIFESTS = Path(__file__).resolve().parents[1] / "examples" / "recovery-point-manifests.json"


class Targets:
    def __init__(self, target):
        self.target = target

    def resolve(self, target_id):
        if target_id != self.target.restore_target_id:
            raise OperationError("ops.protection.reference_missing")
        return self.target


class Engine:
    def __init__(self, preflight_error=None, restore_error=None):
        self.preflight_error = preflight_error
        self.restore_error = restore_error
        self.calls = []

    def preflight(self, manifest, verified_artifact, target, plan):
        self.calls.append(("preflight", target.host, target.data_directory, plan))
        if self.preflight_error:
            raise self.preflight_error

    def restore(self, manifest, verified_artifact, target, plan):
        self.calls.append(("restore", target.host, target.data_directory, plan))
        if self.restore_error:
            raise self.restore_error
        return ControlPlaneRestoreEngineResult(
            "cp-dr-isolated-01", "https://10.20.1.31:6443",
        )


class ArtifactVerifier:
    def __init__(self, error=None):
        self.error = error

    @contextmanager
    def open(self, manifest, artifact_path):
        if self.error:
            raise self.error
        yield SimpleNamespace(
            archive_path=Path("/private/verified.tar"),
            archive_manifest={
                "clusterIdentity": "cluster-lab-0001",
                "kubernetesVersion": "v1.36.6", "etcdVersion": "3.6.5",
                "etcdToolSource": {
                    "version": "3.6.5", "image": "registry.k8s.io/etcd:3.6.5-0",
                    "digest": "sha256:" + "a" * 64,
                },
            },
            source_topology=SimpleNamespace(
                nodes=("lb1", "lb2", "cp1", "w1"),
                node_addresses=(("lb1", "10.20.1.21"), ("lb2", "10.20.1.22"),
                                ("cp1", "10.20.1.23"), ("w1", "10.20.1.24")),
                api_vip="10.20.1.30",
                api_port=6443, pod_cidr="10.244.0.0/16",
                service_cidr="10.96.0.0/12", image_repository="registry.k8s.io",
            ),
        )


class Verifier:
    def __init__(self, checks=None):
        self.checks = checks or [
            {"checkId": "target-api-readable", "status": "passed", "evidenceId": "read-01"},
            {"checkId": "target-api-write", "status": "passed", "evidenceId": "write-01"},
        ]

    def verify(self, result, manifest, target):
        return self.checks


class SourceIsolationGate:
    def __init__(self, error=None):
        self.error = error
        self.calls = []
        self.evidence_id = None

    def verify(self, manifest):
        self.calls.append(manifest["clusterIdentity"])
        if self.error:
            raise self.error
        return SimpleNamespace(cluster_identity=manifest["clusterIdentity"],
                               api_vip="10.20.1.30", hostname="cp1",
                               host_key_fingerprint="SHA256:" + "B" * 43, evidence_id=self.evidence_id)


class TargetPreflight:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def inspect_target(self, target, *, expected_kubernetes_version=None,
                       source_topology=None, source_host_key_fingerprint=None,
                       expected_api_port=6443):
        self.calls.append((target, expected_kubernetes_version, source_topology,
                           source_host_key_fingerprint, expected_api_port))
        if self.error:
            raise self.error
        return SimpleNamespace()


class ControlPlaneRestoreExecutionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.home())
        self.store = SQLiteRestoreOutcomeStore(Path(self.temp.name) / "state")
        self.manifest = json.loads(MANIFESTS.read_text(encoding="utf-8"))[1]
        self.manifest["engineVersion"] = "etcd-3-6-5"
        self.manifest["formatVersion"] = FORMAT_VERSION
        self.target = ControlPlaneTarget(
            "cp-dr-isolated-01", "10.20.1.27", "ubuntu", 22,
            "SHA256:" + "A" * 43, "/protected/id_ed25519", "10.20.1.31",
            "/var/lib/atlas-kubekit/control-plane-restore/cp-dr-isolated-01", True,
        )
        self.engine = Engine()
        self.source_isolation_gate = SourceIsolationGate()
        self.target_preflight = TargetPreflight()
        self.execution = ControlPlaneRestoreExecution(
            Targets(self.target), self.engine, Verifier(), self.store,
            artifact_verifier=ArtifactVerifier(),
            source_isolation_gate=self.source_isolation_gate,
            target_preflight=self.target_preflight,
            clock=lambda: "2026-12-04T02:01:00Z",
            run_id_factory=lambda: "restore-run-cp-test-01",
        )

    def tearDown(self):
        self.temp.cleanup()

    def execute(self):
        return self.execution.execute(
            self.manifest, "/private/payload.tar.age", restore_request_id="cp-drill-01",
            restore_target_id="cp-dr-isolated-01",
        )

    def test_engine_side_effects_follow_read_only_preflight_and_success_needs_api_checks(self):
        outcome = self.execute()
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual([call[0] for call in self.engine.calls], ["preflight", "restore"])
        self.assertEqual(self.source_isolation_gate.calls, ["cluster-lab-0001"])
        self.assertEqual(len(self.target_preflight.calls), 1)
        self.assertEqual(self.target_preflight.calls[0][1], "v1.36.6")
        self.assertEqual(self.target_preflight.calls[0][3], "SHA256:" + "B" * 43)
        self.assertEqual(self.target_preflight.calls[0][4], 6443)
        self.assertTrue(all(call[1] == "10.20.1.27" for call in self.engine.calls))
        self.assertTrue(all(call[2] == self.target.data_directory for call in self.engine.calls))
        self.assertIs(self.engine.calls[0][3], self.engine.calls[1][3])
        self.assertEqual(self.engine.calls[0][3].api_endpoint, "10.20.1.31:6443")
        self.assertEqual(outcome["targetId"], "cp-dr-isolated-01")
        self.assertEqual([row["status"] for row in self.store.list_for_object(
            "cluster-lab-0001", "control-plane", "lab-control-01")], ["succeeded"])

    def test_production_finalizer_is_recorded_as_optional_cleanup_evidence(self):
        self.execution.engine.finalize = lambda _result, _manifest, _target: "cp-cleanup-01"
        outcome = self.execute()
        self.assertEqual(outcome["status"], "succeeded")
        self.assertIn({"checkId": "sensitive-stage-cleanup", "status": "passed",
                       "evidenceId": "cp-cleanup-01"}, outcome["checks"])

    def test_signed_fence_digest_is_recorded_with_successful_api_read_and_write(self):
        self.source_isolation_gate.evidence_id = "fence-" + "a" * 64
        outcome = self.execute()
        self.assertEqual(outcome["status"], "succeeded")
        self.assertIn({"checkId": "source-physical-isolation", "status": "passed",
                       "evidenceId": self.source_isolation_gate.evidence_id}, outcome["checks"])

    def test_preflight_failure_never_calls_mutating_restore(self):
        self.execution.engine = Engine(preflight_error=OperationError(
            "ops.protection.control_plane_target_conflict"))
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "target-conflict"))
        self.assertEqual([call[0] for call in self.execution.engine.calls], ["preflight"])

    def test_missing_registered_target_is_recorded_without_engine_calls(self):
        self.execution.targets = Targets(self.target)
        self.execution.targets.resolve = lambda _target_id: (_ for _ in ()).throw(
            OperationError("ops.protection.reference_missing"))
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "target-unavailable"))
        self.assertEqual(self.engine.calls, [])

    def test_source_and_target_address_aliases_are_rejected_before_engine_preflight(self):
        run_number = [0]
        def next_run_id():
            run_number[0] += 1
            return "restore-run-cp-alias-{}".format(run_number[0])

        for target in (
            replace(self.target, host="10.20.1.23"),
            replace(self.target, api_vip="10.20.1.30"),
            replace(self.target, api_vip="10.20.1.22"),
        ):
            with self.subTest(target=target):
                self.execution.targets = Targets(target)
                self.execution.engine = Engine()
                self.execution.run_id_factory = next_run_id
                outcome = self.execute()
                self.assertEqual((outcome["status"], outcome["errorCode"]),
                                 ("failed", "target-conflict"))
                self.assertEqual(self.execution.engine.calls, [])

    def test_target_dns_or_interface_overlap_probe_fails_before_engine(self):
        self.execution.target_preflight = TargetPreflight(OperationError(
            "ops.protection.control_plane_target_conflict"))
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "target-conflict"))
        self.assertEqual(self.engine.calls, [])

    def test_missing_target_probe_fails_closed_before_engine(self):
        self.execution.target_preflight = None
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "target-unavailable"))
        self.assertEqual(self.engine.calls, [])

    def test_source_isolation_report_must_match_authenticated_archive_topology(self):
        self.execution.source_isolation_gate = SourceIsolationGate()
        self.execution.source_isolation_gate.verify = lambda _point: SimpleNamespace(
            cluster_identity="cluster-lab-0001", api_vip="10.20.1.99", hostname="cp1",
            host_key_fingerprint="SHA256:" + "B" * 43)
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "target-unavailable"))
        self.assertEqual(self.engine.calls, [])

    def test_missing_artifact_verifier_fails_closed_before_target_resolution(self):
        self.execution.artifact_verifier = None
        self.execution.targets.resolve = lambda _target_id: self.fail(
            "target must not be resolved before artifact validation")
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "integrity-failed"))
        self.assertEqual(self.engine.calls, [])

    def test_missing_source_isolation_gate_fails_closed_before_target_resolution(self):
        self.execution.source_isolation_gate = None
        self.execution.targets.resolve = lambda _target_id: self.fail(
            "target must not be resolved without source isolation proof")
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "target-unavailable"))
        self.assertEqual(self.engine.calls, [])

    def test_incomplete_archive_materials_fail_before_source_or_target_probe(self):
        self.execution.artifact_verifier = ArtifactVerifier(OperationError(
            "ops.protection.integrity"))
        self.execution.source_isolation_gate = SourceIsolationGate(error=AssertionError(
            "source probe must follow artifact material validation"))
        self.execution.targets.resolve = lambda _target_id: self.fail(
            "target must not be resolved for an incomplete archive")
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "integrity-failed"))
        self.assertEqual(self.engine.calls, [])

    def test_source_isolation_failure_precedes_target_resolution_and_engine(self):
        self.execution.source_isolation_gate = SourceIsolationGate(OperationError(
            "ops.protection.control_plane_source_isolation"))
        self.execution.targets.resolve = lambda _target_id: self.fail(
            "target must not be resolved after source isolation failure")
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "target-unavailable"))
        self.assertEqual(self.engine.calls, [])

    def test_unknown_remote_restore_result_is_not_reported_as_failure_or_success(self):
        self.execution.engine = Engine(restore_error=OperationError(
            "ops.protection.restore_result_unknown"))
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("outcome-unknown", "result-unconfirmed"))

    def test_incomplete_api_evidence_cannot_be_reported_as_success(self):
        self.execution.verifier = Verifier(checks=[
            {"checkId": "target-api-readable", "status": "passed", "evidenceId": "read-01"},
        ])
        outcome = self.execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "verification-failed"))


if __name__ == "__main__":
    unittest.main()
