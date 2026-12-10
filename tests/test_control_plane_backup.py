# SPDX-License-Identifier: MIT
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_backup import (
    FORMAT_VERSION, ControlPlaneBackupEngine, parameters_sha256,
)
from scripts.operations.protection.backup_execution import read_request
from scripts.operations.protection.backup_execution import BackupExecution
from scripts.operations.protection.run_history import RunHistory


ROOT = Path(__file__).resolve().parents[1]
RECIPIENT = "age1" + "q" * 58
CLUSTER = "cluster-lab-0001"
RECOVERY_KEY = "control-plane-key-v1"


def request(**changes):
    value = {
        "clusterIdentity": CLUSTER,
        "policyId": "cp-nightly",
        "requestId": "request-01",
        "objectKind": "control-plane",
        "objectId": "primary-control-plane",
        "namespace": None,
        "objectName": "primary",
        "targetId": "offsite-a",
        "parametersSha256": parameters_sha256(RECOVERY_KEY),
        "engineVersion": "etcd-3-6-1",
        "formatVersion": FORMAT_VERSION,
    }
    value.update(changes)
    return read_request(value)


class Recipients:
    def __init__(self, value=RECIPIENT, error=None):
        self.value, self.error, self.references = value, error, []

    def resolve(self, recovery_key_ref):
        self.references.append(recovery_key_ref)
        if self.error:
            raise self.error
        return self.value


class ControlPlaneBackupEngineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.artifact_root = self.root / "artifacts"
        self.recipients = Recipients()
        self.engine = ControlPlaneBackupEngine(
            self.artifact_root, RECOVERY_KEY, self.recipients,
            facts_provider=lambda: {"role": "cp", "identityFingerprint": "node-fingerprint",
                                    "versions": {"kubernetes": "v1.33.2"}},
            clock=lambda: "2026-12-02T01:02:03.000000Z",
        )

    def write_legacy_artifact(self, output, *, scope="control-plane", cluster=CLUSTER,
                              run_id="run-01", symlink=False):
        output = Path(output)
        output.mkdir(mode=0o700)
        encrypted = self.root / "encrypted.age"
        encrypted.write_bytes(b"encrypted-control-plane-fixture")
        if symlink:
            (output / "payload.tar.age").symlink_to(encrypted)
        else:
            (output / "payload.tar.age").write_bytes(encrypted.read_bytes())
            encrypted.unlink()
        payload_path = output / "payload.tar.age"
        payload = {
            "name": payload_path.name,
            "size": payload_path.stat().st_size,
            "sha256": hashlib.sha256(payload_path.read_bytes()).hexdigest(),
        }
        (output / "backup.json").write_text(json.dumps({
            "schemaVersion": 1,
            "runId": run_id,
            "toolVersion": "etcd-3-6-1",
            "createdAt": "2026-12-02T01:02:03.000000Z",
            "sourceFingerprint": "node-fingerprint",
            "scope": scope,
            "clusterIdentity": cluster,
            "payload": payload,
            "coverage": {"configuration": True, "etcd": True,
                         "volumes": False, "applications": False},
        }))

    def execute_with_legacy_backup(self, req, *, cluster=CLUSTER, symlink=False):
        def create_backup(output, **kwargs):
            self.assertEqual(kwargs["scope"], "control-plane")
            self.assertEqual(kwargs["facts"]["versions"]["kubernetes"], "v1.33.2")
            self.assertEqual(kwargs["recipient"], RECIPIENT)
            self.assertEqual(kwargs["run_id"], "run-01")
            destination = Path(output) / "backup-run-01"
            self.write_legacy_artifact(destination, cluster=cluster, symlink=symlink)
            return destination, object()

        with (patch("scripts.operations.protection.control_plane_backup.backup.cluster_identity",
                    return_value=cluster),
              patch("scripts.operations.protection.control_plane_backup.backup.ensure_etcd_tools"),
              patch("scripts.operations.protection.control_plane_backup.backup.etcd_version",
                    return_value="3.6.1"),
              patch("scripts.operations.protection.control_plane_backup.backup.create_backup",
                    side_effect=create_backup)):
            return self.engine.execute(req, "run-01")

    def test_converts_verified_control_plane_envelope_to_k1p_manifest(self):
        manifest, artifact = self.execute_with_legacy_backup(request())
        self.assertEqual(manifest["objectKind"], "control-plane")
        self.assertEqual(manifest["artifact"]["recoveryKeyRef"], RECOVERY_KEY)
        self.assertEqual(manifest["artifact"]["fileName"], "payload.tar.age")
        self.assertEqual(manifest["artifact"]["sha256"], hashlib.sha256(artifact.read_bytes()).hexdigest())
        self.assertEqual((manifest["engineVersion"], manifest["formatVersion"]),
                         ("etcd-3-6-1", FORMAT_VERSION))
        self.assertEqual(self.recipients.references, [RECOVERY_KEY])

    def test_versioned_key_reference_is_supported_by_backup_request(self):
        key_ref = "age/control-plane@v4"
        self.assertNotEqual(parameters_sha256(key_ref), parameters_sha256(RECOVERY_KEY))

    def test_missing_source_kubernetes_version_stops_before_snapshot_creation(self):
        self.engine.facts_provider = lambda: {
            "role": "cp", "identityFingerprint": "node-fingerprint",
        }
        with patch("scripts.operations.protection.control_plane_backup.backup.cluster_identity",
                   return_value=CLUSTER), patch(
            "scripts.operations.protection.control_plane_backup.backup.ensure_etcd_tools"), patch(
            "scripts.operations.protection.control_plane_backup.backup.etcd_version",
            return_value="3.6.1"), patch(
            "scripts.operations.protection.control_plane_backup.backup.create_backup") as create:
            with self.assertRaises(OperationError):
                self.engine.execute(request(), "run-01")
        create.assert_not_called()

    def test_rejects_wrong_request_identity_or_engine_version_before_publication(self):
        with patch("scripts.operations.protection.control_plane_backup.backup.create_backup") as create:
            with patch("scripts.operations.protection.control_plane_backup.backup.cluster_identity",
                       return_value="another-cluster"):
                with self.assertRaises(OperationError) as error:
                    self.engine.execute(request(), "run-01")
            self.assertEqual(error.exception.key, "ops.protection.request_conflict")
            create.assert_not_called()

    def test_rejects_malformed_request_before_resolving_keys_or_creating_backup(self):
        malformed = request()
        malformed["unexpected"] = "must-not-be-ignored"
        with patch("scripts.operations.protection.control_plane_backup.backup.create_backup") as create:
            with self.assertRaises(OperationError) as error:
                self.engine.execute(malformed, "run-01")
        self.assertEqual(error.exception.key, "ops.protection.invalid")
        self.assertEqual(self.recipients.references, [])
        create.assert_not_called()

        with patch("scripts.operations.protection.control_plane_backup.backup.create_backup") as create:
            with patch("scripts.operations.protection.control_plane_backup.backup.cluster_identity",
                       return_value=CLUSTER), patch(
                "scripts.operations.protection.control_plane_backup.backup.ensure_etcd_tools",
            ), patch(
                "scripts.operations.protection.control_plane_backup.backup.etcd_version",
                return_value="3.6.2",
            ):
                with self.assertRaises(OperationError) as error:
                    self.engine.execute(request(), "run-01")
            self.assertEqual(error.exception.key, "ops.protection.request_conflict")
            create.assert_not_called()

    def test_rejects_recipient_resolution_failure_without_exposing_detail(self):
        self.engine.recipients = Recipients(error=RuntimeError("private resolver detail"))
        with patch("scripts.operations.protection.control_plane_backup.backup.create_backup") as create:
            with self.assertRaises(OperationError) as error:
                self.engine.execute(request(), "run-01")
        self.assertEqual(error.exception.key, "ops.protection.control_plane_config")
        self.assertNotIn("private resolver detail", str(error.exception))
        create.assert_not_called()

    def test_rejects_artifact_symlink_and_wrong_local_cluster(self):
        with self.assertRaises(OperationError) as error:
            self.execute_with_legacy_backup(request(), symlink=True)
        self.assertEqual(error.exception.key, "ops.error.integrity")

        with self.assertRaises(OperationError) as error:
            self.execute_with_legacy_backup(request(), cluster="other-cluster")
        self.assertEqual(error.exception.key, "ops.protection.request_conflict")

    def test_adapter_composes_with_p2_and_publishes_one_valid_recovery_point(self):
        class Publisher:
            def __init__(inner):
                inner.marker = None

            def find(inner, cluster_identity, request_id):
                return inner.marker

            def publish(inner, manifest, attempt, artifact):
                self.assertTrue(Path(artifact).is_file())
                inner.marker = manifest
                return "published", manifest

        def create_backup(output, **kwargs):
            destination = Path(output) / ("backup-" + kwargs["run_id"])
            self.write_legacy_artifact(destination, run_id=kwargs["run_id"])
            return destination, object()

        req = request()
        publisher = Publisher()
        coordinator = BackupExecution(
            RunHistory(self.root / "history"), self.engine, publisher,
        )
        with (patch("scripts.operations.protection.control_plane_backup.backup.cluster_identity",
                    return_value=CLUSTER),
              patch("scripts.operations.protection.control_plane_backup.backup.ensure_etcd_tools"),
              patch("scripts.operations.protection.control_plane_backup.backup.etcd_version",
                    return_value="3.6.1"),
              patch("scripts.operations.protection.control_plane_backup.backup.create_backup",
                    side_effect=create_backup)):
            result = coordinator.execute(req)
        self.assertEqual(result["state"], "published")
        self.assertEqual(result["record"]["status"], "published")
        self.assertEqual(result["recoveryPoint"]["objectKind"], "control-plane")
        self.assertEqual(publisher.marker["requestId"], req["requestId"])

    def test_prepares_etcd_tools_before_reading_version_and_creating_backup(self):
        events = []

        def create_backup(output, **kwargs):
            events.append("create")
            destination = Path(output) / "backup-run-01"
            self.write_legacy_artifact(destination)
            return destination, object()

        with (patch("scripts.operations.protection.control_plane_backup.backup.cluster_identity",
                    return_value=CLUSTER),
              patch("scripts.operations.protection.control_plane_backup.backup.ensure_etcd_tools",
                    side_effect=lambda: events.append("prepare")),
              patch("scripts.operations.protection.control_plane_backup.backup.etcd_version",
                    side_effect=lambda: (events.append("version"), "3.6.1")[1]),
              patch("scripts.operations.protection.control_plane_backup.backup.create_backup",
                    side_effect=create_backup)):
            self.engine.execute(request(), "run-01")

        self.assertEqual(events, ["prepare", "version", "create"])


if __name__ == "__main__":
    unittest.main()
