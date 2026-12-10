# SPDX-License-Identifier: MIT
"""Official operation command owns scheduler service lifecycle dispatch."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.operations.arguments import parser_for
from scripts.operations.commands import protection_scheduler_service
from scripts.operations.navigation import GROUPS, configure


class SchedulerServiceCommandTest(unittest.TestCase):
    @staticmethod
    def translate(key, *values):
        return key + (" " + " ".join(map(str, values)) if values else "")

    def test_parser_and_backup_menu_expose_install_status_and_remove(self):
        for action in ("install", "status", "remove"):
            args = parser_for("en").parse_args(["--protection-scheduler-service-" + action])
            self.assertEqual(args.action, "protection-scheduler-service-" + action)
            self.assertIn(args.action, dict(GROUPS)["backup"])

    def test_install_uses_shared_runtime_directories(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            args = parser_for("en").parse_args(["--protection-scheduler-service-install"])
            args.policy_dir = str(root / "p")
            args.protection_history_dir = str(root / "h")
            args.profile_dir = str(root / "r")
            args.protection_artifact_dir = str(root / "a")
            args.schedule_dir = str(root / "s")
            with patch.object(protection_scheduler_service.scheduler_systemd, "install",
                              return_value={"unit": "/home/test/.config/systemd/user/unit"}) as install:
                self.assertEqual(protection_scheduler_service.perform(args, self.translate), 0)
            paths = install.call_args.args[0]
            self.assertEqual(paths["policy_directory"], args.policy_dir)
            self.assertEqual(paths["history_directory"], args.protection_history_dir)
            self.assertEqual(paths["profile_directory"], args.profile_dir)
            self.assertEqual(paths["artifact_directory"], args.protection_artifact_dir)
            self.assertEqual(paths["schedule_directory"], args.schedule_dir)

    def test_remove_requires_confirmation_and_status_reports_service_state(self):
        args = parser_for("en").parse_args(["--protection-scheduler-service-remove"])
        with self.assertRaisesRegex(Exception, "ops.error.confirm"):
            protection_scheduler_service.perform(args, self.translate)
        args.confirm = "backup-scheduler"
        with patch.object(protection_scheduler_service.scheduler_systemd, "remove",
                          return_value={"unit": "owned.service"}):
            self.assertEqual(protection_scheduler_service.perform(args, self.translate), 0)
        status = parser_for("en").parse_args(["--protection-scheduler-service-status"])
        with patch.object(protection_scheduler_service.scheduler_systemd, "status", return_value=True):
            self.assertEqual(protection_scheduler_service.perform(status, self.translate), 0)

    def test_install_menu_prompts_for_runtime_paths(self):
        args = parser_for("en").parse_args(["--protection-scheduler-service-install"])
        answers = iter(("p", "h", "r", "a", "s"))
        with patch("builtins.input", side_effect=lambda _prompt: next(answers)):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual((args.policy_dir, args.protection_history_dir, args.profile_dir,
                          args.protection_artifact_dir, args.schedule_dir), ("p", "h", "r", "a", "s"))


if __name__ == "__main__":
    unittest.main()
