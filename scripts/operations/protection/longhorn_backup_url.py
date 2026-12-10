# SPDX-License-Identifier: MIT
"""Parse Longhorn native backup URLs without exposing them in public records."""
import re
from urllib.parse import parse_qsl, urlsplit

from ..models import OperationError


def backup_id(url, volume_name):
    """Extract the opaque backup query value and bind it to its Longhorn volume."""
    try:
        parsed = urlsplit(url)
        if (parsed.scheme not in ("s3", "nfs", "cifs", "azblob", "gs")
                or parsed.fragment or not parsed.netloc):
            raise ValueError()
        parameters = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        if len(parameters) != 2 or {key for key, _ in parameters} != {"backup", "volume"}:
            raise ValueError()
        values = dict(parameters)
        component = values["backup"]
        if (values["volume"] != volume_name
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", component)):
            raise ValueError()
        return component
    except (ValueError, AttributeError, TypeError):
        raise OperationError("ops.protection.longhorn_integrity") from None
