# SPDX-License-Identifier: MIT
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
import tempfile
import subprocess
import unittest
from unittest.mock import patch

from scripts.operations.models import OperationError
from scripts.operations import cli
from scripts.operations.commands import protection_profile
from scripts.operations.navigation import configure
from scripts.operations.protection.postgresql_restore_target import PostgreSQLRestoreTargetStore
from scripts.operations.protection.postgresql_restore_verification import PostgreSQLRestoreVerificationStore
from scripts.operations.protection.control_plane_restore_target import ControlPlaneRestoreTargetStore
from scripts.operations.protection.control_plane_source_target import ControlPlaneSourceTargetStore
from scripts.operations.protection.reference_store import ProtectedReferenceStore
from scripts.operations.protection.longhorn_target_registry import LonghornBackupTargetRegistry
from scripts.operations.protection.longhorn_restore_target import LonghornRestoreClusterRegistry


class ProtectedProfileCommandTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.directory = Path(self.temporary.name) / "profiles"
        self.args = SimpleNamespace(
            action="protection-profile-save", profile_kind="s3-credential",
            profile_dir=str(self.directory), profile_reference="secret://s3/notify@v1",
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_secret_is_prompted_without_echo_or_output_and_saved_by_versioned_ref(self):
        output = StringIO()
        with (patch.object(protection_profile.sys.stdin, "isatty", return_value=True),
              patch.object(protection_profile.getpass, "getpass",
                           side_effect=("access-key", "secret-sentinel", "session-token")) as prompt,
              redirect_stdout(output)):
            translate = lambda key, *values: key + " " + " ".join(values)
            self.assertEqual(protection_profile.perform(self.args, translate), 0)
        self.assertIn(self.args.profile_reference, output.getvalue())
        self.assertNotIn("secret-sentinel", output.getvalue())
        self.assertEqual(prompt.call_count, 3)
        credential = ProtectedReferenceStore(self.directory).resolve(self.args.profile_reference)
        self.assertEqual((credential.access_key, credential.secret_key, credential.session_token),
                         ("access-key", "secret-sentinel", "session-token"))

    def test_secret_profiles_require_interactive_terminal_before_prompting(self):
        with (patch.object(protection_profile.sys.stdin, "isatty", return_value=False),
              patch.object(protection_profile.getpass, "getpass") as prompt):
            with self.assertRaises(OperationError) as raised:
                protection_profile.perform(self.args, lambda key, *args: key)
        self.assertEqual(raised.exception.key, "ops.protection.profile_tty_required")
        prompt.assert_not_called()

    def test_invalid_secret_profile_fails_without_echoing_input(self):
        with (patch.object(protection_profile.sys.stdin, "isatty", return_value=True),
              patch.object(protection_profile.getpass, "getpass",
                           side_effect=("", "secret-sentinel", "")),
              redirect_stdout(StringIO())):
            with self.assertRaises(OperationError) as raised:
                protection_profile.perform(self.args, lambda key, *args: key)
        self.assertEqual(raised.exception.key, "ops.protection.reference_invalid")
        self.assertNotIn("secret-sentinel", str(raised.exception))

    def test_official_06_entrypoint_saves_a_public_recipient_profile(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run([
            "bash", str(root / "06-maintain-cluster.sh"), "--lang", "en",
            "--protection-profile-save", "--profile-kind", "age-recipient",
            "--profile-dir", str(self.directory), "--profile-reference", "age/restore@v2",
            "--profile-recipient", "age1" + "a" * 58,
        ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
           text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("age/restore@v2", result.stdout)
        self.assertEqual(ProtectedReferenceStore(self.directory).resolve("age/restore@v2"),
                         "age1" + "a" * 58)

    def test_isolated_postgresql_restore_target_requires_explicit_isolation_confirmation(self):
        values = dict(action="protection-profile-save", profile_kind="postgresql-restore-target",
                      profile_dir=str(self.directory), profile_target_id="pg-restore-01",
                      profile_host="pg-dr.internal", profile_port=5432,
                      profile_credential_ref="secret://postgresql/dr-target@v2",
                      profile_tls_ca_path=None, profile_isolated=False)
        with self.assertRaises(OperationError):
            protection_profile.perform(SimpleNamespace(**values), lambda key, *args: key)
        values["profile_isolated"] = True
        self.assertEqual(protection_profile.perform(SimpleNamespace(**values),
                                                    lambda key, *args: key), 0)
        target = PostgreSQLRestoreTargetStore(self.directory).resolve("pg-restore-01")
        self.assertEqual((target.host, target.port, target.credential_ref),
                         ("pg-dr.internal", 5432, "secret://postgresql/dr-target@v2"))
        self.assertTrue(target.isolated)

    def test_interactive_control_plane_restore_profile_collects_and_confirms_isolated_target(self):
        args = SimpleNamespace(
            action="protection-profile-save", profile_dir=str(self.directory), profile_kind=None,
            profile_target_id=None, profile_control_plane_host=None, profile_ssh_user=None,
            profile_ssh_port=22, profile_host_key_fingerprint=None,
            profile_ssh_identity_file=None, profile_api_vip=None, profile_isolated=False,
        )
        answers = [
            "-", "7", "cp-dr-01", "10.20.1.27", "ubuntu", "2222",
            "SHA256:" + "A" * 43, "/home/operator/.ssh/restore", "10.20.1.31", "2",
        ]
        with (patch("builtins.input", side_effect=answers),
              redirect_stdout(StringIO())):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual(args.profile_kind, "control-plane-restore-target")
        self.assertEqual(args.profile_target_id, "cp-dr-01")
        self.assertEqual(args.profile_control_plane_host, "10.20.1.27")
        self.assertEqual(args.profile_ssh_user, "ubuntu")
        self.assertEqual(args.profile_ssh_port, 2222)
        self.assertEqual(args.profile_host_key_fingerprint, "SHA256:" + "A" * 43)
        self.assertEqual(args.profile_ssh_identity_file, "/home/operator/.ssh/restore")
        self.assertEqual(args.profile_api_vip, "10.20.1.31")
        self.assertTrue(args.profile_isolated)

    def test_interactive_control_plane_restore_profile_rejects_unconfirmed_isolation(self):
        args = SimpleNamespace(
            action="protection-profile-save", profile_dir=str(self.directory), profile_kind=None,
            profile_target_id=None, profile_control_plane_host=None, profile_ssh_user=None,
            profile_ssh_port=22, profile_host_key_fingerprint=None,
            profile_ssh_identity_file=None, profile_api_vip=None, profile_isolated=False,
        )
        answers = [
            "-", "7", "cp-dr-01", "10.20.1.27", "ubuntu", "22",
            "SHA256:" + "A" * 43, "/home/operator/.ssh/restore", "10.20.1.31", "1",
        ]
        with (patch("builtins.input", side_effect=answers),
              redirect_stdout(StringIO())):
            self.assertFalse(configure(args, lambda key, *values: key))
        self.assertFalse(args.profile_isolated)

    def test_interactive_control_plane_restore_profile_rejects_invalid_ssh_port(self):
        args = SimpleNamespace(
            action="protection-profile-save", profile_dir=str(self.directory), profile_kind=None,
            profile_target_id=None, profile_control_plane_host=None, profile_ssh_user=None,
            profile_ssh_port=22, profile_host_key_fingerprint=None,
            profile_ssh_identity_file=None, profile_api_vip=None, profile_isolated=False,
        )
        answers = ["-", "7", "cp-dr-01", "10.20.1.27", "ubuntu", "not-a-port"]
        with (patch("builtins.input", side_effect=answers),
              redirect_stdout(StringIO())):
            self.assertFalse(configure(args, lambda key, *values: key))
        self.assertFalse(args.profile_isolated)

    def test_interactive_longhorn_source_target_collects_backup_target_and_cluster_connection(self):
        args = SimpleNamespace(
            action="protection-profile-save", profile_dir=str(self.directory), profile_kind=None,
            profile_target_id=None, profile_longhorn_backup_target_name=None,
            control_target=None, kubeconfig=None, ssh_config=None, ssh_identity=None,
        )
        answers = ["-", "12", "offsite-a", "backup-target-prod", "cp1@10.20.1.50",
                   "/secure/source.conf", "/secure/ssh_config", "/secure/id_ed25519"]
        with (patch("builtins.input", side_effect=answers), redirect_stdout(StringIO())):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual(args.profile_kind, "longhorn-target")
        self.assertEqual(args.profile_target_id, "offsite-a")
        self.assertEqual(args.profile_longhorn_backup_target_name, "backup-target-prod")
        self.assertEqual(args.control_target, "cp1@10.20.1.50")
        self.assertEqual(args.kubeconfig, "/secure/source.conf")
        self.assertEqual(args.ssh_config, "/secure/ssh_config")
        self.assertEqual(args.ssh_identity, "/secure/id_ed25519")

    def test_interactive_longhorn_restore_target_collects_isolated_cluster_connection(self):
        args = SimpleNamespace(
            action="protection-profile-save", profile_dir=str(self.directory), profile_kind=None,
            profile_target_id=None, control_target=None, kubeconfig=None,
            ssh_config=None, ssh_identity=None,
        )
        answers = ["-", "13", "restore-a", "cp1@10.20.1.56",
                   "/secure/target.conf", "/secure/ssh_config", "/secure/id_ed25519"]
        with (patch("builtins.input", side_effect=answers), redirect_stdout(StringIO())):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual(args.profile_kind, "longhorn-restore-target")
        self.assertEqual(args.profile_target_id, "restore-a")
        self.assertEqual(args.control_target, "cp1@10.20.1.56")
        self.assertEqual(args.kubeconfig, "/secure/target.conf")

    def test_06_menu_dispatches_both_longhorn_cluster_registrations(self):
        cases = (
            ("12", "longhorn-target", ["source-target", "backup-target-prod",
             "cp1@10.20.1.50", "/secure/source.conf", "", "/secure/id_ed25519"]),
            ("13", "longhorn-restore-target", ["restore-target", "cp1@10.20.1.56",
             "/secure/target.conf", "", "/secure/id_ed25519"]),
        )
        for kind_choice, expected_kind, profile_answers in cases:
            with self.subTest(kind=expected_kind):
                answers = ["5", "8", "", kind_choice, *profile_answers, "0"]
                with (patch("builtins.input", side_effect=answers),
                      patch("scripts.operations.cli.sys.stdin.isatty", return_value=True),
                      patch.object(cli.protection_profile_commands, "perform", return_value=0) as perform,
                      redirect_stdout(StringIO())):
                    result = cli.main(["--lang", "en", "--profile-dir", str(self.directory)])
                self.assertEqual(result, 0)
                self.assertEqual(perform.call_count, 1)
                args = perform.call_args.args[0]
                self.assertEqual(args.profile_kind, expected_kind)
                self.assertEqual(args.profile_target_id,
                                 "source-target" if expected_kind == "longhorn-target"
                                 else "restore-target")
                if expected_kind == "longhorn-target":
                    self.assertEqual(args.profile_longhorn_backup_target_name,
                                     "backup-target-prod")
                    self.assertEqual(args.kubeconfig, "/secure/source.conf")
                else:
                    self.assertEqual(args.kubeconfig, "/secure/target.conf")

    def test_age_private_identity_profile_registers_reference_without_reading_key_in_command(self):
        with patch("scripts.operations.commands.protection_profile.AgePrivateIdentityStore") as store:
            args = SimpleNamespace(action="protection-profile-save", profile_kind="age-private-identity",
                                   profile_dir=str(self.directory), profile_reference="age/restore@v3",
                                   profile_identity_file="/protected/age.identity")
            self.assertEqual(protection_profile.perform(args, lambda key, *values: key), 0)
            store.assert_called_once_with(str(self.directory))
            store.return_value.register.assert_called_once_with(
                "age/restore@v3", "/protected/age.identity")

    def test_longhorn_target_profile_registers_the_current_cluster_binding(self):
        args = SimpleNamespace(
            action="protection-profile-save", profile_kind="longhorn-target",
            profile_dir=str(self.directory), profile_target_id="offsite-a",
            profile_longhorn_backup_target_name="remote-a", kubeconfig="/protected/admin.conf",
            control_target=None, ssh_identity=None, ssh_config=None,
        )
        api = object()
        registration = {"targetId": "offsite-a", "clusterIdentity": "cluster-1",
                        "backupTargetName": "remote-a"}
        with (patch("scripts.operations.commands.protection_profile.Kubernetes", return_value=api) as client,
              patch.object(LonghornBackupTargetRegistry, "register_current_cluster",
                           return_value=registration) as register,
              redirect_stdout(StringIO()) as output):
            result = protection_profile.perform(args, lambda key, *values: key + " " + " ".join(values))
        self.assertEqual(result, 0)
        client.assert_called_once_with("/protected/admin.conf", None, None, None)
        register.assert_called_once()
        self.assertIn("cluster-1", output.getvalue())

    def test_longhorn_restore_target_profile_registers_the_selected_cluster_identity(self):
        args = SimpleNamespace(
            action="protection-profile-save", profile_kind="longhorn-restore-target",
            profile_dir=str(self.directory), profile_target_id="restore-cluster-b",
            kubeconfig="/protected/target.conf", control_target=None, ssh_identity=None,
            ssh_config=None,
        )
        api = object()
        registration = {"restoreTargetId": "restore-cluster-b",
                        "clusterIdentity": "target-cluster-0002"}
        with (patch("scripts.operations.commands.protection_profile.Kubernetes", return_value=api) as client,
              patch.object(LonghornRestoreClusterRegistry, "register_current_cluster",
                           return_value=registration) as register,
              redirect_stdout(StringIO()) as output):
            result = protection_profile.perform(args, lambda key, *values: key + " " + " ".join(values))
        self.assertEqual(result, 0)
        client.assert_called_once_with("/protected/target.conf", None, None, None)
        register.assert_called_once_with("restore-cluster-b", api)
        self.assertIn("target-cluster-0002", output.getvalue())

    def test_official_06_entrypoint_registers_only_explicitly_isolated_pg_restore_target(self):
        root = Path(__file__).resolve().parents[1]
        command = [
            "bash", str(root / "06-maintain-cluster.sh"), "--lang", "en",
            "--protection-profile-save", "--profile-kind", "postgresql-restore-target",
            "--profile-dir", str(self.directory), "--profile-target-id", "pg-dr-01",
            "--profile-host", "pg-dr.internal", "--profile-port", "5432",
            "--profile-credential-ref", "secret://postgresql/dr-target@v2",
            "--profile-isolated",
        ]
        accepted = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, check=False)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        target = PostgreSQLRestoreTargetStore(self.directory).resolve("pg-dr-01")
        self.assertTrue(target.isolated)
        command[command.index("pg-dr-01")] = "pg-dr-02"
        command.remove("--profile-isolated")
        rejected = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        with self.assertRaises(OperationError):
            PostgreSQLRestoreTargetStore(self.directory).resolve("pg-dr-02")

    def test_official_profile_command_registers_immutable_source_endpoint(self):
        identity = self.directory / "source-id"
        identity.parent.mkdir(parents=True, exist_ok=True)
        identity.parent.chmod(0o700)
        identity.write_text("private source key", encoding="utf-8")
        identity.chmod(0o600)
        args = SimpleNamespace(
            action="protection-profile-save", profile_kind="control-plane-source-target",
            profile_dir=str(self.directory), profile_target_id="source-cp-01",
            profile_source_cluster_identity="cluster-lab-0001",
            profile_control_plane_host="10.20.1.23", profile_ssh_user="ubuntu",
            profile_ssh_port=22, profile_host_key_fingerprint="SHA256:" + "A" * 43,
            profile_ssh_identity_file=str(identity), profile_api_vip="10.20.1.30",
        )
        with redirect_stdout(StringIO()):
            self.assertEqual(protection_profile.perform(args, lambda key, *values: key), 0)
        source = ControlPlaneSourceTargetStore(self.directory).resolve("cluster-lab-0001")
        self.assertEqual(source.source_target_id, "source-cp-01")
        self.assertEqual(source.host, "10.20.1.23")

    def test_official_06_entrypoint_registers_source_target_profile(self):
        identity = Path(self.temporary.name) / "source-key"
        identity.write_text("private source key", encoding="utf-8")
        identity.chmod(0o600)
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run([
            "bash", str(root / "06-maintain-cluster.sh"), "--lang", "en",
            "--protection-profile-save", "--profile-kind", "control-plane-source-target",
            "--profile-dir", str(self.directory), "--profile-target-id", "source-cp-01",
            "--profile-source-cluster-identity", "cluster-lab-0001",
            "--profile-control-plane-host", "10.20.1.23", "--profile-ssh-user", "ubuntu",
            "--profile-ssh-port", "22", "--profile-host-key-fingerprint", "SHA256:" + "A" * 43,
            "--profile-ssh-identity-file", str(identity), "--profile-api-vip", "10.20.1.30",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        source = ControlPlaneSourceTargetStore(self.directory).resolve("cluster-lab-0001")
        self.assertEqual(source.source_target_id, "source-cp-01")

    def test_official_06_entrypoint_registers_target_bound_verification_rules(self):
        example = Path(__file__).resolve().parents[1] / "examples/postgresql-restore-verification.json"
        rules_file = Path(self.temporary.name) / "verification.json"
        rules_file.write_bytes(example.read_bytes())
        rules_file.chmod(0o600)
        command = [
            "bash", str(Path(__file__).resolve().parents[1] / "06-maintain-cluster.sh"),
            "--lang", "en", "--protection-profile-save", "--profile-kind",
            "postgresql-restore-verification", "--profile-dir", str(self.directory),
            "--profile-target-id", "pg-dr-isolated", "--profile-verification-file",
            str(rules_file),
        ]
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(PostgreSQLRestoreVerificationStore(self.directory).resolve(
            "pg-dr-isolated"), __import__("json").loads(rules_file.read_text()))

    def test_official_06_entrypoint_registers_only_pinned_isolated_control_plane_target(self):
        ssh_key = Path(self.temporary.name) / "id_ed25519"
        ssh_key.write_text("test external key\n", encoding="utf-8")
        ssh_key.chmod(0o600)
        command = [
            "bash", str(Path(__file__).resolve().parents[1] / "06-maintain-cluster.sh"),
            "--lang", "en", "--protection-profile-save", "--profile-kind",
            "control-plane-restore-target", "--profile-dir", str(self.directory),
            "--profile-target-id", "cp-dr-01", "--profile-control-plane-host", "10.20.1.27",
            "--profile-ssh-user", "ubuntu", "--profile-ssh-port", "22",
            "--profile-host-key-fingerprint", "SHA256:" + "A" * 43,
            "--profile-ssh-identity-file", str(ssh_key), "--profile-api-vip", "10.20.1.31",
            "--profile-isolated",
        ]
        saved = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, check=False)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        target = ControlPlaneRestoreTargetStore(self.directory).resolve("cp-dr-01")
        self.assertEqual((target.host, target.api_vip), ("10.20.1.27", "10.20.1.31"))

        command.remove("--profile-isolated")
        command[command.index("cp-dr-01")] = "cp-dr-02"
        rejected = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        with self.assertRaises(OperationError):
            ControlPlaneRestoreTargetStore(self.directory).resolve("cp-dr-02")


if __name__ == "__main__":
    unittest.main()
