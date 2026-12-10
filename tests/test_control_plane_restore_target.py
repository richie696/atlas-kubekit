# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import tempfile
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_target import ControlPlaneRestoreTargetStore


class ControlPlaneRestoreTargetStoreTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.key = self.root / "id_ed25519"
        self.key.write_text("external private key placeholder\n", encoding="utf-8")
        self.key.chmod(0o600)
        self.store = ControlPlaneRestoreTargetStore(self.root / "profiles")

    def tearDown(self):
        self.temporary.cleanup()

    def save(self, **overrides):
        values = dict(
            target_id="cp-dr-isolated-01", host="10.20.1.27", ssh_user="ubuntu",
            ssh_port=22, host_key_fingerprint="SHA256:" + "A" * 43,
            ssh_identity_file=str(self.key), api_vip="10.20.1.31", isolated=True,
        )
        values.update(overrides)
        return self.store.save(**values)

    def test_registered_target_has_fixed_safe_paths_and_owner_only_profile(self):
        path = self.save()
        target = self.store.resolve("cp-dr-isolated-01")
        self.assertEqual((target.host, target.ssh_user, target.ssh_port),
                         ("10.20.1.27", "ubuntu", 22))
        self.assertEqual(target.host_key_fingerprint, "SHA256:" + "A" * 43)
        self.assertEqual(target.api_vip, "10.20.1.31")
        self.assertEqual(target.data_directory,
                         "/var/lib/atlas-kubekit/control-plane-restore/cp-dr-isolated-01")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("private key placeholder", json.dumps(record))
        self.assertEqual([row.restore_target_id for row in self.store.list()],
                         ["cp-dr-isolated-01"])

    def test_registration_rejects_unconfirmed_or_unsafe_target_fields(self):
        for override in (
            {"isolated": False}, {"host": "10.20.1.999"},
            {"host_key_fingerprint": "SHA256:unverified"},
            {"ssh_user": "ubuntu;touch /tmp/pwned"},
            {"ssh_port": True}, {"api_vip": "2001:db8::1"},
        ):
            with self.subTest(override=override), self.assertRaises(OperationError):
                self.save(**override)

    def test_target_registration_is_immutable_and_replay_safe(self):
        self.save()
        self.save()
        with self.assertRaises(OperationError) as raised:
            self.save(host="10.20.1.28")
        self.assertEqual(raised.exception.key, "ops.protection.reference_conflict")

    def test_identity_key_must_be_owned_and_mode_0600(self):
        self.key.chmod(0o644)
        with self.assertRaises(OperationError) as raised:
            self.save()
        self.assertEqual(raised.exception.key, "ops.protection.private_file")

    def test_tampered_profile_and_key_replacement_fail_closed(self):
        path = self.save()
        value = json.loads(path.read_text(encoding="utf-8"))
        value["dataDirectory"] = "/etc"
        path.write_text(json.dumps(value), encoding="utf-8")
        path.chmod(0o600)
        with self.assertRaises(OperationError):
            self.store.resolve("cp-dr-isolated-01")

        path.unlink()
        self.save()
        self.key.chmod(0o644)
        with self.assertRaises(OperationError):
            self.store.resolve("cp-dr-isolated-01")


if __name__ == "__main__":
    unittest.main()
