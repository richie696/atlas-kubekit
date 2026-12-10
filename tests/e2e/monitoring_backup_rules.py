#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Validate backup protection alert rules with the repository-pinned promtool."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from scripts.operations.monitoring.backup_protection_rules import backup_protection_rules
from scripts.operations.protection.backup_metrics import (
    render_prometheus_metrics,
    summarize_protection_status,
)
from tests.e2e.monitoring_prometheus import cleanup_owned


def render_metrics_fixture():
    """Exercise the real M1 renderer with an empty policy and a failed latest attempt."""
    common = {
        "schemaVersion": "backup-policy/v1beta1", "clusterIdentity": "cluster-lab-0001",
        "objectKind": "postgresql", "namespace": None, "periodSeconds": 3600,
        "retentionCount": 4, "targetId": "offsite-a",
        "credentialRef": "secret://ops/s3@v1", "enabled": True,
    }
    policies = [
        {**common, "policyId": "nightly", "objectId": "db-nightly", "objectName": "nightly"},
        {**common, "policyId": "hourly", "objectId": "db-hourly", "objectName": "hourly"},
    ]
    runs = [
        {"schemaVersion": "backup-run/v1beta1", "clusterIdentity": "cluster-lab-0001",
         "policyId": "hourly", "requestId": "request-success", "runId": "run-success",
         "objectKind": "postgresql", "objectId": "db-hourly", "namespace": None,
         "objectName": "hourly", "startedAt": "2026-12-02T00:00:00Z",
         "endedAt": "2026-12-02T00:01:00Z", "status": "published", "errorCode": None,
         "recoveryPointId": "point-hourly"},
        {"schemaVersion": "backup-run/v1beta1", "clusterIdentity": "cluster-lab-0001",
         "policyId": "hourly", "requestId": "request-failed", "runId": "run-failed",
         "objectKind": "postgresql", "objectId": "db-hourly", "namespace": None,
         "objectName": "hourly", "startedAt": "2026-12-02T00:30:00Z",
         "endedAt": "2026-12-02T00:31:00Z", "status": "failed",
         "errorCode": "target-unreachable", "recoveryPointId": None},
    ]
    points = [{
        "schemaVersion": "recovery-point/v1beta1", "recoveryPointId": "point-hourly",
        "clusterIdentity": "cluster-lab-0001", "objectKind": "postgresql", "namespace": None,
        "objectName": "hourly", "objectId": "db-hourly", "policyId": "hourly",
        "requestId": "request-success", "runId": "run-success", "targetId": "offsite-a",
        "parametersSha256": "a" * 64, "engineVersion": "postgresql-16.15",
        "formatVersion": "pg-custom-1", "dataAt": "2026-12-02T00:00:00Z",
        "completedAt": "2026-12-02T00:01:00Z", "artifact": {
            "fileName": "hourly.dump.age", "size": 256, "sha256": "b" * 64,
            "encryption": "age", "recoveryKeyRef": "key-v1",
        },
    }]
    rows = summarize_protection_status(
        policies, runs, points, [], now="2026-12-02T01:00:00Z"
    )
    metrics = render_prometheus_metrics(rows)
    if "target-unreachable" in metrics or "secret://" in metrics:
        raise RuntimeError("M1 metrics leaked an error code or credential reference")
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm", required=True)
    if parser.parse_args().confirm != "atlas-monitor-e2e":
        parser.error("Explicit confirmation atlas-monitor-e2e is required")

    suffix = uuid.uuid4().hex[:12]
    name, network = "atlas-backup-rules-promtool-" + suffix, "atlas-backup-rules-unused-" + suffix
    identity = 'cluster_identity="lab",policy_id="nightly",object_kind="postgresql",object_id="db-1",namespace="apps",object_name="orders"'
    labels = {"cluster_identity": "lab", "policy_id": "nightly", "object_kind": "postgresql",
              "object_id": "db-1", "namespace": "apps", "object_name": "orders",
              "risk_id": "R-PROT-01", "severity": "warning"}
    summaries = {
        "never_succeeded": "Backup has never succeeded",
        "overdue": "Backup recovery point is overdue",
        "attempt_failed": "Backup attempt failed",
        "credential_rejected": "Backup credentials were rejected",
        "target_unreachable": "Backup target is unreachable",
        "telemetry_missing": "Backup protection telemetry is missing",
    }
    manifest = backup_protection_rules("monitoring", "kube-prometheus-stack", "atlas-kubekit-protection",
                                       60, 120, "warning", summaries, "Inspect backup policy and manager telemetry.")
    spec = manifest["spec"]
    tests = [
        {"name": "never-succeeded policy fires after hold and recovers when disabled", "interval": "60s",
         "input_series": [
             {"series": "atlas_kubekit_backup_policy_expected{" + identity + "}", "values": "1 1 1 0 0"},
             {"series": "atlas_kubekit_backup_policy_period_seconds{" + identity + "}", "values": "86400 86400 86400 86400 86400"},
             {"series": "atlas_kubekit_backup_last_success_timestamp_seconds{" + identity + "}", "values": "0 0 0 0 0"}],
         "alert_rule_test": [
             {"eval_time": "0s", "alertname": "AtlasBackupNeverSucceeded", "exp_alerts": []},
             {"eval_time": "60s", "alertname": "AtlasBackupNeverSucceeded", "exp_alerts": [
                 {"exp_labels": labels, "exp_annotations": {"summary": summaries["never_succeeded"],
                    "description": "Inspect backup policy and manager telemetry."}}]},
             {"eval_time": "240s", "alertname": "AtlasBackupNeverSucceeded", "exp_alerts": []}]},
        {"name": "overdue recovery point fires and a fresh successful backup resolves it", "interval": "60s",
         "input_series": [
             {"series": "atlas_kubekit_backup_policy_expected{" + identity + "}", "values": "1 1 1 1 1"},
             {"series": "atlas_kubekit_backup_policy_period_seconds{" + identity + "}", "values": "120 120 120 120 120"},
             {"series": "atlas_kubekit_backup_last_success_timestamp_seconds{" + identity + "}", "values": "1 1 1 1 1 301"}],
         "alert_rule_test": [
             {"eval_time": "120s", "alertname": "AtlasBackupRecoveryPointOverdue", "exp_alerts": []},
             {"eval_time": "240s", "alertname": "AtlasBackupRecoveryPointOverdue", "exp_alerts": [
                 {"exp_labels": labels, "exp_annotations": {"summary": summaries["overdue"],
                    "description": "Inspect backup policy and manager telemetry."}}]},
             {"eval_time": "300s", "alertname": "AtlasBackupRecoveryPointOverdue", "exp_alerts": []}]},
        {"name": "failed attempt fires then resolves after a successful attempt", "interval": "60s",
         "input_series": [
             {"series": 'atlas_kubekit_backup_last_attempt_timestamp_seconds{status="failed",' + identity + '}',
              "values": "1 1 1 0 0"}],
         "alert_rule_test": [
             {"eval_time": "0s", "alertname": "AtlasBackupAttemptFailed", "exp_alerts": []},
             {"eval_time": "60s", "alertname": "AtlasBackupAttemptFailed", "exp_alerts": [
                 {"exp_labels": {**labels, "risk_id": "R-PROT-02", "status": "failed"},
                  "exp_annotations": {"summary": summaries["attempt_failed"],
                    "description": "Inspect backup policy and manager telemetry."}}]},
             {"eval_time": "180s", "alertname": "AtlasBackupAttemptFailed", "exp_alerts": []}]},
        {"name": "credential rejection fires only for its bounded error category and recovers", "interval": "60s",
         "input_series": [
             {"series": 'atlas_kubekit_backup_last_attempt_timestamp_seconds{status="failed",' + identity + '}',
              "values": "1 1 1 0 0"},
             {"series": 'atlas_kubekit_backup_last_attempt_error{error_category="credential_rejected",' + identity + '}',
              "values": "1 1 1 0 0"}],
         "alert_rule_test": [
             {"eval_time": "0s", "alertname": "AtlasBackupCredentialRejected", "exp_alerts": []},
             {"eval_time": "60s", "alertname": "AtlasBackupCredentialRejected", "exp_alerts": [
                 {"exp_labels": {**labels, "risk_id": "R-PROT-02"},
                  "exp_annotations": {"summary": summaries["credential_rejected"],
                    "description": "Inspect backup policy and manager telemetry."}}]},
             {"eval_time": "180s", "alertname": "AtlasBackupCredentialRejected", "exp_alerts": []}]},
        {"name": "unreachable target fires only for its bounded error category and recovers", "interval": "60s",
         "input_series": [
             {"series": 'atlas_kubekit_backup_last_attempt_timestamp_seconds{status="failed",' + identity + '}',
              "values": "1 1 1 0 0"},
             {"series": 'atlas_kubekit_backup_last_attempt_error{error_category="target_unreachable",' + identity + '}',
              "values": "1 1 1 0 0"}],
         "alert_rule_test": [
             {"eval_time": "0s", "alertname": "AtlasBackupTargetUnreachable", "exp_alerts": []},
             {"eval_time": "60s", "alertname": "AtlasBackupTargetUnreachable", "exp_alerts": [
                 {"exp_labels": {**labels, "risk_id": "R-PROT-02"},
                  "exp_annotations": {"summary": summaries["target_unreachable"],
                    "description": "Inspect backup policy and manager telemetry."}}]},
             {"eval_time": "180s", "alertname": "AtlasBackupTargetUnreachable", "exp_alerts": []}]},
        {"name": "same policy id in another cluster cannot join a categorized failure", "interval": "60s",
         "input_series": [
             {"series": 'atlas_kubekit_backup_last_attempt_timestamp_seconds{status="failed",cluster_identity="cluster-b",policy_id="nightly",object_kind="postgresql",object_id="db-1",namespace="apps",object_name="orders"}',
              "values": "1 1 1"},
             {"series": 'atlas_kubekit_backup_last_attempt_error{error_category="credential_rejected",cluster_identity="cluster-a",policy_id="nightly",object_kind="postgresql",object_id="db-1",namespace="apps",object_name="orders"}',
              "values": "1 1 1"}],
         "alert_rule_test": [
             {"eval_time": "60s", "alertname": "AtlasBackupCredentialRejected", "exp_alerts": []}]},
        {"name": "all exporter targets down fires and recovers", "interval": "60s",
         "input_series": [{"series": 'up{job="atlas-kubekit-protection",instance="manager:9100"}',
                           "values": "1 0 0 1 1"}],
         "alert_rule_test": [
             {"eval_time": "0s", "alertname": "AtlasBackupProtectionTelemetryMissing", "exp_alerts": []},
             {"eval_time": "120s", "alertname": "AtlasBackupProtectionTelemetryMissing", "exp_alerts": [
                 {"exp_labels": {"risk_id": "R-PROT-01", "severity": "warning"},
                  "exp_annotations": {"summary": summaries["telemetry_missing"],
                    "description": "Inspect backup policy and manager telemetry."}}]},
             {"eval_time": "180s", "alertname": "AtlasBackupProtectionTelemetryMissing", "exp_alerts": []}]},
        {"name": "missing exporter target is detected", "interval": "60s",
         "input_series": [], "alert_rule_test": [
             {"eval_time": "60s", "alertname": "AtlasBackupProtectionTelemetryMissing", "exp_alerts": [
                 {"exp_labels": {"job": "atlas-kubekit-protection", "risk_id": "R-PROT-01", "severity": "warning"},
                  "exp_annotations": {"summary": summaries["telemetry_missing"],
                    "description": "Inspect backup policy and manager telemetry."}}]}]},
    ]
    fixture = {"rule_files": ["rules.json"], "evaluation_interval": "1s", "tests": tests}
    try:
        temp_root = "/private/tmp" if Path("/private/tmp").is_dir() else None
        with tempfile.TemporaryDirectory(prefix="atlas-backup-rules-", dir=temp_root) as directory:
            root = Path(directory).resolve()
            (root / "rules.json").write_text(json.dumps(spec))
            (root / "test.json").write_text(json.dumps(fixture))
            metrics = render_metrics_fixture()
            check_metrics = subprocess.run(["docker", "run", "--rm", "--pull=never", "-i",
                "--name", name, "--label", "atlas-kubekit.e2e=" + suffix,
                "--network", "none", "--entrypoint=/bin/promtool", "prom/prometheus:v3.14.0",
                "check", "metrics"], input=metrics, capture_output=True, text=True, timeout=45)
            print(check_metrics.stdout, end="")
            if check_metrics.returncode:
                print(check_metrics.stderr, file=sys.stderr, end="")
                raise RuntimeError("M1 rendered metric exposition validation failed")
            print("M1 rendered metric exposition is valid.")
            check = subprocess.run(["docker", "run", "--rm", "--pull=never", "--name", name,
                "--label", "atlas-kubekit.e2e=" + suffix, "--network", "none", "-v", str(root) + ":/tmp/backup:ro",
                "--entrypoint=/bin/promtool", "prom/prometheus:v3.14.0", "check", "rules", "/tmp/backup/rules.json"],
                capture_output=True, text=True, timeout=45)
            print(check.stdout, end="")
            if check.returncode:
                print(check.stderr, file=sys.stderr, end="")
                raise RuntimeError("Backup protection rule syntax validation failed")
            result = subprocess.run(["docker", "run", "--rm", "--pull=never", "--name", name,
                "--label", "atlas-kubekit.e2e=" + suffix, "--network", "none", "-v", str(root) + ":/tmp/backup:ro",
                "--entrypoint=/bin/promtool", "prom/prometheus:v3.14.0", "test", "rules", "/tmp/backup/test.json"],
                capture_output=True, text=True, timeout=45)
            print(result.stdout, end="")
            if result.returncode:
                print(result.stderr, file=sys.stderr, end="")
                raise RuntimeError("Backup protection rule behavior validation failed")
    finally:
        cleanup_owned(suffix, network, (name,))
        print("Owned backup protection rule test container cleaned up.")


if __name__ == "__main__":
    main()
