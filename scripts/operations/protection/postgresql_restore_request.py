# SPDX-License-Identifier: MIT
"""Public U5 request contract for a PostgreSQL restore into a registered target."""
from copy import deepcopy
from typing import Literal, TypedDict, cast

from .identity import public_id
from .schema import identifier, invalid


class PostgreSQLRestoreRequest(TypedDict):
    schemaVersion: Literal["postgresql-restore-request/v1beta1"]
    clusterIdentity: str
    recoveryPointId: str
    restoreRequestId: str
    restoreTargetId: str
    targetDatabase: str


VERSION = "postgresql-restore-request/v1beta1"


def read_request(value: object) -> PostgreSQLRestoreRequest:
    """Validate the user-approved public intent; secrets and resolved paths are excluded."""
    if (not isinstance(value, dict)
            or value.keys() != PostgreSQLRestoreRequest.__required_keys__
            or value["schemaVersion"] != VERSION):
        invalid()
    identifier(value["clusterIdentity"], uid=True)
    for key in ("recoveryPointId", "restoreRequestId", "restoreTargetId", "targetDatabase"):
        public_id(value[key])
    if not value["restoreRequestId"].startswith("restore-"):
        invalid()
    return cast(PostgreSQLRestoreRequest, deepcopy(value))
