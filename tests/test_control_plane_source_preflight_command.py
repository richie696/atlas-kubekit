# SPDX-License-Identifier: MIT
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from scripts.operations.arguments import parser_for
from scripts.operations.commands.control_plane_source_preflight import perform
from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_source_probe import ControlPlaneSourceIsolationReport
from scripts.operations.protection.control_plane_source_target import ControlPlaneSourceTargetStore


class Probe:
    def inspect_registered_source(self, source):
        return ControlPlaneSourceIsolationReport(
            source.source_target_id, source.cluster_identity, source.api_vip, "cp1",
            source.host_key_fingerprint,
            ("registered-source-host-key", "source-kubelet-stopped", "source-api-vip-refused"),
        )


class ControlPlaneSourcePreflightCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)
        self.identity = self.root / "ssh-key"
        self.identity.write_text("private key reference", encoding="utf-8")
        self.identity.chmod(0o600)
        self.store = ControlPlaneSourceTargetStore(self.root / "profiles")
        self.store.save(
            "source-cp-01", "cluster-lab-0001", host="10.20.1.23", ssh_user="ubuntu",
            ssh_port=22, host_key_fingerprint="SHA256:" + "A" * 43,
            ssh_identity_file=str(self.identity), api_vip="10.20.1.30",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_official_command_reports_only_read_only_isolation_evidence(self):
        args = SimpleNamespace(
            profile_dir=str(self.root / "profiles"),
            control_plane_source_cluster_identity="cluster-lab-0001",
            control_plane_source_target_id="source-cp-01",
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(perform(args, lambda key, *values: key, probe_factory=Probe), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["scope"], "read-only-source-control-plane-and-api-vip")
        self.assertFalse(report["restorePermitted"])
        self.assertEqual(report["clusterIdentity"], "cluster-lab-0001")

    def test_wrong_source_target_id_is_rejected_before_probe(self):
        args = SimpleNamespace(
            profile_dir=str(self.root / "profiles"),
            control_plane_source_cluster_identity="cluster-lab-0001",
            control_plane_source_target_id="another-source",
        )
        with self.assertRaises(OperationError):
            perform(args, lambda key, *values: key, probe_factory=Probe)

    def test_parser_exposes_registered_source_identity_and_target(self):
        args = parser_for("en").parse_args([
            "--control-plane-source-isolation-preflight",
            "--control-plane-source-cluster-identity", "cluster-lab-0001",
            "--control-plane-source-target-id", "source-cp-01",
        ])
        self.assertEqual(args.action, "control-plane-source-isolation-preflight")
        self.assertEqual(args.control_plane_source_cluster_identity, "cluster-lab-0001")
        self.assertEqual(args.control_plane_source_target_id, "source-cp-01")


if __name__ == "__main__":
    unittest.main()
