"""Encrypting document titles, names, files and text, bound to their owner.

Same AES-256-GCM key as stored integration tokens and health notes (TOKEN_ENCRYPTION_KEY,
required in production). The owner's id is the associated data, so a value copied into
another user's row can't be read. Without a key (local development only) values are kept
with a `p:` prefix so they still round-trip.
"""

import base64
import uuid

from app.core import crypto


def _bound(owner_id: uuid.UUID) -> str:
    return f"doc:{owner_id}"


def seal(value: str, owner_id: uuid.UUID) -> str:
    if not crypto.is_configured():
        return "p:" + value
    return crypto.encrypt(value, _bound(owner_id))


def unseal(value: str, owner_id: uuid.UUID) -> str | None:
    if value.startswith("p:"):
        return value[2:]
    try:
        return crypto.decrypt(value, _bound(owner_id))
    except (crypto.CryptoError, ValueError):
        return None


def seal_bytes(data: bytes, owner_id: uuid.UUID) -> str:
    return seal(base64.b64encode(data).decode("ascii"), owner_id)


def unseal_bytes(value: str, owner_id: uuid.UUID) -> bytes | None:
    text = unseal(value, owner_id)
    return None if text is None else base64.b64decode(text)
