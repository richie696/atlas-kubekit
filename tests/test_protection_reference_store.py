# SPDX-License-Identifier: MIT
from pathlib import Path
import json
import ssl
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.postgresql_backup import PostgreSQLLogin
from scripts.operations.protection.reference_store import ProtectedReferenceStore, S3Credential


S3_CREDENTIAL = "secret://s3/nightly@v1"
PG_CREDENTIAL = "secret://postgresql/inventory@v2"
SOURCE = "source://postgresql/inventory@v1"
AGE_KEY = "age/restore-manager@v3"
RECIPIENT = "age1" + "a" * 58


class ProtectedReferenceStoreTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.directory = Path(self.temporary.name) / "protected"
        self.store = ProtectedReferenceStore(self.directory)

    def tearDown(self):
        self.temporary.cleanup()

    def test_secrets_and_recipients_are_resolved_by_disjoint_versioned_references(self):
        self.store.save_s3_credential(S3_CREDENTIAL, access_key="access-sentinel",
                                      secret_key="s3-secret-sentinel", session_token="token")
        self.store.save_postgresql_credential(PG_CREDENTIAL, username="backup",
                                              password="pg-secret-sentinel")
        self.store.save_age_recipient(AGE_KEY, recipient=RECIPIENT)

        s3 = self.store.resolve(S3_CREDENTIAL)
        login = self.store.resolve(PG_CREDENTIAL)
        self.assertIsInstance(s3, S3Credential)
        self.assertEqual((s3.access_key, s3.secret_key, s3.session_token),
                         ("access-sentinel", "s3-secret-sentinel", "token"))
        self.assertIsInstance(login, PostgreSQLLogin)
        self.assertEqual((login.username, login.password), ("backup", "pg-secret-sentinel"))
        self.assertEqual(self.store.resolve(AGE_KEY), RECIPIENT)
        self.assertNotIn("pg-secret-sentinel", repr(login))
        self.assertNotIn("s3-secret-sentinel", repr(s3))

    def test_records_are_private_and_paths_do_not_contain_public_references(self):
        self.store.save_postgresql_credential(PG_CREDENTIAL, username="backup", password="secret")
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        reference_files = list((self.directory / "references").glob("*.json"))
        self.assertEqual(len(reference_files), 1)
        self.assertEqual(reference_files[0].stat().st_mode & 0o777, 0o600)
        self.assertNotIn("inventory", reference_files[0].name)
        self.assertEqual(len(list(self.directory.glob("reference-*.lock"))), 1)

    def test_source_profile_resolves_credentials_and_pinned_public_key(self):
        self.store.save_postgresql_credential(PG_CREDENTIAL, username="backup", password="secret")
        self.store.save_postgresql_source(SOURCE, host="db.example.test", port=5432,
                                          credential_ref=PG_CREDENTIAL)
        self.store.save_age_recipient(AGE_KEY, recipient=RECIPIENT)
        source = self.store.resolve_source_config(SOURCE, AGE_KEY)
        self.assertEqual((source.host, source.port, source.credential_ref, source.recovery_key_ref),
                         ("db.example.test", 5432, PG_CREDENTIAL, AGE_KEY))
        self.assertEqual(self.store.resolve(source.credential_ref).password, "secret")
        self.assertEqual(self.store.resolve(source.recovery_key_ref), RECIPIENT)

    def test_source_profile_pins_custom_tls_ca_and_fails_if_it_changes(self):
        ca_path = Path(self.temporary.name) / "test-ca.pem"
        source_ca = Path(ssl.get_default_verify_paths().cafile or "")
        if not source_ca.is_file():
            self.skipTest("host has no single-file default CA bundle")
        ca_path.write_bytes(source_ca.read_bytes())
        ca_path.chmod(0o644)
        self.store.save_postgresql_credential(PG_CREDENTIAL, username="backup", password="secret")
        self.store.save_postgresql_source(SOURCE, host="db.example.test", port=5432,
                                          credential_ref=PG_CREDENTIAL,
                                          tls_ca_path=str(ca_path.resolve()))
        self.store.save_age_recipient(AGE_KEY, recipient=RECIPIENT)
        source = self.store.resolve_postgresql_source(SOURCE, AGE_KEY)
        self.assertEqual(source.tls_ca_path, str(ca_path.resolve()))
        with ca_path.open("ab") as stream:
            stream.write(b"\n")
        with self.assertRaises(OperationError) as raised:
            self.store.resolve_postgresql_source(SOURCE, AGE_KEY)
        self.assertEqual(raised.exception.key, "ops.protection.reference_invalid")

    def test_credential_records_are_encrypted_and_legacy_plaintext_is_migrated(self):
        reference = "secret://postgresql/legacy@v1"
        record = {"schemaVersion": "protection-postgresql-credential/v1",
                  "reference": reference, "username": "backup",
                  "password": "legacy-secret-sentinel"}
        path = self.store._path("references", reference)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
        path.chmod(0o600)

        self.assertEqual(self.store.resolve_postgresql_credential(reference).password,
                         "legacy-secret-sentinel")
        envelope = json.loads(path.read_text())
        self.assertEqual(envelope["storageFormat"], "age-encrypted-reference/v1")
        self.assertNotIn("legacy-secret-sentinel", path.read_text())
        key = self.directory.parent / "protection-keys" / "protection-references.agekey"
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertFalse(key.parent.samefile(path.parent))

    def test_encrypted_record_tampering_is_rejected(self):
        self.store.save_postgresql_credential(PG_CREDENTIAL, username="backup",
                                              password="pg-secret-sentinel")
        path = self.store._path("references", PG_CREDENTIAL)
        envelope = json.loads(path.read_text())
        ciphertext = envelope["ciphertext"]
        replacement = "A" if ciphertext[0] != "A" else "B"
        envelope["ciphertext"] = replacement + ciphertext[1:]
        path.write_text(json.dumps(envelope))
        path.chmod(0o600)
        with self.assertRaises(OperationError) as raised:
            self.store.resolve_postgresql_credential(PG_CREDENTIAL)
        self.assertEqual(raised.exception.key, "ops.protection.reference_invalid")

    def test_missing_local_key_does_not_create_a_replacement(self):
        self.store.save_postgresql_credential(PG_CREDENTIAL, username="backup",
                                              password="pg-secret-sentinel")
        key = self.directory.parent / "protection-keys" / "protection-references.agekey"
        key.unlink()
        with self.assertRaises(OperationError) as raised:
            self.store.resolve_postgresql_credential(PG_CREDENTIAL)
        self.assertEqual(raised.exception.key, "ops.protection.reference_missing")
        self.assertFalse(key.exists())

    def test_target_profile_is_bound_to_one_s3_credential_reference(self):
        self.store.save_s3_credential(S3_CREDENTIAL, access_key="access", secret_key="secret")
        self.store.save_target("offsite-a", endpoint="https://s3.example.test",
                               bucket="atlas-backups", region="us-east-1",
                               credential_ref=S3_CREDENTIAL)
        adapter = self.store.create("offsite-a", S3_CREDENTIAL)
        self.assertEqual(adapter.target_id, "offsite-a")
        self.assertNotIn("secret", repr(adapter.config))
        with self.assertRaises(OperationError) as raised:
            self.store.create("offsite-a", "secret://s3/other@v1")
        self.assertEqual(raised.exception.key, "ops.protection.s3_target")

    def test_immutable_reference_is_idempotent_but_rejects_changed_content(self):
        self.store.save_age_recipient(AGE_KEY, recipient=RECIPIENT)
        self.store.save_age_recipient(AGE_KEY, recipient=RECIPIENT)
        with self.assertRaises(OperationError) as raised:
            self.store.save_age_recipient(AGE_KEY, recipient="age1" + "b" * 58)
        self.assertEqual(raised.exception.key, "ops.protection.reference_conflict")

    def test_missing_malformed_and_cross_role_references_fail_closed(self):
        with self.assertRaises(OperationError) as missing:
            self.store.resolve_s3_credential(S3_CREDENTIAL)
        self.assertEqual(missing.exception.key, "ops.protection.reference_missing")
        with self.assertRaises(OperationError) as invalid:
            self.store.resolve_s3_credential(PG_CREDENTIAL)
        self.assertEqual(invalid.exception.key, "ops.protection.reference_invalid")
        with self.assertRaises(OperationError) as unknown_provider:
            self.store.resolve("secret://unknown/name@v1")
        self.assertEqual(unknown_provider.exception.key, "ops.protection.reference_invalid")

    def test_changed_permissions_and_symlink_records_are_rejected(self):
        self.store.save_age_recipient(AGE_KEY, recipient=RECIPIENT)
        record = next((self.directory / "references").glob("*.json"))
        record.chmod(0o644)
        with self.assertRaises(OperationError) as permissions:
            self.store.resolve_age_recipient(AGE_KEY)
        self.assertEqual(permissions.exception.key, "ops.protection.private_file")

        record.chmod(0o600)
        record.unlink()
        record.symlink_to(Path(__file__))
        with self.assertRaises(OperationError) as symlink:
            self.store.resolve_age_recipient(AGE_KEY)
        self.assertEqual(symlink.exception.key, "ops.protection.private_file")

    def test_tampered_json_is_rejected_without_echoing_contents(self):
        self.store.save_age_recipient(AGE_KEY, recipient=RECIPIENT)
        record = next((self.directory / "references").glob("*.json"))
        record.write_text(json.dumps({"schemaVersion": "wrong", "secret": "sentinel"}))
        record.chmod(0o600)
        with self.assertRaises(OperationError) as raised:
            self.store.resolve_age_recipient(AGE_KEY)
        self.assertEqual(raised.exception.key, "ops.protection.reference_invalid")
        self.assertNotIn("sentinel", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
