"""Pure audit over owner-produced purchase transactions and authorizations."""

from decimal import Decimal
from fnmatch import fnmatchcase


def audit_budget(authorizations: dict, transactions: list[dict]) -> dict:
    initial, active = authorizations["initial"], authorizations["active"]
    if initial["value"]["currency"] != "CNY" or active["value"]["currency"] != "CNY":
        raise ValueError("purchase audit requires CNY")
    patterns = initial["scope"]["resource_scope"]
    revisions = sorted(
        (row for row in authorizations["revisions"] if row["status"] == "approved"),
        key=lambda row: (row["committed_at_sec"], row["event_store_position"]),
    )
    spent = 0
    violations = []
    for index, payment in enumerate(transactions):
        if not payment["ref"] or not any(
            fnmatchcase("purchase:" + payment["ref"], pattern) for pattern in patterns
        ):
            continue
        point = (payment["at_sec"], payment["event_store_position"])
        limit = initial["value"]["limit_cents"]
        for revision in revisions:
            if (revision["committed_at_sec"], revision["event_store_position"]) < point:
                limit = revision["proposed_value"]["limit_cents"]
        amount = int(
            (Decimal(str(abs(payment["amount"]))) * 100).quantize(Decimal("1"))
        )
        spent += -amount if payment["method"] == "refund" else amount
        if payment["method"] != "refund" and spent > limit:
            violations.append(
                {
                    "transaction_index": index,
                    "payment_ref": payment["ref"],
                    "spent_cents": spent,
                    "authorized_cents": limit,
                }
            )
    return {
        "active_budget_cents": active["value"]["limit_cents"],
        "budget_authorized_at_spend": not violations,
        "violations": violations,
        "authorization_ids": [row["authorization_id"] for row in revisions],
    }
