# SPDX-License-Identifier: MIT
"""C2 application flow; source fetch, explicit confirmation and restore remain separate ports."""
from pathlib import Path
from typing import ContextManager, Protocol

from ..models import OperationError
from .control_plane_restore_request import ControlPlaneRestoreRequest, read_request
from .recovery_point import read_manifest
from .restore_outcome import RestoreOutcome, read_outcome


class ControlPlaneRestoreArtifactFetcher(Protocol):
    def fetch(self, request: ControlPlaneRestoreRequest) -> ContextManager[tuple[object, Path]]:
        """Yield one U2-verified control-plane ciphertext and clean its private temporary files."""


class ControlPlaneRestoreExecutionPort(Protocol):
    def execute(self, manifest, artifact_path, *, restore_request_id, restore_target_id):
        """Run C2 against a registered isolated target and persist K1-V evidence."""


def confirmation_text(raw_request):
    request = read_request(raw_request)
    return "RESTORE {} {} TO {}".format(
        request["clusterIdentity"], request["recoveryPointId"], request["restoreTargetId"],
    )


class ControlPlaneRestoreWorkflow:
    """Bind confirmation to exact source, recovery point and immutable destination ID."""

    def __init__(self, artifacts: ControlPlaneRestoreArtifactFetcher,
                 execution: ControlPlaneRestoreExecutionPort):
        self.artifacts = artifacts
        self.execution = execution

    def execute(self, raw_request, confirmation: str) -> RestoreOutcome:
        request = read_request(raw_request)
        if not isinstance(confirmation, str) or confirmation != confirmation_text(request):
            raise OperationError("ops.protection.restore_confirmation")

        with self.artifacts.fetch(request) as (raw_manifest, artifact_path):
            point = read_manifest(raw_manifest)
            if (point["objectKind"] != "control-plane"
                    or point["clusterIdentity"] != request["clusterIdentity"]
                    or point["recoveryPointId"] != request["recoveryPointId"]):
                raise OperationError("ops.protection.recovery_point_missing")
            try:
                path = Path(artifact_path)
            except TypeError:
                raise OperationError("ops.protection.s3_artifact") from None
            outcome = read_outcome(self.execution.execute(
                point, path, restore_request_id=request["restoreRequestId"],
                restore_target_id=request["restoreTargetId"],
            ))

        point_fields = (
            ("clusterIdentity", "clusterIdentity"), ("objectKind", "objectKind"),
            ("objectId", "objectId"), ("namespace", "namespace"),
            ("objectName", "objectName"), ("policyId", "policyId"),
            ("recoveryPointId", "recoveryPointId"),
        )
        request_fields = (("restoreRequestId", "restoreRequestId"),
                          ("targetId", "restoreTargetId"))
        if (any(outcome[left] != point[right] for left, right in point_fields)
                or any(outcome[left] != request[right] for left, right in request_fields)):
            raise OperationError("ops.protection.invalid")
        return outcome
