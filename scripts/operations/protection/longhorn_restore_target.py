# SPDX-License-Identifier: MIT
"""Bind a logical restore target to the currently selected Kubernetes cluster."""
from ..models import OperationError
from .schema import identifier


class LonghornRestoreClusterRegistry:
    """Persist immutable restoreTargetId -> clusterIdentity bindings."""

    def __init__(self, references):
        self.references = references

    def register_current_cluster(self, restore_target_id, api):
        try:
            cluster_identity = api.cluster_identity()
            identifier(cluster_identity, uid=True)
            self.references.save_longhorn_restore_cluster_binding(
                restore_target_id, cluster_identity)
        except OperationError:
            raise
        except Exception:
            raise OperationError("ops.protection.longhorn_restore_target") from None
        return {"restoreTargetId": restore_target_id, "clusterIdentity": cluster_identity}

    def resolve(self, restore_target_id):
        try:
            return self.references.resolve_longhorn_restore_cluster_binding(restore_target_id)
        except OperationError:
            raise
        except Exception:
            raise OperationError("ops.protection.longhorn_restore_target") from None
