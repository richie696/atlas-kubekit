# SPDX-License-Identifier: MIT
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from scripts.operations.arguments import parser_for
from scripts.operations.commands.control_plane_restore_preflight import perform
from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_probe import ControlPlaneTargetPreflightReport
from scripts.operations.protection.control_plane_restore_target import ControlPlaneRestoreTargetStore


class Probe:
    def inspect_target(self, target):
        return ControlPlaneTargetPreflightReport(
            target.restore_target_id, "cp1", target.host, target.api_vip, 6443,
            "ubuntu 24.04", "x86_64", "v1.33.2",
            (target.host,), (target.api_vip,),
            ("registered-host-key", "kubeadm-present",
             "api-vip-not-serving-kubernetes-api"),
        )


class ControlPlaneRestorePreflightCommandTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)
        self.identity = self.root / "ssh-key"
        self.identity.write_text("test private key reference\n", encoding="utf-8")
        self.identity.chmod(0o600)
        self.store = ControlPlaneRestoreTargetStore(self.root / "profiles")
        self.store.save(
            "cp-dr-isolated-01", host="10.20.1.27", ssh_user="ubuntu", ssh_port=22,
            host_key_fingerprint="SHA256:" + "A" * 43,
            ssh_identity_file=str(self.identity), api_vip="10.20.1.31", isolated=True,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_official_command_prints_read_only_report_and_never_claims_restore_authority(self):
        args = SimpleNamespace(profile_dir=str(self.root / "profiles"),
                               control_plane_restore_target_id="cp-dr-isolated-01")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = perform(args, lambda key, *values: key, probe_factory=Probe)
        report = json.loads(output.getvalue())
        self.assertEqual(result, 0)
        self.assertEqual(report["scope"], "read-only-target-host-and-api-vip")
        self.assertFalse(report["restorePermitted"])
        self.assertEqual(report["restoreTargetId"], "cp-dr-isolated-01")
        self.assertEqual(report["targetAddresses"], ["10.20.1.27"])
        self.assertEqual(report["resolvedApiVIPAddresses"], ["10.20.1.31"])
        self.assertEqual(report["apiPort"], 6443)

    def test_cli_parser_exposes_target_preflight_and_registered_target_argument(self):
        args = parser_for("en").parse_args([
            "--control-plane-restore-preflight",
            "--control-plane-restore-target-id", "cp-dr-isolated-01",
        ])
        self.assertEqual(args.action, "control-plane-restore-preflight")
        self.assertEqual(args.control_plane_restore_target_id, "cp-dr-isolated-01")

    def test_unknown_target_never_calls_preflight(self):
        args = SimpleNamespace(profile_dir=str(self.root / "profiles"),
                               control_plane_restore_target_id="missing-target")
        with self.assertRaises(OperationError):
            perform(args, lambda key, *values: key, probe_factory=Probe)


if __name__ == "__main__":
    unittest.main()
