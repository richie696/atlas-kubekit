# SPDX-License-Identifier: MIT
"""K1-P S3 provider for the M1 recovery-point reader port."""
from typing import Callable

from ..models import OperationError
from .object_store import ObjectStore
from .policy import read_stored_policy
from .s3_recovery_points import discover_recovery_points


class S3RecoveryPointReader:
    """Read completed recovery points for one policy through its selected S3 target.

    The factory owns credential resolution and returns a configured ObjectStore;
    this adapter receives only the public policy and never returns credentials.
    """

    def __init__(self, store_for_policy: Callable[[dict], ObjectStore]):
        if not callable(store_for_policy):
            raise OperationError("ops.protection.invalid")
        self._store_for_policy = store_for_policy

    def list_for_policy(self, policy):
        policy = read_stored_policy(policy)
        store = self._store_for_policy(policy.copy())
        if getattr(store, "target_id", None) != policy["targetId"]:
            raise OperationError("ops.protection.s3_target")
        points = discover_recovery_points(store, policy["clusterIdentity"])
        # Discovery is cluster scoped. Narrow it to this policy so a collector
        # reading multiple policies from the same bucket does not duplicate rows.
        # Retain same-policy source mismatches for the M1 join to reject explicitly.
        return tuple(point for point in points
                     if point["clusterIdentity"] == policy["clusterIdentity"]
                     and point["policyId"] == policy["policyId"])
