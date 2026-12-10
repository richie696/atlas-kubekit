# SPDX-License-Identifier: MIT
"""Cluster-scoped private bindings for preconfigured Longhorn backup targets."""
import hashlib
import re

from ..models import OperationError


class LonghornBackupTargetRegistry:
    """Bind a logical target ID to one cluster-local BackupTarget without saving its URL."""

    def __init__(self, references):
        self.references = references

    def register_current_cluster(self, target_id, target_name, api):
        if (not isinstance(target_name, str)
                or not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", target_name)):
            raise OperationError("ops.protection.reference_invalid")
        try:
            cluster_identity = api.cluster_identity()
            target = api.get("backuptargets.longhorn.io", target_name, "longhorn-system")
        except Exception:
            raise OperationError("ops.protection.longhorn_target") from None
        if (not isinstance(cluster_identity, str) or not isinstance(target, dict)
                or target.get("metadata", {}).get("name") != target_name
                or target.get("status", {}).get("available") is not True):
            raise OperationError("ops.protection.longhorn_target")
        target_url = target.get("spec", {}).get("backupTargetURL")
        if not isinstance(target_url, str) or not target_url or any(ord(c) < 32 for c in target_url):
            raise OperationError("ops.protection.longhorn_target")
        url_digest = hashlib.sha256(target_url.encode("utf-8")).hexdigest()
        try:
            self.references.save_longhorn_target_binding(
                target_id, cluster_identity, target_name, url_digest)
        except OperationError:
            raise
        return {"targetId": target_id, "clusterIdentity": cluster_identity,
                "backupTargetName": target_name}

    def resolve(self, target_id, cluster_identity):
        return self.references.resolve_longhorn_target_binding(target_id, cluster_identity)
