# SPDX-License-Identifier: MIT
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection.age_identity_store import AgePrivateIdentityStore


KEY_REF = "age/restore-key@v3"
RECIPIENT = "age1" + "a" * 58


class AgePrivateIdentityStoreTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir(mode=0o700)
        age_keygen = self.bin / "age-keygen"
        age_keygen.write_text("#!" + sys.executable + "\nimport os\nprint(os.environ['ATLAS_TEST_RECIPIENT'])\n",
                             encoding="utf-8")
        age_keygen.chmod(0o700)
        self.identity = self.root / "identity.txt"
        self.identity.write_text("AGE-SECRET-KEY-1-private-sentinel\n", encoding="utf-8")
        self.identity.chmod(0o600)
        self.store = AgePrivateIdentityStore(self.root / "profiles")
        self.env = patch.dict(os.environ, {
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "ATLAS_TEST_RECIPIENT": RECIPIENT,
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def tearDown(self):
        self.temporary.cleanup()

    def test_keeps_identity_external_and_resolves_exact_recipient_binding(self):
        path = self.store.register(KEY_REF, self.identity)
        self.assertEqual(self.store.resolve(KEY_REF), self.identity)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.directory.stat().st_mode & 0o777, 0o700)
        self.assertNotIn("AGE-SECRET-KEY", path.read_text(encoding="utf-8"))
        self.assertIn(RECIPIENT, json.loads(path.read_text(encoding="utf-8"))["recipient"])

    def test_changed_public_identity_is_rejected(self):
        self.store.register(KEY_REF, self.identity)
        with patch.dict(os.environ, {"ATLAS_TEST_RECIPIENT": "age1" + "b" * 58}):
            with self.assertRaises(OperationError) as raised:
                self.store.resolve(KEY_REF)
        self.assertEqual(raised.exception.key, "ops.protection.reference_invalid")

    def test_identity_must_be_owner_private_regular_and_not_a_symlink(self):
        self.identity.chmod(0o644)
        with self.assertRaises(OperationError) as mode:
            self.store.register(KEY_REF, self.identity)
        self.assertEqual(mode.exception.key, "ops.protection.private_file")
        self.identity.chmod(0o600)
        link = self.root / "identity-link"
        link.symlink_to(self.identity)
        with self.assertRaises(OperationError) as symlink:
            self.store.register(KEY_REF, link)
        self.assertEqual(symlink.exception.key, "ops.protection.private_file")

    def test_private_identity_reference_is_versioned_and_immutable(self):
        with self.assertRaises(OperationError):
            self.store.register("restore-key", self.identity)
        self.store.register(KEY_REF, self.identity)
        other = self.root / "other-identity.txt"
        other.write_text("AGE-SECRET-KEY-1-other\n", encoding="utf-8")
        other.chmod(0o600)
        with self.assertRaises(OperationError) as changed:
            self.store.register(KEY_REF, other)
        self.assertEqual(changed.exception.key, "ops.protection.reference_conflict")


if __name__ == "__main__":
    unittest.main()
