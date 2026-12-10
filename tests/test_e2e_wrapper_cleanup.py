# SPDX-License-Identifier: MIT
"""Regression checks for temporary-resource cleanup in live E2E wrappers."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SMOKE_SCRIPT = REPO_ROOT / "tests/e2e/run_s3_recovery_points_smoke.sh"
POSTGRES_S3_SCRIPT = REPO_ROOT / "tests/e2e/run_postgresql_s3_backup_smoke.sh"
CONTROL_PLANE_SCRIPT = REPO_ROOT / "tests/e2e/run_control_plane_backup_smoke.sh"
CONTROL_PLANE_CLI_SCRIPT = REPO_ROOT / "tests/e2e/run_control_plane_backup_cli_smoke.sh"
CONTROL_PLANE_S3_SCRIPT = REPO_ROOT / "tests/e2e/run_control_plane_s3_backup_smoke.sh"
MANAGER_CATALOG_SCRIPT = REPO_ROOT / "tests/e2e/run_manager_recovery_catalog_smoke.sh"


class E2EWrapperCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="atlas-s3-cleanup-test-")
        self.root = Path(self.temp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.temp_root = self.root / "tmp"
        self.temp_root.mkdir()
        self.host_key = self.root / "host_ed25519"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.host_key)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        public_fields = self.host_key.with_suffix(".pub").read_text().split()
        self.fingerprint = subprocess.check_output(
            ["ssh-keygen", "-lf", str(self.host_key.with_suffix(".pub"))], text=True
        ).split()[1]
        self.ssh_config = self.root / "ssh_config"
        self.ssh_config.write_text("Host *\n  BatchMode yes\n")
        self.temp_record = self.root / "remote-temp-path"
        self.cp_temp_record = self.root / "remote-cp-temp-path"
        self.cp_cli_temp_record = self.root / "remote-cp-cli-temp-path"
        self.cp_s3_temp_record = self.root / "remote-cp-s3-temp-path"
        self.cp_s3_command_record = self.root / "remote-cp-s3-command"
        self.local_temp_record = self.root / "local-temp-path"
        self.local_cp_s3_temp_record = self.root / "local-cp-s3-temp-path"
        self._write_executable(
            "ssh-keyscan",
            "#!/usr/bin/env python3\n"
            "import os\n"
            "print(os.environ['ATLAS_FAKE_SCAN'])\n",
        )
        self._write_executable(
            "ssh",
            """#!/usr/bin/env python3
import os
import re
import shutil
import subprocess
import sys

command = sys.argv[-1]
if command.startswith("mktemp -d /tmp/atlas-kubekit-s3-e2e."):
    path = subprocess.check_output(
        ["mktemp", "-d", "/tmp/atlas-kubekit-s3-e2e.XXXXXX"], text=True
    ).strip()
    open(os.environ["ATLAS_FAKE_TEMP_RECORD"], "w").write(path)
    print(path)
elif command.startswith("mktemp -d /tmp/atlas-kubekit-cp-e2e."):
    path = subprocess.check_output(
        ["mktemp", "-d", "/tmp/atlas-kubekit-cp-e2e.XXXXXX"], text=True
    ).strip()
    open(os.environ["ATLAS_FAKE_CP_TEMP_RECORD"], "w").write(path)
    print(path)
elif command.startswith("mktemp -d /tmp/atlas-kubekit-cp-cli-e2e."):
    path = subprocess.check_output(
        ["mktemp", "-d", "/tmp/atlas-kubekit-cp-cli-e2e.XXXXXX"], text=True
    ).strip()
    open(os.environ["ATLAS_FAKE_CP_CLI_TEMP_RECORD"], "w").write(path)
    print(path)
elif command.startswith("mktemp -d /tmp/atlas-kubekit-cp-s3-e2e."):
    path = subprocess.check_output(
        ["mktemp", "-d", "/tmp/atlas-kubekit-cp-s3-e2e.XXXXXX"], text=True
    ).strip()
    open(os.environ["ATLAS_FAKE_CP_S3_TEMP_RECORD"], "w").write(path)
    print(path)
elif command.startswith("tar -xzf - -C '"):
    match = re.fullmatch(r"tar -xzf - -C '([^']+)'", command)
    if not match:
        sys.exit(90)
    sys.exit(subprocess.run(
        ["tar", "-xzf", "-", "-C", match.group(1)], stdin=sys.stdin.buffer
    ).returncode)
elif command.startswith("sudo -n bash -s -- '"):
    sys.stdin.buffer.read()
    key = "ATLAS_FAKE_CP_CLI_E2E_EXIT" if "atlas-kubekit-cp-cli-e2e." in command else "ATLAS_FAKE_CP_E2E_EXIT"
    sys.exit(int(os.environ.get(key, "0")))
elif command.startswith("sudo -n env PYTHONPATH="):
    sys.stdin.buffer.read()
    open(os.environ["ATLAS_FAKE_CP_S3_COMMAND_RECORD"], "w").write(command)
    sys.exit(int(os.environ.get("ATLAS_FAKE_CP_S3_E2E_EXIT", "0")))
elif command == "sudo -n python3 -":
    sys.stdin.buffer.read()
    print('{"accessKey":"' + 'A' * 32 + '","secretKey":"' + 'b' * 64 + '","endpoint":"http://10.20.1.21:9000","bucket":"atlas-e0-temporary","targetId":"e0-rustfs","insecureLabHttp":true,"createBucket":true}')
    sys.exit(0)
elif "sudo -n python3 -c " in command and "shutil.rmtree" in command:
    match = re.search(
        r"'(/tmp/atlas-kubekit-(?:s3|cp-s3|cp-cli|cp)-e2e\\.[A-Za-z0-9]+)'", command
    )
    if not match:
        sys.exit(91)
    if os.environ.get("ATLAS_FAKE_FAIL_CLEANUP") == "1":
        sys.exit(1)
    shutil.rmtree(match.group(1))
    sys.exit(0 if not os.path.exists(match.group(1)) else 92)
else:
    sys.exit(93)
""",
        )
        self._write_executable(
            "python3",
            f"""#!{sys.executable}
import os
import sys
args = sys.argv[1:]
if args and args[0] == "-" and len(args) == 2:
    sys.stdin.read()
    sys.exit(0)
if args and args[0] == "tests/e2e/postgresql_backup_restore_smoke.py":
    sys.exit(int(os.environ.get("ATLAS_FAKE_E2E_EXIT", "0")))
os.execv(os.environ["ATLAS_REAL_PYTHON"], [os.environ["ATLAS_REAL_PYTHON"]] + args)
""",
        )
        self._write_executable(
            "mktemp",
            """#!/usr/bin/env python3
import os
import subprocess
import sys
args = sys.argv[1:]
if len(args) == 2 and args[0] == "-d" and args[1].endswith(("/atlas-pg-s3-e2e.XXXXXX", "/atlas-cp-s3-e2e.XXXXXX")):
    path = subprocess.check_output([os.environ["ATLAS_REAL_MKTEMP"]] + args, text=True).strip()
    record = ("ATLAS_FAKE_LOCAL_CP_S3_TEMP_RECORD" if "/atlas-cp-s3-e2e." in path
              else "ATLAS_FAKE_LOCAL_TEMP_RECORD")
    open(os.environ[record], "w").write(path)
    print(path)
else:
    os.execv(os.environ["ATLAS_REAL_MKTEMP"], [os.environ["ATLAS_REAL_MKTEMP"]] + args)
""",
        )
        self._write_executable(
            "rm",
            """#!/usr/bin/env python3
import os
import sys
args = sys.argv[1:]
if os.environ.get("ATLAS_FAKE_FAIL_LOCAL_CLEANUP") == "1" and any(
    os.path.dirname(arg) == os.environ["ATLAS_FAKE_TMP_ROOT"]
    and os.path.basename(arg).startswith("atlas-pg-s3-e2e.") for arg in args
):
    sys.exit(1)
os.execv(os.environ["ATLAS_REAL_RM"], [os.environ["ATLAS_REAL_RM"]] + args)
""",
        )
        self.environment = os.environ.copy()
        self.environment.update({
            "PATH": str(self.bin_dir) + os.pathsep + self.environment["PATH"],
            "ATLAS_E0_SSH_CONFIG": str(self.ssh_config),
            "ATLAS_E0_S3_HOSTKEY_SHA256": self.fingerprint,
            "ATLAS_E0_CP_HOSTKEY_SHA256": self.fingerprint,
            "ATLAS_FAKE_SCAN": "10.20.1.21 " + " ".join(public_fields[:2]),
            "ATLAS_FAKE_TEMP_RECORD": str(self.temp_record),
            "ATLAS_FAKE_CP_TEMP_RECORD": str(self.cp_temp_record),
            "ATLAS_FAKE_CP_CLI_TEMP_RECORD": str(self.cp_cli_temp_record),
            "ATLAS_FAKE_CP_S3_TEMP_RECORD": str(self.cp_s3_temp_record),
            "ATLAS_FAKE_CP_S3_COMMAND_RECORD": str(self.cp_s3_command_record),
            "ATLAS_FAKE_LOCAL_TEMP_RECORD": str(self.local_temp_record),
            "ATLAS_FAKE_LOCAL_CP_S3_TEMP_RECORD": str(self.local_cp_s3_temp_record),
            "ATLAS_FAKE_TMP_ROOT": str(self.temp_root),
            "TMPDIR": str(self.temp_root),
            "ATLAS_REAL_PYTHON": os.path.realpath(shutil.which("python3")),
            "ATLAS_REAL_MKTEMP": os.path.realpath(shutil.which("mktemp")),
            "ATLAS_REAL_RM": os.path.realpath(shutil.which("rm")),
        })

    def tearDown(self):
        if self.temp_record.exists():
            path = Path(self.temp_record.read_text())
            if re.fullmatch(r"/tmp/atlas-kubekit-s3-e2e\.[A-Za-z0-9]+", str(path)):
                shutil.rmtree(path, ignore_errors=True)
        if self.cp_temp_record.exists():
            path = Path(self.cp_temp_record.read_text())
            if re.fullmatch(r"/tmp/atlas-kubekit-cp-e2e\.[A-Za-z0-9]+", str(path)):
                shutil.rmtree(path, ignore_errors=True)
        if self.cp_cli_temp_record.exists():
            path = Path(self.cp_cli_temp_record.read_text())
            if re.fullmatch(r"/tmp/atlas-kubekit-cp-cli-e2e\.[A-Za-z0-9]+", str(path)):
                shutil.rmtree(path, ignore_errors=True)
        if self.cp_s3_temp_record.exists():
            path = Path(self.cp_s3_temp_record.read_text())
            if re.fullmatch(r"/tmp/atlas-kubekit-cp-s3-e2e\.[A-Za-z0-9]+", str(path)):
                shutil.rmtree(path, ignore_errors=True)
        if self.local_temp_record.exists():
            path = Path(self.local_temp_record.read_text())
            if path.name.startswith("atlas-pg-s3-e2e.") and path.parent == self.temp_root:
                shutil.rmtree(path, ignore_errors=True)
        if self.local_cp_s3_temp_record.exists():
            path = Path(self.local_cp_s3_temp_record.read_text())
            if path.name.startswith("atlas-cp-s3-e2e.") and path.parent == self.temp_root:
                shutil.rmtree(path, ignore_errors=True)
        self.temp.cleanup()

    def _write_executable(self, name, content):
        path = self.bin_dir / name
        path.write_text(content)
        path.chmod(0o755)

    def _run_smoke_wrapper(self, fail_cleanup):
        environment = self.environment.copy()
        if fail_cleanup:
            environment["ATLAS_FAKE_FAIL_CLEANUP"] = "1"
        return subprocess.run(
            ["bash", str(SMOKE_SCRIPT)],
            cwd=REPO_ROOT,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )

    def _run_postgresql_wrapper(self, e2e_exit=0, fail_cleanup=False):
        environment = self.environment.copy()
        environment["ATLAS_FAKE_E2E_EXIT"] = str(e2e_exit)
        if fail_cleanup:
            environment["ATLAS_FAKE_FAIL_LOCAL_CLEANUP"] = "1"
        return subprocess.run(
            ["bash", str(POSTGRES_S3_SCRIPT)],
            cwd=REPO_ROOT,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )

    def _run_control_plane_wrapper(
        self, e2e_exit=0, fail_cleanup=False, expected_fingerprint=None
    ):
        environment = self.environment.copy()
        environment["ATLAS_FAKE_CP_E2E_EXIT"] = str(e2e_exit)
        environment["ATLAS_FAKE_FAIL_CLEANUP"] = "1" if fail_cleanup else "0"
        if expected_fingerprint is not None:
            environment["ATLAS_E0_CP_HOSTKEY_SHA256"] = expected_fingerprint
        return subprocess.run(
            ["bash", str(CONTROL_PLANE_SCRIPT)],
            cwd=REPO_ROOT,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )

    def _run_control_plane_cli_wrapper(self, e2e_exit=0, fail_cleanup=False):
        environment = self.environment.copy()
        environment["ATLAS_FAKE_CP_CLI_E2E_EXIT"] = str(e2e_exit)
        if fail_cleanup:
            environment["ATLAS_FAKE_FAIL_CLEANUP"] = "1"
        return subprocess.run(
            ["bash", str(CONTROL_PLANE_CLI_SCRIPT)],
            cwd=REPO_ROOT,
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )

    def _run_control_plane_s3_wrapper(self, e2e_exit=0, fail_cleanup=False,
                                      expected_fingerprint=None, arguments=()):
        environment = self.environment.copy()
        environment["ATLAS_FAKE_CP_S3_E2E_EXIT"] = str(e2e_exit)
        environment["ATLAS_FAKE_FAIL_CLEANUP"] = "1" if fail_cleanup else "0"
        if expected_fingerprint is not None:
            environment["ATLAS_E0_CP_HOSTKEY_SHA256"] = expected_fingerprint
        return subprocess.run(
            ["bash", str(CONTROL_PLANE_S3_SCRIPT), *arguments], cwd=REPO_ROOT, env=environment,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )

    def test_manager_catalog_wrapper_avoids_bash4_only_array_builtins(self):
        source = MANAGER_CATALOG_SCRIPT.read_text(encoding="utf-8")

        self.assertNotRegex(source, r"(?m)^\s*(?:mapfile|readarray)\b")
        self.assertIn("while IFS= read -r value", source)

    def test_successful_remote_test_requires_verified_temp_cleanup(self):
        result = self._run_smoke_wrapper(fail_cleanup=False)

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(self.temp_record.exists())
        self.assertFalse(Path(self.temp_record.read_text()).exists())

    def test_cleanup_failure_turns_successful_remote_test_into_failure(self):
        result = self._run_smoke_wrapper(fail_cleanup=True)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Could not verify cleanup", result.stderr)
        self.assertTrue(Path(self.temp_record.read_text()).exists())

    def test_postgresql_wrapper_preserves_e2e_failure_after_cleanup(self):
        result = self._run_postgresql_wrapper(e2e_exit=42)

        self.assertEqual(42, result.returncode, result.stderr)
        self.assertTrue(self.local_temp_record.exists())
        self.assertFalse(Path(self.local_temp_record.read_text()).exists())

    def test_postgresql_wrapper_fails_when_local_cleanup_fails(self):
        result = self._run_postgresql_wrapper(fail_cleanup=True)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Could not verify cleanup", result.stderr)
        self.assertTrue(Path(self.local_temp_record.read_text()).exists())

    def test_control_plane_wrapper_requires_verified_remote_cleanup(self):
        result = self._run_control_plane_wrapper()

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(self.cp_temp_record.exists())
        self.assertFalse(Path(self.cp_temp_record.read_text()).exists())

    def test_control_plane_wrapper_fails_when_remote_cleanup_fails(self):
        result = self._run_control_plane_wrapper(fail_cleanup=True)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Could not verify cleanup", result.stderr)
        self.assertTrue(Path(self.cp_temp_record.read_text()).exists())

    def test_control_plane_wrapper_preserves_remote_failure_after_cleanup(self):
        result = self._run_control_plane_wrapper(e2e_exit=42)

        self.assertEqual(42, result.returncode, result.stderr)
        self.assertTrue(self.cp_temp_record.exists())
        self.assertFalse(Path(self.cp_temp_record.read_text()).exists())

    def test_control_plane_wrapper_preserves_remote_failure_when_cleanup_fails(self):
        result = self._run_control_plane_wrapper(e2e_exit=42, fail_cleanup=True)

        self.assertEqual(42, result.returncode, result.stderr)
        self.assertIn("Could not verify cleanup", result.stderr)
        self.assertTrue(Path(self.cp_temp_record.read_text()).exists())

    def test_control_plane_wrapper_rejects_unverified_host_before_ssh(self):
        wrong_fingerprint = "SHA256:" + ("A" * 43)
        result = self._run_control_plane_wrapper(expected_fingerprint=wrong_fingerprint)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("fingerprint mismatch", result.stderr)
        self.assertFalse(self.cp_temp_record.exists())

    def test_control_plane_cli_wrapper_cleans_remote_temporary_resources(self):
        result = self._run_control_plane_cli_wrapper()

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(self.cp_cli_temp_record.exists())
        self.assertFalse(Path(self.cp_cli_temp_record.read_text()).exists())

    def test_control_plane_cli_wrapper_fails_when_cleanup_cannot_be_verified(self):
        result = self._run_control_plane_cli_wrapper(fail_cleanup=True)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Could not verify cleanup", result.stderr)
        self.assertTrue(Path(self.cp_cli_temp_record.read_text()).exists())

    def test_control_plane_cli_wrapper_preserves_remote_failure_after_cleanup(self):
        result = self._run_control_plane_cli_wrapper(e2e_exit=42)

        self.assertEqual(42, result.returncode, result.stderr)
        self.assertTrue(self.cp_cli_temp_record.exists())
        self.assertFalse(Path(self.cp_cli_temp_record.read_text()).exists())

    def test_control_plane_s3_wrapper_cleans_remote_and_local_temporary_resources(self):
        result = self._run_control_plane_s3_wrapper()

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(self.cp_s3_temp_record.exists())
        self.assertFalse(Path(self.cp_s3_temp_record.read_text()).exists())
        self.assertTrue(self.local_cp_s3_temp_record.exists())
        self.assertFalse(Path(self.local_cp_s3_temp_record.read_text()).exists())

    def test_control_plane_s3_wrapper_preserves_remote_failure_after_cleanup(self):
        result = self._run_control_plane_s3_wrapper(e2e_exit=42)

        self.assertEqual(42, result.returncode, result.stderr)
        self.assertFalse(Path(self.cp_s3_temp_record.read_text()).exists())
        self.assertFalse(Path(self.local_cp_s3_temp_record.read_text()).exists())

    def test_control_plane_s3_wrapper_rejects_unverified_host_before_ssh(self):
        wrong_fingerprint = "SHA256:" + ("A" * 43)
        result = self._run_control_plane_s3_wrapper(expected_fingerprint=wrong_fingerprint)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("fingerprint mismatch", result.stderr)
        self.assertFalse(self.cp_s3_temp_record.exists())
        self.assertFalse(Path(self.local_cp_s3_temp_record.read_text()).exists())

    def test_control_plane_s3_wrapper_fails_if_remote_cleanup_fails(self):
        result = self._run_control_plane_s3_wrapper(fail_cleanup=True)

        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("Could not verify cleanup", result.stderr)
        self.assertFalse(Path(self.local_cp_s3_temp_record.read_text()).exists())

    def test_control_plane_s3_wrapper_forwards_official_p4_runtime_option(self):
        result = self._run_control_plane_s3_wrapper(arguments=("--protection-runtime-cli",))

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("--protection-runtime-cli", self.cp_s3_command_record.read_text())

    def test_control_plane_s3_wrapper_rejects_unknown_option_before_ssh(self):
        result = self._run_control_plane_s3_wrapper(arguments=("--unsafe",))

        self.assertEqual(2, result.returncode, result.stderr)
        self.assertIn("Usage:", result.stderr)
        self.assertFalse(self.cp_s3_temp_record.exists())
        self.assertFalse(self.local_cp_s3_temp_record.exists())


if __name__ == "__main__":
    unittest.main()
