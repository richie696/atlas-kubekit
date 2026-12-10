# SPDX-License-Identifier: MIT
from contextlib import contextmanager
import json
from pathlib import Path
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.postgresql_restore_workflow import (
    PostgreSQLRestoreWorkflow,
    confirmation_text,
)


ROOT = Path(__file__).resolve().parents[1]


class ArtifactFetcher:
    def __init__(self, manifest=None):
        self.manifest = manifest or json.loads(
            (ROOT / "examples/recovery-point-manifests.json").read_text()
        )[0]
        self.calls = []
        self.closed = False

    @contextmanager
    def fetch(self, request):
        self.calls.append(dict(request))
        try:
            yield self.manifest, Path("/private/verified/point-01.age")
        finally:
            self.closed = True


class RestoreExecutor:
    def __init__(self, outcome=None):
        self.outcome = outcome or json.loads(
            (ROOT / "examples/restore-outcomes.json").read_text()
        )[0]
        self.calls = []
        self.target_override = None

    def execute(self, manifest, artifact_path, *, restore_request_id, target_id,
                target_database):
        self.calls.append((manifest, artifact_path, restore_request_id, target_id,
                           target_database))
        return {
            **self.outcome,
            "restoreRequestId": restore_request_id,
            "targetId": self.target_override or target_id,
            "restoreRunId": "restore-run-u5-01",
        }


class PostgreSQLRestoreWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.request = json.loads((ROOT / "examples/postgresql-restore-request.json").read_text())
        self.fetcher = ArtifactFetcher()
        self.executor = RestoreExecutor()
        self.workflow = PostgreSQLRestoreWorkflow(self.fetcher, self.executor)

    def test_confirmation_binds_the_source_point_target_and_database(self):
        self.assertEqual(
            confirmation_text(self.request),
            "RESTORE cluster-lab-0001 rp-example-0001 TO pg-isolated-dr/inventory_restore_20261204",
        )
        with self.assertRaises(OperationError):
            self.workflow.execute(self.request, "RESTORE cluster-lab-0001 rp-example-0001")
        self.assertEqual(self.fetcher.calls, [])
        self.assertEqual(self.executor.calls, [])

    def test_selected_point_is_fetched_and_delegated_to_d2_with_exact_target(self):
        self.request["recoveryPointId"] = "point-01"
        self.request["restoreRequestId"] = "restore-request-0001"
        outcome = self.workflow.execute(self.request, confirmation_text(self.request))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(len(self.fetcher.calls), 1)
        self.assertTrue(self.fetcher.closed)
        call = self.executor.calls[0]
        self.assertEqual(call[0]["recoveryPointId"], "point-01")
        self.assertEqual(call[1], Path("/private/verified/point-01.age"))
        self.assertEqual(call[2:], ("restore-request-0001", "pg-isolated-dr",
                                    "inventory_restore_20261204"))

    def test_cluster_or_point_mismatch_is_rejected_before_d2(self):
        self.request["recoveryPointId"] = "point-01"
        self.fetcher.manifest = {**self.fetcher.manifest, "clusterIdentity": "cluster-lab-0002"}
        with self.assertRaises(OperationError):
            self.workflow.execute(self.request, confirmation_text(self.request))
        self.assertEqual(self.executor.calls, [])
        self.assertTrue(self.fetcher.closed)

    def test_outcome_identity_mismatch_is_never_reported_as_success(self):
        self.request["recoveryPointId"] = "point-01"
        self.executor.target_override = "other-target"
        with self.assertRaises(OperationError):
            self.workflow.execute(self.request, confirmation_text(self.request))


if __name__ == "__main__":
    unittest.main()
