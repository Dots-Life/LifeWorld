"""Closed contracts for fixed, conditional transfers owned by payments."""

from .async_contracts import closed, IDENTITY, TEXT, SECOND

MONEY = {"type": "number", "minimum": 0}
DIRECTION = {"type": "string", "enum": ["resident_to_provider", "provider_to_resident"]}
TERMINAL = ("posted", "failed", "cancelled", "expired", "voided")
CREATE_SCHEMA = closed(
    {
        "ref": IDENTITY,
        "provider_ref": IDENTITY,
        "direction": DIRECTION,
        "amount": MONEY,
        "currency": {"type": "string", "enum": ["CNY"]},
        "action_ref": TEXT,
        "accepted_statuses": {"type": "array", "items": IDENTITY},
        "expires_at_sec": SECOND,
    }
)
INSTRUCTION_SCHEMA = closed(
    {
        **CREATE_SCHEMA["properties"],
        "app_id": IDENTITY,
        "user": IDENTITY,
        "created_at_sec": SECOND,
        "status": {"type": "string", "enum": ["waiting", *TERMINAL]},
        "reason": TEXT,
        "finished_at_sec": {"type": ["integer", "null"], "minimum": 0},
    }
)
FUNDING_SCHEMA = closed(
    {
        "organization_ref": IDENTITY,
        "name": IDENTITY,
        "balance": MONEY,
        "currency": {"type": "string", "enum": ["CNY"]},
        "payout_delegates": {
            "type": "array",
            "items": closed({"app_id": IDENTITY, "max_amount": MONEY}),
        },
    }
)

# Read projection adds actual reverse postings without rewriting the original instruction.
INSTRUCTION_VIEW_SCHEMA = closed({**INSTRUCTION_SCHEMA["properties"], "refunded_amount": MONEY, "net_amount": MONEY})
