# SPDX-License-Identifier: MIT
"""M1 runtime composition keeps collection read-only and credentials in adapters."""
from datetime import datetime, timezone
from unittest.mock import patch
import tempfile
from pathlib import Path
import unittest

from scripts.operations.protection.metrics_runtime_factory import (
    create_local_protection_metrics_app,
)
from scripts.operations.protection.policy import PolicyStore
from scripts.operations.protection.reference_store import ProtectedReferenceStore


POLICY = {
    "schemaVersion": "backup-policy/v1beta1", "policyId": "nightly",
    "clusterIdentity": "cluster-lab-0001", "objectKind": "postgresql",
    "objectId": "inventory-db-01", "namespace": None, "objectName": "inventory",
    "periodSeconds": 3600, "retentionCount": 4, "targetId": "offsite-a",
    "credentialRef": "secret://s3/archive@v1", "enabled": True,
}


class EmptyTargetStore:
    target_id = "offsite-a"

    def list(self, prefix, continuation_token=None):
        return (), None


class MetricsRuntimeFactoryTest(unittest.TestCase):
    def request(self, app):
        result = {}

        def start_response(status, headers):
            result["status"] = status
            result["headers"] = dict(headers)

        body = b"".join(app({
            "PATH_INFO": "/metrics", "QUERY_STRING": "", "REQUEST_METHOD": "GET",
            "HTTP_AUTHORIZATION": "Bearer " + "a" * 48,
        }, start_response))
        return result, body.decode("utf-8")

    def test_provider_reads_registered_policy_and_uses_its_target_credentials(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            root = Path(root)
            store_factory = patch.object(
                ProtectedReferenceStore, "create", return_value=EmptyTargetStore(),
            )
            with patch.object(PolicyStore, "list", return_value=(POLICY,)), store_factory as create:
                app = create_local_protection_metrics_app(
                    policy_directory=root / "policies", history_directory=root / "runs",
                    restore_history_directory=root / "restores", profile_directory=root / "profiles",
                    bearer_token_provider=lambda: "a" * 48,
                    now=datetime(2026, 12, 5, tzinfo=timezone.utc),
                )
                response, body = self.request(app)

        self.assertEqual(response["status"], "200 OK")
        self.assertIn('atlas_kubekit_backup_policy_expected{cluster_identity="cluster-lab-0001",policy_id="nightly"', body)
        self.assertIn("atlas_kubekit_backup_last_attempt_timestamp_seconds", body)
        self.assertEqual(create.call_args.args, ("offsite-a", "secret://s3/archive@v1"))
        self.assertNotIn("archive@v1", body)

    def test_empty_registration_is_a_valid_scrape_without_creating_s3_client(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as root:
            root = Path(root)
            with patch.object(ProtectedReferenceStore, "create") as create:
                app = create_local_protection_metrics_app(
                    policy_directory=root / "policies", history_directory=root / "runs",
                    restore_history_directory=root / "restores", profile_directory=root / "profiles",
                    bearer_token_provider=lambda: "a" * 48,
                )
                response, body = self.request(app)

        self.assertEqual(response["status"], "200 OK")
        self.assertIn("# TYPE atlas_kubekit_backup_policy_expected gauge", body)
        self.assertFalse(create.called)

    def test_saved_runtime_policy_is_visible_to_authenticated_scrapes(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            root = Path(directory)
            policies = PolicyStore(root / "policies")
            policies.save(dict(
                POLICY, schemaVersion="backup-policy/v1beta2",
                sourceConfigRef="source://postgresql/runtime-source@v1", recoveryKeyRef="age/runtime-key@v1",
            ))
            app = create_local_protection_metrics_app(
                policy_directory=policies.directory, history_directory=root / "runs",
                restore_history_directory=root / "restores", profile_directory=root / "profiles",
                bearer_token_provider=lambda: "a" * 48,
            )
            with patch.object(ProtectedReferenceStore, "create", return_value=EmptyTargetStore()):
                response, body = self.request(app)

        self.assertEqual(response["status"], "200 OK")
        self.assertIn('atlas_kubekit_backup_policy_expected{cluster_identity="cluster-lab-0001",policy_id="nightly"', body)
        for reference in ("archive@v1", "runtime-source@v1", "runtime-key@v1"):
            self.assertNotIn(reference, body)


if __name__ == "__main__":
    unittest.main()
