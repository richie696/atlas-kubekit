# SPDX-License-Identifier: MIT
"""Safety contract for the fixed C2 phase-two acceptance runner."""
import ast
import io
import tarfile
import unittest

from tests.e2e import proxmox_c2_phase2


class ProxmoxC2PhaseTwoTest(unittest.TestCase):
    def test_runner_is_fixed_to_verified_lab_and_requires_explicit_confirmation(self):
        program = proxmox_c2_phase2.build_remote_program(b"fixture").decode()
        ast.parse(program)
        self.assertIn('payload["targetVMID"]', program)
        self.assertIn("10.20.1.55", program)
        self.assertIn("qm", program)
        self.assertIn("/usr/local/lib/k8s-deploy/01-prepare-node.sh", program)
        self.assertIn("pairing-code-target-mismatch:", program)
        self.assertIn("enrollment-port-unreachable:", program)
        self.assertIn("enrollment-service-inactive:", program)
        self.assertIn("--quiet --flush --return", program)
        with self.assertRaises(ValueError):
            proxmox_c2_phase2.build_remote_program(b"fixture", "DEPLOY OTHER CLUSTER")

    def test_package_contains_only_deployable_repo_directories_and_no_private_key(self):
        data = proxmox_c2_phase2._bundle()
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            names = set(archive.getnames())
        self.assertIn("02-deploy-cluster.sh", names)
        self.assertIn("scripts/stages/init-cluster.sh", names)
        self.assertIn("scripts/deploy/enrollment.sh", names)
        self.assertIn("scripts/operations/cli.py", names)
        self.assertIn("locales/zh_cn.json", names)
        self.assertFalse(any(name.endswith(("id_ed25519", ".pem", ".key")) for name in names))
        self.assertFalse(any("__pycache__" in name or name.endswith(".pyc") for name in names))

    def test_runner_does_not_delete_or_reset_vms_or_run_manual_cluster_commands(self):
        program = proxmox_c2_phase2.build_remote_program(b"fixture").decode()
        ast.parse(program)
        self.assertNotIn('["qm", "destroy"', program)
        self.assertNotIn('["qm", "reset"', program)
        self.assertNotIn("kubeadm init", program)
        self.assertNotIn("systemctl enable", program)
        self.assertIn("02-deploy-cluster.sh --lang zh_CN", program)
        self.assertIn('" < " + answers_path', proxmox_c2_phase2._REMOTE)

    def test_interactive_node_registration_keeps_ssh_from_consuming_qa_answers(self):
        script = (proxmox_c2_phase2.ROOT / "02-deploy-cluster.sh").read_text()
        self.assertIn('"$SSH_USER@$candidate" hostname -s </dev/null', script)
        self.assertIn('remote() { ssh "${SSH_OPTS[@]}" "$SSH_USER@${IP[$1]}" "$2" </dev/null; }', script)
        self.assertIn('remote_input() { ssh "${SSH_OPTS[@]}" "$SSH_USER@${IP[$1]}" "$2"; }', script)
        self.assertIn('remote_input "$n" "sudo -n tee $STATE/cluster-hosts.tmp >/dev/null" < "$HOSTS_FILE"', script)
        self.assertIn('printf \'%s\\n\' "$cred" | remote_input "$n"', script)
        self.assertIn('$(q "$SSH_USER@$peer") true </dev/null', script)
        ops = (proxmox_c2_phase2.ROOT / "scripts/deploy/operations.sh").read_text()
        self.assertIn('| remote_input "$node"', ops)


if __name__ == "__main__":
    unittest.main()
