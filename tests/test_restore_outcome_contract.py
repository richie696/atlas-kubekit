# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.restore_outcome import read_outcome, summarize_outcomes


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "restore-outcomes.json"


class RestoreOutcomeContractTest(unittest.TestCase):
    def setUp(self):
        self.success, self.failure = json.loads(EXAMPLE.read_text())

    def test_latest_failure_does_not_hide_last_successful_evidence(self):
        summary = summarize_outcomes(
            [self.success, self.failure],
            "cluster-lab-0001",
            "postgresql",
            "inventory-db-01",
        )
        self.assertEqual(summary["latestOutcome"]["restoreRunId"], "restore-run-02")
        self.assertEqual(summary["latestOutcome"]["status"], "failed")
        self.assertEqual(summary["lastSuccessfulOutcome"]["restoreRunId"], "restore-run-01")
        self.assertEqual(summary["lastSuccessfulOutcome"]["checks"][0]["evidenceId"],
                         "evidence-row-count-01")

    def test_summaries_are_scoped_to_cluster_and_source_object(self):
        other = {**self.success, "clusterIdentity": "cluster-lab-0002"}
        summary = summarize_outcomes(
            [self.success, other], "cluster-lab-0001", "postgresql", "inventory-db-01"
        )
        self.assertEqual(summary["latestOutcome"]["clusterIdentity"], "cluster-lab-0001")
        missing = summarize_outcomes([], "cluster-lab-0001", "postgresql", "inventory-db-01")
        self.assertIsNone(missing["latestOutcome"])
        self.assertIsNone(missing["lastSuccessfulOutcome"])

    def test_same_named_pvcs_in_different_namespaces_are_scoped_by_uid(self):
        first = {**self.success, "objectKind": "persistentvolumeclaim",
                 "objectId": "11111111-1111-4111-8111-111111111111",
                 "namespace": "team-a", "objectName": "data"}
        second = {**first, "objectId": "22222222-2222-4222-8222-222222222222",
                  "namespace": "team-b", "restoreRunId": "restore-run-other"}
        summary = summarize_outcomes(
            [first, second], "cluster-lab-0001", "persistentvolumeclaim", first["objectId"]
        )
        self.assertEqual(summary["latestOutcome"]["namespace"], "team-a")
        self.assertEqual(summary["latestOutcome"]["objectId"], first["objectId"])

    def test_running_and_unknown_results_remain_non_success(self):
        for fields in (
            dict(status="running", endedAt=None, errorCode=None, checks=[]),
            dict(status="outcome-unknown", errorCode="result-unconfirmed"),
        ):
            row = {**self.failure, **fields}
            self.assertEqual(read_outcome(row)["status"], fields["status"])

    def test_rejects_invalid_state_checks_and_private_fields(self):
        for fields in (
            dict(status="failed", errorCode="raw remote exception"),
            dict(status="outcome-unknown", errorCode="target-unavailable"),
            dict(status="running", endedAt="2026-12-01T02:00:01Z"),
            dict(checks=[{"checkId": "database-write", "status": "passed", "evidenceId": None},
                         {"checkId": "database-write", "status": "passed", "evidenceId": None}]),
            dict(checks=[{"checkId": "database-write", "status": "passed",
                          "evidenceId": "https://internal.example/secret"}]),
            dict(checks=[{"checkId": [], "status": "passed", "evidenceId": None}]),
            dict(status="failed", errorCode=[]),
            dict(password="private"),
        ):
            with self.subTest(fields=tuple(fields)), self.assertRaises(OperationError):
                read_outcome({**self.success, **fields})

    def test_summary_rejects_invalid_source_identity_filters(self):
        for identity in (
            ("bad_cluster", "postgresql", "inventory-db-01"),
            ("cluster-lab-0001", "unknown", "inventory-db-01"),
            ("cluster-lab-0001", "persistentvolumeclaim", "bad"),
        ):
            with self.subTest(identity=identity), self.assertRaises(OperationError):
                summarize_outcomes([self.success], *identity)


if __name__ == "__main__":
    unittest.main()
