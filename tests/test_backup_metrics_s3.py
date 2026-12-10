# SPDX-License-Identifier: MIT
"""K1-P S3 adapter tests for the M1 recovery-point reader port."""
import json
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.backup_metrics import collect_protection_status
from scripts.operations.protection.object_store import ObjectStoreError, StoredObject
from scripts.operations.protection.s3_metrics_reader import S3RecoveryPointReader


CLUSTER = "cluster-lab-0001"


def policy(policy_id="nightly", target_id="offsite-a"):
    return {
        "schemaVersion": "backup-policy/v1beta1", "policyId": policy_id,
        "clusterIdentity": CLUSTER, "objectKind": "postgresql", "objectId": "inventory-db-01",
        "namespace": None, "objectName": "inventory", "periodSeconds": 3600,
        "retentionCount": 4, "targetId": target_id,
        "credentialRef": "secret://ops/s3@v1", "enabled": True,
    }


def manifest(policy_id="nightly", *, object_id="inventory-db-01", target_id="offsite-a"):
    request_id = "request-" + policy_id
    run_id = "run-" + policy_id
    return {
        "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": "point-" + policy_id,
        "clusterIdentity": CLUSTER, "objectKind": "postgresql", "namespace": None,
        "objectName": "inventory", "objectId": object_id, "policyId": policy_id,
        "requestId": request_id, "runId": run_id, "targetId": target_id,
        "parametersSha256": "a" * 64, "engineVersion": "postgresql-16.15",
        "formatVersion": "pg-custom-1", "dataAt": "2026-12-02T00:00:00Z",
        "completedAt": "2026-12-02T00:01:00Z", "artifact": {
            "fileName": "inventory.dump.age", "size": 256, "sha256": "b" * 64,
            "encryption": "age", "recoveryKeyRef": "key-v1",
        },
    }


class MemoryStore:
    def __init__(self, target_id):
        self.target_id = target_id
        self.markers = {}
        self.list_calls = 0

    def add(self, point):
        key = f"requests/{point['clusterIdentity']}/{point['requestId']}.json"
        self.markers[key] = json.dumps(point).encode("utf-8")

    def list(self, prefix, continuation_token=None):
        self.list_calls += 1
        keys = sorted(key for key in self.markers if key.startswith(prefix))
        return tuple(StoredObject(key, len(self.markers[key]), "") for key in keys), None

    def get(self, key):
        try:
            return self.markers[key]
        except KeyError:
            raise ObjectStoreError(404, "not-found") from None


class BackupMetricsS3ReaderTest(unittest.TestCase):
    def test_reader_scopes_points_to_policy_when_bucket_has_multiple_policies(self):
        store = MemoryStore("offsite-a")
        store.add(manifest("nightly"))
        store.add(manifest("hourly"))
        requests = []
        reader = S3RecoveryPointReader(lambda item: requests.append(item["policyId"]) or store)

        points = reader.list_for_policy(policy("nightly"))

        self.assertEqual([item["recoveryPointId"] for item in points], ["point-nightly"])
        self.assertEqual(requests, ["nightly"])
        self.assertEqual(store.list_calls, 1)

    def test_wrong_target_store_is_rejected_before_remote_listing(self):
        store = MemoryStore("different-target")
        reader = S3RecoveryPointReader(lambda _item: store)

        with self.assertRaises(OperationError) as caught:
            reader.list_for_policy(policy())

        self.assertEqual(caught.exception.key, "ops.protection.s3_target")
        self.assertEqual(store.list_calls, 0)

    def test_same_policy_source_identity_mismatch_is_not_filtered_away(self):
        store = MemoryStore("offsite-a")
        store.add(manifest(object_id="recreated-database"))
        reader = S3RecoveryPointReader(lambda _item: store)

        class Policies:
            def list(self):
                return [policy()]

        class Runs:
            def list_all(self):
                return []

        class Outcomes:
            def list_all(self):
                return []

        with self.assertRaises(OperationError):
            collect_protection_status(Policies(), Runs(), reader, Outcomes())

    def test_reader_requires_a_store_factory(self):
        with self.assertRaises(OperationError):
            S3RecoveryPointReader(None)


if __name__ == "__main__":
    unittest.main()
