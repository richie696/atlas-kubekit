# SPDX-License-Identifier: MIT
import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.backup_execution import (
    BackupExecution, RunHistory, _failure_code, _record, read_request,
)


ROOT = Path(__file__).resolve().parents[1]
SECRET = "test-only-secret-do-not-persist"


def fixtures():
    manifest, _, _ = json.loads((ROOT / "examples/recovery-point-manifests.json").read_text())
    attempt, _ = json.loads((ROOT / "examples/backup-run-retry.json").read_text())
    request = {key: manifest[key] for key in (
        "clusterIdentity", "policyId", "requestId", "objectKind", "objectId", "namespace",
        "objectName", "targetId", "parametersSha256", "engineVersion", "formatVersion"
    )}
    return request, manifest, attempt


class FakeEngine:
    def __init__(self, template):
        self.template = template
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def execute(self, request, run_id):
        self.calls += 1
        self.started.set()
        self.release.wait(timeout=2)
        point = copy.deepcopy(self.template)
        point["runId"] = run_id
        point["recoveryPointId"] = "point-" + run_id.removeprefix("run-")[:12]
        return point, SECRET


class FakePublisher:
    def __init__(self):
        self.marker = None
        self.fail_after_write = False
        self.fail_lookup = False
        self.calls = 0

    def find(self, cluster_identity, request_id):
        if self.fail_lookup:
            raise OperationError("ops.protection.s3_unavailable")
        if self.marker and (self.marker["clusterIdentity"], self.marker["requestId"]) == (
            cluster_identity, request_id
        ):
            return self.marker
        return None

    def publish(self, manifest, attempt, artifact):
        self.calls += 1
        if self.marker is not None:
            return "replay", self.marker
        self.marker = copy.deepcopy(manifest)
        if self.fail_after_write:
            self.fail_after_write = False
            raise OperationError("ops.protection.publication_unknown")
        return "published", self.marker


class BackupExecutionTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.request, self.template, _ = fixtures()
        self.history = RunHistory(Path(self.temporary.name) / "state")
        self.engine = FakeEngine(self.template)
        self.publisher = FakePublisher()
        self.coordinator = BackupExecution(self.history, self.engine, self.publisher)

    def test_clock_skew_is_a_target_failure_not_a_credential_failure(self):
        error = OperationError("ops.protection.s3_clock_skew")
        self.assertEqual(_failure_code(error), "target-unreachable")

    def tearDown(self):
        self.temporary.cleanup()

    def test_concurrent_duplicate_request_does_not_call_engine_twice(self):
        self.engine.release.clear()
        results = []
        first = threading.Thread(target=lambda: results.append(
            self.coordinator.execute(self.request)))
        first.start()
        self.assertTrue(self.engine.started.wait(timeout=2))
        with self.assertRaises(OperationError) as caught:
            self.coordinator.execute(self.request)
        self.assertEqual(caught.exception.key, "ops.error.locked")
        self.engine.release.set()
        first.join(timeout=2)
        self.assertFalse(first.is_alive())
        self.assertEqual((self.engine.calls, self.publisher.calls), (1, 1))
        self.assertEqual(len(self.history.attempts(
            self.request["clusterIdentity"], self.request["requestId"])), 1)
        self.assertEqual(results[0]["state"], "published")

    def test_lost_publication_receipt_keeps_two_attempts_and_reuses_marker(self):
        self.publisher.fail_after_write = True
        first = self.coordinator.execute(self.request)
        self.assertEqual(first["state"], "publication-unknown")
        second = self.coordinator.execute(self.request)
        attempts = self.history.attempts(
            self.request["clusterIdentity"], self.request["requestId"])
        self.assertEqual([row["status"] for row in attempts],
                         ["publication-unknown", "published"])
        self.assertEqual(attempts[1]["recoveryPointId"], self.publisher.marker["recoveryPointId"])
        self.assertEqual((self.engine.calls, self.publisher.calls), (1, 1))
        self.assertTrue(second["replayed"])

    def test_parameter_change_under_same_request_id_conflicts_without_side_effects(self):
        self.coordinator.execute(self.request)
        conflict = dict(self.request, parametersSha256="0" * 64)
        with self.assertRaises(OperationError) as caught:
            self.coordinator.execute(conflict)
        self.assertEqual(caught.exception.key, "ops.protection.request_conflict")
        self.assertEqual(self.engine.calls, 1)

    def test_running_attempt_is_retained_as_unknown_after_restart(self):
        self.history.bind(self.request)
        stale = _record(self.request, "run-interrupted", "2026-12-01T00:00:00Z")
        self.history.write_attempt(stale)
        # A fresh store/coordinator represents a process restart.
        history = RunHistory(self.history.directory)
        coordinator = BackupExecution(history, self.engine, self.publisher)
        coordinator.execute(self.request)
        attempts = history.attempts(self.request["clusterIdentity"], self.request["requestId"])
        self.assertEqual([row["status"] for row in attempts], [
            "publication-unknown", "published"
        ])

    def test_unreachable_reconciliation_does_not_start_engine(self):
        self.publisher.fail_lookup = True
        result = self.coordinator.execute(self.request)
        self.assertEqual(result["state"], "publication-unknown")
        self.assertEqual(self.engine.calls, 0)

    def test_existing_marker_with_changed_engine_contract_is_not_replayed(self):
        self.publisher.marker = copy.deepcopy(self.template)
        self.publisher.marker["formatVersion"] = "format-next"
        result = self.coordinator.execute(self.request)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["record"]["errorCode"], "request-conflict")
        self.assertEqual(self.engine.calls, 0)

    def test_engine_manifest_mismatch_is_recorded_before_remote_publish(self):
        class MismatchedEngine(FakeEngine):
            def execute(inner, request, run_id):
                point, artifact = super().execute(request, run_id)
                point["objectId"] = "another-object"
                return point, artifact

        engine = MismatchedEngine(self.template)
        coordinator = BackupExecution(self.history, engine, self.publisher)
        result = coordinator.execute(self.request)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["record"]["errorCode"], "request-conflict")
        self.assertEqual((engine.calls, self.publisher.calls), (1, 0))
        attempts = self.history.attempts(
            self.request["clusterIdentity"], self.request["requestId"])
        self.assertEqual([row["status"] for row in attempts], ["failed"])

    def test_history_survives_reopen_and_contains_no_credentials(self):
        self.coordinator.execute(self.request)
        reopened = RunHistory(self.history.directory)
        attempts = reopened.attempts(self.request["clusterIdentity"], self.request["requestId"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(reopened.list_all(), tuple(attempts))
        self.assertEqual(reopened.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(SECRET.encode(), reopened.path.read_bytes())
        with self.assertRaises(OperationError):
            read_request(dict(self.request, password=SECRET))


if __name__ == "__main__":
    unittest.main()
