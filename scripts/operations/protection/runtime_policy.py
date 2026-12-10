# SPDX-License-Identifier: MIT
"""Beta policy contract for assembling backup dependencies from pinned references."""
import re
from typing import Literal, Optional, TypedDict, cast

from .identity import public_id
from .policy import BackupPolicy, read_policy
from .schema import invalid


class RuntimeBackupPolicy(TypedDict):
    schemaVersion: Literal["backup-policy/v1beta2"]
    policyId: str
    clusterIdentity: str
    objectKind: Literal["control-plane", "persistentvolumeclaim", "postgresql"]
    objectId: str
    namespace: Optional[str]
    objectName: str
    periodSeconds: int
    retentionCount: int
    targetId: str
    credentialRef: str
    sourceConfigRef: Optional[str]
    recoveryKeyRef: Optional[str]
    enabled: bool


VERSION = "backup-policy/v1beta2"
_SOURCE_CONFIG_REFERENCE = re.compile(
    r"source://postgresql/[A-Za-z0-9._-]+@v[1-9][0-9]*"
)
_RECOVERY_KEY_REFERENCE = re.compile(r"age/[A-Za-z0-9._-]+@v[1-9][0-9]*")
_FIELDS = RuntimeBackupPolicy.__required_keys__


def read_runtime_policy(value: object) -> RuntimeBackupPolicy:
    """Validate v1beta2 exactly; never infer the new references from v1beta1."""
    if not isinstance(value, dict) or value.keys() != _FIELDS or value.get("schemaVersion") != VERSION:
        invalid()

    # Reuse the stable v1beta1 validation for fields whose meaning did not change.
    base = {key: value[key] for key in BackupPolicy.__required_keys__}
    base["schemaVersion"] = "backup-policy/v1beta1"
    read_policy(base)

    source_ref = value["sourceConfigRef"]
    recovery_ref = value["recoveryKeyRef"]
    if value["objectKind"] == "postgresql":
        if not isinstance(source_ref, str) or not _SOURCE_CONFIG_REFERENCE.fullmatch(source_ref):
            invalid()
        if not isinstance(recovery_ref, str) or not _RECOVERY_KEY_REFERENCE.fullmatch(recovery_ref):
            invalid()
    elif value["objectKind"] == "control-plane":
        if source_ref is not None:
            invalid()
        if not isinstance(recovery_ref, str) or not _RECOVERY_KEY_REFERENCE.fullmatch(recovery_ref):
            invalid()
    elif value["objectKind"] == "persistentvolumeclaim":
        if source_ref is not None or recovery_ref is not None:
            invalid()
    else:
        invalid()

    return cast(RuntimeBackupPolicy, value.copy())


def require_runtime_policy(value: object) -> RuntimeBackupPolicy:
    """Reject pre-Beta policies before a caller can compose execution side effects."""
    return read_runtime_policy(value)
