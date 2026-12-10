# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import unittest

from scripts.operations.changes.coordinator import managed_map
from scripts.operations.models import OperationError, fingerprint
from scripts.operations.protection import records
from scripts.operations.protection.recovery_point import compare_request, read_manifest


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class RecoveryPointContractTest(unittest.TestCase):
    def setUp(self):
        self.pg, self.control, self.volume = json.loads(
            (EXAMPLES / "recovery-point-manifests.json").read_text())
        self.first, self.retry = json.loads((EXAMPLES / "backup-run-retry.json").read_text())

    def test_consumers_read_three_engine_artifacts(self):
        for row in (self.pg, self.control, self.volume):
            with self.subTest(kind=row["objectKind"]):
                point = read_manifest(row)
                self.assertEqual(point, row)
                self.assertIsNot(point["artifact"], row["artifact"])
        self.assertEqual(self.control["artifact"]["fileName"], "payload.tar.age")
        self.assertEqual(self.volume["artifact"]["backupId"], "backup-lab-01")
        versioned = dict(self.pg, artifact=dict(
            self.pg["artifact"], recoveryKeyRef="age/restore-manager@v3"))
        self.assertEqual(read_manifest(versioned)["artifact"]["recoveryKeyRef"],
                         "age/restore-manager@v3")

    def test_receipt_loss_replay_preserves_publishing_attempt(self):
        point = read_manifest(self.pg)
        self.assertEqual(point["runId"], self.first["runId"])
        self.assertNotEqual(point["runId"], self.retry["runId"])
        self.assertEqual(point["recoveryPointId"], self.retry["recoveryPointId"])
        digest = fingerprint({"format": "pg-custom", "recoveryKeyRef": "lab-key-v1"})
        for run in (self.first, self.retry):
            self.assertEqual(compare_request(point, run, point["targetId"], digest), "replay")

    def test_same_names_in_different_clusters_and_conflicts(self):
        digest = self.pg["parametersSha256"]
        for changes, target, params, result in (
            ({"clusterIdentity": "cluster-lab-0002"}, "offsite-a", digest, "different-request"),
            ({"requestId": "new-request"}, "offsite-a", digest, "different-request"),
            ({"objectId": "new-db"}, "offsite-a", digest, "request-conflict"),
            ({"policyId": "weekly"}, "offsite-a", digest, "request-conflict"),
            ({}, "offsite-b", digest, "request-conflict"),
            ({}, "offsite-a", "0" * 64, "request-conflict"),
        ):
            with self.subTest(changes=changes, target=target, result=result):
                self.assertEqual(compare_request(self.pg, dict(self.retry, **changes), target,
                                                 params), result)

    def test_incomplete_malformed_and_private_artifacts(self):
        file = self.pg["artifact"]
        for changes in (dict(schemaVersion=1), dict(credentials="private"),
                        dict(completedAt=None), dict(dataAt="2027-01-01T00:00:00Z"),
                        dict(artifact=self.volume["artifact"]), dict(parametersSha256="x"),
                        dict(artifact=dict(file, fileName="../backup")),
                        dict(artifact=dict(file, size=True)), dict(artifact=dict(file, sha256="")),
                        dict(artifact=dict(file, password="private"))):
            with self.subTest(fields=list(changes)), self.assertRaises(OperationError):
                read_manifest(dict(self.pg, **changes))
        with self.assertRaises(OperationError):
            read_manifest(dict(self.volume, artifact=file))

    def test_legacy_registration_remains_readable_and_unselectable(self):
        declaration = dict(schemaVersion=1, provider="age-archive",
                           clusterIdentity=self.pg["clusterIdentity"], createdAt=self.pg["dataAt"],
                           objects=[dict(kind="persistentvolumeclaim", name="inventory",
                                         namespace="app", uid="pvc-lab-0001")],
                           artifact=dict(size=256, sha256=self.pg["artifact"]["sha256"]))
        record_id = fingerprint(declaration)
        evidence = dict(integrity="ciphertext-verified", decryption="unverified",
                        restoration="unverified")
        old = dict(schemaVersion=1, id=record_id, declaration=declaration, evidence=evidence)
        stored = managed_map(records.PREFIX + record_id[:24], records.NAMESPACE,
                             {"record": json.dumps(old)})
        self.assertEqual(records.read(stored, declaration["clusterIdentity"]), old)
        with self.assertRaises(OperationError):
            read_manifest(old)
