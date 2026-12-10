# SPDX-License-Identifier: MIT
"""Public C2 request contract for one isolated control-plane restore."""
from copy import deepcopy
from typing import Literal, TypedDict, cast

from .identity import public_id
from .schema import identifier, invalid


class ControlPlaneRestoreRequest(TypedDict):
    schemaVersion: Literal["control-plane-restore-request/v1beta1"]
    clusterIdentity: str
    recoveryPointId: str
    restoreRequestId: str
    restoreTargetId: str


VERSION = "control-plane-restore-request/v1beta1"


def read_request(value: object) -> ControlPlaneRestoreRequest:
    """Accept only explicit source point and registered destination identities."""
    if (not isinstance(value, dict)
            or value.keys() != ControlPlaneRestoreRequest.__required_keys__
            or value["schemaVersion"] != VERSION):
        invalid()
    identifier(value["clusterIdentity"], uid=True)
    for key in ("recoveryPointId", "restoreRequestId", "restoreTargetId"):
        public_id(value[key])
    if not value["restoreRequestId"].startswith("restore-"):
        invalid()
    return cast(ControlPlaneRestoreRequest, deepcopy(value))
