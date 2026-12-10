# SPDX-License-Identifier: MIT
"""Contract and safety checks for fixed Proxmox QGA guest preparation."""
import ast
import base64
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from tests.e2e import proxmox_guest_prepare


class ProxmoxGuestPrepareTest(unittest.TestCase):
    def _public_key(self, directory):
        private = Path(directory) / "fixture"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                        "-f", str(private)], check=True)
        return Path(str(private) + ".pub")

    def test_only_fixed_c2_targets_are_supported(self):
        for name, vmid in (("cp1", 142), ("w1", 143), ("w2", 144),
                           ("lb1", 145), ("lb2", 146)):
            source = proxmox_guest_prepare.build_remote_program(name, b"fixture").decode()
            ast.parse(source)
            encoded = source.split('payload = json.loads(base64.b64decode("', 1)[1].split('"))', 1)[0]
            payload = json.loads(base64.b64decode(encoded))
            self.assertEqual(payload["targetName"], name)
            self.assertEqual(payload["targetVMID"], vmid)
            self.assertEqual(payload["bundle"], base64.b64encode(b"fixture").decode())
        with self.assertRaises(ValueError):
            proxmox_guest_prepare.build_remote_program("unknown", b"fixture")

    def test_restore_target_profile_is_fixed_to_cp1_and_lb1(self):
        restore_inventory = proxmox_guest_prepare.proxmox_c2_lab.RESTORE_TARGET_INVENTORY
        self.assertEqual([(item["hostname"], item["vmid"]) for item in restore_inventory],
                         [("cp1", 147), ("lb1", 148)])
        for target in restore_inventory:
            name, vmid, address = target["hostname"], target["vmid"], target["address"]
            source = proxmox_guest_prepare.build_remote_program(
                name, b"fixture", profile="restore-target",
            ).decode()
            encoded = re.search(r'base64\.b64decode\("([A-Za-z0-9+/=]+)"\)', source).group(1)
            payload = json.loads(base64.b64decode(encoded))
            self.assertEqual(payload["targetVMID"], vmid)
            self.assertIn(address, [item["address"] for item in payload["inventory"]])
            self.assertEqual(payload["owner"], "Atlas KubeKit 0.5.0 C2 blank restore target")
        with self.assertRaises(ValueError):
            proxmox_guest_prepare.build_remote_program("w1", b"fixture",
                                                       profile="restore-target")

    def test_guest_driver_is_narrow_and_never_destroys_or_initializes_vm(self):
        source = proxmox_guest_prepare.build_remote_program("cp1", b"fixture").decode()
        ast.parse(source)
        self.assertIn('["qm", "guest", "exec"', source)
        self.assertIn("/usr/bin/script --quiet", source)
        self.assertIn("test -e /var/lib/k8s-deploy/ready", source)
        self.assertIn('"/dev/sdb"', source)
        self.assertIn('("cp", "worker", "lb")', source)
        self.assertIn("wait_for_guest_agent(target)", source)
        self.assertIn("phase1-resume-service-failed", source)
        self.assertNotIn('["qm", "destroy"', source)
        self.assertNotIn('["qm", "reset"', source)
        self.assertNotIn("kubeadm init", source)
        self.assertNotIn("--target-address", source)

    def test_bundle_contains_only_official_phase_one_runtime_and_public_key(self):
        with tempfile.TemporaryDirectory() as directory:
            public_key = self._public_key(directory)
            data = proxmox_guest_prepare._bundle(public_key)
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                names = set(archive.getnames())
                self.assertIn("atlas-kubekit-050-c2-bootstrap/01-prepare-node.sh", names)
                self.assertIn("atlas-kubekit-050-c2-bootstrap/scripts/stages/storage.py", names)
                self.assertIn("atlas-kubekit-050-c2-bootstrap/scripts/lib/network.sh", names)
                self.assertIn("atlas-kubekit-050-c2-bootstrap/scripts/lib/identity.sh", names)
                self.assertIn("atlas-kubekit-050-c2-bootstrap/authorized_key.pub", names)
                self.assertFalse(any(name.endswith("id_ed25519") for name in names))
                key = archive.extractfile(
                    "atlas-kubekit-050-c2-bootstrap/authorized_key.pub",
                ).read().decode().strip()
                self.assertEqual(key, public_key.read_text().strip())

    def test_bundle_rejects_non_ed25519_or_missing_public_key(self):
        with tempfile.TemporaryDirectory() as directory:
            invalid = Path(directory) / "bad.pub"
            invalid.write_text("ssh-rsa invalid-key\n")
            with self.assertRaises(RuntimeError):
                proxmox_guest_prepare._bundle(invalid)
            with self.assertRaises(RuntimeError):
                proxmox_guest_prepare._bundle(Path(directory) / "missing.pub")

    def test_timeout_cannot_exceed_guest_agent_orchestration_limit(self):
        with self.assertRaises(ValueError):
            proxmox_guest_prepare.build_remote_program("cp1", b"x", 2401)
        with self.assertRaises(ValueError):
            proxmox_guest_prepare.build_remote_program("cp1", b"x", 59)


if __name__ == "__main__":
    unittest.main()
