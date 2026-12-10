# SPDX-License-Identifier: MIT
"""U2 read-only adapter for one native Longhorn recovery-point marker."""
from ..models import OperationError
from .longhorn_restore_request import read_restore_request
from .recovery_catalog import fetch_native_longhorn_recovery_point


class ProfiledS3LonghornRecoveryPointFetcher:
    """Resolve catalog credentials from an immutable local profile; never fetch block data."""

    def __init__(self, references):
        self.references = references

    def fetch(self, raw_request):
        request = read_restore_request(raw_request)
        store = self.references.create_for_target(request.catalog_target_id)
        point = fetch_native_longhorn_recovery_point(
            store, request.cluster_identity, request.recovery_point_id)
        if point["targetId"] != request.catalog_target_id:
            raise OperationError("ops.protection.recovery_point_missing")
        return point
