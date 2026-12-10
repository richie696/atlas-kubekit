# SPDX-License-Identifier: MIT
"""Compose registered PostgreSQL target, D2 restore and K1-V outcome storage."""
from ..models import OperationError
from .identity import public_id
from .postgresql_restore import PostgreSQLRestoreEngine
from .postgresql_restore_target import PostgreSQLRestoreTargetStore
from .restore_execution import PostgreSQLRestoreExecution


class RegisteredPostgreSQLRestoreExecution:
    """D2 adapter bound to one approved target registry and injected verifier."""

    def __init__(self, targets: PostgreSQLRestoreTargetStore, credentials, identities,
                 temporary_directory, verifier, outcomes, *, engine_factory=None,
                 execution_factory=None, verifier_factory=None):
        self.targets = targets
        self.credentials = credentials
        self.identities = identities
        self.temporary_directory = temporary_directory
        self.verifier = verifier
        self.verifier_factory = verifier_factory
        self.outcomes = outcomes
        self.engine_factory = engine_factory or PostgreSQLRestoreEngine
        self.execution_factory = execution_factory or PostgreSQLRestoreExecution

    def execute(self, manifest, artifact_path, *, restore_request_id, target_id,
                target_database):
        public_id(target_id)
        target = self.targets.resolve(target_id)
        if (target.restore_target_id != target_id or target.isolated is not True):
            raise OperationError("ops.protection.postgresql_config")
        verifier = self.verifier_factory(target) if self.verifier_factory else self.verifier
        engine = self.engine_factory(
            target.host, target.port, target.credential_ref,
            self.credentials, self.identities, self.temporary_directory,
            tls_ca_path=target.tls_ca_path,
        )
        execution = self.execution_factory(engine, verifier, self.outcomes)
        return execution.execute(
            manifest, artifact_path, restore_request_id=restore_request_id,
            target_id=target.restore_target_id, target_database=target_database,
        )
