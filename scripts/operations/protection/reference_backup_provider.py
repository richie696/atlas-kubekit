# SPDX-License-Identifier: MIT
"""Build supported backup engines from the protected-reference store."""
from .. import backup
from ..models import OperationError
from ..reporting import private_directory
from .control_plane_backup import (
    FORMAT_VERSION as CONTROL_PLANE_FORMAT,
    ControlPlaneBackupEngine,
    parameters_sha256 as control_plane_parameters_sha256,
)
from .longhorn_backup import (
    ENGINE_VERSION as LONGHORN_ENGINE_VERSION,
    FORMAT_VERSION as LONGHORN_FORMAT,
    LonghornPVCBackupEngine,
    parameters_sha256 as longhorn_parameters_sha256,
)
from .postgresql_backup import (
    FORMAT_VERSION as POSTGRESQL_FORMAT,
    PostgreSQLBackupEngine,
    parameters_sha256 as postgresql_parameters_sha256,
)
from .runtime_composition import PreparedBackupEngine


class ReferenceBackupEngineProvider:
    """Prepare control-plane or PostgreSQL engines without receiving target secrets."""

    def __init__(self, references, artifact_directory, *, longhorn_api=None,
                 longhorn_targets=None):
        self.references = references
        self.artifact_directory = private_directory(artifact_directory)
        self.longhorn_api = longhorn_api
        self.longhorn_targets = longhorn_targets

    def prepare(self, inputs):
        kind = inputs["objectKind"]
        recovery_key_ref = inputs["recoveryKeyRef"]
        if kind == "control-plane":
            if not recovery_key_ref:
                raise OperationError("ops.protection.reference_invalid")
            backup.ensure_etcd_tools()
            try:
                version = backup.etcd_version()
            except OperationError:
                raise
            except Exception:
                raise OperationError("ops.protection.control_plane_config") from None
            return PreparedBackupEngine(
                ControlPlaneBackupEngine(self.artifact_directory, recovery_key_ref,
                                         self.references),
                control_plane_parameters_sha256(recovery_key_ref),
                "etcd-" + version.replace(".", "-"),
                CONTROL_PLANE_FORMAT,
            )

        if kind == "postgresql":
            source_ref = inputs["sourceConfigRef"]
            if not source_ref or not recovery_key_ref:
                raise OperationError("ops.protection.reference_invalid")
            source = self.references.resolve_source_config(source_ref, recovery_key_ref)
            engine = PostgreSQLBackupEngine(
                source, self.artifact_directory, self.references, self.references)
            version = engine.engine_version(inputs["objectName"])
            return PreparedBackupEngine(
                engine,
                postgresql_parameters_sha256(inputs["objectName"], source),
                version,
                POSTGRESQL_FORMAT,
            )

        if kind == "persistentvolumeclaim":
            if self.longhorn_api is None or self.longhorn_targets is None:
                raise OperationError("ops.protection.engine_unavailable")
            engine = LonghornPVCBackupEngine(self.longhorn_api, self.longhorn_targets)
            return PreparedBackupEngine(
                engine,
                longhorn_parameters_sha256(inputs["targetId"], inputs["objectId"]),
                LONGHORN_ENGINE_VERSION,
                LONGHORN_FORMAT,
            )
        raise OperationError("ops.protection.invalid")
