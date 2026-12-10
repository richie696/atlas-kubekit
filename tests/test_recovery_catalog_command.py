# SPDX-License-Identifier: MIT
import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from scripts.operations.arguments import parser_for
from scripts.operations import cli
from scripts.operations.commands import recovery_catalog
from scripts.operations.navigation import GROUPS, configure, menu
from scripts.operations.models import OperationError


class RecoveryCatalogCommandTest(unittest.TestCase):
    def test_cli_contract_is_exposed_in_arguments_and_menu(self):
        args = parser_for("en").parse_args([
            "--recovery-points-list", "--recovery-cluster-identity", "cluster-01",
            "--recovery-object-kind", "postgresql", "--recovery-at-or-before",
            "2026-12-01T00:00:00Z",
        ])
        self.assertEqual(args.action, "recovery-points-list")
        self.assertEqual(args.recovery_cluster_identity, "cluster-01")
        self.assertIn("recovery-points-list", dict(GROUPS)["backup"])
        fetch_args = parser_for("en").parse_args([
            "--recovery-point-fetch", "--recovery-cluster-identity", "cluster-01",
            "--recovery-point-id", "point-01", "--recovery-destination", "/secure/point.age",
        ])
        self.assertEqual(fetch_args.action, "recovery-point-fetch")
        self.assertIn("recovery-point-fetch", dict(GROUPS)["backup"])
        for locale in ("en", "zh_cn", "zh_tw"):
            parser_for(locale)

    def test_interactive_flow_requires_cluster_and_allows_optional_filters(self):
        args = SimpleNamespace(
            action="recovery-points-list",
            recovery_cluster_identity=None,
            recovery_object_id=None,
            recovery_namespace=None,
            recovery_object_name=None,
            recovery_at_or_before=None,
        )
        with patch("builtins.input", side_effect=["cluster-01", "1", "-", "-", "-", "-"]):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual(args.recovery_cluster_identity, "cluster-01")
        self.assertIsNone(args.recovery_object_kind)
        self.assertIsNone(args.recovery_at_or_before)

    def test_interactive_fetch_requires_cluster_point_and_private_destination(self):
        args = SimpleNamespace(
            action="recovery-point-fetch",
            recovery_cluster_identity=None,
            recovery_point_id=None,
            recovery_destination=None,
        )
        with patch("builtins.input", side_effect=[
            "cluster-01", "point-01", "/home/operator/.local/state/atlas/recovery.age",
        ]):
            self.assertTrue(configure(args, lambda key, *values: key))
        self.assertEqual(args.recovery_cluster_identity, "cluster-01")
        self.assertEqual(args.recovery_point_id, "point-01")
        self.assertEqual(args.recovery_destination,
                         "/home/operator/.local/state/atlas/recovery.age")

        for missing in ("recovery_cluster_identity", "recovery_point_id", "recovery_destination"):
            incomplete = SimpleNamespace(
                action="recovery-point-fetch",
                recovery_cluster_identity="cluster-01",
                recovery_point_id="point-01",
                recovery_destination="/home/operator/.local/state/atlas/recovery.age",
            )
            setattr(incomplete, missing, None)
            with patch("builtins.input", side_effect=["-", "-", "-"]):
                self.assertFalse(configure(incomplete, lambda key, *values: key))

    def test_backup_menu_routes_recovery_list_and_fetch_with_collected_values(self):
        args = parser_for("en").parse_args([])
        executions = []
        backup_group = tuple(name for name, _ in GROUPS).index("backup") + 1
        actions = dict(GROUPS)["backup"]
        list_action = actions.index("recovery-points-list") + 1
        fetch_action = actions.index("recovery-point-fetch") + 1
        answers = [
            # Backup group -> recovery point list, including its filters.
            str(backup_group), str(list_action), "cluster-01", "4", "db-01", "-", "inventory", "-",
            # Return to group menu, choose backup -> recovery point fetch.
            str(backup_group), str(fetch_action), "cluster-01", "point-01", "/private/recovery.age",
            # Exit the top-level menu.
            "0",
        ]
        with patch("builtins.input", side_effect=answers), contextlib.redirect_stdout(io.StringIO()):
            result = menu(args, lambda key, *values: key,
                          lambda current, tr: executions.append(current) or 0)

        self.assertEqual(result, 0)
        self.assertEqual([item.action for item in executions],
                         ["recovery-points-list", "recovery-point-fetch"])
        listing, fetching = executions
        self.assertEqual(listing.recovery_cluster_identity, "cluster-01")
        self.assertEqual(listing.recovery_object_kind, "postgresql")
        self.assertEqual(listing.recovery_object_id, "db-01")
        self.assertEqual(listing.recovery_object_name, "inventory")
        self.assertEqual(fetching.recovery_cluster_identity, "cluster-01")
        self.assertEqual(fetching.recovery_point_id, "point-01")
        self.assertEqual(fetching.recovery_destination, "/private/recovery.age")

    def test_command_emits_only_preview_contract_and_never_credentials(self):
        secret = "s3-secret-must-not-appear"
        args = SimpleNamespace(
            action="recovery-points-list",
            recovery_cluster_identity="cluster-01",
            recovery_object_kind="postgresql",
            recovery_object_id="db-01",
            recovery_namespace=None,
            recovery_object_name="inventory",
            recovery_at_or_before=None,
        )
        preview = {
            "clusterIdentity": "cluster-01",
            "objectKind": "postgresql",
            "objectName": "inventory",
            "availability": "present-size-matches-unverified",
            "requiredCredentialRef": "secret://age/key@v1",
        }
        output = io.StringIO()
        with patch.dict("os.environ", {"ATLAS_S3_SECRET_ACCESS_KEY": secret}), \
             patch.object(recovery_catalog.S3Config, "from_env", return_value=object()), \
             patch.object(recovery_catalog, "S3Store", return_value=object()), \
             patch.object(recovery_catalog, "list_recovery_point_previews", return_value=(preview,)) as listing, \
             contextlib.redirect_stdout(output):
            result = recovery_catalog.perform(args, lambda key, *values: key)

        self.assertEqual(result, 0)
        self.assertNotIn(secret, output.getvalue())
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["schemaVersion"], "recovery-point-preview/v1beta1")
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["recoveryPoints"], [preview])
        listing.assert_called_once()
        self.assertEqual(listing.call_args.args[1], "cluster-01")
        self.assertEqual(listing.call_args.kwargs["object_id"], "db-01")

    def test_missing_source_identity_fails_before_reading_object_store(self):
        args = SimpleNamespace(action="recovery-points-list", recovery_cluster_identity=None)
        with patch.object(recovery_catalog, "S3Store") as store:
            with self.assertRaises(OperationError):
                recovery_catalog.perform(args, lambda key, *values: key)
        store.assert_not_called()

    def test_fetch_response_reports_verified_encrypted_artifact(self):
        args = SimpleNamespace(
            action="recovery-point-fetch", recovery_cluster_identity="cluster-01",
            recovery_point_id="point-01", recovery_destination="/private/point.age",
        )
        point = {
            "clusterIdentity": "cluster-01",
            "recoveryPointId": "point-01",
            "artifact": {"fileName": "db.dump.age", "sha256": "a" * 64},
        }
        output = io.StringIO()
        with patch.object(recovery_catalog.S3Config, "from_env", return_value=object()), \
             patch.object(recovery_catalog, "S3Store", return_value=object()), \
             patch.object(recovery_catalog, "fetch_recovery_point", return_value=(point, args.recovery_destination)), \
             contextlib.redirect_stdout(output):
            result = recovery_catalog.perform(args, lambda key, *values: key)
        self.assertEqual(result, 0)
        response = json.loads(output.getvalue())
        self.assertEqual(response["integrity"], "sha256-and-size-verified")
        self.assertEqual(response["verifiedPath"], "/private/point.age")

    def test_cli_dispatches_fetch_action_to_recovery_catalog_command(self):
        for action in ("recovery-points-list", "recovery-point-fetch"):
            args = SimpleNamespace(action=action)
            with patch.object(cli.recovery_catalog_commands, "perform", return_value=7) as handler:
                self.assertEqual(cli.perform(args, lambda key, *values: key, ()), 7)
            handler.assert_called_once_with(args, unittest.mock.ANY)


if __name__ == "__main__":
    unittest.main()
