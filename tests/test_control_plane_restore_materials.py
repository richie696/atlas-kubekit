# SPDX-License-Identifier: MIT
"""C2 materializer tests execute the actual fixed remote script in a private tree."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations.protection import control_plane_restore_materials as materials


class LocalScriptSSH:
    def __init__(self):
        self.calls = 0

    def run_script(self, target, script, *, timeout):
        self.calls += 1
        result = subprocess.run(["bash", "-s"], input=script, capture_output=True,
                                 check=False, timeout=timeout)
        if result.returncode:
            raise OperationError("ops.error.target")
        return result.stdout


class ControlPlaneRestoreMaterialsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)
        self.target_id = "cp-dr-test-01"
        self.base = self.root / self.target_id
        self.incoming = self.base / "incoming"
        self.incoming.mkdir(parents=True, mode=0o700)
        self.base.chmod(0o700)
        self.incoming.chmod(0o700)
        self.archive = self.incoming / "payload.tar"
        self.archive.chmod(0o600) if self.archive.exists() else None
        self.payloads = {path: ("material:" + path).encode() for path in materials._MATERIAL_PATHS}
        self.payloads["snapshot.db"] = b"etcd-snapshot" * 150000
        self.records = {path: {"size": len(value), "sha256": hashlib.sha256(value).hexdigest()}
                        for path, value in self.payloads.items()}
        self.identity = {"runId": "run-test", "scope": "control-plane",
                         "clusterIdentity": "cluster-test"}
        self._write_archive()
        self.staged = SimpleNamespace(
            path=str(self.base) + "/incoming/payload.tar",
            size=self.archive.stat().st_size,
            sha256=self._hash(self.archive),
        )
        self.verified = SimpleNamespace(
            archive_manifest={**self.identity, "files": [
                {"path": path, **record} for path, record in self.records.items()
            ]},
        )
        self.manifest = {"clusterIdentity": "cluster-test"}
        self.target = SimpleNamespace(
            restore_target_id=self.target_id, isolated=True,
            data_directory=str(self.base),
        )
        self.ssh = LocalScriptSSH()

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _hash(path):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(65536), b""):
                digest.update(block)
        return digest.hexdigest()

    def _write_archive(self):
        manifest = {**self.identity, "files": [
            {"path": path, **record} for path, record in self.records.items()
        ]}
        with tarfile.open(self.archive, "w") as output:
            values = {"manifest.json": json.dumps(manifest).encode(), **self.payloads}
            for path, value in values.items():
                member_name = path if path in ("manifest.json", "snapshot.db") else "payload/" + path
                info = tarfile.TarInfo(member_name)
                info.size = len(value)
                info.mode = 0o600
                import io
                output.addfile(info, io.BytesIO(value))
        self.archive.chmod(0o600)

    def _run(self):
        with patch.object(materials, "_TARGET_ROOT", str(self.root) + "/"):
            return materials.ControlPlaneRestoreMaterializer(self.ssh).materialize(
                self.staged, self.target, self.verified, self.manifest,
            )

    def test_materializes_only_authenticated_files_and_streams_snapshot(self):
        result = Path(self._run())
        self.assertEqual(result, self.incoming / "materials")
        for path, value in self.payloads.items():
            destination = result / "rootfs" / (path if path != "snapshot.db" else "snapshot.db")
            if path == "snapshot.db":
                destination = result / "rootfs" / "snapshot.db"
            self.assertEqual(destination.read_bytes(), value)
            self.assertEqual(os.stat(destination).st_mode & 0o777, 0o600)
        marker = json.loads((result / "stage.json").read_text())
        self.assertEqual(marker["archiveSha256"], self.staged.sha256)

    def test_exact_retry_is_idempotent_and_changed_material_is_refused(self):
        first = self._run()
        self.assertEqual(self._run(), first)
        destination = Path(first) / "rootfs" / "etc/kubernetes/pki/ca.key"
        destination.write_bytes(b"tampered")
        with self.assertRaises(OperationError):
            self._run()
        self.assertEqual(self.ssh.calls, 3)

    def test_corrupt_archive_digest_is_rejected_without_material_directory(self):
        self.archive.write_bytes(b"changed")
        with self.assertRaises(OperationError):
            self._run()
        self.assertFalse((self.incoming / "materials").exists())

    def test_retry_rejects_unexpected_files_in_material_directory(self):
        result = Path(self._run())
        extra = result / "rootfs" / "unexpected"
        extra.write_text("unowned material")
        extra.chmod(0o600)
        with self.assertRaises(OperationError):
            self._run()

    def test_wrong_cluster_or_incomplete_material_is_rejected_before_ssh(self):
        self.manifest["clusterIdentity"] = "another-cluster"
        with self.assertRaises(OperationError):
            self._run()
        self.manifest["clusterIdentity"] = "cluster-test"
        self.verified.archive_manifest["files"] = []
        with self.assertRaises(OperationError):
            self._run()
        self.assertEqual(self.ssh.calls, 0)

    def test_nonisolated_target_and_unregistered_stage_path_are_refused(self):
        self.target.isolated = False
        with self.assertRaises(OperationError):
            self._run()
        self.target.isolated = True
        self.staged.path = "/tmp/payload.tar"
        with self.assertRaises(OperationError):
            self._run()
        self.assertEqual(self.ssh.calls, 0)


if __name__ == "__main__":
    unittest.main()
