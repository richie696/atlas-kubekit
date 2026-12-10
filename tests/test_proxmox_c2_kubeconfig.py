import os
from pathlib import Path
import tempfile
import unittest

from tests.e2e import proxmox_c2_kubeconfig as exporter


VALID = b"""apiVersion: v1
kind: Config
clusters:
- cluster:
    certificate-authority-data: Y2E=
    server: https://10.20.1.55:6443
  name: c2
users:
- name: admin
  user:
    client-certificate-data: Y2VydA==
    client-key-data: a2V5
contexts:
- context:
    cluster: c2
    user: admin
  name: c2
current-context: c2
"""


class ProxmoxC2KubeconfigTest(unittest.TestCase):
    def test_exporter_reads_only_fixed_control_plane_guest(self):
        program = exporter.build_remote_program().decode()
        self.assertIn('"qm", "config", "142"', program)
        self.assertIn("atlas-050-c2-cp1", program)
        self.assertIn("10.20.1.50/24", program)
        self.assertIn("/etc/kubernetes/admin.conf", program)
        self.assertNotIn("qm set", program)
        self.assertNotIn("qm start", program)

    def test_kubeconfig_endpoint_must_match_fixed_c2_vip(self):
        exporter._validate_kubeconfig(VALID)
        with self.assertRaisesRegex(ValueError, "endpoint"):
            exporter._validate_kubeconfig(VALID.replace(b"10.20.1.55", b"10.20.1.90"))

    def test_export_creates_private_file_without_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "private" / "c2.config"
            exporter._atomic_create_private_file(target, VALID)
            self.assertEqual(target.read_bytes(), VALID)
            if os.name == "posix":
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
            with self.assertRaisesRegex(ValueError, "already exists"):
                exporter._atomic_create_private_file(target, b"replacement")
            self.assertEqual(target.read_bytes(), VALID)

    @unittest.skipUnless(os.name == "posix", "directory permission bits are POSIX-specific")
    def test_export_refuses_to_change_or_use_shared_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / "shared"
            shared.mkdir(mode=0o755)
            shared.chmod(0o755)
            target = shared / "c2.config"
            with self.assertRaisesRegex(ValueError, "not be accessible"):
                exporter._atomic_create_private_file(target, VALID)
            self.assertFalse(target.exists())
            self.assertEqual(shared.stat().st_mode & 0o777, 0o755)


if __name__ == "__main__":
    unittest.main()
