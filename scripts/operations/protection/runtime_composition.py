# SPDX-License-Identifier: MIT
"""P4 Beta composition for a pinned policy and replaceable backup plugins."""
from dataclasses import dataclass
import re
from typing import Optional, Protocol, TypedDict

from ..models import OperationError
from .backup_execution import (
    BackupEngine, BackupExecution, RecoveryPointPublisher, RunHistory, read_request,
)
from .identity import public_id
from .object_store import ObjectStore
from .runtime_policy import RuntimeBackupPolicy, require_runtime_policy
from .schema import identifier


class EnginePreparationInput(TypedDict):
    """Public engine inputs; deliberately excludes target credentialRef."""
    clusterIdentity: str
    policyId: str
    objectKind: str
    objectId: str
    namespace: Optional[str]
    objectName: str
    targetId: str
    sourceConfigRef: Optional[str]
    recoveryKeyRef: Optional[str]


@dataclass(frozen=True)
class PreparedBackupEngine:
    engine: BackupEngine
    parameters_sha256: str
    engine_version: str
    format_version: str


class RuntimePolicyReader(Protocol):
    def get(self, policy_id: str, cluster_identity: str): ...


class BackupEngineProvider(Protocol):
    def prepare(self, inputs: EnginePreparationInput) -> PreparedBackupEngine:
        """Resolve plugin-specific immutable refs and return a side-effect-free engine."""


class TargetObjectStoreFactory(Protocol):
    def create(self, target_id: str, credential_ref: str) -> ObjectStore:
        """Resolve only the K1-P target credentials and create its object store."""


class RecoveryPointPublisherFactory(Protocol):
    def create(self, store: ObjectStore) -> RecoveryPointPublisher: ...


class S3RecoveryPointPublisherFactory:
    """Create the K1-P publisher from the same target object used by runtime."""

    def create(self, store):
        from .backup_execution import S3RecoveryPointAdapter
        return S3RecoveryPointAdapter(store)


def _engine_inputs(policy: RuntimeBackupPolicy) -> EnginePreparationInput:
    return {
        "clusterIdentity": policy["clusterIdentity"],
        "policyId": policy["policyId"],
        "objectKind": policy["objectKind"],
        "objectId": policy["objectId"],
        "namespace": policy["namespace"],
        "objectName": policy["objectName"],
        "targetId": policy["targetId"],
        "sourceConfigRef": policy["sourceConfigRef"],
        "recoveryKeyRef": policy["recoveryKeyRef"],
    }


class PolicyBackupRuntime:
    """Compose P2 from the persisted policy and injected engine/target providers."""

    def __init__(self, policies: RuntimePolicyReader, history: RunHistory,
                 engine_provider: BackupEngineProvider,
                 target_store_factory: TargetObjectStoreFactory,
                 publisher_factory: RecoveryPointPublisherFactory):
        self.policies = policies
        self.history = history
        self.engine_provider = engine_provider
        self.target_store_factory = target_store_factory
        self.publisher_factory = publisher_factory

    def execute(self, cluster_identity: str, policy_id: str, request_id: str):
        identifier(cluster_identity, True)
        public_id(policy_id)
        public_id(request_id)
        policy = require_runtime_policy(self.policies.get(policy_id, cluster_identity))
        return self.execute_snapshot(policy, request_id, cluster_identity, policy_id)

    def execute_snapshot(self, policy_snapshot, request_id: str,
                         expected_cluster_identity: Optional[str] = None,
                         expected_policy_id: Optional[str] = None):
        """Execute a persisted P3 occurrence without replacing its pinned policy."""
        public_id(request_id)
        policy = require_runtime_policy(policy_snapshot)
        identifier(policy["clusterIdentity"], True)
        public_id(policy["policyId"])
        if (expected_cluster_identity is not None
                and policy["clusterIdentity"] != expected_cluster_identity):
            raise OperationError("ops.protection.invalid")
        if expected_policy_id is not None and policy["policyId"] != expected_policy_id:
            raise OperationError("ops.protection.invalid")
        if not policy["enabled"]:
            raise OperationError("ops.protection.invalid")

        # Resolve and bind the target before preparing a source engine. This
        # rejects a missing/mismatched target before database probes or tools.
        try:
            store = self.target_store_factory.create(policy["targetId"], policy["credentialRef"])
            store_target_id = getattr(store, "target_id", None)
        except OperationError:
            raise
        except Exception:
            # Provider exception text can contain URLs, credentials or request
            # details. Keep it outside CLI output and persisted records.
            raise OperationError("ops.protection.s3_unavailable") from None
        if store_target_id != policy["targetId"]:
            raise OperationError("ops.protection.s3_target")

        # Plugin preparation sees public object/target identity and immutable
        # source/key references, but never the catalog credential reference.
        try:
            prepared = self.engine_provider.prepare(_engine_inputs(policy))
        except OperationError:
            raise
        except Exception:
            raise OperationError("ops.protection.engine_failed") from None
        if not isinstance(prepared, PreparedBackupEngine):
            raise OperationError("ops.protection.engine_failed")
        public_id(prepared.engine_version)
        public_id(prepared.format_version)
        if (not isinstance(prepared.parameters_sha256, str)
                or not re.fullmatch(r"[0-9a-f]{64}", prepared.parameters_sha256)):
            raise OperationError("ops.protection.invalid")

        request = read_request({
            "clusterIdentity": policy["clusterIdentity"],
            "policyId": policy["policyId"],
            "requestId": request_id,
            "objectKind": policy["objectKind"],
            "objectId": policy["objectId"],
            "namespace": policy["namespace"],
            "objectName": policy["objectName"],
            "targetId": policy["targetId"],
            "parametersSha256": prepared.parameters_sha256,
            "engineVersion": prepared.engine_version,
            "formatVersion": prepared.format_version,
        })

        try:
            publisher = self.publisher_factory.create(store)
        except OperationError:
            raise
        except Exception:
            raise OperationError("ops.protection.s3_unavailable") from None
        return BackupExecution(self.history, prepared.engine, publisher).execute(request)
