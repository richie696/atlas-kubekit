# SPDX-License-Identifier: MIT
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.restore_history import SQLiteRestoreOutcomeStore
from scripts.operations.protection.restore_outcome import summarize_outcomes


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "restore-outcomes.json"


class RestoreOutcomeHistoryTest(unittest.TestCase):
    def setUp(self):
        # The production private-directory guard rejects symlinked macOS /var paths.
        self.temp = tempfile.TemporaryDirectory(dir=Path.home())
        self.root = Path(self.temp.name) / "state"
        self.store = SQLiteRestoreOutcomeStore(self.root)
        self.success, self.failure = json.loads(EXAMPLE.read_text())

    def tearDown(self):
        self.temp.cleanup()

    def test_persists_latest_failure_and_last_success_by_cluster_identity(self):
        self.assertTrue(self.store.write(self.success))
        self.assertTrue(self.store.write(self.failure))
        other_cluster = {**self.success, "clusterIdentity": "cluster-lab-0002",
                         "restoreRequestId": "drill-other", "restoreRunId": "run-other"}
        self.store.write(other_cluster)
        summary = summarize_outcomes(
            self.store.list_for_object("cluster-lab-0001", "postgresql", "inventory-db-01"),
            "cluster-lab-0001", "postgresql", "inventory-db-01",
        )
        self.assertEqual(len(self.store.list_all()), 3)
        self.assertEqual(summary["latestOutcome"]["restoreRunId"], "restore-run-02")
        self.assertEqual(summary["latestOutcome"]["status"], "failed")
        self.assertEqual(summary["lastSuccessfulOutcome"]["restoreRunId"], "restore-run-01")
        self.assertEqual(os.stat(self.store.path).st_mode & 0o777, 0o600)

    def test_write_is_idempotent_and_running_can_transition_once(self):
        running = {**self.failure, "status": "running", "endedAt": None,
                   "errorCode": None, "checks": []}
        self.assertTrue(self.store.write(running))
        self.assertFalse(self.store.write(running))
        completed = {**running, "status": "succeeded", "endedAt": "2026-12-01T02:01:10Z",
                     "checks": [
                         {"checkId": "database-record-match", "status": "passed",
                          "evidenceId": "evidence-restore-01"},
                         {"checkId": "database-constraints-preserved", "status": "passed",
                          "evidenceId": "evidence-constraints-01"},
                         {"checkId": "database-write", "status": "passed",
                          "evidenceId": "evidence-write-01"},
                     ]}
        self.assertFalse(self.store.write(completed))
        self.assertFalse(self.store.write(completed))
        with self.assertRaises(OperationError):
            self.store.write({**completed, "targetId": "different-target"})

    def test_running_record_cannot_be_rewritten_before_terminal_transition(self):
        running = {**self.failure, "status": "running", "endedAt": None,
                   "errorCode": None, "checks": []}
        self.assertTrue(self.store.write(running))
        changed = {**running, "checks": [{"checkId": "database-record-match",
                                           "status": "passed", "evidenceId": "rows-01"}]}
        with self.assertRaises(OperationError):
            self.store.write(changed)
        self.assertEqual(self.store.list_all(), (running,))

    def test_terminal_record_cannot_be_rewritten_through_mutable_fields(self):
        self.assertTrue(self.store.write(self.success))
        changed_evidence = {**self.success, "endedAt": "2026-11-30T02:02:10Z",
                            "checks": [{**self.success["checks"][0],
                                        "evidenceId": "different-evidence"},
                                       *self.success["checks"][1:]]}
        with self.assertRaises(OperationError):
            self.store.write(changed_evidence)
        failed_reclassification = {**self.success, "status": "failed",
                                   "errorCode": "verification-failed"}
        with self.assertRaises(OperationError):
            self.store.write(failed_reclassification)
        self.assertEqual(self.store.list_all(), (self.success,))

    def test_concurrent_replay_creates_only_one_history_row(self):
        stores = (self.store, SQLiteRestoreOutcomeStore(self.root))
        with ThreadPoolExecutor(max_workers=2) as pool:
            created = list(pool.map(lambda store: store.write(self.success), stores))
        self.assertEqual(sum(created), 1)
        self.assertEqual(len(self.store.list_for_object(
            "cluster-lab-0001", "postgresql", "inventory-db-01")), 1)

    def test_symlinked_database_path_is_rejected(self):
        link = Path(self.temp.name) / "linked-state"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OperationError):
            SQLiteRestoreOutcomeStore(link)

    def test_object_history_rejects_invalid_source_identity_filters(self):
        for identity in (
            ("bad_cluster", "postgresql", "inventory-db-01"),
            ("cluster-lab-0001", "unknown", "inventory-db-01"),
            ("cluster-lab-0001", "persistentvolumeclaim", "bad"),
        ):
            with self.subTest(identity=identity), self.assertRaises(OperationError):
                self.store.list_for_object(*identity)

    def test_index_corruption_cannot_misattribute_history_to_another_cluster(self):
        self.store.write(self.success)
        with sqlite3.connect(self.store.path) as connection:
            connection.execute(
                "UPDATE restore_outcomes SET cluster_identity=?",
                ("cluster-lab-0002",),
            )
        with self.assertRaises(OperationError):
            self.store.list_for_object(
                "cluster-lab-0002", "postgresql", "inventory-db-01"
            )
        with self.assertRaises(OperationError):
            self.store.list_all()

    def test_same_named_pvcs_in_different_namespaces_have_separate_histories(self):
        first = {**self.success, "objectKind": "persistentvolumeclaim",
                 "objectId": "11111111-1111-4111-8111-111111111111",
                 "namespace": "team-a", "objectName": "data",
                 "checks": [
                     {"checkId": "file-content-match", "status": "passed", "evidenceId": None},
                     {"checkId": "file-write", "status": "passed", "evidenceId": None},
                 ]}
        second = {**first, "objectId": "22222222-2222-4222-8222-222222222222",
                  "namespace": "team-b", "restoreRequestId": "restore-other",
                  "restoreRunId": "restore-run-other"}
        self.store.write(first)
        self.store.write(second)
        rows = self.store.list_for_object(
            "cluster-lab-0001", "persistentvolumeclaim", first["objectId"]
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["namespace"], "team-a")


if __name__ == "__main__":
    unittest.main()
