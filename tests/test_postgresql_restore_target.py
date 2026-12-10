# SPDX-License-Identifier: MIT
import json
import os
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.postgresql_restore_target import PostgreSQLRestoreTargetStore


class PostgreSQLRestoreTargetStoreTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.store = PostgreSQLRestoreTargetStore(self.root / "profiles")

    def tearDown(self):
        self.temporary.cleanup()

    def _save(self, **overrides):
        values = dict(target_id="pg-dr-isolated-01", host="pg-dr.internal", port=5432,
                      credential_ref="secret://postgresql/dr-target@v2", isolated=True)
        values.update(overrides)
        return self.store.save(**values)

    def test_resolves_only_registered_isolated_target_and_keeps_record_private(self):
        path = self._save()
        target = self.store.resolve("pg-dr-isolated-01")
        self.assertEqual((target.restore_target_id, target.host, target.port),
                         ("pg-dr-isolated-01", "pg-dr.internal", 5432))
        self.assertEqual(target.credential_ref, "secret://postgresql/dr-target@v2")
        self.assertTrue(target.isolated)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("pg-dr-isolated-01", path.name)
        self.assertEqual([item.restore_target_id for item in self.store.list()],
                         ["pg-dr-isolated-01"])

    def test_unregistered_or_non_isolated_targets_fail_closed(self):
        with self.assertRaises(OperationError) as missing:
            self.store.resolve("pg-dr-isolated-01")
        self.assertEqual(missing.exception.key, "ops.protection.reference_missing")
        with self.assertRaises(OperationError) as unsafe:
            self._save(isolated=False)
        self.assertEqual(unsafe.exception.key, "ops.protection.postgresql_config")
        with self.assertRaises(OperationError):
            self._save(credential_ref="secret://s3/backup@v1")

    def test_target_configuration_is_immutable_and_replay_is_idempotent(self):
        self._save()
        self._save()
        with self.assertRaises(OperationError) as changed:
            self._save(host="other.internal")
        self.assertEqual(changed.exception.key, "ops.protection.reference_conflict")

    def test_tampered_record_and_private_file_permissions_are_rejected(self):
        path = self._save()
        record = json.loads(path.read_text(encoding="utf-8"))
        record["isolated"] = False
        path.write_text(json.dumps(record), encoding="utf-8")
        path.chmod(0o600)
        with self.assertRaises(OperationError):
            self.store.resolve("pg-dr-isolated-01")
        path.chmod(0o644)
        with self.assertRaises(OperationError) as mode:
            self.store.resolve("pg-dr-isolated-01")
        self.assertEqual(mode.exception.key, "ops.protection.private_file")

    def test_symlink_profile_is_rejected_without_following_target(self):
        path = self._save()
        path.unlink()
        path.symlink_to(self.root / "missing.json")
        with self.assertRaises(OperationError) as raised:
            self.store.resolve("pg-dr-isolated-01")
        self.assertEqual(raised.exception.key, "ops.protection.private_file")


if __name__ == "__main__":
    unittest.main()
