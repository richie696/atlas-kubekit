# SPDX-License-Identifier: MIT
"""Identity and UTC fields shared by protection records."""
from datetime import datetime
import re

from .schema import identifier, invalid


_RECOVERY_KEY_REFERENCE = re.compile(r"age/[A-Za-z0-9._-]+@v[1-9][0-9]*")


def public_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        invalid()


def recovery_key_reference(value):
    """Validate a versioned key reference while retaining legacy public IDs."""
    if isinstance(value, str) and _RECOVERY_KEY_REFERENCE.fullmatch(value):
        return
    public_id(value)


def utc_timestamp(value):
    # Require a complete date and UTC time regardless of Python's ISO parser version.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value
    ):
        invalid()
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        invalid()


def validate_source(record):
    identifier(record["clusterIdentity"], uid=True)
    for key in ("objectId", "objectName"):
        public_id(record[key])
    kind = record["objectKind"]
    if kind == "persistentvolumeclaim":
        identifier(record["namespace"])
        identifier(record["objectName"])
        identifier(record["objectId"], uid=True)
    elif kind not in ("control-plane", "postgresql") or record["namespace"] is not None:
        invalid()
