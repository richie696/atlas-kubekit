# SPDX-License-Identifier: MIT
"""PostgreSQL server/tool version normalization shared by backup and restore engines."""
import re

from ..models import OperationError


def normalize_server_version(value):
    """Extract the numeric server version from vendor-decorated SHOW server_version output."""
    match = re.match(r"([0-9]+(?:\.[0-9]+){1,2})(?:\s|$)", value)
    if not match:
        raise OperationError("ops.protection.postgresql_tool")
    return match.group(1)


def postgres_major(version):
    parts = version.split(".")
    return ".".join(parts[:2]) if int(parts[0]) < 10 and len(parts) > 1 else parts[0]
