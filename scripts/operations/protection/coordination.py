# SPDX-License-Identifier: MIT
"""Single-manager coordination for destructive S3 retention and recovery reads."""
import hashlib
import os
from pathlib import Path

from ..locking import exclusive_lock, shared_lock
from .identity import public_id


def _lock_directory():
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    if not base.is_absolute():
        base = Path.home() / ".local" / "state"
    return base / "atlas-kubekit" / "locks"


def _lock_name(target_id):
    public_id(target_id)
    suffix = hashlib.sha256(target_id.encode("utf-8")).hexdigest()
    return "s3-target-" + suffix


def recovery_read_lock(target_id):
    """Allow parallel reads while excluding retention for the same target on this manager."""
    return shared_lock(_lock_directory(), _lock_name(target_id))


def retention_write_lock(target_id):
    """Exclude recovery reads and other retention operations for the same target."""
    return exclusive_lock(_lock_directory(), _lock_name(target_id))
