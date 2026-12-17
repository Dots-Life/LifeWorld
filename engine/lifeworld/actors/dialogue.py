"""Actor-owned receipts for identified user conversation requests."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json


class DialogueRequestError(ValueError):
    """Malformed input or a conflicting native request identity."""

    def __init__(self, message: str, *, conflict: bool = False):
        super().__init__(message)
        self.status = 409 if conflict else 400
        self.code = (
            "dialogue_request_conflict" if conflict else "dialogue_request_invalid"
        )


@dataclass(frozen=True)
class DialogueRequest:
    request_id: str
    actor_id: str
    message: str
    digest: str = field(init=False)
    event_id: str = field(init=False)
    deliver_via_outbox: bool = False
    # An interim delivery may be empty text; only that channel allows it.
    allow_empty: bool = False
    # I-17: return a structured, Agent-invisible simulator outcome.
    classify: bool = False

    def __post_init__(self):
        for name, value in (
            ("request_id", self.request_id),
            ("actor_id", self.actor_id),
        ):
            if (
                not isinstance(value, str)
                or not value
                or value.strip() != value
                or len(value) > 256
            ):
                raise DialogueRequestError(
                    f"dialogue {name} must be a nonempty identifier of at most 256 characters"
                )
        if not isinstance(self.message, str) or (
            not self.allow_empty and not self.message.strip()
        ):
            raise DialogueRequestError("dialogue message must be a nonempty string")
        if type(self.deliver_via_outbox) is not bool:
            raise DialogueRequestError("dialogue delivery mode must be boolean")

        # Decode/encode validation belongs to admission, before inference or
        # business writes. JSON parsers accept lone surrogate escapes.
        try:
            data = json.dumps(
                [self.actor_id, self.message],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            identity = self.request_id.encode("utf-8")
        except UnicodeError as error:
            raise DialogueRequestError(
                "dialogue request must contain valid Unicode"
            ) from error
        object.__setattr__(self, "digest", hashlib.sha256(data).hexdigest())
        object.__setattr__(
            self, "event_id", "dialogue-" + hashlib.sha256(identity).hexdigest()
        )

    def replay(self, receipts):
        previous = receipts.get(self.request_id)
        if previous is None:
            return None
        if previous["digest"] != self.digest:
            raise DialogueRequestError(
                "dialogue request identity was reused with different content or actor",
                conflict=True,
            )
        return dict(previous["response"])


def validate_receipts(value):
    if not isinstance(value, dict):
        raise DialogueRequestError("dialogue_receipts must be an object")
    for identity, row in value.items():
        if not isinstance(identity, str) or not identity or len(identity) > 256:
            raise ValueError("invalid dialogue receipt identity")
        if not isinstance(row, dict) or set(row) != {"digest", "response"}:
            raise ValueError("invalid dialogue receipt fields")
        digest, response = row["digest"], row["response"]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError("invalid dialogue receipt digest")
        if not isinstance(response, dict) or set(response) not in (
            {"reply", "asked_count"},
            {"reply", "asked_count", "outcome"},
        ):
            raise ValueError("invalid dialogue receipt response")
        if "outcome" in response and response["outcome"] not in (
            "continue",
            "acknowledge",
            "no_reply",
            "deferred",
        ):
            raise ValueError("invalid dialogue receipt outcome")
        if (
            not isinstance(response["reply"], str)
            or type(response["asked_count"]) is not int
            or response["asked_count"] < 0
        ):
            raise ValueError("invalid dialogue receipt response values")
    return value
