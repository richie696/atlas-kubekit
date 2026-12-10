# SPDX-License-Identifier: MIT
import tempfile
from pathlib import Path
import unittest

from tests.e2e.manager_recovery_catalog_runner import (
    decrypt_verified_artifact,
    run_interactive_menu,
    run_expected_failure,
)


class ManagerRecoveryCatalogRunnerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.cli = root / "fake-06"
        self.cli.write_text("#!/bin/sh\nprintf '%s\\n' 'expected refusal' >&2\nexit 1\n",
                            encoding="utf-8")
        self.cli.chmod(0o700)
        self.output_directory = root / "reports"
        self.output_directory.mkdir(mode=0o700)

    def tearDown(self):
        self.temporary.cleanup()

    def test_accepts_only_nonzero_exit_with_expected_error_and_no_secret(self):
        stderr = run_expected_failure(
            self.cli, ["--recovery-points-list"], {}, ("secret-sentinel",),
            "expected refusal", self.output_directory,
        )
        self.assertIn("expected refusal", stderr)

    def test_rejects_successful_command(self):
        self.cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "failure-classification-mismatch"):
            run_expected_failure(
                self.cli, [], {}, (), "expected refusal", self.output_directory,
            )

    def test_rejects_unexpected_error(self):
        with self.assertRaisesRegex(RuntimeError, "failure-classification-mismatch"):
            run_expected_failure(
                self.cli, [], {}, (), "different refusal", self.output_directory,
            )

    def test_rejects_output_containing_secret(self):
        self.cli.write_text("#!/bin/sh\nprintf '%s\\n' 'sentinel' >&2\nexit 1\n",
                            encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "failure-classification-mismatch"):
            run_expected_failure(
                self.cli, [], {}, ("sentinel",), "sentinel", self.output_directory,
            )

    def test_interactive_menu_selection_tracks_menu_growth(self):
        from scripts.operations.navigation import GROUPS

        backup_index = next(index for index, (name, _) in enumerate(GROUPS, 1)
                            if name == "backup")
        actions = next(actions for name, actions in GROUPS if name == "backup")
        list_index = actions.index("recovery-points-list") + 1
        fetch_index = actions.index("recovery-point-fetch") + 1
        self.assertGreater(backup_index, 0)
        self.assertGreater(list_index, 0)
        self.assertGreater(fetch_index, list_index)

    def test_decrypts_private_artifact_and_checks_known_plaintext(self):
        import hashlib
        from unittest.mock import Mock

        identity_directory = self.output_directory / "identity"
        identity_directory.mkdir(mode=0o700)
        identity = identity_directory / "identity.txt"
        identity.write_text("test identity", encoding="utf-8")
        identity.chmod(0o600)
        ciphertext = self.output_directory / "artifact.age"
        ciphertext.write_bytes(b"age ciphertext")
        plaintext = b"known fixture payload"
        runner = Mock(return_value=Mock(returncode=0, stdout=plaintext))
        digest = decrypt_verified_artifact(
            identity, ciphertext, hashlib.sha256(plaintext).hexdigest(), runner,
        )
        self.assertEqual(hashlib.sha256(plaintext).hexdigest(), digest)
        self.assertEqual(str(identity), runner.call_args.args[0][3])

    def test_rejects_plaintext_checksum_mismatch(self):
        from unittest.mock import Mock

        identity_directory = self.output_directory / "identity"
        identity_directory.mkdir(mode=0o700)
        identity = identity_directory / "identity.txt"
        identity.write_text("test identity", encoding="utf-8")
        identity.chmod(0o600)
        ciphertext = self.output_directory / "artifact.age"
        ciphertext.write_bytes(b"age ciphertext")
        runner = Mock(return_value=Mock(returncode=0, stdout=b"unexpected"))
        with self.assertRaisesRegex(RuntimeError, "plaintext-checksum-mismatch"):
            decrypt_verified_artifact(identity, ciphertext, "0" * 64, runner)

    def test_rejects_insecure_recovery_identity_permissions(self):
        from unittest.mock import Mock

        identity = self.output_directory / "identity.txt"
        identity.write_text("test identity", encoding="utf-8")
        identity.chmod(0o644)
        ciphertext = self.output_directory / "artifact.age"
        ciphertext.write_bytes(b"age ciphertext")
        with self.assertRaisesRegex(RuntimeError, "identity-file-is-not-private"):
            decrypt_verified_artifact(identity, ciphertext, "0" * 64, Mock())


if __name__ == "__main__":
    unittest.main()
