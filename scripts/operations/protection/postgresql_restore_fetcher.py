# SPDX-License-Identifier: MIT
"""U2 adapter that fetches one PostgreSQL point through a registered S3 profile."""
from contextlib import contextmanager
from pathlib import Path
import tempfile

from ..models import OperationError
from ..reporting import private_directory
from .postgresql_restore_request import read_request
from .recovery_catalog import fetch_recovery_point
from .s3_recovery_points import discover_recovery_points


class ProfiledS3PostgreSQLArtifactFetcher:
    """Fetch only the request's point and keep ciphertext in a private temp scope."""

    def __init__(self, references, s3_target_id, artifact_directory):
        from .identity import public_id

        public_id(s3_target_id)
        self.references = references
        self.s3_target_id = s3_target_id
        self.directory = private_directory(artifact_directory)

    @contextmanager
    def fetch(self, raw_request):
        request = read_request(raw_request)
        store = self.references.create_for_target(self.s3_target_id)
        points = discover_recovery_points(store, request["clusterIdentity"])
        selected = next((point for point in points
                         if point["recoveryPointId"] == request["recoveryPointId"]), None)
        if selected is None:
            raise OperationError("ops.protection.recovery_point_missing")
        file_name = selected["artifact"].get("fileName")
        if not isinstance(file_name, str):
            raise OperationError("ops.protection.native_recovery_unsupported")
        with tempfile.TemporaryDirectory(prefix="atlas-pg-restore-fetch-",
                                         dir=self.directory) as temporary:
            os_directory = Path(temporary)
            os_directory.chmod(0o700)
            manifest, artifact = fetch_recovery_point(
                store, request["clusterIdentity"], request["recoveryPointId"],
                os_directory / file_name,
            )
            if (manifest["targetId"] != self.s3_target_id
                    or manifest["objectKind"] != "postgresql"
                    or manifest["clusterIdentity"] != request["clusterIdentity"]
                    or manifest["recoveryPointId"] != request["recoveryPointId"]):
                raise OperationError("ops.protection.recovery_point_missing")
            yield manifest, artifact
