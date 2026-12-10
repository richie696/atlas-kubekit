# SPDX-License-Identifier: MIT
"""Synchronize policy configuration into the local durable schedule state."""
from datetime import datetime, timezone

from ..models import OperationError
from ..protection.policy import PolicyStore
from ..protection.scheduler import ScheduleStore


def perform(args, tr):
    if args.target:
        raise OperationError("ops.config.no_target")
    policies = PolicyStore(args.policy_dir).list()
    schedules = ScheduleStore(args.schedule_dir)
    schedules.reconcile(policies, datetime.now(timezone.utc))
    rows = schedules.rows()
    if not rows:
        print(tr("ops.protection.schedule_empty"))
        return 0
    for row in rows:
        pending = row["pendingScheduledAt"] or "-"
        print(tr(
            "ops.protection.schedule_line", row["policyId"], row["clusterIdentity"],
            tr("ops.protection.enabled" if row["enabled"] else "ops.protection.disabled"),
            row["periodSeconds"], row["nextDueAt"], pending,
        ))
    return 0
