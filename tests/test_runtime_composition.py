# SPDX-License-Identifier: MIT
"""P4 composer contract: policy identity and secret boundaries stay explicit."""
from pathlib import Path
import tempfile
import unittest
import copy

from scripts.operations.models import OperationError
from scripts.operations.protection.backup_execution import RunHistory
from scripts.operations.protection.runtime_composition import (
    PolicyBackupRuntime, PreparedBackupEngine,
)
from scripts.operations.protection.scheduler import PolicyRuntimeScheduledBackupExecutor
from tests.test_backup_execution import FakeEngine, FakePublisher, fixtures
from tests.test_runtime_policy import runtime_policy


class _Policies:
    def __init__(self, policy):
        self.policy = policy
        self.calls = []

    def get(self, policy_id, cluster_identity):
        self.calls.append((policy_id, cluster_identity))
        return self.policy


class _EngineProvider:
    def __init__(self, prepared):
        self.prepared = prepared
        self.inputs = []

    def prepare(self, inputs):
        self.inputs.append(inputs)
        return self.prepared


class _Store:
    def __init__(self, target_id):
        self.target_id = target_id


class _StoreFactory:
    def __init__(self, store):
        self.store = store
        self.calls = []

    def create(self, target_id, credential_ref):
        self.calls.append((target_id, credential_ref))
        return self.store


class _PublisherFactory:
    def __init__(self, publisher):
        self.publisher = publisher
        self.stores = []

    def create(self, store):
        self.stores.append(store)
        return self.publisher


class RuntimeCompositionTest(unittest.TestCase):
    def setUp(self):
        self.template_request, self.template, _ = fixtures()
        self.policy = runtime_policy(
            policyId=self.template_request["policyId"],
            clusterIdentity=self.template_request["clusterIdentity"],
            objectId=self.template_request["objectId"],
            objectName=self.template_request["objectName"],
            targetId=self.template_request["targetId"],
        )
        self.policies = _Policies(self.policy)
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.history = RunHistory(Path(self.temporary.name) / "state")
        self.engine = FakeEngine(self.template)
        self.engine_provider = _EngineProvider(PreparedBackupEngine(
            self.engine,
            self.template_request["parametersSha256"],
            self.template_request["engineVersion"],
            self.template_request["formatVersion"],
        ))
        self.store = _Store(self.policy["targetId"])
        self.store_factory = _StoreFactory(self.store)
        self.publisher = FakePublisher()
        self.publisher_factory = _PublisherFactory(self.publisher)
        self.runtime = PolicyBackupRuntime(
            self.policies, self.history, self.engine_provider,
            self.store_factory, self.publisher_factory,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_composes_valid_request_and_never_exposes_target_credentials_to_engine(self):
        result = self.runtime.execute(
            self.policy["clusterIdentity"], self.policy["policyId"],
            self.template_request["requestId"],
        )
        self.assertEqual(result["state"], "published")
        self.assertEqual(self.engine.calls, 1)
        self.assertEqual(self.store_factory.calls, [(
            self.policy["targetId"], self.policy["credentialRef"],
        )])
        self.assertIs(self.publisher_factory.stores[0], self.store)
        self.assertNotIn("credentialRef", self.engine_provider.inputs[0])
        self.assertEqual(self.engine_provider.inputs[0]["recoveryKeyRef"],
                         self.policy["recoveryKeyRef"])

    def test_disabled_or_legacy_policy_rejects_before_provider_or_storage_calls(self):
        for policy in (
            dict(self.policy, enabled=False),
            {key: value for key, value in self.policy.items()
             if key not in ("sourceConfigRef", "recoveryKeyRef")},
        ):
            with self.subTest(schema=policy.get("schemaVersion"), enabled=policy.get("enabled")):
                runtime = PolicyBackupRuntime(
                    _Policies(policy), self.history, self.engine_provider,
                    self.store_factory, self.publisher_factory,
                )
                with self.assertRaises(OperationError):
                    runtime.execute(
                        self.policy["clusterIdentity"], self.policy["policyId"],
                        self.template_request["requestId"],
                    )
        self.assertEqual(self.engine_provider.inputs, [])
        self.assertEqual(self.store_factory.calls, [])
        self.assertEqual(self.engine.calls, 0)

    def test_target_mismatch_rejects_before_p2_engine_execution(self):
        self.store.target_id = "different-target"
        with self.assertRaises(OperationError) as raised:
            self.runtime.execute(
                self.policy["clusterIdentity"], self.policy["policyId"],
                self.template_request["requestId"],
            )
        self.assertEqual(raised.exception.key, "ops.protection.s3_target")
        self.assertEqual(self.engine_provider.inputs, [])
        self.assertEqual(self.engine.calls, 0)

    def test_unexpected_target_provider_error_is_normalized_without_exception_text(self):
        class BrokenStoreFactory:
            def create(self, *_args):
                raise RuntimeError("s3-secret-sentinel https://user:password@example.test")

        runtime = PolicyBackupRuntime(
            self.policies, self.history, self.engine_provider,
            BrokenStoreFactory(), self.publisher_factory,
        )
        with self.assertRaises(OperationError) as raised:
            runtime.execute(self.policy["clusterIdentity"], self.policy["policyId"],
                             self.template_request["requestId"])
        self.assertEqual(raised.exception.key, "ops.protection.s3_unavailable")
        self.assertNotIn("s3-secret-sentinel", str(raised.exception))
        self.assertEqual(self.engine_provider.inputs, [])
        self.assertEqual(self.engine.calls, 0)

    def test_unexpected_engine_provider_error_is_normalized_without_exception_text(self):
        class BrokenEngineProvider:
            def prepare(self, _inputs):
                raise RuntimeError("postgres-secret-sentinel user:password@db")

        runtime = PolicyBackupRuntime(
            self.policies, self.history, BrokenEngineProvider(),
            self.store_factory, self.publisher_factory,
        )
        with self.assertRaises(OperationError) as raised:
            runtime.execute(self.policy["clusterIdentity"], self.policy["policyId"],
                             self.template_request["requestId"])
        self.assertEqual(raised.exception.key, "ops.protection.engine_failed")
        self.assertNotIn("postgres-secret-sentinel", str(raised.exception))
        self.assertEqual(self.engine.calls, 0)

    def test_unexpected_publisher_provider_error_is_normalized_without_exception_text(self):
        class BrokenPublisherFactory:
            def create(self, _store):
                raise RuntimeError("catalog-secret-sentinel access-key")

        runtime = PolicyBackupRuntime(
            self.policies, self.history, self.engine_provider,
            self.store_factory, BrokenPublisherFactory(),
        )
        with self.assertRaises(OperationError) as raised:
            runtime.execute(self.policy["clusterIdentity"], self.policy["policyId"],
                             self.template_request["requestId"])
        self.assertEqual(raised.exception.key, "ops.protection.s3_unavailable")
        self.assertNotIn("catalog-secret-sentinel", str(raised.exception))
        self.assertEqual(self.engine.calls, 0)

    def test_invalid_cluster_identity_rejects_before_policy_lookup(self):
        with self.assertRaises(OperationError):
            self.runtime.execute(
                "not a cluster identity", self.policy["policyId"],
                self.template_request["requestId"],
            )
        self.assertEqual(self.policies.calls, [])
        self.assertEqual(self.engine_provider.inputs, [])
        self.assertEqual(self.store_factory.calls, [])

    def test_scheduler_executes_its_pinned_v1beta2_snapshot_without_rereading_policy(self):
        snapshot = runtime_policy(objectId="snapshot-object", objectName="snapshot-db")

        def execute_snapshot_engine(request, run_id):
            manifest = copy.deepcopy(self.template)
            manifest.update({key: request[key] for key in request if key in manifest})
            manifest["runId"] = run_id
            manifest["recoveryPointId"] = "point-pinned-snapshot"
            return manifest, "test-artifact"

        self.engine.execute = execute_snapshot_engine
        executor = PolicyRuntimeScheduledBackupExecutor(self.runtime)
        result = executor.execute(
            snapshot, "scheduled-pinned-123", "2026-12-04T00:00:00.000000Z",
        )

        self.assertEqual(result["state"], "published")
        self.assertEqual(self.policies.calls, [])
        self.assertEqual(self.engine_provider.inputs[0]["objectId"], "snapshot-object")
        self.assertEqual(self.engine_provider.inputs[0]["objectName"], "snapshot-db")


if __name__ == "__main__":
    unittest.main()
