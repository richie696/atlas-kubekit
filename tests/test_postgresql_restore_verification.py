# SPDX-License-Identifier: MIT
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection.postgresql_restore_verification import (
    PostgreSQLRestoreTargetVerifier, PostgreSQLRestoreVerificationStore,
)
from scripts.operations.protection.postgresql_restore_target import PostgreSQLRestoreTarget
from scripts.operations.protection.reference_store import ProtectedReferenceStore


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/postgresql-restore-verification.json"


class PostgreSQLRestoreVerificationStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.store = PostgreSQLRestoreVerificationStore(Path(self.temp.name) / "profiles")
        self.rules = json.loads(EXAMPLE.read_text(encoding="utf-8"))

    def tearDown(self):
        self.temp.cleanup()

    def test_registration_is_immutable_private_and_bound_to_target_id(self):
        path = self.store.save("pg-dr-isolated", self.rules)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.resolve("pg-dr-isolated"), self.rules)
        self.store.save("pg-dr-isolated", self.rules)
        changed = dict(self.rules, knownRows=[])
        with self.assertRaises(OperationError):
            self.store.save("pg-dr-isolated", changed)
        with self.assertRaises(OperationError):
            self.store.save("another-target", self.rules)

    def test_rejects_sql_injection_unknown_fields_and_non_scalar_expected_values(self):
        unsafe = json.loads(json.dumps(self.rules))
        unsafe["knownRows"][0]["table"] = 'inventory; DROP TABLE users'
        with self.assertRaises(OperationError):
            self.store.save("pg-dr-isolated", unsafe)
        unsafe = json.loads(json.dumps(self.rules))
        unsafe["knownRows"][0]["expected"]["quantity"] = {"$sql": "DROP"}
        with self.assertRaises(OperationError):
            self.store.save("pg-dr-isolated", unsafe)
        unsafe = dict(self.rules, query="SELECT pg_sleep(99)")
        with self.assertRaises(OperationError):
            self.store.save("pg-dr-isolated", unsafe)

    def test_registration_file_requires_owner_only_regular_file(self):
        source = Path(self.temp.name) / "rules.json"
        source.write_text(json.dumps(self.rules), encoding="utf-8")
        source.chmod(0o600)
        self.assertEqual(PostgreSQLRestoreVerificationStore.read_registration_file(
            str(source), "pg-dr-isolated"), self.rules)
        source.chmod(0o644)
        with self.assertRaises(OperationError):
            PostgreSQLRestoreVerificationStore.read_registration_file(
                str(source), "pg-dr-isolated")

    def test_target_verifier_uses_separate_read_sessions_and_committed_write(self):
        target = PostgreSQLRestoreTarget(
            "pg-dr-isolated", "pg-dr.internal", 5432,
            "secret://postgresql/dr-target@v2", None, True,
        )
        references = ProtectedReferenceStore(Path(self.temp.name) / "credentials")
        references.save_postgresql_credential(
            "secret://postgresql/dr-target@v2", username="restore", password="secret")
        calls = []
        responses = iter(("1\n", "1\n", "1\n", "", "1\n"))

        class Result:
            returncode = 0

            def __init__(self, stdout):
                self.stdout = stdout

        def runner(command, **kwargs):
            calls.append((command, kwargs))
            return Result(next(responses))

        with patch("scripts.operations.protection.postgresql_restore_verification._which_executable",
                   return_value="/usr/bin/psql"):
            verifier = PostgreSQLRestoreTargetVerifier(target, references, self.rules, runner)
            checks = verifier.verify({}, {}, "inventory_restored")
        self.assertEqual([item["checkId"] for item in checks], [
            "database-record-match", "database-constraints-preserved", "database-write"])
        self.assertTrue(all(item["status"] == "passed" for item in checks))
        self.assertEqual(len(calls), 5)
        self.assertIn('"public"."inventory"', calls[0][1]["input"])
        self.assertIn("BEGIN; INSERT INTO", calls[3][1]["input"])
        self.assertIn("COMMIT", calls[3][1]["input"])
        self.assertNotIn("secret", calls[3][1]["input"])
        self.assertTrue(all("stdin" not in kwargs for _, kwargs in calls))

    def test_unavailable_rule_or_failed_evidence_never_returns_passed_checks(self):
        target = PostgreSQLRestoreTarget(
            "pg-dr-isolated", "pg-dr.internal", 5432,
            "secret://postgresql/dr-target@v2", None, True,
        )
        references = ProtectedReferenceStore(Path(self.temp.name) / "credentials")
        references.save_postgresql_credential(
            "secret://postgresql/dr-target@v2", username="restore", password="secret")
        class Result:
            returncode = 0
            stdout = "0\n"
        with patch("scripts.operations.protection.postgresql_restore_verification._which_executable",
                   return_value="/usr/bin/psql"):
            verifier = PostgreSQLRestoreTargetVerifier(target, references, self.rules,
                                                       lambda *args, **kwargs: Result())
            with self.assertRaises(OperationError):
                verifier.verify({}, {}, "inventory_restored")
        with self.assertRaises(OperationError):
            PostgreSQLRestoreVerificationStore(Path(self.temp.name) / "profiles").resolve(
                "pg-dr-isolated")


if __name__ == "__main__":
    unittest.main()
