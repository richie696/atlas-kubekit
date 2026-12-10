# SPDX-License-Identifier: MIT
import base64
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from scripts.operations.models import OperationError
from scripts.operations.protection.control_plane_restore_transport import (
    ControlPlaneRestoreArtifactStager,
    _REMOTE_RECEIVER,
)


class FakePinnedSSH:
    def __init__(self):
        self.calls = []

    def run_stream(self, target, command, source, *, expected_size, expected_sha256, timeout):
        self.calls.append((target, command, Path(source), expected_size, expected_sha256, timeout))


class ControlPlaneRestoreTransportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)
        self.archive_path = self.root / "verified.tar"
        self.content = b"verified control-plane artifact" * 512
        self.archive_path.write_bytes(self.content)
        self.archive_path.chmod(0o600)
        self.artifact = SimpleNamespace(archive_path=self.archive_path,
                                        archive_manifest={"scope": "control-plane"})
        self.target = SimpleNamespace(
            restore_target_id="cp-dr-isolated-01", isolated=True,
            data_directory=("/var/lib/atlas-kubekit/control-plane-restore/"
                            "cp-dr-isolated-01"),
        )
        self.ssh = FakePinnedSSH()
        self.stager = ControlPlaneRestoreArtifactStager(self.ssh)

    def tearDown(self):
        self.temp.cleanup()

    def test_stage_uses_only_fixed_registered_destination_and_verified_digest(self):
        staged = self.stager.stage(self.artifact, self.target)
        digest = hashlib.sha256(self.content).hexdigest()
        self.assertEqual(staged.path, self.target.data_directory + "/incoming/payload.tar")
        self.assertEqual((staged.size, staged.sha256), (len(self.content), digest))
        self.assertEqual(len(self.ssh.calls), 1)
        target, command, source, size, checksum, timeout = self.ssh.calls[0]
        self.assertIs(target, self.target)
        self.assertEqual(source, self.archive_path)
        self.assertEqual((size, checksum, timeout), (len(self.content), digest, 1800))
        self.assertEqual(command[0:2], ["python3", "-c"])
        receiver = command[2]
        encoded = receiver.removeprefix("import base64;exec(base64.b64decode('").removesuffix("'))")
        self.assertEqual(base64.b64decode(encoded).decode("utf-8"), _REMOTE_RECEIVER)
        compile(_REMOTE_RECEIVER, "<c2-remote-receiver>", "exec")
        self.assertEqual(command[3:], [self.target.data_directory, str(len(self.content)), digest])

    def test_nonisolated_or_nonregistry_path_is_rejected_before_ssh(self):
        self.target.isolated = False
        with self.assertRaises(OperationError):
            self.stager.stage(self.artifact, self.target)
        self.target.isolated = True
        self.target.data_directory = "/var/lib/other/target"
        with self.assertRaises(OperationError):
            self.stager.stage(self.artifact, self.target)
        self.assertEqual(self.ssh.calls, [])

    def test_symlink_and_permissive_artifact_are_rejected_before_ssh(self):
        link = self.root / "artifact-link"
        link.symlink_to(self.archive_path)
        self.artifact.archive_path = link
        with self.assertRaises(OperationError):
            self.stager.stage(self.artifact, self.target)
        self.artifact.archive_path = self.archive_path
        self.archive_path.chmod(0o644)
        with self.assertRaises(OperationError):
            self.stager.stage(self.artifact, self.target)
        self.assertEqual(self.ssh.calls, [])


if __name__ == "__main__":
    unittest.main()
