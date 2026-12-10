# SPDX-License-Identifier: MIT
"""Safety contract tests for VM117's read-only Proxmox host-key check."""
import ast
import base64
import json
import re
import unittest
from unittest import mock

from tests.e2e import proxmox_vm117_ssh_hostkey_live as check


FINGERPRINT = "SHA256:pN1oSt4ALIoibU4bxupIIv5HAC/W71o/yoQcN7+1PYs"


class ProxmoxVm117HostkeyTest(unittest.TestCase):
    def test_fingerprint_format_is_strict(self):
        self.assertEqual(check.validate_fingerprint(FINGERPRINT), FINGERPRINT)
        for value in ("", FINGERPRINT[:-1], FINGERPRINT + "x", "SHA256:bad"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                check.validate_fingerprint(value)

    def test_remote_payload_is_fixed_read_only_and_compares_expected_pin(self):
        source = check.remote_program(FINGERPRINT).decode()
        ast.parse(source)
        encoded = re.search(r'b64decode\("([A-Za-z0-9+/=]+)"\)', source).group(1)
        payload = json.loads(base64.b64decode(encoded))
        self.assertEqual(payload, {"expectedFingerprint": FINGERPRINT})
        self.assertIn('["qm", "config", "117"]', source)
        self.assertIn('["qm", "status", "117"]', source)
        self.assertIn('["qm", "guest", "exec", "117", "--synchronous", "1"', source)
        self.assertIn('"/etc/ssh/ssh_host_ed25519_key.pub"', source)
        self.assertIn('"fingerprint-mismatch"', source)
        for mutation in ('["qm", "start"', '["qm", "shutdown"',
                         '["qm", "set"', '["qm", "destroy"',
                         '["qm", "reset"'):
            self.assertNotIn(mutation, source)

    def test_invalid_expected_fingerprint_fails_before_remote_execution(self):
        with mock.patch.object(check.subprocess, "run") as run:
            with self.assertRaises(SystemExit) as failure:
                check.main(["--expected-fingerprint", "SHA256:bad"])
            self.assertEqual(failure.exception.code, 2)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
