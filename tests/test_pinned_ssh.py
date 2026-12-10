# SPDX-License-Identifier: MIT
import base64
import hashlib
import io
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from scripts.operations.models import OperationError
from scripts.operations.adapters.pinned_ssh import PinnedSSH


def _ssh_string(value):
    return len(value).to_bytes(4, "big") + value


def _host_key(seed=b"verified-test-key"):
    blob = base64.b64encode(_ssh_string(b"ssh-ed25519") + _ssh_string(seed)).decode("ascii")
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(
        _ssh_string(b"ssh-ed25519") + _ssh_string(seed)
    ).digest()).decode("ascii").rstrip("=")
    return blob, fingerprint


class PinnedSSHTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temporary.name)
        self.identity = self.root / "id_ed25519"
        self.identity.write_text("private-key-placeholder", encoding="ascii")
        self.identity.chmod(0o600)
        self.blob, self.fingerprint = _host_key()
        self.target = SimpleNamespace(
            host="10.20.1.27", ssh_user="ubuntu", ssh_port=2222,
            host_key_fingerprint=self.fingerprint, ssh_identity_file=str(self.identity),
            isolated=True,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_pins_verified_key_and_runs_only_fixed_remote_script_command(self):
        calls = []
        pin_path = []

        def runner(args, **kwargs):
            calls.append((args, kwargs))
            if args[0] == "ssh-keyscan":
                return subprocess.CompletedProcess(args, 0,
                    stdout=f"10.20.1.27 ssh-ed25519 {self.blob}\n".encode(), stderr=b"")
            known_hosts_option = next(value for value in args if value.startswith("UserKnownHostsFile="))
            known_hosts = Path(known_hosts_option.split("=", 1)[1])
            pin_path.append(known_hosts)
            self.assertEqual(known_hosts.stat().st_mode & 0o777, 0o600)
            self.assertEqual(known_hosts.read_text(encoding="ascii"),
                             f"[10.20.1.27]:2222 ssh-ed25519 {self.blob}\n")
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("GlobalKnownHostsFile=/dev/null", args)
            self.assertIn("-F", args)
            self.assertEqual(args[-2:], ["ubuntu@10.20.1.27", "sudo -n bash -s"])
            self.assertEqual(kwargs["input"], b"printf safe\n")
            return subprocess.CompletedProcess(args, 0, stdout=b"ready\n", stderr=b"")

        output = PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan").run_script(self.target, b"printf safe\n")
        self.assertEqual(output, b"ready\n")
        self.assertEqual([call[0][0] for call in calls], ["ssh-keyscan", "ssh"])
        self.assertFalse(pin_path[0].exists())

    def test_registered_read_only_source_is_allowed_but_still_requires_exact_pin(self):
        source = SimpleNamespace(
            host=self.target.host, ssh_user=self.target.ssh_user, ssh_port=self.target.ssh_port,
            host_key_fingerprint=self.fingerprint, ssh_identity_file=str(self.identity),
            read_only_source=True,
        )
        calls = []

        def runner(args, **kwargs):
            calls.append(args[0])
            if args[0] == "ssh-keyscan":
                return subprocess.CompletedProcess(args, 0,
                    stdout=f"10.20.1.27 ssh-ed25519 {self.blob}\n".encode(), stderr=b"")
            return subprocess.CompletedProcess(args, 0, stdout=b"facts\n", stderr=b"")

        output = PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan").run_script(source, b"read only\n")
        self.assertEqual(output, b"facts\n")
        self.assertEqual(calls, ["ssh-keyscan", "ssh"])
        source.host_key_fingerprint = _host_key(b"wrong-source-key")[1]
        calls.clear()
        with self.assertRaises(OperationError):
            PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan").run_script(source, b"read only\n")
        self.assertEqual(calls, ["ssh-keyscan"])

    def test_mismatched_fingerprint_never_runs_ssh(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(args[0])
            return subprocess.CompletedProcess(args, 0,
                stdout=f"10.20.1.27 ssh-ed25519 {self.blob}\n".encode(), stderr=b"")

        self.target.host_key_fingerprint = _host_key(b"different-key")[1]
        with self.assertRaises(OperationError) as raised:
            PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan").run_script(self.target, b"do not run\n")
        self.assertEqual(raised.exception.key, "ops.protection.control_plane_config")
        self.assertEqual(calls, ["ssh-keyscan"])

    def test_scan_failure_and_malformed_key_fail_before_connect(self):
        for result in (
            subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"network detail"),
            subprocess.CompletedProcess([], 0, stdout=b"host ssh-rsa abc\n", stderr=b""),
        ):
            calls = []

            def runner(args, **kwargs):
                calls.append(args[0])
                return result

            with self.subTest(result=result.returncode), self.assertRaises(OperationError):
                PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan").run_script(self.target, b"script\n")
            self.assertEqual(calls, ["ssh-keyscan"])

    def test_invalid_target_identity_and_script_are_rejected_before_scan(self):
        calls = []

        def runner(args, **kwargs):
            calls.append(args[0])
            return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

        client = PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan")
        self.target.host = "10.20.1.27;touch /tmp/no"
        with self.assertRaises(OperationError):
            client.run_script(self.target, b"script")
        self.target.host = "10.20.1.27"
        self.identity.chmod(0o644)
        with self.assertRaises(OperationError):
            client.run_script(self.target, b"script")
        self.identity.chmod(0o600)
        with self.assertRaises(OperationError):
            client.run_script(self.target, b"x" * (2 * 1024 * 1024 + 1))
        self.assertEqual(calls, [])

    def test_ssh_failure_is_redacted_and_temporary_pin_is_removed(self):
        pin_path = []

        def runner(args, **kwargs):
            if args[0] == "ssh-keyscan":
                return subprocess.CompletedProcess(args, 0,
                    stdout=f"10.20.1.27 ssh-ed25519 {self.blob}\n".encode(), stderr=b"")
            pin_path.append(Path(args[args.index("-o") + 1].split("=", 1)[1]))
            return subprocess.CompletedProcess(args, 255, stdout=b"", stderr=b"private detail")

        with self.assertRaises(OperationError) as raised:
            PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan").run_script(self.target, b"script\n")
        self.assertEqual(raised.exception.key, "ops.error.target")
        self.assertNotIn("private detail", str(raised.exception))
        self.assertFalse(pin_path[0].exists())

    def test_streams_private_file_over_the_same_pinned_ssh_boundary_without_argv_data(self):
        source = self.root / "payload.tar"
        payload = b"large-archive-fixture" * 4096
        source.write_bytes(payload)
        source.chmod(0o600)
        calls, processes = [], []

        class Writer:
            def __init__(self):
                self.value = bytearray()
                self.closed = False

            def write(self, value):
                self.value.extend(value)
                return len(value)

            def close(self):
                self.closed = True

        class Process:
            def __init__(self, args, **kwargs):
                self.args, self.kwargs = args, kwargs
                self.stdin = Writer()
                self.returncode = 0
                processes.append(self)

            def wait(self, timeout=None):
                self.timeout = timeout
                return self.returncode

            def poll(self):
                return self.returncode

            def kill(self):
                self.returncode = -9

        def runner(args, **kwargs):
            calls.append(args[0])
            return subprocess.CompletedProcess(args, 0,
                stdout=f"10.20.1.27 ssh-ed25519 {self.blob}\n".encode(), stderr=b"")

        client = PinnedSSH(runner=runner, process_factory=Process,
                           keyscan_binary="ssh-keyscan")
        client.run_stream(
            self.target, ["python3", "-c", "receive-safe-bytes"], source,
            expected_size=len(payload), expected_sha256=hashlib.sha256(payload).hexdigest(),
        )
        self.assertEqual(calls, ["ssh-keyscan"])
        self.assertEqual(bytes(processes[0].stdin.value), payload)
        self.assertTrue(processes[0].stdin.closed)
        self.assertEqual(processes[0].kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(processes[0].kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(processes[0].args[-2], "ubuntu@10.20.1.27")
        self.assertTrue(processes[0].args[-1].startswith("sudo -n -- python3 -c"))
        self.assertNotIn(payload.decode("ascii"), " ".join(processes[0].args))

    def test_stream_fails_closed_for_hash_drift_permissions_and_unknown_remote_write(self):
        source = self.root / "payload.tar"
        source.write_bytes(b"expected")
        source.chmod(0o600)
        calls = []

        def runner(args, **kwargs):
            calls.append(args[0])
            return subprocess.CompletedProcess(args, 0,
                stdout=f"10.20.1.27 ssh-ed25519 {self.blob}\n".encode(), stderr=b"")

        client = PinnedSSH(runner=runner, keyscan_binary="ssh-keyscan")
        with self.assertRaises(OperationError) as raised:
            client.run_stream(self.target, ["cat"], source, expected_size=7,
                              expected_sha256="0" * 64)
        self.assertEqual(raised.exception.key, "ops.protection.integrity")
        self.assertEqual(calls, [])
        source.chmod(0o644)
        with self.assertRaises(OperationError):
            client.run_stream(self.target, ["cat"], source, expected_size=8,
                              expected_sha256=hashlib.sha256(b"expected").hexdigest())
        self.assertEqual(calls, [])

        class TimeoutProcess:
            def __init__(self, *_args, **_kwargs):
                self.stdin = io.BytesIO()
                self.returncode = None

            def wait(self, timeout=None):
                if self.returncode is None:
                    raise subprocess.TimeoutExpired("ssh", timeout)
                return self.returncode

            def poll(self):
                return self.returncode

            def kill(self):
                self.returncode = -9

        source.chmod(0o600)
        client = PinnedSSH(runner=runner, process_factory=TimeoutProcess,
                           keyscan_binary="ssh-keyscan")
        with self.assertRaises(OperationError) as raised:
            client.run_stream(self.target, ["cat"], source, expected_size=8,
                              expected_sha256=hashlib.sha256(b"expected").hexdigest())
        self.assertEqual(raised.exception.key, "ops.protection.restore_result_unknown")

        class RejectedProcess:
            def __init__(self, *_args, **_kwargs):
                self.stdin = io.BytesIO()
                self.returncode = 7

            def wait(self, timeout=None):
                return self.returncode

            def poll(self):
                return self.returncode

        client = PinnedSSH(runner=runner, process_factory=RejectedProcess,
                           keyscan_binary="ssh-keyscan")
        with self.assertRaises(OperationError) as raised:
            client.run_stream(self.target, ["cat"], source, expected_size=8,
                              expected_sha256=hashlib.sha256(b"expected").hexdigest())
        self.assertEqual(raised.exception.key, "ops.protection.restore_result_unknown")


if __name__ == "__main__":
    unittest.main()
