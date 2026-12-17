"""Verifiable detached signatures over exact file bytes and signing context."""

from __future__ import annotations

import base64
import hashlib
import json

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


def canonical(value: dict) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def sign(vault, owner: str, content: bytes, context: dict) -> bytes:
    payload = {
        "signer": owner,
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "context": context,
    }
    return canonical(
        {
            "algorithm": "Ed25519",
            "payload": payload,
            "signature": base64.b64encode(
                vault.signing_key(owner).sign(canonical(payload))
            ).decode("ascii"),
        }
    )


def verify(
    content: bytes, signature: bytes, *, public_key: str, owner: str, context: dict
) -> bool:
    try:
        envelope = json.loads(signature)
        if (
            type(envelope) is not dict
            or set(envelope) != {"algorithm", "payload", "signature"}
            or envelope["algorithm"] != "Ed25519"
        ):
            return False
        expected = {
            "signer": owner,
            "content_sha256": hashlib.sha256(content).hexdigest(),
            "context": context,
        }
        if envelope["payload"] != expected:
            return False
        Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public_key, validate=True)
        ).verify(
            base64.b64decode(envelope["signature"], validate=True), canonical(expected)
        )
        return True
    except (ValueError, TypeError, KeyError, InvalidSignature):
        return False
