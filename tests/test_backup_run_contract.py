# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.backup_run import read_run

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "backup-run-retry.json"


class BackupRunContractTest(unittest.TestCase):
    def setUp(self):
        self.first, self.retry = json.loads(EXAMPLE.read_text())

    def test_history_consumer_can_group_attempts_without_counting_unknown_as_success(self):
        rows = [read_run(row) for row in (self.first, self.retry)]
        self.assertEqual(len({(r["clusterIdentity"], r["requestId"]) for r in rows}), 1)
        self.assertEqual(len({r["runId"] for r in rows}), 2)
        self.assertEqual([r["recoveryPointId"] for r in rows if r["status"] == "published"],
                         ["point-01"])

    def test_running_and_definite_failure(self):
        for fields in (dict(status="running", endedAt=None, errorCode=None),
                       dict(status="failed", errorCode="credential-rejected")):
            row = {**self.first, **fields}
            self.assertEqual(read_run(row), row)

    def test_pvc_and_control_plane(self):
        for fields in (dict(objectKind="persistentvolumeclaim", namespace="app"),
                       dict(objectKind="control-plane")):
            row = {**self.first, **fields}
            self.assertEqual(read_run(row), row)

    def test_rejects_inconsistent_or_private_data(self):
        for fields in (dict(status="failed"), dict(status="published"),
                       dict(status="running"), dict(recoveryPointId="point-01"),
                       dict(endedAt="2025-01-01T00:00:00Z"), dict(startedAt="yesterday"),
                       dict(schemaVersion=1), dict(objectKind="persistentvolumeclaim"),
                       dict(errorCode="raw vendor error"), dict(password="private"),
                       dict(status="unknown"), dict(clusterIdentity=""),
                       dict(objectId="postgres://example")):
            with self.subTest(fields=tuple(fields)), self.assertRaises(OperationError):
                read_run({**self.first, **fields})
