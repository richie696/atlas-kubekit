# SPDX-License-Identifier: MIT
"""P1 versioned backup-policy contract and private local policy repository."""
from contextlib import closing
import json
import hashlib
import os
from pathlib import Path
import re
import stat
from typing import Literal, Optional, TypedDict, cast

from ..locking import exclusive_lock
from ..models import OperationError
from ..reporting import atomic_json, private_directory
from .identity import identifier, public_id, validate_source
from .schema import invalid


class BackupPolicy(TypedDict):
    schemaVersion: Literal["backup-policy/v1beta1"]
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
    enabled: bool


VERSION = "backup-policy/v1beta1"
RUNTIME_VERSION = "backup-policy/v1beta2"
_CREDENTIAL_REFERENCE = re.compile(r"secret://[a-z0-9.-]+/[A-Za-z0-9._-]+@v[1-9][0-9]*")
_MAX_POLICY_BYTES = 64 * 1024


def read_policy(value: object) -> BackupPolicy:
    """Validate the exact public schema; secret material is not part of this contract."""
    if not isinstance(value, dict) or value.keys() != BackupPolicy.__required_keys__:
        invalid()
    if value["schemaVersion"] != VERSION:
        invalid()
    source = {key: value[key] for key in (
        "clusterIdentity", "objectKind", "objectId", "namespace", "objectName"
    )}
    validate_source(source)
    public_id(value["policyId"])
    public_id(value["targetId"])
    if (not isinstance(value["credentialRef"], str)
            or not _CREDENTIAL_REFERENCE.fullmatch(value["credentialRef"])):
        invalid()
    if type(value["periodSeconds"]) is not int or not 60 <= value["periodSeconds"] <= 365 * 86400:
        invalid()
    if type(value["retentionCount"]) is not int or not 1 <= value["retentionCount"] <= 1000:
        invalid()
    if type(value["enabled"]) is not bool:
        invalid()
    return cast(BackupPolicy, value.copy())


def read_stored_policy(value: object):
    """Validate either readable schema; execution callers must require v1beta2."""
    if isinstance(value, dict) and value.get("schemaVersion") == RUNTIME_VERSION:
        # Local import avoids a cycle: the runtime schema reuses read_policy for
        # all v1beta1 fields whose meaning remains unchanged.
        from .runtime_policy import read_runtime_policy
        return read_runtime_policy(value)
    return read_policy(value)


class PolicyStore:
    """Store atomic policies by the composite (clusterIdentity, policyId) identity."""

    def __init__(self, directory):
        self.directory = private_directory(directory)

    @staticmethod
    def _identity_digest(cluster_identity, policy_id):
        public_id(policy_id)
        return hashlib.sha256((cluster_identity + "\0" + policy_id).encode("utf-8")).hexdigest()

    def path_for(self, policy):
        policy = read_stored_policy(policy)
        digest = self._identity_digest(policy["clusterIdentity"], policy["policyId"])
        return self.directory / ("policy-v2-" + digest + ".json")

    def _legacy_path(self, policy_id):
        public_id(policy_id)
        return self.directory / ("policy-" + policy_id + ".json")

    @staticmethod
    def _lock_name(prefix, digest):
        return prefix + digest[:40]

    @staticmethod
    def _decode(payload):
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    invalid()
                result[key] = value
            return result

        try:
            return read_stored_policy(json.loads(payload.decode("utf-8"), object_pairs_hook=unique))
        except (UnicodeError, ValueError, TypeError):
            invalid()

    def _read_path(self, path):
        if path.is_symlink():
            raise OperationError("ops.protection.private_file")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > _MAX_POLICY_BYTES):
                raise OperationError("ops.protection.private_file")
            with closing(os.fdopen(fd, "rb")) as stream:
                fd = -1
                payload = stream.read(_MAX_POLICY_BYTES + 1)
            if len(payload) > _MAX_POLICY_BYTES:
                raise OperationError("ops.protection.private_file")
            policy = self._decode(payload)
            return policy
        except FileNotFoundError:
            return None
        except OSError:
            raise OperationError("ops.protection.private_file") from None
        finally:
            if "fd" in locals() and fd >= 0:
                os.close(fd)

    def get(self, policy_id, cluster_identity=None):
        public_id(policy_id)
        if cluster_identity is not None:
            identifier(cluster_identity, uid=True)
            composite = self.directory / (
                "policy-v2-" + self._identity_digest(cluster_identity, policy_id) + ".json"
            )
            policy = self._read_path(composite)
            legacy = self._read_path(self._legacy_path(policy_id))
            if policy is not None and policy["policyId"] != policy_id:
                raise OperationError("ops.protection.invalid")
            if legacy is not None and legacy["policyId"] != policy_id:
                raise OperationError("ops.protection.invalid")
            if policy is not None and legacy is not None:
                if legacy["clusterIdentity"] == cluster_identity:
                    if legacy != policy and policy.get("schemaVersion") != RUNTIME_VERSION:
                        raise OperationError("ops.protection.policy_conflict")
                    return policy
            if policy is not None:
                if policy["clusterIdentity"] != cluster_identity:
                    raise OperationError("ops.protection.invalid")
                return policy
            if legacy is not None and legacy["clusterIdentity"] == cluster_identity:
                return legacy
            raise OperationError("ops.protection.policy_missing")

        matches = [row for row in self.list() if row["policyId"] == policy_id]
        if not matches:
            raise OperationError("ops.protection.policy_missing")
        if len(matches) != 1:
            raise OperationError("ops.protection.policy_ambiguous")
        return matches[0]

    def list(self):
        policies = {}
        for path in sorted(self.directory.glob("policy-*.json")):
            policy = self._read_path(path)
            if policy is None:
                continue
            key = (policy["clusterIdentity"], policy["policyId"])
            previous = policies.get(key)
            if previous is not None and previous != policy:
                if policy.get("schemaVersion") == RUNTIME_VERSION:
                    policies[key] = policy
                    continue
                if previous.get("schemaVersion") != RUNTIME_VERSION:
                    raise OperationError("ops.protection.policy_conflict")
                continue
            policies[key] = policy
        return tuple(policies[key] for key in sorted(policies))

    def save(self, value):
        policy = read_stored_policy(value)
        path = self.path_for(policy)
        digest = self._identity_digest(policy["clusterIdentity"], policy["policyId"])
        lock = self._lock_name("policy-", digest)
        legacy = self._legacy_path(policy["policyId"])
        with exclusive_lock(self.directory, lock):
            if path.is_symlink():
                raise OperationError("ops.protection.private_file")
            if legacy.exists() or legacy.is_symlink():
                legacy_digest = hashlib.sha256(policy["policyId"].encode("utf-8")).hexdigest()
                with exclusive_lock(self.directory, self._lock_name("policy-legacy-", legacy_digest)):
                    existing_legacy = self._read_path(legacy)
                    existing_composite = self._read_path(path)
                    if existing_legacy is not None and existing_legacy["policyId"] != policy["policyId"]:
                        raise OperationError("ops.protection.invalid")
                    if (existing_legacy is not None
                            and existing_legacy["clusterIdentity"] == policy["clusterIdentity"]
                            and policy.get("schemaVersion") != RUNTIME_VERSION):
                        if existing_composite is not None:
                            if existing_composite != existing_legacy:
                                raise OperationError("ops.protection.policy_conflict")
                            legacy.unlink()
                        else:
                            os.replace(legacy, path)
            if path.is_symlink():
                raise OperationError("ops.protection.private_file")
            atomic_json(path, policy)
            return self.get(policy["policyId"], policy["clusterIdentity"])
