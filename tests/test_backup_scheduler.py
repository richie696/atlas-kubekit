# SPDX-License-Identifier: MIT
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.policy import read_policy
from scripts.operations.protection.runtime_policy import read_runtime_policy
from scripts.operations.protection.scheduler import P2ScheduledBackupExecutor, ScheduleStore


ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)


def policy(**changes):
    value = {
        "schemaVersion": "backup-policy/v1beta1",
        "policyId": "nightly-db",
        "clusterIdentity": "cluster-lab-0001",
        "objectKind": "postgresql",
        "objectId": "inventory-db-01",
        "namespace": None,
        "objectName": "inventory",
        "periodSeconds": 60,
        "retentionCount": 7,
        "targetId": "offsite-a",
        "credentialRef": "secret://s3/profile@v1",
        "enabled": True,
    }
    value.update(changes)
    return read_policy(value)


class Executor:
    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.calls = []

    def execute(self, saved_policy, request_id, scheduled_at):
        self.calls.append((saved_policy, request_id, scheduled_at))
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return {"state": "published"}


class BackupSchedulerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(self.temp.cleanup)
        self.store = ScheduleStore(Path(self.temp.name) / "scheduler")

    def test_only_one_policy_occurrence_runs_when_due(self):
        executor = Executor()
        self.assertEqual(self.store.tick([policy()], START, executor), ())
        self.assertEqual(self.store.tick([policy()], START + timedelta(seconds=59), executor), ())
        result = self.store.tick([policy()], START + timedelta(seconds=60), executor)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["state"], "published")
        self.assertEqual(len(executor.calls), 1)
        self.assertEqual(executor.calls[0][2], "2026-12-02T00:01:00.000000Z")
        self.assertEqual(self.store.tick([policy()], START + timedelta(seconds=60), executor), ())
        self.assertIsNone(self.store.rows()[0]["pendingRequestId"])

    def test_runtime_policy_snapshot_and_references_survive_due_schedule_claim(self):
        runtime = policy()
        runtime.update({
            "schemaVersion": "backup-policy/v1beta2",
            "sourceConfigRef": "source://postgresql/inventory@v1",
            "recoveryKeyRef": "age/restore-manager@v1",
        })
        runtime = read_runtime_policy(runtime)
        executor = Executor()
        self.store.tick([runtime], START, executor)
        result = self.store.tick([runtime], START + timedelta(seconds=60), executor)
        self.assertEqual(result[0]["state"], "published")
        self.assertEqual(executor.calls[0][0]["schemaVersion"], "backup-policy/v1beta2")
        self.assertEqual(executor.calls[0][0]["sourceConfigRef"],
                         "source://postgresql/inventory@v1")
        self.assertEqual(executor.calls[0][0]["recoveryKeyRef"],
                         "age/restore-manager@v1")

    def test_failed_or_unconfirmed_occurrence_retries_same_snapshot_and_request_id(self):
        self.store.tick([policy()], START, Executor())
        executor = Executor([RuntimeError("do-not-persist-this"), {"state": "published"}])
        first = self.store.tick([policy()], START + timedelta(seconds=60), executor)
        self.assertEqual(first[0]["state"], "retry-pending")
        self.assertEqual(first[0]["errorCode"], "execution-failed")

        changed = policy(targetId="offsite-b", credentialRef="secret://s3/next@v2")
        second = self.store.tick([changed], START + timedelta(seconds=61), executor)
        self.assertEqual(second[0]["state"], "published")
        self.assertEqual(executor.calls[0][1], executor.calls[1][1])
        self.assertEqual(executor.calls[0][2], executor.calls[1][2])
        self.assertEqual(executor.calls[1][0]["targetId"], "offsite-a")
        self.assertNotIn("do-not-persist-this", self.store.path.read_bytes().decode("latin1"))
        self.assertIsNone(self.store.rows()[0]["pendingRequestId"])

    def test_restart_retries_pending_occurrence_without_creating_another_plan(self):
        self.store.tick([policy()], START, Executor())
        first_executor = Executor([{"state": "publication-unknown"}])
        first = self.store.tick([policy()], START + timedelta(seconds=60), first_executor)
        self.assertEqual(first[0]["state"], "retry-pending")
        original_request_id = first[0]["requestId"]

        restarted = ScheduleStore(self.store.directory)
        next_executor = Executor()
        result = restarted.tick([policy()], START + timedelta(seconds=120), next_executor)
        self.assertEqual(result[0]["requestId"], original_request_id)
        self.assertEqual(len(restarted.rows()), 1)
        self.assertEqual(next_executor.calls[0][1], original_request_id)

    def test_late_scheduler_coalesces_missed_periods_into_one_attempt(self):
        self.store.reconcile([policy()], START)
        executor = Executor()
        result = self.store.tick([policy()], START + timedelta(seconds=301), executor)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["scheduledAt"], "2026-12-02T00:01:00.000000Z")
        self.assertEqual(self.store.rows()[0]["nextDueAt"], "2026-12-02T00:06:00.000000Z")
        self.assertEqual(len(executor.calls), 1)

    def test_longest_policy_period_fires_only_at_its_exact_utc_boundary(self):
        long_policy = policy(periodSeconds=365 * 24 * 60 * 60)
        executor = Executor()
        self.store.reconcile([long_policy], START)
        self.assertEqual(self.store.tick(
            [long_policy], START + timedelta(days=365) - timedelta(microseconds=1), executor
        ), ())
        result = self.store.tick(
            [long_policy], START + timedelta(days=365), executor
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["scheduledAt"], "2027-12-02T00:00:00.000000Z")
        self.assertEqual(len(executor.calls), 1)

    def test_clock_rollback_after_claim_does_not_duplicate_or_rewind_schedule(self):
        executor = Executor([{"state": "publication-unknown"}, {"state": "published"}])
        self.store.reconcile([policy()], START)
        first = self.store.tick([policy()], START + timedelta(seconds=180), executor)
        self.assertEqual(first[0]["state"], "retry-pending")
        scheduled_at = first[0]["scheduledAt"]
        next_due = self.store.rows()[0]["nextDueAt"]

        # A clock correction before the next due time may retry the existing
        # logical occurrence, but must not create a second occurrence.
        retry = self.store.tick([policy()], START + timedelta(seconds=60), executor)
        self.assertEqual(len(retry), 1)
        self.assertEqual(retry[0]["scheduledAt"], scheduled_at)
        self.assertEqual(len(executor.calls), 2)
        self.assertEqual(self.store.rows()[0]["nextDueAt"], next_due)

    def test_tick_rejects_non_utc_clock_without_mutating_schedule(self):
        self.store.reconcile([policy()], START)
        before = self.store.rows()
        with self.assertRaises(OperationError):
            self.store.tick([policy()], START.astimezone(timezone(timedelta(hours=8))), Executor())
        self.assertEqual(self.store.rows(), before)

    def test_pause_and_resume_keep_one_plan_and_reset_next_due(self):
        executor = Executor()
        self.store.reconcile([policy()], START)
        paused = policy(enabled=False)
        result = self.store.tick([paused], START + timedelta(seconds=600), executor)
        self.assertEqual(result, ())
        self.assertEqual(len(self.store.rows()), 1)
        self.assertFalse(self.store.rows()[0]["enabled"])

        resumed_at = START + timedelta(seconds=700)
        self.store.reconcile([policy()], resumed_at)
        row = self.store.rows()[0]
        self.assertTrue(row["enabled"])
        self.assertEqual(row["nextDueAt"], "2026-12-02T00:12:40.000000Z")

    def test_removed_policy_is_paused_without_deleting_pending_evidence(self):
        self.store.tick([policy()], START, Executor())
        executor = Executor([RuntimeError("transient")])
        self.store.tick([policy()], START + timedelta(seconds=60), executor)
        request_id = self.store.rows()[0]["pendingRequestId"]
        self.store.reconcile([], START + timedelta(seconds=61))
        row = self.store.rows()[0]
        self.assertFalse(row["enabled"])
        self.assertEqual(row["pendingRequestId"], request_id)

    def test_invalid_or_duplicate_policy_batch_is_rejected_without_changes(self):
        self.store.reconcile([policy()], START)
        with self.assertRaises(OperationError):
            self.store.reconcile([policy(), policy()], START + timedelta(seconds=1))
        self.assertEqual(len(self.store.rows()), 1)
        self.assertTrue(self.store.rows()[0]["enabled"])

    def test_same_policy_id_schedules_independently_per_cluster(self):
        first = policy()
        second = policy(clusterIdentity="cluster-lab-0002", objectId="inventory-db-02")
        self.store.reconcile([first, second], START)
        rows = self.store.rows()
        self.assertEqual({row["clusterIdentity"] for row in rows},
                         {"cluster-lab-0001", "cluster-lab-0002"})
        executor = Executor()
        results = self.store.tick([first, second], START + timedelta(seconds=60), executor)
        self.assertEqual(len(results), 2)
        self.assertEqual({result["clusterIdentity"] for result in results},
                         {"cluster-lab-0001", "cluster-lab-0002"})
        self.assertEqual(len({result["requestId"] for result in results}), 2)
        self.assertEqual(len(self.store.rows()), 2)

    def test_pausing_one_cluster_does_not_pause_same_named_policy_in_another(self):
        first = policy()
        second = policy(clusterIdentity="cluster-lab-0002", objectId="inventory-db-02")
        self.store.reconcile([first, second], START)
        paused_second = policy(clusterIdentity="cluster-lab-0002", objectId="inventory-db-02",
                               enabled=False)
        self.store.reconcile([first, paused_second], START + timedelta(seconds=1))
        rows = {row["clusterIdentity"]: row for row in self.store.rows()}
        self.assertTrue(rows["cluster-lab-0001"]["enabled"])
        self.assertFalse(rows["cluster-lab-0002"]["enabled"])

    def test_legacy_schedule_database_migrates_composite_identity_and_pending_state(self):
        directory = Path(self.temp.name) / "legacy-scheduler"
        directory.mkdir(mode=0o700)
        database = directory / "backup-schedules.sqlite"
        saved_policy = policy()
        scheduled_at = "2026-12-02T00:01:00.000000Z"
        with sqlite3.connect(database) as connection:
            connection.execute("""CREATE TABLE policy_schedules (
                policy_id TEXT PRIMARY KEY,
                policy_json TEXT NOT NULL,
                period_seconds INTEGER NOT NULL,
                enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
                next_due_at TEXT NOT NULL,
                pending_request_id TEXT,
                pending_scheduled_at TEXT,
                pending_policy_json TEXT,
                CHECK ((pending_request_id IS NULL AND pending_scheduled_at IS NULL
                        AND pending_policy_json IS NULL) OR
                       (pending_request_id IS NOT NULL AND pending_scheduled_at IS NOT NULL
                        AND pending_policy_json IS NOT NULL))
            )""")
            connection.execute(
                "INSERT INTO policy_schedules VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (saved_policy["policyId"], json.dumps(saved_policy), saved_policy["periodSeconds"],
                 1, "2026-12-02T00:02:00.000000Z", "scheduled-legacy-request", scheduled_at,
                 json.dumps(saved_policy)),
            )
        database.chmod(0o600)
        migrated = ScheduleStore(directory)
        row, = migrated.rows()
        self.assertEqual(row["clusterIdentity"], "cluster-lab-0001")
        self.assertEqual(row["policyId"], "nightly-db")
        self.assertEqual(row["pendingRequestId"], "scheduled-legacy-request")
        self.assertEqual(row["pendingScheduledAt"], scheduled_at)
        with sqlite3.connect(database) as connection:
            primary_key = [column[1] for column in sorted(
                (column for column in connection.execute("PRAGMA table_info(policy_schedules)")
                 if column[5]), key=lambda column: column[5]
            )]
        self.assertEqual(primary_key, ["cluster_identity", "policy_id"])

    def test_p2_adapter_checks_factory_request_against_policy_before_execution(self):
        class Coordinator:
            def __init__(inner):
                inner.requests = []

            def execute(inner, request_value):
                inner.requests.append(request_value)
                return {"state": "published"}

        class Factory:
            def __init__(inner, **changes):
                inner.changes = changes

            def build(inner, saved_policy, request_id, scheduled_at):
                source = json.loads((ROOT / "examples/recovery-point-manifests.json").read_text())[0]
                result = {key: source[key] for key in (
                    "clusterIdentity", "policyId", "requestId", "objectKind", "objectId",
                    "namespace", "objectName", "targetId", "parametersSha256", "engineVersion",
                    "formatVersion",
                )}
                result.update(
                    clusterIdentity=saved_policy["clusterIdentity"],
                    policyId=saved_policy["policyId"],
                    requestId=request_id,
                    objectKind=saved_policy["objectKind"],
                    objectId=saved_policy["objectId"],
                    namespace=saved_policy["namespace"],
                    objectName=saved_policy["objectName"],
                    targetId=saved_policy["targetId"],
                )
                result.update(inner.changes)
                return result

        coordinator = Coordinator()
        adapter = P2ScheduledBackupExecutor(coordinator, Factory())
        saved = policy()
        outcome = adapter.execute(saved, "scheduled-example", "2026-12-02T00:01:00Z")
        self.assertEqual(outcome["state"], "published")
        self.assertEqual(coordinator.requests[0]["requestId"], "scheduled-example")

        wrong = P2ScheduledBackupExecutor(coordinator, Factory(targetId="wrong-target"))
        with self.assertRaises(OperationError):
            wrong.execute(saved, "scheduled-conflict", "2026-12-02T00:02:00Z")
        self.assertEqual(len(coordinator.requests), 1)


if __name__ == "__main__":
    unittest.main()
