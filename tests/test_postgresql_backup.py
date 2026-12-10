# SPDX-License-Identifier: MIT
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.backup_execution import BackupExecution, S3RecoveryPointAdapter
from scripts.operations.protection.postgresql_backup import (
    PostgreSQLBackupEngine, PostgreSQLLogin, PostgreSQLSource, parameters_sha256,
)
from scripts.operations.protection.run_history import RunHistory
from scripts.operations.protection.s3_recovery_points import discover_recovery_points


SECRET = "pg-password-never-log-this"
RECIPIENT = "age1" + "a" * 58
SOURCE = PostgreSQLSource("db.example.test", 5432, "secret://database/prod@v3", "db-age-v3")


class Credentials:
    def resolve(self, ref):
        if ref != SOURCE.credential_ref:
            raise ValueError("unknown secret")
        return PostgreSQLLogin("backup-user", SECRET)


class Recipients:
    def resolve(self, ref):
        if ref != SOURCE.recovery_key_ref:
            raise ValueError("unknown public key")
        return RECIPIENT


class MemoryStore:
    target_id = "offsite-a"

    def __init__(self):
        self.objects = {}
        self.fail_marker_after_write = False

    def put_file(self, key, path, if_absent=False):
        if if_absent and key in self.objects:
            from scripts.operations.protection.s3_store import S3RequestError
            raise S3RequestError(412, "precondition-failed")
        self.objects[key] = Path(path).read_bytes()

    def put_bytes(self, key, payload, if_absent=False):
        if if_absent and key in self.objects:
            from scripts.operations.protection.s3_store import S3RequestError
            raise S3RequestError(412, "precondition-failed")
        self.objects[key] = payload
        if self.fail_marker_after_write and key.startswith("requests/"):
            from scripts.operations.protection.s3_store import S3RequestError
            self.fail_marker_after_write = False
            raise S3RequestError(0, "response-lost")

    def head(self, key):
        if key not in self.objects:
            from scripts.operations.protection.s3_store import S3RequestError
            raise S3RequestError(404, "not-found")
        return type("Object", (), {"size": len(self.objects[key])})()

    def get_to_file(self, key, path, *, max_bytes=None):
        payload = self.objects[key]
        if max_bytes is not None and len(payload) > max_bytes:
            from scripts.operations.protection.object_store import ObjectStoreError
            raise ObjectStoreError(0, "response-too-large")
        Path(path).write_bytes(payload)

    def get(self, key):
        if key not in self.objects:
            from scripts.operations.protection.s3_store import S3RequestError
            raise S3RequestError(404, "not-found")
        return self.objects[key]

    def list(self, prefix, continuation_token=None):
        from scripts.operations.protection.s3_store import S3Object
        rows = tuple(S3Object(key, len(value), "") for key, value in sorted(self.objects.items())
                     if key.startswith(prefix))
        return rows, None


def request(**changes):
    value = {
        "clusterIdentity": "cluster-lab-0001", "policyId": "nightly-db",
        "requestId": "request-01", "objectKind": "postgresql", "objectId": "inventory-db",
        "namespace": None, "objectName": "inventory", "targetId": "offsite-a",
        "parametersSha256": parameters_sha256("inventory", SOURCE),
        "engineVersion": "server16-6-dump16-4-age1-2-1", "formatVersion": "pg-custom-age-v1",
    }
    value.update(changes)
    return value


class PostgreSQLBackupTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir(mode=0o700)
        self.log = self.root / "tool-observations.jsonl"
        self._tool("pg_dump", '''
import json, os, pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("pg_dump (PostgreSQL) 16.4"); raise SystemExit(0)
args = sys.argv[1:]
path = pathlib.Path(args[args.index("--file") + 1])
record = {"tool":"pg_dump", "args":args, "passwordEnv":"PGPASSWORD" in os.environ,
          "unexpectedPGEnv":[k for k in os.environ if k.startswith("PG") and k not in ("PGPASSFILE", "PGSSLMODE")],
          "passfileMode":oct(pathlib.Path(os.environ["PGPASSFILE"]).stat().st_mode & 0o777),
          "passfileContainsSecret":%r in pathlib.Path(os.environ["PGPASSFILE"]).read_text()}
with open(%r, "a") as out: out.write(json.dumps(record)+"\\n")
if os.environ.get("ATLAS_FAKE_PG_DUMP_FAIL"): raise SystemExit(2)
path.write_bytes(b"custom-format-dump-with-known-row")
''' % (SECRET, str(self.log)))
        self._tool("psql", '''
import json, os, pathlib, sys
record = {"tool":"psql", "args":sys.argv[1:], "passwordEnv":"PGPASSWORD" in os.environ,
          "unexpectedPGEnv":[k for k in os.environ if k.startswith("PG") and k not in ("PGPASSFILE", "PGSSLMODE")],
          "passfileContainsSecret":%r in pathlib.Path(os.environ["PGPASSFILE"]).read_text()}
with open(%r, "a") as out: out.write(json.dumps(record)+"\\n")
print(os.environ.get("ATLAS_FAKE_SERVER_VERSION", "16.6"))
''' % (SECRET, str(self.log)))
        self._tool("age", '''
import os, pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("1.2.1"); raise SystemExit(0)
if os.environ.get("ATLAS_FAKE_AGE_FAIL"): raise SystemExit(2)
payload = pathlib.Path(sys.argv[-1]).read_bytes()
sys.stdout.buffer.write(b"age-encryption.org/v1\\n" + payload)
''')
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                        PGPASSWORD="ambient-password-must-not-win", PGSERVICE="wrong-service",
                        PGHOST="wrong-host")
        self.artifacts = self.root / "artifacts"
        self.engine = PostgreSQLBackupEngine(SOURCE, self.artifacts, Credentials(), Recipients())

    def tearDown(self):
        self.temporary.cleanup()

    def _tool(self, name, body):
        path = self.bin / name
        path.write_text("#!" + sys.executable + "\n" + body)
        path.chmod(0o700)

    def _execute(self, env=None):
        old_env = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update(self.env)
            if env:
                os.environ.update(env)
            return self.engine.execute(request(), "run-01")
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_exports_versions_private_credentials_and_age_manifest(self):
        old_env = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update(self.env)
            self.assertEqual(self.engine.engine_version("inventory"),
                             "server16-6-dump16-4-age1-2-1")
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        manifest, artifact = self._execute()
        self.assertEqual(manifest["engineVersion"], "server16-6-dump16-4-age1-2-1")
        self.assertEqual(manifest["formatVersion"], "pg-custom-age-v1")
        self.assertEqual(manifest["artifact"]["recoveryKeyRef"], "db-age-v3")
        self.assertEqual(artifact.read_bytes(), b"age-encryption.org/v1\ncustom-format-dump-with-known-row")
        self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
        self.assertFalse((artifact.parent / "database.dump").exists())
        self.assertFalse((artifact.parent / ".pgpass").exists())
        observed = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertTrue(all(not item["passwordEnv"] for item in observed))
        self.assertTrue(all(not item["unexpectedPGEnv"] for item in observed))
        self.assertTrue(all(item["passfileContainsSecret"] for item in observed))
        self.assertEqual(next(item["passfileMode"] for item in observed
                              if "passfileMode" in item), "0o600")
        self.assertTrue(all(SECRET not in " ".join(item["args"]) for item in observed))

    def test_normalizes_postgresql_server_version_with_distribution_suffix(self):
        manifest, artifact = self._execute({
            "ATLAS_FAKE_SERVER_VERSION": "16.6 (Debian 16.6-1.pgdg13+1)"
        })
        self.assertEqual(manifest["engineVersion"], "server16-6-dump16-4-age1-2-1")
        self.assertTrue(artifact.is_file())

    def test_failed_pg_dump_cleans_plaintext_and_never_returns_artifact(self):
        with self.assertRaises(OperationError) as raised:
            self._execute({"ATLAS_FAKE_PG_DUMP_FAIL": "1"})
        self.assertEqual(raised.exception.key, "ops.protection.postgresql_source")
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_failed_encryption_cleans_plaintext_and_partial_ciphertext(self):
        with self.assertRaises(OperationError) as raised:
            self._execute({"ATLAS_FAKE_AGE_FAIL": "1"})
        self.assertEqual(raised.exception.key, "ops.protection.postgresql_encryption")
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_request_fingerprint_mismatch_does_not_resolve_credentials(self):
        invalid = request(parametersSha256="0" * 64)
        class MustNotResolve:
            def resolve(self, _):
                raise AssertionError("resolver called before request validation")
        engine = PostgreSQLBackupEngine(SOURCE, self.artifacts, MustNotResolve(), Recipients())
        with self.assertRaises(OperationError) as raised:
            engine.execute(invalid, "run-01")
        self.assertEqual(raised.exception.key, "ops.protection.request_conflict")
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_pg_dump_major_mismatch_is_rejected_before_creating_archive(self):
        with self.assertRaises(OperationError) as raised:
            self._execute({"ATLAS_FAKE_SERVER_VERSION": "17.1"})
        self.assertEqual(raised.exception.key, "ops.protection.postgresql_version")
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_secret_resolver_errors_are_sanitized(self):
        class Rejected:
            def resolve(self, _):
                raise RuntimeError(SECRET)
        engine = PostgreSQLBackupEngine(SOURCE, self.artifacts, Rejected(), Recipients())
        with self.assertRaises(OperationError) as raised:
            engine.execute(request(), "run-01")
        self.assertEqual(raised.exception.key, "ops.protection.postgresql_credentials")
        self.assertNotIn(SECRET, str(raised.exception))

    def test_d1_executes_through_p2_and_publishes_one_k1p_recovery_point(self):
        old_env = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update(self.env)
            engine_version = self.engine.engine_version("inventory")
            publisher_store = MemoryStore()
            coordinator = BackupExecution(
                RunHistory(self.root / "p2-history"), self.engine,
                S3RecoveryPointAdapter(publisher_store))
            result = coordinator.execute(request(engineVersion=engine_version))
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        self.assertEqual(result["state"], "published", result["record"])
        points = discover_recovery_points(publisher_store, "cluster-lab-0001")
        self.assertEqual(len(points), 1)
        self.assertEqual(points[0]["artifact"]["recoveryKeyRef"], "db-age-v3")
        self.assertEqual(len([key for key in publisher_store.objects if key.startswith("requests/")]), 1)
        self.assertNotIn(SECRET, (self.root / "p2-history" / "backup-runs.sqlite").read_bytes().decode(
            "latin-1"))

    def test_d1_lost_marker_receipt_retries_without_a_second_database_dump(self):
        old_env = os.environ.copy()
        class CountingEngine:
            calls = 0

            def execute(inner, request_value, run_id):
                inner.calls += 1
                return self.engine.execute(request_value, run_id)
        engine = CountingEngine()
        try:
            os.environ.clear()
            os.environ.update(self.env)
            engine_version = self.engine.engine_version("inventory")
            store = MemoryStore()
            store.fail_marker_after_write = True
            coordinator = BackupExecution(
                RunHistory(self.root / "p2-lost-receipt"), engine,
                S3RecoveryPointAdapter(store))
            request_value = request(engineVersion=engine_version)
            first = coordinator.execute(request_value)
            retry = coordinator.execute(request_value)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        attempts = coordinator.history.attempts("cluster-lab-0001", "request-01")
        self.assertEqual(first["state"], "publication-unknown")
        self.assertEqual(retry["state"], "published")
        self.assertEqual([row["status"] for row in attempts],
                         ["publication-unknown", "published"])
        self.assertEqual(engine.calls, 1)
        self.assertEqual(len([key for key in store.objects if key.startswith("requests/")]), 1)


if __name__ == "__main__":
    unittest.main()
