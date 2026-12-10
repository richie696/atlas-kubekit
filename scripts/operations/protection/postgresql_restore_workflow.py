# SPDX-License-Identifier: MIT
"""U5 application flow; artifact transport and D2 target runtime are injected ports."""
from pathlib import Path
from typing import ContextManager, Protocol

from ..models import OperationError
from .postgresql_restore_request import PostgreSQLRestoreRequest, read_request
from .recovery_point import read_manifest
from .restore_outcome import RestoreOutcome, read_outcome


class PostgreSQLRestoreArtifactFetcher(Protocol):
    def fetch(self, request: PostgreSQLRestoreRequest) -> ContextManager[tuple[object, Path]]:
        """Yield the U2-verified manifest and private ciphertext, then remove temporary files."""


class PostgreSQLRestoreExecutionPort(Protocol):
    def execute(self, manifest, artifact_path, *, restore_request_id, target_id,
                target_database) -> RestoreOutcome:
        """Delegate the selected point to the registered D2 runtime and persist K1-V outcome."""


def confirmation_text(raw_request):
    request = read_request(raw_request)
    return "RESTORE {} {} TO {}/{}".format(
        request["clusterIdentity"], request["recoveryPointId"],
        request["restoreTargetId"], request["targetDatabase"],
    )


class PostgreSQLRestoreWorkflow:
    """Validate user intent, fetch only its selected point, and map the D2 result."""

    def __init__(self, artifacts: PostgreSQLRestoreArtifactFetcher,
                 execution: PostgreSQLRestoreExecutionPort):
        self.artifacts = artifacts
        self.execution = execution

    def execute(self, raw_request, confirmation: str) -> RestoreOutcome:
        request = read_request(raw_request)
        if not isinstance(confirmation, str) or confirmation != confirmation_text(request):
            raise OperationError("ops.protection.restore_confirmation")

        with self.artifacts.fetch(request) as (raw_manifest, artifact_path):
            point = read_manifest(raw_manifest)
            if (point["objectKind"] != "postgresql"
                    or point["clusterIdentity"] != request["clusterIdentity"]
                    or point["recoveryPointId"] != request["recoveryPointId"]):
                raise OperationError("ops.protection.recovery_point_missing")
            try:
                path = Path(artifact_path)
            except TypeError:
                raise OperationError("ops.protection.s3_artifact") from None
            outcome = read_outcome(self.execution.execute(
                point, path, restore_request_id=request["restoreRequestId"],
                target_id=request["restoreTargetId"], target_database=request["targetDatabase"],
            ))
        if any(outcome[key] != point[value] for key, value in (
            ("clusterIdentity", "clusterIdentity"),
            ("objectKind", "objectKind"),
            ("objectId", "objectId"),
            ("namespace", "namespace"),
            ("objectName", "objectName"),
            ("policyId", "policyId"),
            ("recoveryPointId", "recoveryPointId"),
        )) or any(outcome[key] != request[value] for key, value in (
            ("restoreRequestId", "restoreRequestId"),
            ("targetId", "restoreTargetId"),
        )):
            raise OperationError("ops.protection.invalid")
        return outcome
