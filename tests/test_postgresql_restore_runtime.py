# SPDX-License-Identifier: MIT
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.postgresql_restore_runtime import RegisteredPostgreSQLRestoreExecution
from scripts.operations.protection.postgresql_restore_target import PostgreSQLRestoreTarget


class Targets:
    def __init__(self, target=None):
        self.target = target

    def resolve(self, target_id):
        if self.target is None or self.target.restore_target_id != target_id:
            raise OperationError("ops.protection.reference_missing")
        return self.target


class EngineFactory:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return "engine"


class ExecutionFactory:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, *args):
        owner = self

        class Execution:
            def execute(self, manifest, artifact_path, **kwargs):
                owner.calls.append((manifest, artifact_path, kwargs))
                return owner.result

        return Execution()


class RegisteredPostgreSQLRestoreExecutionTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.target = PostgreSQLRestoreTarget(
            "pg-dr-isolated", "pg-dr.internal", 5432,
            "secret://postgresql/dr@v1", "/etc/ssl/certs/test-ca.pem", True,
        )
        self.engine_factory = EngineFactory()
        self.expected = {"status": "outcome-unknown"}
        self.execution_factory = ExecutionFactory(self.expected)
        self.runtime = RegisteredPostgreSQLRestoreExecution(
            Targets(self.target), object(), object(), self.temporary.name,
            object(), object(), engine_factory=self.engine_factory,
            execution_factory=self.execution_factory,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_resolves_only_registered_target_and_passes_tls_binding_into_d2(self):
        manifest, artifact = {"recoveryPointId": "rp-01"}, Path(self.temporary.name) / "point.age"
        result = self.runtime.execute(
            manifest, artifact, restore_request_id="restore-01",
            target_id="pg-dr-isolated", target_database="inventory_restore",
        )
        self.assertIs(result, self.expected)
        args, kwargs = self.engine_factory.calls[0]
        self.assertEqual(args[:3], ("pg-dr.internal", 5432, "secret://postgresql/dr@v1"))
        self.assertEqual(kwargs["tls_ca_path"], "/etc/ssl/certs/test-ca.pem")
        call_manifest, call_artifact, values = self.execution_factory.calls[0]
        self.assertIs(call_manifest, manifest)
        self.assertEqual(call_artifact, artifact)
        self.assertEqual(values, {"restore_request_id": "restore-01",
                                  "target_id": "pg-dr-isolated",
                                  "target_database": "inventory_restore"})

    def test_arbitrary_or_unregistered_target_never_reaches_d2(self):
        runtime = RegisteredPostgreSQLRestoreExecution(
            Targets(), object(), object(), self.temporary.name, object(), object(),
            engine_factory=self.engine_factory, execution_factory=self.execution_factory,
        )
        with self.assertRaises(OperationError):
            runtime.execute({}, Path("/tmp/not-used"), restore_request_id="restore-01",
                            target_id="not-registered", target_database="inventory_restore")
        self.assertEqual(self.engine_factory.calls, [])
        self.assertEqual(self.execution_factory.calls, [])

    def test_missing_target_verification_profile_fails_before_engine_creation(self):
        def no_rules(target):
            raise OperationError("ops.protection.reference_missing")
        runtime = RegisteredPostgreSQLRestoreExecution(
            Targets(self.target), object(), object(), self.temporary.name, object(), object(),
            engine_factory=self.engine_factory, execution_factory=self.execution_factory,
            verifier_factory=no_rules,
        )
        with self.assertRaises(OperationError):
            runtime.execute({}, Path("/tmp/not-used"), restore_request_id="restore-01",
                            target_id="pg-dr-isolated", target_database="inventory_restore")
        self.assertEqual(self.engine_factory.calls, [])
        self.assertEqual(self.execution_factory.calls, [])


if __name__ == "__main__":
    unittest.main()
