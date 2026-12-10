# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.postgresql_restore_request import read_request


class PostgreSQLRestoreRequestContractTest(unittest.TestCase):
    def setUp(self):
        sample = Path(__file__).resolve().parents[1] / "examples/postgresql-restore-request.json"
        self.request = json.loads(sample.read_text())

    def test_reads_public_restore_intent_and_returns_a_copy(self):
        result = read_request(self.request)
        self.assertEqual(result, self.request)
        self.assertIsNot(result, self.request)

    def test_rejects_wrong_source_and_request_identity(self):
        for fields in (
            {"clusterIdentity": "bad_uid"},
            {"recoveryPointId": "bad id"},
            {"restoreRequestId": "request-0001"},
            {"restoreTargetId": "../production"},
            {"targetDatabase": "db;drop-database"},
        ):
            with self.subTest(fields=fields), self.assertRaises(OperationError):
                read_request({**self.request, **fields})

    def test_rejects_unversioned_private_or_secret_fields(self):
        for fields in (
            {"schemaVersion": "postgresql-restore-request/v2"},
            {"password": "do-not-accept"},
            {"host": "db.example"},
            {"artifactPath": "/tmp/restore.age"},
            {"identityPath": "/tmp/age.key"},
        ):
            with self.subTest(fields=fields), self.assertRaises(OperationError):
                read_request({**self.request, **fields})


if __name__ == "__main__":
    unittest.main()
