# SPDX-License-Identifier: MIT
"""Prometheus alerts for backup freshness and protection telemetry."""
from .rules import _DNS_LABEL, _dns_name, _message


_IDENTITY = "cluster_identity,policy_id,object_kind,object_id,namespace,object_name"


def backup_protection_rules(namespace, release, exporter_job, hold_seconds, max_age_seconds,
                            severity, summaries, description):
    """Render bounded rules for never-successful, overdue and failed policies.

    `exporter_job` is explicit because the manager exporter and its scrape
    configuration are not yet part of the default add-on installation.
    Rendering does not prove that Prometheus selects the exporter or rules.
    """
    if (not isinstance(namespace, str) or not _DNS_LABEL.fullmatch(namespace) or
            not isinstance(release, str) or len(release) > 53 or not _dns_name(release) or
            not isinstance(exporter_job, str) or not _dns_name(exporter_job) or
            type(hold_seconds) is not int or not 1 <= hold_seconds <= 86400 or
            type(max_age_seconds) is not int or not 15 <= max_age_seconds <= 86400 or
            severity not in ("critical", "warning", "info") or
            not isinstance(summaries, dict) or
            set(summaries) != {"never_succeeded", "overdue", "attempt_failed", "credential_rejected",
                               "target_unreachable", "telemetry_missing"} or
            not all(_message(value) for value in summaries.values()) or not _message(description)):
        raise ValueError("invalid backup protection rule configuration")

    labels = _IDENTITY
    expected = "atlas_kubekit_backup_policy_expected"
    period = "atlas_kubekit_backup_policy_period_seconds"
    success = "atlas_kubekit_backup_last_success_timestamp_seconds"
    attempt = 'atlas_kubekit_backup_last_attempt_timestamp_seconds{status="failed"}'
    fresh = "(time() - timestamp(" + attempt + ") <= " + str(max_age_seconds) + ")"
    freshness_metrics = (expected, period, success)
    fresh_policy = (" and on(" + labels + ") ").join([
        "(time() - timestamp(" + metric + ") <= " + str(max_age_seconds) + ")"
        for metric in freshness_metrics
    ])
    expected_enabled = "(" + expected + " == 1)"
    never_succeeded = ("(" + expected_enabled + " and on(" + labels + ") (" + success +
                       " == 0) and " + fresh_policy + ")")
    overdue = ("((" + expected_enabled + " and on(" + labels + ") (" + success +
               " > 0) and on(" + labels + ") ((time() - " + success + " > " + period +
               ") and " + fresh_policy + ")))")
    failed = "(" + attempt + " > 0 and " + fresh + ")"
    error_metric = "atlas_kubekit_backup_last_attempt_error"
    categorized_failure = lambda category: (
        "(max without (error_category) (" + error_metric + '{error_category="' + category + '"} == 1) and on(' + labels +
        ") (time() - timestamp(" + attempt + ") <= " + str(max_age_seconds) + "))"
    )
    exporter_up = 'up{job="' + exporter_job + '"}'
    telemetry_missing = "(absent(" + exporter_up + ") or max(" + exporter_up + ") < 1)"

    entries = (
        ("AtlasBackupNeverSucceeded", never_succeeded, "R-PROT-01", "never_succeeded"),
        ("AtlasBackupRecoveryPointOverdue", overdue, "R-PROT-01", "overdue"),
        ("AtlasBackupAttemptFailed", failed, "R-PROT-02", "attempt_failed"),
        ("AtlasBackupCredentialRejected", categorized_failure("credential_rejected"),
         "R-PROT-02", "credential_rejected"),
        ("AtlasBackupTargetUnreachable", categorized_failure("target_unreachable"),
         "R-PROT-02", "target_unreachable"),
        ("AtlasBackupProtectionTelemetryMissing", telemetry_missing, "R-PROT-01", "telemetry_missing"),
    )
    rules = [{"alert": name, "expr": expr, "for": str(hold_seconds) + "s",
              "labels": {"risk_id": risk_id, "severity": severity},
              "annotations": {"summary": summaries[summary_key], "description": description}}
             for name, expr, risk_id, summary_key in entries]
    return {"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule",
            "metadata": {"name": "atlas-backup-protection", "namespace": namespace,
                         "labels": {"release": release, "atlas-kubekit.io/managed-by": "monitoring"}},
            "spec": {"groups": [{"name": "atlas.protection.backup", "rules": rules}]}}
