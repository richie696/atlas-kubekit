# SPDX-License-Identifier: MIT
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import sys
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.postgresql_backup import PostgreSQLLogin
from scripts.operations.protection.postgresql_restore import PostgreSQLRestoreEngine


PASSWORD = "restore-password-never-log-this"
PRIVATE_KEY = "AGE-SECRET-KEY-1NEVER-LOG-THIS"
SECRET_REF = "secret://database/restore@v1"
KEY_REF = "db-age-v3"


class Credentials:
    def resolve(self, ref):
        if ref != SECRET_REF:
            raise ValueError("unexpected credential reference")
        return PostgreSQLLogin("restore-user", PASSWORD)


class Identities:
    def __init__(self, path):
        self.path = path

    def resolve(self, ref):
        if ref != KEY_REF:
            raise ValueError("unknown recovery identity")
        return self.path


class PostgreSQLRestoreTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir(mode=0o700)
        self.log = self.root / "calls.jsonl"
        self._tool("age", '''
import os, pathlib, sys
if os.environ.get("ATLAS_FAKE_AGE_FAIL"): raise SystemExit(2)
if pathlib.Path(sys.argv[-1]).read_bytes().startswith(b"age-encryption.org/v1\\n"):
    sys.stdout.buffer.write(pathlib.Path(sys.argv[-1]).read_bytes()[22:])
else: raise SystemExit(2)
''')
        self._tool("pg_restore", '''
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("pg_restore (PostgreSQL) 16.4"); raise SystemExit(0)
with open(%r, "a") as out: out.write(json.dumps({"args":sys.argv[1:], "passfile":os.environ.get("PGPASSFILE"), "tlsCA":os.environ.get("PGSSLROOTCERT"), "secretEnv":"PGPASSWORD" in os.environ})+"\\n")
if os.environ.get("ATLAS_FAKE_RESTORE_FAIL") and "--list" not in sys.argv: raise SystemExit(2)
''' % str(self.log))
        self._tool("createdb", '''
import json, os, sys
with open(%r, "a") as out: out.write(json.dumps({"createdb":sys.argv[1:], "passfile":os.environ.get("PGPASSFILE"), "tlsCA":os.environ.get("PGSSLROOTCERT"), "secretEnv":"PGPASSWORD" in os.environ})+"\\n")
if os.environ.get("ATLAS_FAKE_DB_PRESENT"): raise SystemExit(1)
''' % str(self.log))
        self._tool("psql", '''
import json, os, sys
with open(%r, "a") as out: out.write(json.dumps({"psql":sys.argv[1:], "passfile":os.environ.get("PGPASSFILE"), "tlsCA":os.environ.get("PGSSLROOTCERT"), "secretEnv":"PGPASSWORD" in os.environ})+"\\n")
args=sys.argv[1:]
if "SHOW server_version" in args: print(os.environ.get("ATLAS_FAKE_SERVER_VERSION", "16.6"))
elif "pg_database" in " ".join(args): print("present" if os.environ.get("ATLAS_FAKE_DB_PRESENT") else "absent")
elif "SELECT 1" in args:
 if os.environ.get("ATLAS_FAKE_READBACK_FAIL"): raise SystemExit(1)
 print("1")
else: print("1")
''' % str(self.log))
        self.identity = self.root / "identity.txt"
        self.identity.write_text(PRIVATE_KEY + "\n")
        self.identity.chmod(0o600)
        self.artifact = self.root / "backup.age"
        self.artifact.write_bytes(b"age-encryption.org/v1\n" + b"custom database archive")
        self.artifact.chmod(0o600)
        self.manifest = {
            "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": "rp-001",
            "clusterIdentity": "cluster-lab-0001", "objectKind": "postgresql",
            "namespace": None, "objectName": "inventory", "objectId": "inventory-db",
            "policyId": "nightly-db", "requestId": "request-01", "runId": "run-01",
            "targetId": "offsite-a", "parametersSha256": "a" * 64,
            "engineVersion": "server16-6-dump16-4-age1-2-1",
            "formatVersion": "pg-custom-age-v1", "dataAt": "2026-12-01T01:00:00Z",
            "completedAt": "2026-12-01T01:00:01Z",
            "artifact": {"fileName": self.artifact.name, "size": self.artifact.stat().st_size,
                         "sha256": hashlib.sha256(self.artifact.read_bytes()).hexdigest(),
                         "encryption": "age", "recoveryKeyRef": KEY_REF},
        }
        self.temporary_files = self.root / "restore-tmp"
        self.temporary_files.mkdir(mode=0o700)
        self.engine = PostgreSQLRestoreEngine(
            "db-target.example.test", 5432, SECRET_REF, Credentials(),
            Identities(self.identity), self.temporary_files)
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                        PGPASSWORD="ambient-password-must-not-win", PGHOST="wrong-host")

    def tearDown(self):
        self.temporary.cleanup()

    def _tool(self, name, body):
        path = self.bin / name
        path.write_text("#!" + sys.executable + "\n" + body)
        path.chmod(0o700)

    def _restore(self, env=None):
        old_env = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update(self.env)
            if env:
                os.environ.update(env)
            return self.engine.restore(self.manifest, self.artifact, "inventory-restored")
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_restores_verified_archive_only_to_new_database(self):
        result = self._restore()
        self.assertEqual(result["state"], "restored")
        self.assertEqual(result["targetDatabase"], "inventory-restored")
        self.assertEqual(result["serverVersion"], "16.6")
        self.assertEqual(list(self.temporary_files.iterdir()), [])
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertTrue(calls)
        self.assertTrue(all(not call["secretEnv"] for call in calls))
        self.assertTrue(all(PASSWORD not in json.dumps(call) for call in calls))
        self.assertFalse(any(PRIVATE_KEY in json.dumps(call) for call in calls))

    def test_accepts_target_server_version_with_distribution_suffix(self):
        result = self._restore({
            "ATLAS_FAKE_SERVER_VERSION": "16.6 (Debian 16.6-1.pgdg13+1)"
        })
        self.assertEqual(result["state"], "restored")
        self.assertEqual(result["serverVersion"], "16.6 (Debian 16.6-1.pgdg13+1)")

    def test_uses_registered_custom_ca_with_verify_full_tls(self):
        system_ca = ssl.get_default_verify_paths().cafile
        if not system_ca or not Path(system_ca).is_file():
            self.skipTest("host has no CA bundle to use as a test certificate")
        ca_path = self.root / "restore-ca.pem"
        shutil.copyfile(system_ca, ca_path)
        ca_path.chmod(0o600)
        self.engine = PostgreSQLRestoreEngine(
            "db-target.example.test", 5432, SECRET_REF, Credentials(),
            Identities(self.identity), self.temporary_files, tls_ca_path=str(ca_path))
        self._restore()
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertTrue(all(call["tlsCA"] == str(ca_path) for call in calls))

    def test_wrong_identity_stops_before_database_creation(self):
        with self.assertRaises(OperationError) as raised:
            self._restore({"ATLAS_FAKE_AGE_FAIL": "1"})
        self.assertEqual(raised.exception.key, "ops.protection.recovery_key_rejected")
        self.assertFalse(self.log.exists())
        self.assertEqual(list(self.temporary_files.iterdir()), [])

    def test_existing_database_is_never_overwritten(self):
        with self.assertRaises(OperationError) as raised:
            self._restore({"ATLAS_FAKE_DB_PRESENT": "1"})
        self.assertEqual(raised.exception.key, "ops.protection.postgresql_target_conflict")
        self.assertNotIn('"createdb"', self.log.read_text())

    def test_incompatible_server_is_rejected_before_database_creation(self):
        with self.assertRaises(OperationError) as raised:
            self._restore({"ATLAS_FAKE_SERVER_VERSION": "17.1"})
        self.assertEqual(raised.exception.key, "ops.protection.postgresql_version")
        self.assertNotIn('"createdb"', self.log.read_text())

    def test_corrupt_ciphertext_is_rejected_before_credentials_or_mutation(self):
        self.artifact.write_bytes(b"x" * self.manifest["artifact"]["size"])
        with self.assertRaises(OperationError) as raised:
            self._restore()
        self.assertEqual(raised.exception.key, "ops.protection.ciphertext")
        self.assertFalse(self.log.exists())

    def test_import_failure_is_reported_without_automatic_drop(self):
        with self.assertRaises(OperationError) as raised:
            self._restore({"ATLAS_FAKE_RESTORE_FAIL": "1"})
        self.assertEqual(raised.exception.key, "ops.protection.postgresql_restore")
        calls = self.log.read_text()
        self.assertIn('"createdb"', calls)
        self.assertNotIn("dropdb", calls)

    def test_lost_post_restore_readback_is_explicitly_unconfirmed(self):
        with self.assertRaises(OperationError) as raised:
            self._restore({"ATLAS_FAKE_READBACK_FAIL": "1"})
        self.assertEqual(raised.exception.key, "ops.protection.restore_result_unknown")
        calls = self.log.read_text()
        self.assertIn('"createdb"', calls)
        self.assertIn('"--exit-on-error"', calls)


if __name__ == "__main__":
    unittest.main()
