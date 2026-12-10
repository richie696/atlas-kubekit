# SPDX-License-Identifier: MIT
"""M1 aggregation and Prometheus exposition for backup and restore status."""
from datetime import datetime, timezone
from typing import Protocol

from .backup_run import FAILURE_CODES, PUBLICATION_UNKNOWN_CODE, read_run
from .identity import utc_timestamp
from .policy import read_stored_policy
from .recovery_point import read_manifest
from .restore_outcome import read_outcome
from .schema import invalid


class RecoveryPointReader(Protocol):
    """Provider-owned port for listing one policy's completed remote recovery points."""

    def list_for_policy(self, policy):
        """Return validated recovery-point records for this policy; never return credentials."""


def _source_key(record):
    return tuple(record[key] for key in (
        "clusterIdentity", "policyId", "objectKind", "objectId", "namespace", "objectName"
    ))


def _time_key(record, field):
    return (utc_timestamp(record[field]), record.get("runId", record.get("restoreRunId", "")))


def _now(value):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        return utc_timestamp(value)
    if not isinstance(value, datetime) or value.tzinfo is None:
        invalid()
    return value.astimezone(timezone.utc)


def summarize_protection_status(policies, runs, recovery_points, restore_outcomes, now=None):
    """Join validated histories to configured policies without conflating clusters.

    A published attempt counts as a successful recovery point only when a validated
    manifest matches source identity, request ID, run ID, recoveryPointId, and target.
    Policies without reports remain in the output with empty status fields.
    """
    if not all(isinstance(rows, (list, tuple)) for rows in
               (policies, runs, recovery_points, restore_outcomes)):
        invalid()
    moment = _now(now)
    policy_rows = [read_stored_policy(item) for item in policies]
    run_rows = [read_run(item) for item in runs]
    point_rows = [read_manifest(item) for item in recovery_points]
    outcome_rows = [read_outcome(item) for item in restore_outcomes]

    keys = [_source_key(policy) for policy in policy_rows]
    policy_ids = [(policy["clusterIdentity"], policy["policyId"]) for policy in policy_rows]
    if len(policy_ids) != len(set(policy_ids)):
        invalid()

    result = []
    for policy in policy_rows:
        key = _source_key(policy)
        matching_runs = [record for record in run_rows
                         if (record["clusterIdentity"], record["policyId"]) == key[:2]]
        matching_points = [record for record in point_rows
                           if (record["clusterIdentity"], record["policyId"]) == key[:2]]
        matching_outcomes = [record for record in outcome_rows
                             if (record["clusterIdentity"], record["policyId"]) == key[:2]]
        if any(_source_key(record) != key for record in matching_runs + matching_points + matching_outcomes):
            invalid()
        if (len({record["runId"] for record in matching_runs}) != len(matching_runs)
                or len({record["runId"] for record in matching_points}) != len(matching_points)
                or len({record["restoreRunId"] for record in matching_outcomes})
                != len(matching_outcomes)):
            invalid()

        matching_runs.sort(key=lambda record: _time_key(record, "startedAt"))
        latest_attempt = matching_runs[-1] if matching_runs else None
        points_by_run = {record["runId"]: record for record in matching_points}
        successful_points = [
            points_by_run[record["runId"]]
            for record in matching_runs
            if record["status"] == "published"
            and record["runId"] in points_by_run
            and points_by_run[record["runId"]]["recoveryPointId"] == record["recoveryPointId"]
            and points_by_run[record["runId"]]["requestId"] == record["requestId"]
            and points_by_run[record["runId"]]["targetId"] == policy["targetId"]
        ]
        successful_points.sort(key=lambda record: _time_key(record, "completedAt"))
        latest_point = successful_points[-1] if successful_points else None

        matching_outcomes.sort(key=lambda record: _time_key(record, "startedAt"))
        latest_restore = matching_outcomes[-1] if matching_outcomes else None
        age = None
        if latest_point is not None:
            age = max(0.0, (moment - utc_timestamp(latest_point["dataAt"])).total_seconds())
        result.append({
            "policy": policy,
            "expected": policy["enabled"],
            "latestAttempt": latest_attempt,
            "latestSuccessfulRecoveryPoint": latest_point,
            "recoveryPointDataAgeSeconds": age,
            "latestRestoreOutcome": latest_restore,
        })
    return result


def collect_protection_status(policy_store, run_history, recovery_point_reader,
                              restore_outcome_store, now=None):
    """Read validated local histories and remote points through injected storage ports."""
    policies = policy_store.list()
    runs = run_history.list_all()
    outcomes = restore_outcome_store.list_all()
    points = []
    for policy in policies:
        points.extend(recovery_point_reader.list_for_policy(policy))
    return summarize_protection_status(policies, runs, points, outcomes, now=now)


def _label(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _sample(name, labels, value):
    rendered = ",".join(f'{key}="{_label(item)}"' for key, item in labels.items())
    return f"{name}{{{rendered}}} {value}"


def render_prometheus_metrics(summaries):
    """Render low-cardinality Prometheus samples; error text and secrets are excluded."""
    if not isinstance(summaries, (list, tuple)):
        invalid()
    lines = [
        "# HELP atlas_kubekit_backup_policy_expected Whether the configured policy is enabled.",
        "# TYPE atlas_kubekit_backup_policy_expected gauge",
        "# HELP atlas_kubekit_backup_policy_period_seconds Expected interval between successful backups.",
        "# TYPE atlas_kubekit_backup_policy_period_seconds gauge",
        "# HELP atlas_kubekit_backup_last_attempt_timestamp_seconds Start time of the newest backup attempt; zero means none.",
        "# TYPE atlas_kubekit_backup_last_attempt_timestamp_seconds gauge",
        "# HELP atlas_kubekit_backup_last_attempt_error One-hot category of the newest backup attempt error; all categories are emitted with zero or one.",
        "# TYPE atlas_kubekit_backup_last_attempt_error gauge",
        "# HELP atlas_kubekit_backup_last_success_timestamp_seconds Completion time of the newest verified published recovery point; zero means none.",
        "# TYPE atlas_kubekit_backup_last_success_timestamp_seconds gauge",
        "# HELP atlas_kubekit_backup_recovery_point_available Whether a published attempt has a matching validated manifest.",
        "# TYPE atlas_kubekit_backup_recovery_point_available gauge",
        "# HELP atlas_kubekit_backup_recovery_point_data_age_seconds Age of recovery point data, based on dataAt.",
        "# TYPE atlas_kubekit_backup_recovery_point_data_age_seconds gauge",
        "# HELP atlas_kubekit_backup_last_restore_timestamp_seconds Start time and bounded status of the newest restore rehearsal; zero means none.",
        "# TYPE atlas_kubekit_backup_last_restore_timestamp_seconds gauge",
    ]
    seen = set()
    for summary in summaries:
        if not isinstance(summary, dict) or set(summary) != {
            "policy", "expected", "latestAttempt", "latestSuccessfulRecoveryPoint",
            "recoveryPointDataAgeSeconds", "latestRestoreOutcome",
        }:
            invalid()
        policy = read_stored_policy(summary["policy"])
        key = _source_key(policy)
        if key in seen or type(summary["expected"]) is not bool:
            invalid()
        seen.add(key)
        labels = {
            "cluster_identity": policy["clusterIdentity"], "policy_id": policy["policyId"],
            "object_kind": policy["objectKind"], "object_id": policy["objectId"],
            "namespace": policy["namespace"] or "", "object_name": policy["objectName"],
        }
        lines.append(_sample("atlas_kubekit_backup_policy_expected", labels,
                             1 if summary["expected"] else 0))
        lines.append(_sample("atlas_kubekit_backup_policy_period_seconds", labels,
                             policy["periodSeconds"]))

        attempt = summary["latestAttempt"]
        if attempt is not None:
            attempt = read_run(attempt)
            if _source_key(attempt) != key:
                invalid()
            at = utc_timestamp(attempt["startedAt"]).timestamp()
            status = attempt["status"]
        else:
            at, status = 0, "none"
        lines.append(_sample("atlas_kubekit_backup_last_attempt_timestamp_seconds",
                             {**labels, "status": status}, at))
        error_category = None
        if attempt is not None and attempt["status"] == "failed":
            error_category = attempt["errorCode"].replace("-", "_")
        elif attempt is not None and attempt["status"] == "publication-unknown":
            error_category = PUBLICATION_UNKNOWN_CODE.replace("-", "_")
        categories = tuple(code.replace("-", "_") for code in FAILURE_CODES) + (
            PUBLICATION_UNKNOWN_CODE.replace("-", "_"), "none",
        )
        if error_category is not None and error_category not in categories:
            invalid()
        for category in categories:
            lines.append(_sample("atlas_kubekit_backup_last_attempt_error",
                                 {**labels, "error_category": category},
                                 1 if category == error_category else 0))

        point = summary["latestSuccessfulRecoveryPoint"]
        if point is not None:
            point = read_manifest(point)
            if _source_key(point) != key:
                invalid()
            completed = utc_timestamp(point["completedAt"]).timestamp()
            age = summary["recoveryPointDataAgeSeconds"]
            if type(age) not in (float, int) or age < 0:
                invalid()
            available = 1
            lines.append(_sample("atlas_kubekit_backup_recovery_point_data_age_seconds", labels, age))
        else:
            if summary["recoveryPointDataAgeSeconds"] is not None:
                invalid()
            completed, available = 0, 0
        lines.append(_sample("atlas_kubekit_backup_last_success_timestamp_seconds", labels, completed))
        lines.append(_sample("atlas_kubekit_backup_recovery_point_available", labels, available))

        restore = summary["latestRestoreOutcome"]
        if restore is not None:
            restore = read_outcome(restore)
            if _source_key(restore) != key:
                invalid()
            restore_at = utc_timestamp(restore["startedAt"]).timestamp()
            restore_status = restore["status"]
        else:
            restore_at, restore_status = 0, "none"
        lines.append(_sample("atlas_kubekit_backup_last_restore_timestamp_seconds",
                             {**labels, "status": restore_status}, restore_at))
    return "\n".join(lines) + "\n"
