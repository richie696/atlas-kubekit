# SPDX-License-Identifier: MIT
"""Consumer-owned minimal contract for immutable recovery-point object storage."""
from dataclasses import dataclass
from typing import Optional, Protocol


class ObjectStoreError(Exception):
    """Redacted storage failure shared by providers; status 0 means no response was received."""

    def __init__(self, status, code):
        self.status = status
        self.code = code
        super().__init__(f"Object storage request failed ({status}, {code})")


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    etag: str


class ObjectStore(Protocol):
    @property
    def target_id(self) -> str: ...

    def put_bytes(self, key: str, data: bytes, if_absent: bool = False): ...
    def put_file(self, key: str, path, if_absent: bool = False): ...
    def get(self, key: str) -> bytes: ...
    def get_to_file(self, key: str, path, *, max_bytes: Optional[int] = None) -> None:
        """Create an absent file, enforce the optional byte ceiling, and remove partial output on error."""
        ...
    def head(self, key: str) -> StoredObject: ...
    def list(self, prefix: str, continuation_token: Optional[str] = None): ...


class ObjectDeleter(Protocol):
    """Optional destructive capability used only by retention cleanup adapters."""

    def delete(self, key: str) -> None:
        """Delete one object; deleting an already absent key is successful."""
        ...
