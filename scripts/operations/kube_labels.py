# SPDX-License-Identifier: MIT
"""Represent full SHA-256 identities in Kubernetes label values."""
import base64
import re


def sha256_label(digest_hex: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", digest_hex):
        raise ValueError("expected a lowercase SHA-256 digest")
    return base64.b32encode(bytes.fromhex(digest_hex)).decode("ascii").rstrip("=").lower()


def is_sha256_label(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z2-7]{51}[aq]", value) is not None
