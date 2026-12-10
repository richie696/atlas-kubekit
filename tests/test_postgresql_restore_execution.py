# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.restore_execution import PostgreSQLRestoreExecution
from scripts.operations.protection.restore_history import SQLiteRestoreOutcomeStore
from scripts.operations.protection.restore_outcome import summarize_outcomes


MANIFESTS = Path(__file__).resolve().parents[1] / "examples" / "recovery-point-manifests.json"


class Engine:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def restore(self, manifest, artifact, target_database):
        self.calls.append((manifest["recoveryPointId"], artifact, target_database))
        if self.error:
            raise self.error
        return {"state": "restored", "targetDatabase": target_database}


class Verifier:
    def __init__(self, checks=None, error=None):
        self.checks = checks or [
            {"checkId": "database-record-match", "status": "passed", "evidenceId": "rows-01"},
            {"checkId": "database-constraints-preserved", "status": "passed",
             "evidenceId": "constraints-01"},
            {"checkId": "database-write", "status": "passed", "evidenceId": "write-01"},
        ]
        self.error = error

    def verify(self, result, manifest, target_database):
        if self.error:
            raise self.error
        return self.checks


class PostgreSQLRestoreExecutionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.home())
        self.store = SQLiteRestoreOutcomeStore(Path(self.temp.name) / "state")
        self.manifest = json.loads(MANIFESTS.read_text())[0]
        self.engine = Engine()
        self.execution = PostgreSQLRestoreExecution(
            self.engine, Verifier(), self.store, clock=lambda: "2026-12-01T02:01:00Z",
            run_id_factory=lambda: "restore-run-test-01",
        )

    def tearDown(self):
        self.temp.cleanup()

    def _execute(self):
        return self.execution.execute(
            self.manifest, "/private/restore/inventory.dump.age",
            restore_request_id="drill-test-01", target_id="isolated-db-01",
            target_database="inventory-restored",
        )

    def test_engine_result_is_success_only_after_all_verification_checks_pass(self):
        outcome = self._execute()
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(len(self.engine.calls), 1)
        rows = self.store.list_for_object("cluster-lab-0001", "postgresql", "inventory-db-01")
        self.assertEqual([row["status"] for row in rows], ["succeeded"])
        summary = summarize_outcomes(rows, "cluster-lab-0001", "postgresql", "inventory-db-01")
        self.assertEqual(summary["latestOutcome"]["restoreRunId"], "restore-run-test-01")
        self.assertEqual(summary["lastSuccessfulOutcome"]["status"], "succeeded")

    def test_invalid_or_failed_verification_never_records_success(self):
        self.execution.verifier = Verifier(checks=[
            {"checkId": "database-record-match", "status": "failed", "evidenceId": "rows-01"}
        ])
        outcome = self._execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "verification-failed"))
        self.assertEqual(outcome["checks"][0]["status"], "failed")
        rows = self.store.list_for_object("cluster-lab-0001", "postgresql", "inventory-db-01")
        self.assertEqual(rows[-1]["status"], "failed")

    def test_incomplete_all_passed_verification_is_failure_and_keeps_partial_evidence(self):
        partial = [{"checkId": "database-record-match", "status": "passed",
                    "evidenceId": "rows-01"}]
        self.execution.verifier = Verifier(checks=partial)
        outcome = self._execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "verification-failed"))
        self.assertEqual(outcome["checks"], partial)

    def test_malformed_check_identifier_becomes_persisted_failure(self):
        self.execution.verifier = Verifier(checks=[
            {"checkId": [], "status": "passed", "evidenceId": None}
        ])
        outcome = self._execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "verification-failed"))
        self.assertEqual(outcome["checks"], [])
        self.assertEqual(self.store.list_for_object(
            "cluster-lab-0001", "postgresql", "inventory-db-01")[-1]["status"], "failed")

    def test_recovery_key_rejection_is_persisted_as_safe_failure_code(self):
        self.execution.engine = Engine(OperationError("ops.protection.recovery_key_rejected"))
        outcome = self._execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "credential-rejected"))
        rows = self.store.list_for_object("cluster-lab-0001", "postgresql", "inventory-db-01")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")

    def test_verifier_error_is_failure_not_an_unverified_success(self):
        self.execution.verifier = Verifier(error=RuntimeError("details must not be persisted"))
        outcome = self._execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("failed", "verification-failed"))
        self.assertNotIn("details", json.dumps(outcome))

    def test_unconfirmed_target_state_is_not_reported_as_failure_or_success(self):
        self.execution.engine = Engine(OperationError("ops.protection.restore_result_unknown"))
        outcome = self._execute()
        self.assertEqual((outcome["status"], outcome["errorCode"]),
                         ("outcome-unknown", "result-unconfirmed"))
        self.assertEqual(self.store.list_for_object(
            "cluster-lab-0001", "postgresql", "inventory-db-01")[0]["status"],
            "outcome-unknown")


if __name__ == "__main__":
    unittest.main()
