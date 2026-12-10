# SPDX-License-Identifier: MIT
"""U4 consumer workflow for confirming and restoring one selected Longhorn point."""
from typing import Protocol

from ..models import OperationError
from .longhorn_restore_request import LonghornPVCRestoreRequest, read_restore_request
from .recovery_point import read_manifest
from .restore_outcome import RestoreOutcome, read_outcome


class LonghornRecoveryPointFetcher(Protocol):
    def fetch(self, raw_request: dict) -> dict: ...


class LonghornRestoreExecutionPort(Protocol):
    def execute(self, manifest, raw_request: dict) -> RestoreOutcome: ...


def confirmation_text(raw_request):
    request = read_restore_request(raw_request)
    return "RESTORE {} {} VIA {} TO {}/{}".format(
        request.cluster_identity, request.recovery_point_id, request.restore_target_id,
        request.target_namespace, request.target_pvc_name,
    )


class LonghornPVCRestoreWorkflow:
    """Check explicit user confirmation before fetching or mutating target resources."""

    def __init__(self, points: LonghornRecoveryPointFetcher,
                 execution: LonghornRestoreExecutionPort):
        self.points = points
        self.execution = execution

    def execute(self, raw_request, confirmation):
        request = read_restore_request(raw_request)
        if not isinstance(confirmation, str) or confirmation != confirmation_text(raw_request):
            raise OperationError("ops.protection.restore_confirmation")
        # Keep the wire DTO at adapter boundaries. Fetcher and execution adapters
        # independently validate it, so a parsed domain value cannot accidentally
        # bypass their contract parser or change the public port shape.
        point = read_manifest(self.points.fetch(raw_request))
        if (point["objectKind"] != "persistentvolumeclaim"
                or point["clusterIdentity"] != request.cluster_identity
                or point["recoveryPointId"] != request.recovery_point_id
                or point["targetId"] != request.catalog_target_id):
            raise OperationError("ops.protection.recovery_point_missing")
        outcome = read_outcome(self.execution.execute(point, raw_request))
        if any(outcome[key] != point[value] for key, value in (
            ("clusterIdentity", "clusterIdentity"), ("objectKind", "objectKind"),
            ("objectId", "objectId"), ("namespace", "namespace"),
            ("objectName", "objectName"), ("policyId", "policyId"),
            ("recoveryPointId", "recoveryPointId"),
        )) or any(outcome[key] != request_value for key, request_value in (
            ("restoreRequestId", request.restore_request_id),
            ("targetId", request.restore_target_id),
        )):
            raise OperationError("ops.protection.invalid")
        return outcome
