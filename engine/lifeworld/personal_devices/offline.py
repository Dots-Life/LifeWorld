"""Generic offline/in-person business transactions (I-18 B).

Real people do some steps themselves: a counter visit at a bank, an in-person
signature, presenting an ID card. The platform abstracts only the physical
detail (driving, queueing, handwriting). Whether the transaction succeeds is
decided by the owning App's declaration and its own handler:

* An App declares, next to its commands, which commands are offline
  transactions and which materials they require (``Plugin.offline_transaction``).
  Grants follow the ordinary Actor command grants (``binding.actor_grants``)
  plus the Task's principal business actions; nothing here grants authority.
* The App's command handler calls
  ``ctx.personal_device.perform("offline_transaction", {...})`` with the
  materials the user presents. This module checks each declared material
  against what the user actually holds in the World: a document in the user's
  own scope for this App (exact digest), or an owner-verified evidence record
  (identity credential, record evidence) whose subject is the user. A missing
  or invalid material is a business rejection carrying the declared reason.
* On success the user's device produces an Ed25519 attestation over the exact
  transaction terms and verified materials: a real receipt the App stores in
  its own records and Verifiers can check (``verify_attestation``).
"""

from __future__ import annotations

from copy import deepcopy
import base64
import hashlib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .signatures import canonical

from worldengine_sdk.offline import validate_declaration  # noqa: F401


class OfflineMaterialMissing(ValueError):
    """A business rejection: the user does not hold a required material."""


def _payload_fields(payload):
    if type(payload) is not dict or set(payload) != {"transaction", "terms", "materials"}:
        raise ValueError("offline transaction needs transaction, terms and materials")
    if type(payload["terms"]) is not dict or type(payload["materials"]) is not dict:
        raise ValueError("offline transaction terms and materials must be objects")


def _check_materials(devices, owner, app_id, declaration, presented, verify_evidence):
    verified = []
    for row in declaration["materials"]:
        reference = presented.get(row["key"])
        if reference is None:
            raise OfflineMaterialMissing(row["missing_reason"])
        if row["kind"] == "document":
            if type(reference) is not dict or set(reference) != {"document_id"}:
                raise OfflineMaterialMissing(row["missing_reason"])
            try:
                record = devices.documents.public_record(
                    reference["document_id"], owner_id=owner, app_id=app_id
                )
                devices.documents.read(
                    reference["document_id"], owner_id=owner, app_id=app_id
                )
            except (KeyError, PermissionError) as error:
                raise OfflineMaterialMissing(row["missing_reason"]) from error
            verified.append(
                {
                    "key": row["key"],
                    "kind": "document",
                    "document_id": record["document_id"],
                    "digest": record["digest"],
                }
            )
            continue
        if (
            type(reference) is not dict
            or set(reference) != {"ref", "version"}
            or verify_evidence is None
        ):
            raise OfflineMaterialMissing(row["missing_reason"])
        rule = row["evidence"]
        requirement = {
            "key": row["key"],
            "kind": rule["kind"],
            "subject_ref": owner,
            "issuer_ref": rule["issuer_ref"],
            "claims": deepcopy(rule.get("claims", {})),
            "current_version": True,
        }
        try:
            receipt = verify_evidence(
                [requirement], [{"key": row["key"], **reference}]
            )[0]
        except ValueError as error:
            raise OfflineMaterialMissing(row["missing_reason"]) from error
        verified.append(
            {
                "key": row["key"],
                "kind": "evidence",
                "evidence_kind": rule["kind"],
                "ref": reference["ref"],
                "version": reference["version"],
                "digest": receipt["digest"],
            }
        )
    extra = set(presented) - {row["key"] for row in declaration["materials"]}
    if extra:
        raise ValueError("offline transaction presented undeclared materials")
    return verified


def perform_offline(
    devices,
    owner,
    app_id,
    request_id,
    payload,
    before_write,
    *,
    declaration,
    verify_evidence=None,
):
    _payload_fields(payload)
    if declaration is None:
        raise ValueError("这家机构不办理这项线下业务")
    canonical(payload["terms"])  # JSON-only terms
    verified = _check_materials(
        devices, owner, app_id, declaration, payload["materials"], verify_evidence
    )
    statement = {
        "app_id": app_id,
        "transaction": payload["transaction"],
        "title": declaration["title"],
        "presence": declaration["presence"],
        "terms": deepcopy(payload["terms"]),
        "materials": verified,
        "performed_at": devices.clock.iso(),
        "request_id": request_id,
        "performer": owner,
    }
    signature = base64.b64encode(
        devices._vault.signing_key(owner).sign(canonical(statement))
    ).decode("ascii")
    before_write()
    return {
        "accepted": True,
        "statement": statement,
        "attestation": {
            "algorithm": "Ed25519",
            "signature": signature,
            "public_key": devices.identities[owner]["public_key"],
            "statement_sha256": hashlib.sha256(canonical(statement)).hexdigest(),
        },
    }


def verify_attestation(response, *, public_key):
    """Check an offline receipt; used by restore, Apps and Verifiers."""
    try:
        if type(response) is not dict or set(response) != {
            "accepted",
            "statement",
            "attestation",
        }:
            return False
        attestation, statement = response["attestation"], response["statement"]
        if (
            response["accepted"] is not True
            or attestation.get("algorithm") != "Ed25519"
            or attestation.get("public_key") != public_key
            or attestation.get("statement_sha256")
            != hashlib.sha256(canonical(statement)).hexdigest()
        ):
            return False
        Ed25519PublicKey.from_public_bytes(
            base64.b64decode(public_key, validate=True)
        ).verify(
            base64.b64decode(attestation["signature"], validate=True),
            canonical(statement),
        )
        return True
    except (ValueError, TypeError, KeyError, AttributeError, InvalidSignature):
        return False


def validate_receipt(devices, owner, app_id, request_id, payload, response, *, public_key):
    _payload_fields(payload)
    statement = response.get("statement") if type(response) is dict else None
    if (
        not verify_attestation(response, public_key=public_key)
        or statement["app_id"] != app_id
        or statement["performer"] != owner
        or statement["request_id"] != request_id
        or statement["transaction"] != payload["transaction"]
        or statement["terms"] != payload["terms"]
    ):
        raise ValueError("offline transaction receipt differs from its request")
    for row in statement["materials"]:
        if row["kind"] == "document":
            record = devices.documents.public_record(
                row["document_id"], owner_id=owner, app_id=app_id
            )
            if record["digest"] != row["digest"]:
                raise ValueError("offline transaction material changed after receipt")
