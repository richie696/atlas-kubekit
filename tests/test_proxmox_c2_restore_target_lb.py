# SPDX-License-Identifier: MIT
"""Safety checks for the fixed isolated C2 restore-target preparation adapter."""
import ast
import base64
import io
import json
import re
import tarfile
import unittest
from unittest.mock import patch

from tests.e2e import proxmox_c2_restore_target_lb as runner


class ProxmoxC2RestoreTargetLbTest(unittest.TestCase):
    def test_remote_program_is_syntax_valid_fixed_and_non_destructive(self):
        source = runner.build_remote_program(b"fixture").decode()
        ast.parse(source)
        encoded = re.search(r'base64\.b64decode\("([A-Za-z0-9+/=]+)"\)', source).group(1)
        payload = json.loads(base64.b64decode(encoded))
        self.assertEqual(payload["cp"]["vmid"], 147)
        self.assertEqual(payload["lb"]["vmid"], 148)
        self.assertEqual(payload["apiVIP"], "10.20.1.58")
        self.assertIn("setup-lb.sh", source)
        self.assertIn("setup-k8s-node.sh", source)
        self.assertIn("DATA_DEVICE", source)
        self.assertIn("stage_bundle(bundle, cp)", source)
        self.assertIn("stage_bundle(bundle, lb)", source)
        self.assertIn('"restore-target-ready"', source)
        self.assertGreaterEqual(source.count('guest(cp["vmid"], ["/bin/rm", "-rf", stage])'), 1)
        self.assertIn("restore-control-plane-is-not-blank", source)
        self.assertNotIn('["qm", "destroy"', source)
        self.assertNotIn('["qm", "reset"', source)
        self.assertNotIn('"kubeadm init"', source)

    def test_bundle_contains_official_setup_stage_and_no_private_material(self):
        data = runner._bundle()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            names = archive.getnames()
        self.assertIn("scripts/stages/setup-lb.sh", names)
        self.assertIn("scripts/stages/setup-k8s-node.sh", names)
        self.assertIn("scripts/lib/stage-runtime.sh", names)
        self.assertFalse(any(name.endswith((".pem", ".key", "id_ed25519")) for name in names))

    def test_confirmation_mismatch_stops_before_ssh(self):
        with patch("tests.e2e.proxmox_c2_restore_target_lb.subprocess.run") as run:
            with self.assertRaises(ValueError):
                runner.build_remote_program(b"fixture", "CONFIGURE OTHER")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
