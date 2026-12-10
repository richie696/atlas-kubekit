# SPDX-License-Identifier: MIT
import argparse
import unittest
from unittest.mock import patch

from scripts.operations import navigation


class ControlPlaneRestoreNavigationTest(unittest.TestCase):
    def test_backup_menu_routes_restore_request_to_official_executor(self):
        args = argparse.Namespace(
            profile_dir="/var/lib/atlas-kubekit/profiles",
            protection_artifact_dir="/var/lib/atlas-kubekit/artifacts",
            protection_history_dir="/var/lib/atlas-kubekit/history",
            control_target=None, kubeconfig=None, ssh_config=None, ssh_identity=None,
            config=None, profile_name=None,
            control_plane_restore_request_file=None,
            control_plane_restore_s3_target_id=None,
        )
        prompts = (args.profile_dir, args.protection_artifact_dir,
                   args.protection_history_dir, "/tmp/restore-request.json", "s3-lab-01", "/tmp/fence.json")
        executed = []

        with patch.object(navigation, "select",
                          side_effect=("backup", "control-plane-restore", None)), \
                patch("builtins.input", side_effect=prompts):
            result = navigation.menu(
                args, lambda key, *values: key,
                lambda command, _tr: executed.append(command),
            )

        self.assertEqual(result, 0)
        self.assertEqual(len(executed), 1)
        command = executed[0]
        self.assertEqual(command.action, "control-plane-restore")
        self.assertEqual(command.control_plane_restore_request_file,
                         "/tmp/restore-request.json")
        self.assertEqual(command.control_plane_restore_s3_target_id, "s3-lab-01")
        self.assertEqual(command.control_plane_source_fence_evidence, "/tmp/fence.json")
        self.assertEqual(command.profile_dir, "/var/lib/atlas-kubekit/profiles")

    def test_backup_menu_cannot_execute_restore_without_required_inputs(self):
        args = argparse.Namespace(
            profile_dir="/var/lib/atlas-kubekit/profiles",
            protection_artifact_dir="/var/lib/atlas-kubekit/artifacts",
            protection_history_dir="/var/lib/atlas-kubekit/history",
            control_target=None, kubeconfig=None, ssh_config=None, ssh_identity=None,
            config=None, profile_name=None,
            control_plane_restore_request_file=None,
            control_plane_restore_s3_target_id=None,
        )
        prompts = (args.profile_dir, args.protection_artifact_dir,
                   args.protection_history_dir, "-", "s3-lab-01")
        executed = []

        with patch.object(navigation, "select",
                          side_effect=("backup", "control-plane-restore", None)), \
                patch("builtins.input", side_effect=prompts):
            result = navigation.menu(
                args, lambda key, *values: key,
                lambda command, _tr: executed.append(command),
            )

        self.assertEqual(result, 0)
        self.assertEqual(executed, [])


if __name__ == "__main__":
    unittest.main()
