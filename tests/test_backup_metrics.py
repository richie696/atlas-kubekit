# SPDX-License-Identifier: MIT
"""M1 status aggregation and Prometheus exposition regression tests."""
from copy import deepcopy
import unittest

from scripts.operations.protection.backup_metrics import (
    _label,
    collect_protection_status,
    render_prometheus_metrics,
    summarize_protection_status,
)
from scripts.operations.models import OperationError


CLUSTER = "cluster-lab-0001"
BASE = {
    "schemaVersion": "backup-policy/v1beta1", "policyId": "nightly",
    "clusterIdentity": CLUSTER, "objectKind": "postgresql", "objectId": "inventory-db-01",
    "namespace": None, "objectName": "inventory", "periodSeconds": 3600,
    "retentionCount": 4, "targetId": "offsite-a",
    "credentialRef": "secret://ops/s3@v1", "enabled": True,
}


def run(run_id, status, started, point_id=None, error=None):
    return {
        "schemaVersion": "backup-run/v1beta1", "clusterIdentity": CLUSTER,
        "policyId": "nightly", "requestId": "request-" + run_id, "runId": run_id,
        "objectKind": "postgresql", "objectId": "inventory-db-01", "namespace": None,
        "objectName": "inventory", "startedAt": started,
        "endedAt": started if status != "running" else None, "status": status,
        "errorCode": error, "recoveryPointId": point_id,
    }


def point(run_id="run-1", point_id="point-1", data_at="2026-12-02T00:00:00Z"):
    return {
        "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": point_id,
        "clusterIdentity": CLUSTER, "objectKind": "postgresql", "namespace": None,
        "objectName": "inventory", "objectId": "inventory-db-01", "policyId": "nightly",
        "requestId": "request-" + run_id, "runId": run_id, "targetId": "offsite-a",
        "parametersSha256": "a" * 64, "engineVersion": "postgresql-16.15",
        "formatVersion": "pg-custom-1", "dataAt": data_at,
        "completedAt": data_at, "artifact": {
            "fileName": "inventory.dump.age", "size": 256, "sha256": "b" * 64,
            "encryption": "age", "recoveryKeyRef": "key-v1",
        },
    }


def outcome(run_id, status, started):
    return {
        "schemaVersion": "restore-outcome/v1beta1", "clusterIdentity": CLUSTER,
        "objectKind": "postgresql", "objectId": "inventory-db-01", "namespace": None,
        "objectName": "inventory", "policyId": "nightly", "restoreRequestId": "drill-" + run_id,
        "restoreRunId": run_id, "recoveryPointId": "point-1", "targetId": "isolated-a",
        "startedAt": started, "endedAt": started, "status": status,
        "errorCode": "target-unavailable" if status == "failed" else None,
        "checks": [] if status == "failed" else [
            {"checkId": "database-record-match", "status": "passed", "evidenceId": "rows-1"},
            {"checkId": "database-constraints-preserved", "status": "passed",
             "evidenceId": "constraints-1"},
            {"checkId": "database-write", "status": "passed", "evidenceId": "write-1"},
        ],
    }


class BackupMetricsTest(unittest.TestCase):
    def test_collector_uses_injected_local_and_remote_ports(self):
        class Policies:
            def list(self):
                return [BASE]

        class Runs:
            def list_all(self):
                return [run("run-1", "published", "2026-12-02T00:00:00Z", "point-1")]

        class Points:
            def __init__(self):
                self.requested = []

            def list_for_policy(self, policy):
                self.requested.append((policy["clusterIdentity"], policy["policyId"]))
                return [point()]

        class Outcomes:
            def list_all(self):
                return []

        reader = Points()
        rows = collect_protection_status(
            Policies(), Runs(), reader, Outcomes(), now="2026-12-02T02:00:00Z"
        )
        self.assertEqual(reader.requested, [(CLUSTER, "nightly")])
        self.assertEqual(rows[0]["latestSuccessfulRecoveryPoint"]["recoveryPointId"], "point-1")

    def test_expected_policy_without_any_reports_is_explicit(self):
        rows = summarize_protection_status([BASE], [], [], [], now="2026-12-02T02:00:00Z")
        self.assertTrue(rows[0]["expected"])
        self.assertIsNone(rows[0]["latestAttempt"])
        self.assertIsNone(rows[0]["latestSuccessfulRecoveryPoint"])
        self.assertIsNone(rows[0]["latestRestoreOutcome"])
        metrics = render_prometheus_metrics(rows)
        self.assertIn('atlas_kubekit_backup_policy_expected{', metrics)
        self.assertIn('atlas_kubekit_backup_policy_period_seconds{', metrics)
        self.assertIn('cluster_identity="cluster-lab-0001",policy_id="nightly",object_kind="postgresql",object_id="inventory-db-01",namespace="",object_name="inventory"} 3600', metrics)
        self.assertIn('atlas_kubekit_backup_last_attempt_timestamp_seconds{', metrics)
        self.assertIn('status="none"} 0', metrics)
        self.assertIn("atlas_kubekit_backup_recovery_point_available", metrics)

    def test_failed_new_attempt_does_not_hide_last_success(self):
        rows = summarize_protection_status(
            [BASE],
            [run("run-1", "published", "2026-12-02T00:00:00Z", "point-1"),
             run("run-2", "failed", "2026-12-02T01:00:00Z", error="target-unreachable")],
            [point()], [], now="2026-12-02T02:00:00Z",
        )
        row = rows[0]
        self.assertEqual(row["latestAttempt"]["runId"], "run-2")
        self.assertEqual(row["latestSuccessfulRecoveryPoint"]["recoveryPointId"], "point-1")

    def test_error_metric_uses_only_fixed_k1r_categories(self):
        rows = summarize_protection_status(
            [BASE], [run("run-failed", "failed", "2026-12-02T01:00:00Z",
                         error="target-unreachable")], [], [],
        )
        metrics = render_prometheus_metrics(rows)
        self.assertIn('error_category="target_unreachable"} 1', metrics)
        self.assertIn('error_category="source_unavailable"} 0', metrics)
        self.assertIn('error_category="none"} 0', metrics)
        self.assertNotIn("target-unreachable", metrics)

    def test_publication_unknown_has_fixed_error_category(self):
        rows = summarize_protection_status(
            [BASE], [run("run-unknown", "publication-unknown",
                         "2026-12-02T01:00:00Z", error="publication-unconfirmed")], [], [],
        )
        metrics = render_prometheus_metrics(rows)
        self.assertIn('error_category="publication_unconfirmed"} 1', metrics)
        self.assertIn('error_category="none"} 0', metrics)

    def test_published_attempt_without_matching_manifest_is_not_success(self):
        rows = summarize_protection_status(
            [BASE], [run("run-1", "published", "2026-12-02T00:00:00Z", "point-1")],
            [point(run_id="another-run")], [], now="2026-12-02T02:00:00Z",
        )
        self.assertIsNone(rows[0]["latestSuccessfulRecoveryPoint"])
        self.assertEqual(rows[0]["recoveryPointDataAgeSeconds"], None)

    def test_manifest_with_wrong_request_or_target_is_not_success(self):
        published = run("run-1", "published", "2026-12-02T00:00:00Z", "point-1")
        wrong_request = point()
        wrong_request["requestId"] = "different-request"
        wrong_target = point()
        wrong_target["targetId"] = "unconfigured-target"
        for manifest in (wrong_request, wrong_target):
            with self.subTest(target=manifest["targetId"], request=manifest["requestId"]):
                rows = summarize_protection_status([BASE], [published], [manifest], [])
                self.assertIsNone(rows[0]["latestSuccessfulRecoveryPoint"])

    def test_latest_restore_failure_is_reported_without_erasing_backup_status(self):
        rows = summarize_protection_status(
            [BASE], [run("run-1", "published", "2026-12-02T00:00:00Z", "point-1")],
            [point()],
            [outcome("restore-1", "succeeded", "2026-12-02T00:10:00Z"),
             outcome("restore-2", "failed", "2026-12-02T01:10:00Z")],
            now="2026-12-02T02:00:00Z",
        )
        self.assertEqual(rows[0]["latestRestoreOutcome"]["status"], "failed")
        metrics = render_prometheus_metrics(rows)
        self.assertIn('atlas_kubekit_backup_last_restore_timestamp_seconds{', metrics)
        self.assertIn('status="failed"}', metrics)
        self.assertEqual(rows[0]["recoveryPointDataAgeSeconds"], 7200)
        self.assertIn("atlas_kubekit_backup_recovery_point_data_age_seconds", metrics)
        self.assertNotIn("target-unreachable", metrics)

    def test_same_named_object_in_two_clusters_remains_isolated(self):
        other_policy = deepcopy(BASE)
        other_policy["clusterIdentity"] = "cluster-lab-0002"
        other_policy["policyId"] = "nightly"
        other_run = run("run-2", "failed", "2026-12-02T01:00:00Z", error="engine-failed")
        other_run["clusterIdentity"] = other_policy["clusterIdentity"]
        rows = summarize_protection_status(
            [BASE, other_policy], [run("run-1", "published", "2026-12-02T00:00:00Z", "point-1"), other_run],
            [point()], [], now="2026-12-02T02:00:00Z",
        )
        self.assertEqual(rows[0]["latestAttempt"]["clusterIdentity"], CLUSTER)
        self.assertEqual(rows[1]["latestAttempt"]["clusterIdentity"], other_policy["clusterIdentity"])
        rendered = render_prometheus_metrics(rows)
        self.assertIn('cluster_identity="cluster-lab-0001"', rendered)
        self.assertIn('cluster_identity="cluster-lab-0002"', rendered)

    def test_same_named_pvc_in_two_namespaces_remains_isolated(self):
        policies = []
        runs = []
        points = []
        for suffix, namespace, uid in (("a", "team-a", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
                                       ("b", "team-b", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")):
            policy = deepcopy(BASE)
            policy.update({
                "policyId": "pvc-" + suffix, "objectKind": "persistentvolumeclaim",
                "objectId": uid, "namespace": namespace, "objectName": "app-data",
            })
            attempt = run("run-" + suffix, "published",
                          f"2026-12-02T0{1 if suffix == 'a' else 2}:00:00Z",
                          "point-" + suffix)
            attempt.update({
                "policyId": policy["policyId"], "objectKind": "persistentvolumeclaim",
                "objectId": uid, "namespace": namespace, "objectName": "app-data",
            })
            manifest = point(
                run_id="run-" + suffix, point_id="point-" + suffix,
                data_at=f"2026-12-02T0{1 if suffix == 'a' else 2}:00:00Z",
            )
            manifest.update({
                "policyId": policy["policyId"], "objectKind": "persistentvolumeclaim",
                "objectId": uid, "namespace": namespace, "objectName": "app-data",
                "artifact": {"volumeName": "pvc-" + suffix, "backupId": "backup-" + suffix},
            })
            policies.append(policy)
            runs.append(attempt)
            points.append(manifest)

        rows = summarize_protection_status(
            policies, runs, points, [], now="2026-12-02T03:00:00Z"
        )
        self.assertEqual(
            [(row["policy"]["namespace"], row["latestAttempt"]["objectId"])
             for row in rows],
            [("team-a", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
             ("team-b", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")],
        )
        self.assertEqual(
            [row["latestSuccessfulRecoveryPoint"]["objectId"] for row in rows],
            ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
             "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"],
        )
        rendered = render_prometheus_metrics(rows)
        self.assertIn('object_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",namespace="team-a",object_name="app-data"', rendered)
        self.assertIn('object_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",namespace="team-b",object_name="app-data"', rendered)
        availability = [line for line in rendered.splitlines()
                        if line.startswith("atlas_kubekit_backup_recovery_point_available{")]
        self.assertEqual(len(availability), 2)
        self.assertTrue(all(line.endswith("} 1") for line in availability))

    def test_policy_source_mismatch_is_rejected(self):
        wrong = run("run-1", "failed", "2026-12-02T00:00:00Z", error="engine-failed")
        wrong["objectId"] = "other-database"
        with self.assertRaises(OperationError):
            summarize_protection_status([BASE], [wrong], [], [])

    def test_duplicate_policy_and_run_identity_are_rejected(self):
        duplicate = run("run-1", "failed", "2026-12-02T00:00:00Z", error="engine-failed")
        with self.assertRaises(OperationError):
            summarize_protection_status([BASE], [duplicate, deepcopy(duplicate)], [], [])
        other_object = deepcopy(BASE)
        other_object["objectName"] = "inventory-copy"
        with self.assertRaises(OperationError):
            summarize_protection_status([BASE, other_object], [], [], [])

    def test_metric_label_values_are_escaped(self):
        self.assertEqual(_label('inventory"\\\nprimary'), 'inventory\\"\\\\\\nprimary')

    def test_disabled_policy_is_not_expected(self):
        policy = deepcopy(BASE)
        policy["enabled"] = False
        rows = summarize_protection_status([policy], [], [], [])
        self.assertFalse(rows[0]["expected"])
        self.assertIn("} 0", render_prometheus_metrics(rows))


if __name__ == "__main__":
    unittest.main()
