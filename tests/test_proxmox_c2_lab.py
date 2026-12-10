# SPDX-License-Identifier: MIT
"""Safety and plan tests for the fixed Proxmox C2 lab provisioner."""
import ast
import base64
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.e2e import proxmox_c2_lab


class ProxmoxC2LabTest(unittest.TestCase):
    def test_inventory_is_fixed_and_keeps_api_vip_unassigned(self):
        self.assertEqual([node["vmid"] for node in proxmox_c2_lab.INVENTORY],
                         [142, 143, 144, 145, 146])
        self.assertEqual([node["address"] for node in proxmox_c2_lab.INVENTORY],
                         ["10.20.1.50", "10.20.1.51", "10.20.1.52",
                          "10.20.1.53", "10.20.1.54"])
        self.assertNotIn(proxmox_c2_lab.API_VIP,
                         [node["address"] for node in proxmox_c2_lab.INVENTORY])

    def test_restore_target_inventory_is_fixed_and_vip_is_not_assigned_to_a_vm(self):
        self.assertEqual([node["vmid"] for node in proxmox_c2_lab.RESTORE_TARGET_INVENTORY],
                         [147, 148])
        self.assertEqual([node["address"] for node in proxmox_c2_lab.RESTORE_TARGET_INVENTORY],
                         ["10.20.1.56", "10.20.1.57"])
        self.assertEqual(proxmox_c2_lab.RESTORE_TARGET_API_VIP, "10.20.1.58")
        self.assertNotIn(proxmox_c2_lab.RESTORE_TARGET_API_VIP,
                         [node["address"] for node in proxmox_c2_lab.RESTORE_TARGET_INVENTORY])

    def test_restore_target_remote_plan_is_owned_and_never_initializes_control_plane(self):
        source = proxmox_c2_lab.build_remote_program("apply", "restore-target").decode()
        ast.parse(source)
        encoded = re.search(r'base64\.b64decode\("([A-Za-z0-9+/=]+)"\)', source).group(1)
        payload = json.loads(base64.b64decode(encoded))
        self.assertEqual(payload["owner"], "Atlas KubeKit 0.5.0 C2 blank restore target")
        self.assertEqual(payload["apiVIP"], "10.20.1.58")
        self.assertEqual([item["vmid"] for item in payload["inventory"]], [147, 148])
        self.assertNotIn('["qm", "destroy"', source)
        self.assertNotIn('["qm", "reset"', source)
        self.assertNotIn("kubeadm init", source)

    def test_remote_program_is_valid_python_and_has_no_delete_or_reset(self):
        source = proxmox_c2_lab._REMOTE.replace(
            "@PAYLOAD@", proxmox_c2_lab._payload("apply"),
        )
        ast.parse(source)
        self.assertIn('["qm", "clone"', source)
        self.assertIn('["qm", "start"', source)
        self.assertNotIn('["qm", "destroy"', source)
        self.assertNotIn('["qm", "reset"', source)
        self.assertNotIn("kubeadm init", source)
        self.assertIn('] + [api_vip]', source)
        self.assertIn('"vm-start-not-confirmed"', source)
        self.assertIn('"apiVIP": api_vip', source)
        self.assertNotIn('"apiVIP": API_VIP', source)

    def test_mode_is_embedded_as_json_and_not_shell_code(self):
        source = proxmox_c2_lab.build_remote_program("plan").decode()
        encoded = re.search(
            r'base64\.b64decode\("([A-Za-z0-9+/=]+)"\)', source,
        ).group(1)
        payload = json.loads(base64.b64decode(encoded))
        self.assertEqual(payload["mode"], "plan")
        self.assertEqual(payload["apiVIP"], "10.20.1.55")
        with self.assertRaises(ValueError):
            proxmox_c2_lab.build_remote_program("arbitrary")

    def test_host_fingerprint_check_uses_only_pinned_ed25519_key(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "host"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                            "-f", str(key)], check=True)
            fingerprint = subprocess.check_output(
                ["ssh-keygen", "-lf", str(key) + ".pub"], text=True,
            ).split()[1]
            known_hosts = Path(directory) / "known_hosts"
            known_hosts.write_text(
                "10.20.1.10 " + key.with_suffix(".pub").read_text().split()[0]
                + " " + key.with_suffix(".pub").read_text().split()[1] + "\n"
            )
            with patch.object(proxmox_c2_lab, "PVE_HOSTKEY_SHA256", fingerprint):
                self.assertEqual(proxmox_c2_lab._fingerprint_from_known_hosts(known_hosts),
                                 fingerprint)

    def test_invalid_apply_confirmation_stops_before_ssh(self):
        with patch("tests.e2e.proxmox_c2_lab.subprocess.run") as run:
            with self.assertRaises(SystemExit):
                proxmox_c2_lab.main(["--apply", "--confirm", "CREATE EVERYTHING"])
            run.assert_not_called()

    def test_restore_target_requires_its_own_explicit_confirmation_before_ssh(self):
        with patch("tests.e2e.proxmox_c2_lab.subprocess.run") as run:
            with self.assertRaises(SystemExit):
                proxmox_c2_lab.main(["--profile", "restore-target", "--apply",
                                     "--confirm", proxmox_c2_lab.CONFIRMATION])
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
