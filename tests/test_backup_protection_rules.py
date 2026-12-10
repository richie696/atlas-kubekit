# SPDX-License-Identifier: MIT
"""M2 backup protection Prometheus rule rendering tests."""
import unittest

from scripts.operations.monitoring.backup_protection_rules import backup_protection_rules


SUMMARIES = {
    "never_succeeded": "Backup has never succeeded",
    "overdue": "Backup recovery point is overdue",
    "attempt_failed": "Backup attempt failed",
    "credential_rejected": "Backup credentials were rejected",
    "target_unreachable": "Backup target is unreachable",
    "telemetry_missing": "Backup protection telemetry is missing",
}


class BackupProtectionRulesTest(unittest.TestCase):
    def setUp(self):
        self.manifest = backup_protection_rules(
            "monitoring", "kube-prometheus-stack", "atlas-kubekit-protection",
            60, 120, "warning", SUMMARIES, "Inspect backup policy and manager telemetry.",
        )

    def test_renders_rules_for_initial_gap_staleness_failure_and_telemetry(self):
        rules = self.manifest["spec"]["groups"][0]["rules"]
        self.assertEqual([rule["alert"] for rule in rules], [
            "AtlasBackupNeverSucceeded", "AtlasBackupRecoveryPointOverdue",
            "AtlasBackupAttemptFailed", "AtlasBackupCredentialRejected",
            "AtlasBackupTargetUnreachable", "AtlasBackupProtectionTelemetryMissing",
        ])
        self.assertIn("atlas_kubekit_backup_policy_period_seconds", rules[1]["expr"])
        self.assertIn("cluster_identity,policy_id,object_kind,object_id,namespace,object_name", rules[0]["expr"])
        self.assertNotIn("and  and", rules[0]["expr"])
        self.assertNotIn("object_name(time()", rules[1]["expr"])
        self.assertIn('error_category="credential_rejected"', rules[3]["expr"])
        self.assertIn('error_category="target_unreachable"', rules[4]["expr"])
        self.assertIn('up{job="atlas-kubekit-protection"}', rules[5]["expr"])
        self.assertTrue(all(rule["for"] == "60s" for rule in rules))
        self.assertTrue(all(rule["labels"]["risk_id"].startswith("R-PROT-") for rule in rules))

    def test_failed_attempt_alert_is_limited_to_failed_status_sample(self):
        rule = self.manifest["spec"]["groups"][0]["rules"][2]
        self.assertIn('status="failed"', rule["expr"])
        self.assertIn("timestamp(atlas_kubekit_backup_last_attempt_timestamp_seconds", rule["expr"])

    def test_invalid_scrape_identity_or_messages_are_rejected(self):
        with self.assertRaises(ValueError):
            backup_protection_rules(
                "monitoring", "release", 'bad"job', 60, 120, "warning", SUMMARIES, "desc",
            )
        with self.assertRaises(ValueError):
            backup_protection_rules(
                "monitoring", "release", "job", 60, 120, "warning", {"bad": "summary"}, "desc",
            )
        with self.assertRaises(ValueError):
            backup_protection_rules(
                "monitoring", "release", "job", 60, 120, "warning", SUMMARIES, "{{ $labels.secret }}",
            )


if __name__ == "__main__":
    unittest.main()
